"""Open-Meteo weather source with disk cache + friendly background polling."""
import json
import math
import os
import random
import threading
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

API = "https://api.open-meteo.com/v1/forecast"
HOURLY_TOLERANCE_SECONDS = 1800
_DATETIME_TYPE = datetime


def _num(value):
    """Return int/float when numeric and finite (excluding bool), else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        if not math.isfinite(value):
            return None
    except OverflowError:
        return None
    return value


def _at(seq, idx):
    if isinstance(seq, list) and 0 <= idx < len(seq):
        return seq[idx]
    return None


def _is_aware(dt):
    return isinstance(dt, _DATETIME_TYPE) and dt.tzinfo is not None and dt.utcoffset() is not None


def _safe_astimezone(dt, tz):
    if not _is_aware(dt):
        return None
    if dt.tzinfo is tz:
        return dt
    try:
        return dt.astimezone(tz)
    except (OverflowError, ValueError, OSError):
        return None


def _min_dt(current, candidate):
    if candidate is None:
        return current
    return candidate if current is None or candidate < current else current


def _parse_current(cur):
    if not isinstance(cur, dict):
        return None
    parsed = {
        "temp": _num(cur.get("temperature_2m")),
        "feels": _num(cur.get("apparent_temperature")),
        "precip": _num(cur.get("precipitation")),
        "code": _num(cur.get("weather_code")),
        "wind": _num(cur.get("wind_speed_10m")),
    }
    return parsed if any(v is not None for v in parsed.values()) else None


def _parse_local_dt_utc(value, tz, prev_utc=None):
    """Parse an ISO timestamp into (aware_local, aware_utc) in tz.
    Aware strings preserve their instant; naive strings are interpreted in tz,
    rejecting spring-forward gaps, resolving fall-back folds chronologically,
    and returning (None, None) on invalid or out-of-range dates."""
    if not isinstance(value, str):
        return None, None
    try:
        dt = _DATETIME_TYPE.fromisoformat(value)
    except (ValueError, OverflowError):
        return None, None
    if _is_aware(dt):
        dt_utc = _safe_astimezone(dt, timezone.utc)
        if dt_utc is None:
            return None, None
        dt_local = _safe_astimezone(dt_utc, tz)
        if dt_local is None:
            return None, None
        return dt_local, dt_utc
    try:
        cand0 = dt.replace(tzinfo=tz, fold=0)
        cand0_utc = cand0.astimezone(timezone.utc)
        roundtrip = cand0_utc.astimezone(tz)
    except (OverflowError, ValueError, OSError):
        return None, None
    if roundtrip.replace(tzinfo=None) != dt:
        return None, None
    if prev_utc is not None and cand0_utc <= prev_utc:
        try:
            cand1 = dt.replace(tzinfo=tz, fold=1)
            cand1_utc = cand1.astimezone(timezone.utc)
        except (OverflowError, ValueError, OSError):
            return cand0, cand0_utc
        if cand1_utc > prev_utc:
            return cand1, cand1_utc
    return cand0, cand0_utc


def _parse_local_dt(value, tz, prev_utc=None):
    return _parse_local_dt_utc(value, tz, prev_utc)[0]


class WeatherSource:
    def __init__(self, cfg, state_dir):
        self.loc = cfg.get("location", {})
        w = cfg.get("weather", {})
        self.poll = max(300, w.get("poll_minutes", 30) * 60)
        self.offsets = w.get("offsets_hours", [3, 6, 12, 24])
        self.cache_path = os.path.join(state_dir, "weather.json")
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._raw = None
        self._fetched_at = None
        self._fail = 0
        self._snapshot_key = None
        self._snapshot = None
        self._snapshot_built_utc = None
        self._snapshot_at_limit = None
        self._snapshot_after_limit = None
        self._tz_name = None
        self._tz = None
        self._load_cache()

    @property
    def tz(self):
        name = self.loc.get("timezone", "Europe/Prague")
        if name != self._tz_name:
            self._tz = ZoneInfo(name)
            self._tz_name = name
        return self._tz

    def _is_stale(self, fetched_utc, now_utc):
        if fetched_utc is None:
            return True
        age = now_utc - fetched_utc
        return age < timedelta(0) or age > timedelta(seconds=3 * self.poll)

    # -- persistence ----------------------------------------------------
    def _load_cache(self):
        try:
            with open(self.cache_path, encoding="utf-8") as f:
                d = json.load(f)
            if not isinstance(d, dict):
                return
            raw = d.get("raw")
            fetched_str = d.get("fetched_at")
            if not isinstance(raw, dict) or not isinstance(fetched_str, str):
                return
            if _parse_current(raw.get("current")) is None:
                return
            parsed = _DATETIME_TYPE.fromisoformat(fetched_str)
            self._raw = raw
            # Legacy naive timestamps or out-of-range instants that cannot be
            # safely converted to UTC and the configured timezone are treated
            # conservatively as stale until a fresh aware UTC fetch replaces them.
            utc_dt = _safe_astimezone(parsed, timezone.utc)
            if utc_dt is not None and _safe_astimezone(utc_dt, self.tz) is not None:
                self._fetched_at = utc_dt
            else:
                self._fetched_at = None
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            pass

    def _save_cache(self, fetched_at=None, raw=None):
        if fetched_at is None:
            fetched_at = self._fetched_at
        if raw is None:
            raw = self._raw
        utc_dt = _safe_astimezone(fetched_at, timezone.utc)
        if utc_dt is None:
            return
        try:
            with open(self.cache_path, "w", encoding="utf-8") as f:
                json.dump({
                    "fetched_at": utc_dt.isoformat(),
                    "raw": raw,
                }, f)
        except (OSError, OverflowError, TypeError, ValueError):
            pass

    # -- background polling ---------------------------------------------
    def start(self):
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self):
        # tiny stagger so we don't hit APIs the instant the box boots
        self._stop.wait(random.uniform(2, 6))
        while not self._stop.is_set():
            self._fetch_once()
            jitter = self.poll * random.uniform(0.85, 1.15)
            self._stop.wait(jitter)

    def _fetch_once(self):
        try:
            r = requests.get(
                API,
                params={
                    "latitude": self.loc.get("latitude", 50.0796),
                    "longitude": self.loc.get("longitude", 14.4308),
                    "current": "temperature_2m,apparent_temperature,precipitation,"
                               "weather_code,wind_speed_10m",
                    "hourly": "temperature_2m,apparent_temperature,"
                              "precipitation_probability,weather_code,wind_speed_10m",
                    "minutely_15": "precipitation,precipitation_probability",
                    "forecast_minutely_15": 8,
                    "daily": "temperature_2m_max,temperature_2m_min,"
                             "precipitation_sum,sunrise,sunset",
                    "timezone": self.loc.get("timezone", "Europe/Prague"),
                    "forecast_days": 3,
                },
                timeout=15,
            )
            r.raise_for_status()
            payload = r.json()
            if not isinstance(payload, dict) or _parse_current(payload.get("current")) is None:
                raise ValueError("malformed weather payload")
            fetched_at = datetime.now(timezone.utc)
            with self._lock:
                self._raw = payload
                self._fetched_at = fetched_at
                self._fail = 0
                self._snapshot_key = None
            self._save_cache(fetched_at, payload)
        except Exception:
            with self._lock:
                self._fail += 1

    # -- read side --------------------------------------------------------
    @property
    def fetched_at(self):
        with self._lock:
            return self._fetched_at

    def snapshot(self):
        now_utc = datetime.now(timezone.utc)
        tz = self.tz
        with self._lock:
            fetched_utc = _safe_astimezone(self._fetched_at, timezone.utc)
            is_stale = isinstance(self._raw, dict) and self._is_stale(fetched_utc, now_utc)
            minute_bucket = int(now_utc.timestamp()) // 60
            key = (self._fetched_at, self._fail, is_stale, minute_bucket, self._tz_name)
            expired = (
                (self._snapshot_built_utc is not None and now_utc < self._snapshot_built_utc)
                or (self._snapshot_at_limit is not None and now_utc >= self._snapshot_at_limit)
                or (self._snapshot_after_limit is not None and now_utc > self._snapshot_after_limit)
            )
            if key != self._snapshot_key or expired:
                now_local = _safe_astimezone(now_utc, tz) or now_utc
                try:
                    next_minute_utc = _DATETIME_TYPE.fromtimestamp((minute_bucket + 1) * 60, tz=timezone.utc)
                except (OverflowError, OSError, ValueError):
                    next_minute_utc = None
                snap, at_limit, after_limit = self._build_snapshot(
                    self._raw, fetched_utc, is_stale, self._fail, now_utc, now_local, tz, next_minute_utc
                )
                self._snapshot = snap
                self._snapshot_built_utc = now_utc
                self._snapshot_at_limit = at_limit
                self._snapshot_after_limit = after_limit
                self._snapshot_key = key
            return self._snapshot

    def _build_snapshot(self, raw, fetched_utc, is_stale, fail, now_utc, now_local, tz, next_minute_utc=None):
        at_limit = None
        after_limit = None
        fetched_local = (
            _safe_astimezone(fetched_utc, tz)
            if fetched_utc is not None and now_utc >= fetched_utc
            else None
        )
        out = {
            "status": "ok" if isinstance(raw, dict) else ("error" if (fail or raw is not None) else "empty"),
            "place": self.loc.get("name", ""),
            "fail": fail,
            "stale": False,
            "fetched_at": fetched_local,
            "current": None,
            "forecast": [],
            "today": None,   # {tmax, tmin, precip, sunrise, sunset}
            "nowcast": [],   # upcoming 15-min slots with rain [{dt, precip}]
        }
        if not isinstance(raw, dict):
            return out, at_limit, after_limit

        out["stale"] = is_stale or fetched_local is None

        # -- current readings (never fabricate zeros for missing fields) --
        parsed_cur = _parse_current(raw.get("current"))
        if parsed_cur is not None:
            out["current"] = parsed_cur
        else:
            out["status"] = "error"

        # -- hourly forecast: match real UTC offsets within usable coverage --
        hourly = raw.get("hourly")
        if isinstance(hourly, dict) and isinstance(hourly.get("time"), list):
            temps = hourly.get("temperature_2m")
            rains = hourly.get("precipitation_probability")
            codes = hourly.get("weather_code")
            winds = hourly.get("wind_speed_10m")

            usable = []
            prev_utc = None
            for idx, tstr in enumerate(hourly["time"]):
                dt_local, dt_utc = _parse_local_dt_utc(tstr, tz, prev_utc)
                if dt_local is None:
                    continue
                prev_utc = dt_utc
                temp = _num(_at(temps, idx))
                code = _num(_at(codes, idx))
                if temp is None and code is None:
                    continue
                usable.append((
                    dt_local,
                    dt_utc,
                    temp,
                    _num(_at(rains, idx)),
                    code,
                    _num(_at(winds, idx)),
                ))

            if usable:
                usable.sort(key=lambda s: s[1])
                first_utc = usable[0][1]
                last_utc = usable[-1][1]
                tol_td = timedelta(seconds=HOURLY_TOLERANCE_SECONDS)
                near_window = HOURLY_TOLERANCE_SECONDS + 60

                for off in self.offsets:
                    off_td = timedelta(hours=off)
                    try:
                        target_utc = now_utc + off_td
                    except OverflowError:
                        continue
                    if next_minute_utc is not None:
                        try:
                            b_start = first_utc - off_td
                            if now_utc < b_start < next_minute_utc:
                                at_limit = _min_dt(at_limit, b_start)
                        except OverflowError:
                            pass
                        try:
                            b_end = last_utc - off_td
                            if now_utc <= b_end < next_minute_utc:
                                after_limit = _min_dt(after_limit, b_end)
                        except OverflowError:
                            pass
                    if target_utc < first_utc or target_utc > last_utc:
                        continue
                    best = None
                    best_delta = None
                    for i, sample in enumerate(usable):
                        dt_utc = sample[1]
                        if next_minute_utc is not None and now_utc < dt_utc < next_minute_utc:
                            at_limit = _min_dt(at_limit, dt_utc)
                        if dt_utc <= now_utc:
                            continue
                        delta = abs((dt_utc - target_utc).total_seconds())
                        if next_minute_utc is not None and delta <= near_window:
                            try:
                                b_in = dt_utc - off_td - tol_td
                                if now_utc < b_in < next_minute_utc:
                                    at_limit = _min_dt(at_limit, b_in)
                            except OverflowError:
                                pass
                            try:
                                b_out = dt_utc - off_td + tol_td
                                if now_utc <= b_out < next_minute_utc:
                                    after_limit = _min_dt(after_limit, b_out)
                            except OverflowError:
                                pass
                            if i + 1 < len(usable):
                                next_utc = usable[i + 1][1]
                                if next_utc - dt_utc < 2 * tol_td:
                                    try:
                                        b_mid = dt_utc + (next_utc - dt_utc) / 2 - off_td
                                        if now_utc <= b_mid < next_minute_utc:
                                            after_limit = _min_dt(after_limit, b_mid)
                                    except OverflowError:
                                        pass
                        if delta <= HOURLY_TOLERANCE_SECONDS and (best_delta is None or delta < best_delta):
                            best = sample
                            best_delta = delta
                    if best is None:
                        continue
                    dt_local, _, temp, rain, code, wind = best
                    out["forecast"].append({
                        "label": f"+{off} h",
                        "dt": dt_local,
                        "temp": temp,
                        "rain": rain,
                        "code": code,
                        "wind": wind,
                    })

        # -- daily summary matched to configured local date ---------------
        daily = raw.get("daily")
        if isinstance(daily, dict) and isinstance(daily.get("time"), list):
            today_iso = now_local.date().isoformat()
            day_idx = next(
                (i for i, dstr in enumerate(daily["time"])
                 if isinstance(dstr, str)
                 and (dstr == today_iso
                      or (len(dstr) > 10 and dstr[:10] == today_iso and dstr[10] in ("T", " ")))),
                None,
            )
            if day_idx is not None:
                today = {
                    "tmax": _num(_at(daily.get("temperature_2m_max"), day_idx)),
                    "tmin": _num(_at(daily.get("temperature_2m_min"), day_idx)),
                    "precip": _num(_at(daily.get("precipitation_sum"), day_idx)),
                    "sunrise": _parse_local_dt(_at(daily.get("sunrise"), day_idx), tz),
                    "sunset": _parse_local_dt(_at(daily.get("sunset"), day_idx), tz),
                }
                if any(v is not None for v in today.values()):
                    out["today"] = today

        # -- 15-minute rain nowcast (strictly within next 2h UTC) ---------
        minutely = raw.get("minutely_15")
        if isinstance(minutely, dict) and isinstance(minutely.get("time"), list):
            precips = minutely.get("precipitation")
            prev_utc = None
            try:
                horizon_utc = now_utc + timedelta(hours=2)
            except OverflowError:
                horizon_utc = None
            if horizon_utc is not None:
                two_h = timedelta(hours=2)
                for j, tstr in enumerate(minutely["time"]):
                    dt_local, dt_utc = _parse_local_dt_utc(tstr, tz, prev_utc)
                    if dt_local is None:
                        continue
                    prev_utc = dt_utc
                    p = _num(_at(precips, j))
                    if p is None or p <= 0.05:
                        continue
                    if next_minute_utc is not None:
                        if now_utc < dt_utc < next_minute_utc:
                            at_limit = _min_dt(at_limit, dt_utc)
                        try:
                            b_enter = dt_utc - two_h
                            if now_utc < b_enter < next_minute_utc:
                                at_limit = _min_dt(at_limit, b_enter)
                        except OverflowError:
                            pass
                    if dt_utc <= now_utc or dt_utc > horizon_utc:
                        continue
                    out["nowcast"].append({"dt": dt_local, "precip": p})
                    if len(out["nowcast"]) >= 8:
                        break

        return out, at_limit, after_limit
