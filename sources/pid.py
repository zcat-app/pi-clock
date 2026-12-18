"""Live Golemio departures and PID alerts.
GTFS supplies an estimated usual headsign per line/direction for supplementary
display. The departure API supplies the actual trip destination in trip.headsign.
"""
import math
import logging
import xml.etree.ElementTree as ET
import csv
import io
import json
import os
import tempfile
import time
import threading
import zipfile
from collections import Counter
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

API = "https://api.golemio.cz/v2/pid/departureboards"
GTFS_URL = "https://data.pid.cz/PID_GTFS.zip"

GTFS_MAX_BYTES = 128 * 1024 * 1024

GTFS_NAMES = {0: "tram", 1: "metro", 2: "train", 3: "bus", 4: "ferry", 7: "funicular"}
_NAME_TO_GTFS = {name: code for code, name in GTFS_NAMES.items()}
TZ = ZoneInfo("Europe/Prague")
_DATETIME_TYPE = datetime


def _normalize_route_type(value):
    """Normalize numeric GTFS route type IDs, numeric strings, and named types."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return GTFS_NAMES.get(value, str(value))
    text = str(value).strip().lower()
    if not text:
        return None
    try:
        code = int(text)
    except ValueError:
        return text
    return GTFS_NAMES.get(code, str(code))


def _route_type_code(value):
    """Best-effort integer GTFS route type for badge styling."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    text = str(value).strip().lower()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return _NAME_TO_GTFS.get(text)


def _normalize_trip_id(value):
    """Return a hashable non-blank string trip ID, or None for invalid/unhashable values."""
    if isinstance(value, str):
        text = value.strip()
        return text or None
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return None


def _to_utc(dt):
    if dt.tzinfo is None:
        return dt.replace(tzinfo=TZ).astimezone(timezone.utc)
    return dt.astimezone(timezone.utc)


def _alert_active(alert, now):
    start = alert.get("start")
    end = alert.get("end")
    if start and start > now:
        return False
    if end and end < now:
        return False
    return True


def _parse_alert_epoch(raw_text):
    """Parse an RSS dateFrom/dateTo epoch field.
    Missing, blank, or '0' means unbounded (None, True).
    Non-integer, negative, or out-of-range values return (None, False)."""
    if raw_text is None:
        return None, True
    text = raw_text.strip()
    if not text:
        return None, True
    try:
        val = int(text)
    except ValueError:
        return None, False
    if val == 0:
        return None, True
    if val < 0:
        return None, False
    try:
        _DATETIME_TYPE.fromtimestamp(val, TZ)
    except (OverflowError, OSError, ValueError):
        return None, False
    return val, True


def _valid_gtfs_mapping(routes, trip_dir):
    """Verify nested GTFS routes/trip_dir shapes and usable string IDs."""
    if not isinstance(routes, dict) or not routes:
        return False
    if not isinstance(trip_dir, dict) or not trip_dir:
        return False
    all_dirs = set()
    for line, dirs in routes.items():
        if not isinstance(line, str) or not line.strip():
            return False
        if not isinstance(dirs, dict) or not dirs:
            return False
        for d, term in dirs.items():
            if not isinstance(d, str) or not d.strip():
                return False
            if not isinstance(term, str) or not term.strip():
                return False
            all_dirs.add(d)
    has_usable_dir = False
    for tid, d in trip_dir.items():
        if not isinstance(tid, str) or not tid.strip():
            return False
        if not isinstance(d, str) or not d.strip():
            return False
        if d in all_dirs:
            has_usable_dir = True
    return has_usable_dir

_MOCK_DEPARTURES = [
    {"type": 1, "line": "A", "headsign": "Náměstí Míru", "minutes": 4, "time": "14:32", "delay_min": None, "night": False, "substitute": False, "platform": "A", "canceled": False},
    {"type": 0, "line": "22", "headsign": "Karlovo náměstí", "minutes": 7, "time": "14:35", "delay_min": 2, "night": False, "substitute": False, "platform": "1", "canceled": False},
    {"type": 3, "line": "101", "headsign": "U Lípy", "minutes": 12, "time": "14:40", "delay_min": None, "night": False, "substitute": False, "platform": None, "canceled": True},
    {"type": 2, "line": "S1", "headsign": "Kolín", "minutes": 18, "time": "14:46", "delay_min": 5, "night": False, "substitute": False, "platform": None, "canceled": False},
    {"type": 0, "line": "91", "headsign": "Ořechová", "minutes": 42, "time": "15:10", "delay_min": None, "night": True, "substitute": False, "platform": "3", "canceled": False},
]


class PidSource:
    def __init__(self, cfg, state_dir=None):
        p = cfg.get("pid", {})
        self.enabled = bool(p.get("enabled") and p.get("api_key"))
        self.api_key = p.get("api_key", "")
        self.gtfs_refresh_days = max(1, p.get("gtfs_refresh_days", 7))
        self.stops = []
        for s in p.get("stops", []):
            if isinstance(s, str):
                self.stops.append({"name": s, "types": None, "default": False, "label": None})
            else:
                raw_types = s.get("types") or []
                types = list(dict.fromkeys(
                    nt for nt in (_normalize_route_type(t) for t in raw_types) if nt is not None
                ))
                self.stops.append({"name": s.get("name", ""), "types": types or None,
                                   "default": bool(s.get("default")), "label": s.get("label")})
        if self.stops and not any(s["default"] for s in self.stops):
            self.stops[0]["default"] = True
        self.poll = max(20, p.get("poll_departures_seconds", 45))
        self.alert_poll = max(60, p.get("poll_news_minutes", 3) * 60)
        self._feeds = {}
        self._feed_incomplete = {}
        self._alerts_polled = False
        self.mock = False
        self._lock = threading.Lock()
        self._dismissed = set()
        self._stop_ev = threading.Event()
        self._thread = None
        self._active_idx = 0
        self._visible = False
        self._priority_used = False
        self._wake = threading.Event()
        self._data = {}
        self._fail = {}
        self._next_fetch = {}
        self._routes = {}    # short_name -> {"0": terminal, "1": terminal}
        self._trip_dir = {}  # trip_id -> "0"/"1"
        self._routes_loaded = False
        self._routes_fetched_at = None
        if state_dir:
            os.makedirs(state_dir, exist_ok=True)
            self._routes_path = os.path.join(state_dir, "pid_routes.json")
        else:
            self._routes_path = None

    # -- lifecycle ----------------------------------------------------------
    def start(self):
        if not self.mock:
            threading.Thread(target=self._alerts_loop, daemon=True).start()
        if not self.enabled:
            return
        threading.Thread(target=self._routes_loop, daemon=True).start()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _routes_fresh(self, now_utc=None):
        with self._lock:
            has_routes = bool(self._routes)
            fetched_at = self._routes_fetched_at
        if not has_routes or fetched_at is None:
            return False
        now = _to_utc(now_utc if now_utc is not None else datetime.now(timezone.utc))
        age = now - fetched_at
        return timedelta(0) <= age < timedelta(days=self.gtfs_refresh_days)

    def _check_routes(self):
        """Load persisted GTFS mapping once at startup; refresh only when due."""
        if not self._routes_loaded:
            self._routes_loaded = True
            try:
                self._load_routes()
            except Exception:
                pass
        if self._routes_fresh():
            return True
        try:
            self._fetch_routes()
            return True
        except Exception:
            return False

    def _routes_loop(self):
        while not self._stop_ev.is_set():
            self._check_routes()
            self._stop_ev.wait(6 * 3600)

    def set_mock(self, on=True):
        self.mock = on
        if on:
            now = datetime.now()
            for i in range(max(1, len(self.stops))):
                self._data[i] = {"fetched_at": now, "departures": _MOCK_DEPARTURES}

    def default_idx(self):
        return next((i for i, s in enumerate(self.stops) if s["default"]), 0)

    def set_active(self, idx):
        changed = False
        with self._lock:
            if idx != self._active_idx:
                self._active_idx = idx
                changed = True
        if changed:
            self._wake.set()

    def set_visible(self, on):
        """Prioritize the visible stop; every stop also supplies the info ticker."""
        with self._lock:
            self._visible = bool(on)
        if on:
            self._wake.set()

    # -- GTFS: canonical per-direction terminals ------------------------------
    def _load_routes(self):
        """Load persisted map; returns True when fresh enough."""
        if not self._routes_path or not os.path.exists(self._routes_path):
            return False
        try:
            with open(self._routes_path, encoding="utf-8") as f:
                d = json.load(f)
            if not isinstance(d, dict):
                return False
            fetched_raw = d.get("fetched")
            if not isinstance(fetched_raw, str):
                return False
            fetched = _to_utc(_DATETIME_TYPE.fromisoformat(fetched_raw))
            routes = d.get("routes")
            trip_dir = d.get("trip_dir")
            if _valid_gtfs_mapping(routes, trip_dir):
                with self._lock:
                    self._routes = routes
                    self._trip_dir = trip_dir
                    self._routes_fetched_at = fetched
                return self._routes_fresh()
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            pass
        return False

    def _fetch_routes(self):
        """Download PID GTFS and derive, from routes.txt + trips.txt only:
        routes:   short_name -> {"0": terminal, "1": terminal}
                  (canonical terminal = most frequent trip_headsign per
                  line+direction — this is a frequency-based estimate)
        trip_dir: trip_id -> direction, binding live departures to a side.
        Runs weekly in a background thread; takes seconds."""
        # Raspberry Pi OS mounts /tmp in RAM. Use the device cache volume.
        archive_dir = os.path.dirname(self._routes_path) if self._routes_path else None
        with tempfile.TemporaryFile(dir=archive_dir) as archive:
            with requests.get(GTFS_URL, stream=True, timeout=300) as response:
                response.raise_for_status()
                for chunk in response.iter_content(256 * 1024):
                    if archive.tell() + len(chunk) > GTFS_MAX_BYTES:
                        raise ValueError("GTFS archive exceeds download limit")
                    archive.write(chunk)
            return self._read_routes(archive)

    def _read_routes(self, archive):
        route_short = {}   # route_id -> short_name
        tally = {}         # (short_name, direction) -> Counter(trip_headsign)
        trip_dir = {}      # trip_id -> direction
        with zipfile.ZipFile(archive) as z:
            names = z.namelist()
            with z.open(next(n for n in names if n.endswith("routes.txt"))) as f:
                for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8")):
                    rid = (row.get("route_id") or "").strip()
                    sn = (row.get("route_short_name") or "").strip()
                    if rid and sn:
                        route_short[rid] = sn
            with z.open(next(n for n in names if n.endswith("trips.txt"))) as f:
                for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8")):
                    rid = (row.get("route_id") or "").strip()
                    sn = route_short.get(rid)
                    tid = (row.get("trip_id") or "").strip()
                    if not sn or not tid:
                        continue
                    d = (row.get("direction_id") or "").strip() or "0"
                    trip_dir[tid] = d
                    head = (row.get("trip_headsign") or "").strip()
                    if head:
                        tally.setdefault((sn, d), Counter())[head] += 1
        routes = {}
        for (sn, d), c in tally.items():
            routes.setdefault(sn, {})[d] = c.most_common(1)[0][0]
        if not _valid_gtfs_mapping(routes, trip_dir):
            raise ValueError("GTFS archive produced no usable route mapping")
        fetched_at = _to_utc(datetime.now(timezone.utc))
        with self._lock:
            self._routes = routes
            self._trip_dir = trip_dir
            self._routes_fetched_at = fetched_at
            self._routes_loaded = True
        if self._routes_path:
            tmp_path = f"{self._routes_path}.tmp"
            try:
                with open(tmp_path, "w", encoding="utf-8") as f:
                    json.dump({"fetched": fetched_at.isoformat(),
                               "routes": routes, "trip_dir": trip_dir},
                              f, ensure_ascii=False)
                os.replace(tmp_path, self._routes_path)
            except OSError:
                try:
                    if os.path.exists(tmp_path):
                        os.unlink(tmp_path)
                except OSError:
                    pass
                raise
        return routes

    # -- departures polling -----------------------------------------------------
    def _next_due_stop(self, now):
        """Select the next due stop fairly (most-overdue first) while allowing the
        visible stop bounded priority when feasible without starving other stops."""
        n = len(self.stops)
        if n == 0:
            return None, None
        due = []
        soonest = None
        for i in range(n):
            nf = self._next_fetch.get(i)
            if nf is not None and (soonest is None or nf < soonest):
                soonest = nf
            if nf is None or now >= nf:
                due.append((nf, i))
        if not due:
            return None, soonest
        with self._lock:
            visible = self._visible
            active = self._active_idx
        due.sort(key=lambda item: (
            0 if item[0] is None else 1,
            0.0 if item[0] is None else item[0],
            0 if (visible and item[1] == active) else 1,
            item[1],
        ))
        oldest_nf, oldest_idx = due[0]
        if (
            visible
            and active != oldest_idx
            and any(i == active for _, i in due)
            and oldest_nf is not None
            and not self._priority_used
            and (now - oldest_nf) < self.poll
        ):
            self._priority_used = True
            return active, soonest
        if not (visible and oldest_idx == active):
            self._priority_used = False
        return oldest_idx, soonest

    def _poll_step(self):
        self._wake.clear()
        now = time.monotonic()
        idx, soonest = self._next_due_stop(now)
        if idx is not None:
            self._fetch(idx)
            done = time.monotonic()
            with self._lock:
                failures = self._fail.get(idx, 0)
            self._next_fetch[idx] = done + self.poll * 2 ** min(failures, 4)
            return 0.0
        if soonest is None:
            return 1.0
        return max(0.05, min(1.0, soonest - now))

    def _loop(self):
        self._stop_ev.wait(2)
        while not self._stop_ev.is_set():
            wait = self._poll_step()
            if wait > 0 and not self._wake.is_set():
                self._stop_ev.wait(wait)

    def _fetch(self, idx):
        stop = self.stops[idx]
        try:
            r = requests.get(
                API,
                params={"names": stop["name"], "limit": 12, "minutesAfter": 360},
                headers={"X-Access-Token": self.api_key},
                timeout=12,
            )
            r.raise_for_status()
            deps = []
            now = datetime.now(TZ)
            for b in r.json().get("departures", []):
                if not isinstance(b, dict):
                    continue
                route = b.get("route") if isinstance(b.get("route"), dict) else {}
                raw_t = route.get("type")
                t = _route_type_code(raw_t)
                tname = _normalize_route_type(raw_t)
                if stop["types"] and tname not in stop["types"]:
                    continue
                ts = b.get("departure_timestamp") if isinstance(b.get("departure_timestamp"), dict) else {}
                iso = ts.get("predicted") or ts.get("scheduled")
                delay = b.get("delay") if isinstance(b.get("delay"), dict) else {}
                trip = b.get("trip") if isinstance(b.get("trip"), dict) else {}
                minutes = None
                time_str = None
                departure_at = None
                if isinstance(iso, str) and iso:
                    try:
                        dt = _DATETIME_TYPE.fromisoformat(iso)
                        minutes = int((dt - now).total_seconds() // 60)
                        departure_at = dt.timestamp()
                        time_str = dt.strftime("%H:%M")
                    except ValueError:
                        pass
                if minutes is None:
                    try:
                        minutes = int(ts.get("minutes"))
                    except (TypeError, ValueError):
                        continue
                headsign = trip.get("headsign").strip() if isinstance(trip.get("headsign"), str) else ""
                stop_info = b.get("stop") if isinstance(b.get("stop"), dict) else {}
                deps.append({
                    "type": t,
                    "line": str(route.get("short_name", "")).strip(),
                    "headsign": headsign,
                    "minutes": minutes,
                    "departure_at": departure_at,
                    "time": time_str,
                    "delay_min": delay.get("minutes") if delay.get("is_available") else None,
                    "night": bool(route.get("is_night")),
                    "substitute": bool(route.get("is_substitute_transport")),
                    "platform": stop_info.get("platform_code"),
                    "canceled": bool(trip.get("is_canceled")),
                    "trip_id": _normalize_trip_id(trip.get("id")),
                })
            deps.sort(key=lambda x: x["minutes"] if x["minutes"] is not None else 999)
            with self._lock:
                self._data[idx] = {"fetched_at": datetime.now(), "departures": deps[:10]}
                self._fail[idx] = 0
        except Exception:
            with self._lock:
                self._fail[idx] = self._fail.get(idx, 0) + 1

    # -- read side ------------------------------------------------------------
    def snapshot(self, idx):
        with self._lock:
            data = self._data.get(idx)
            failures = self._fail.get(idx, 0)
            if data and not self.mock:
                now = datetime.now()
                age = (now - data["fetched_at"]).total_seconds()
                if failures or age >= 2 * self.poll:
                    data = dict(data, stale=True, departures=[])
                else:
                    departures = []
                    for departure in data["departures"]:
                        target = departure.get("departure_at")
                        if target is None:
                            target = data["fetched_at"].timestamp() + departure["minutes"] * 60
                        seconds = target - now.timestamp()
                        if seconds >= -60:
                            departures.append(dict(departure, minutes=max(0, math.ceil(seconds / 60))))
                    data = dict(data, departures=departures)
            return data, failures

    def terminal_for(self, dep):
        """Canonical line terminal for this trip's direction (GTFS), or None."""
        if not isinstance(dep, dict):
            return None
        tid = _normalize_trip_id(dep.get("trip_id"))
        line = dep.get("line")
        if not tid or not isinstance(line, str) or not line:
            return None
        with self._lock:
            trip_dir = self._trip_dir
            routes = self._routes
        if not isinstance(trip_dir, dict) or not isinstance(routes, dict):
            return None
        d = trip_dir.get(tid)
        if not isinstance(d, str) or not d:
            return None
        by_dir = routes.get(line)
        if not isinstance(by_dir, dict):
            return None
        term = by_dir.get(d)
        return term if isinstance(term, str) and term else None

    def _poll_alerts_once(self):
        fetched = {}
        incomplete = {}
        for kind in ("mimoradnosti", "vyluky"):
            try:
                rows, had_invalid = self._fetch_alerts_checked(kind)
            except (requests.RequestException, ValueError, ET.ParseError, LookupError, UnicodeError) as exc:
                logging.warning("PID %s feed unavailable: %s", kind, exc)
                rows, had_invalid = None, True
            fetched[kind] = rows
            incomplete[kind] = had_invalid
        with self._lock:
            for kind in ("mimoradnosti", "vyluky"):
                self._feeds[kind] = fetched[kind]
                self._feed_incomplete[kind] = incomplete[kind]
            self._alerts_polled = True
            if self._alerts_complete_locked():
                self._dismissed.intersection_update(
                    a["id"] for rows in self._feeds.values() for a in rows)

    def _alerts_loop(self):
        while not self._stop_ev.is_set():
            self._poll_alerts_once()
            self._stop_ev.wait(self.alert_poll)

    def _fetch_alerts_checked(self, kind):
        with requests.get(f"https://pid.cz/feed/rss-{kind}/", timeout=12, stream=True) as response:
            response.raise_for_status()
            xml = bytearray()
            for chunk in response.iter_content(32768):
                xml.extend(chunk)
                if len(xml) > 4 * 1024 * 1024:
                    raise ValueError("oversize alert feed")
        try:
            root = ET.fromstring(xml)
        except (ET.ParseError, LookupError, UnicodeError) as exc:
            raise ValueError(f"invalid alert XML: {exc}") from exc
        channel = root.find("channel")
        if channel is None:
            raise ValueError("missing RSS channel")
        now = time.time()
        rows = []
        had_invalid = False
        for item in channel.findall("item"):
            title = (item.findtext("title") or "").strip()
            guid = (item.findtext("guid") or "").strip() or (item.findtext("link") or "").strip()
            if not title or not guid:
                had_invalid = True
                logging.warning("PID %s item skipped due to missing title or id", kind)
                continue
            start, start_ok = _parse_alert_epoch(item.findtext("dateFrom"))
            end, end_ok = _parse_alert_epoch(item.findtext("dateTo"))
            if not start_ok or not end_ok or (start is not None and end is not None and end < start):
                had_invalid = True
                logging.warning("PID %s item %s skipped due to invalid timing", kind, guid)
                continue
            if end is not None and end < now:
                continue
            lines = ", ".join(x.text.strip() for x in item.findall("lines/line") if x.text and x.text.strip())
            created = _DATETIME_TYPE.fromtimestamp(start, TZ) if start is not None else None
            rows.append({
                "id": f"{kind}/{guid}", "text": title, "lines": lines,
                "kind": kind,
                "start": start,
                "end": end,
                "created": created,
            })
        rows.sort(key=lambda row: row["created"].timestamp() if row["created"] else 0, reverse=True)
        active_count = sum(1 for row in rows if _alert_active(row, now))
        logging.info("PID %s: %d active notices (%d retained)", kind, active_count, len(rows))
        return rows, had_invalid

    def _fetch_alerts(self, kind):
        rows, had_invalid = self._fetch_alerts_checked(kind)
        with self._lock:
            self._feed_incomplete[kind] = had_invalid
        return rows

    def _alerts_ready_locked(self):
        return self.mock or self._alerts_polled or bool(self._feeds)

    def _alerts_complete_locked(self):
        return (
            self.mock
            or (
                len(self._feeds) == 2
                and None not in self._feeds.values()
                and not any(self._feed_incomplete.values())
            )
        )

    def alerts_snapshot(self):
        """Return (active_alerts, complete) sampled atomically under one lock."""
        if self.mock:
            return [{
                "id": "mock-1",
                "severity": "warning",
                "text": "Výluka: tramvaje X na Václavském náměstí, "
                        "náhradní doprava od Hlavního nádraží (demo)",
                "created": datetime.now(),
            }], True
        now = time.time()
        with self._lock:
            rows = [
                a for kind in ("mimoradnosti", "vyluky")
                for a in (self._feeds.get(kind) or [])
                if _alert_active(a, now)
            ]
            complete = self._alerts_complete_locked()
        return rows, complete

    @property
    def alerts_ready(self):
        with self._lock:
            return self._alerts_ready_locked()

    @property
    def alerts_complete(self):
        with self._lock:
            return self._alerts_complete_locked()

    def alerts(self):
        return self.alerts_snapshot()[0]

    def undismissed(self):
        with self._lock:
            dis = set(self._dismissed)
        return [a for a in self.alerts() if a["id"] not in dis]

    def dismiss_all(self, ids):
        with self._lock:
            self._dismissed.update(ids)
