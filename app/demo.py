"""Offline demo mode with explicitly labelled synthetic data.

Provides deterministic synthetic weather, PID departures/alerts, service
health, and a disabled no-thread speech reader for ``--demo`` and
``--demo --screenshot DIR``. Never reads or writes private config/state or
performs any network, thread, or subprocess activity.
"""
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pygame

from app import theme, ui
from app.ticker import Ticker

DEMO_TZ = ZoneInfo("Europe/Prague")
DEMO_NOW = datetime(2026, 10, 14, 8, 42, 15, tzinfo=DEMO_TZ)
DEMO_LANGS = ("cs", "en")
DEMO_PANES = ("weather", "departures", "pid", "health", "settings")


def demo_config():
    """Return a self-contained synthetic kiosk configuration."""
    return {
        "location": {
            "name": "Praha · Demo",
            "latitude": 50.0796,
            "longitude": 14.4308,
            "timezone": "Europe/Prague",
        },
        "weather": {
            "poll_minutes": 30,
            "offsets_hours": [3, 6, 12, 24],
        },
        "health": {
            "poll_seconds": 60,
            "services": [
                {
                    "name": "Demo · Gateway",
                    "url": "https://router.demo.example/",
                    "local": True,
                    "expect_status": 200,
                },
                {
                    "name": "Demo · Local DNS",
                    "url": "https://dns.demo.example/",
                    "local": True,
                    "expect_status": 200,
                },
                {
                    "name": "Demo · Cloud Status",
                    "url": "https://status.demo.example/",
                    "local": False,
                    "expect_status": 200,
                },
                {
                    "name": "Demo · Backup Node",
                    "url": "https://backup.demo.example/",
                    "local": False,
                    "expect_status": 200,
                },
            ],
        },
        "pid": {
            "enabled": True,
            "api_key": "",
            "stops": [
                {
                    "name": "Muzeum (Demo)",
                    "label": "Muzeum (Demo)",
                    "default": True,
                    "types": ["metro", "tram", "bus"],
                },
                {
                    "name": "Smíchov (Demo)",
                    "label": "Smíchov (Demo)",
                    "default": False,
                    "types": ["metro", "tram", "train"],
                },
            ],
            "poll_departures_seconds": 45,
            "gtfs_refresh_days": 7,
        },
        "ui": {
            "fps": 30,
            "idle_resume_seconds": 60,
        },
        "rotation": {
            "weather_seconds": 25,
            "pid_seconds": 20,
            "departures_seconds": 15,
            "health_seconds": 20,
        },
    }


def demo_settings():
    """Return safe initial UI settings for demo mode (speech disabled)."""
    return {"lang": "cs", "sound": False, "skin": "original"}


class DemoReader:
    """Disabled, threadless speech reader for offline demo mode."""

    def __init__(self, lang="cs"):
        self.enabled = False
        self.lang = lang if lang in DEMO_LANGS else "cs"
        self.pane_id = None

    def set_enabled(self, on):
        self.enabled = False

    def set_lang(self, lang):
        if lang in DEMO_LANGS:
            self.lang = lang

    def available(self, lang=None):
        return False

    def has(self, text, lang=None):
        return False

    def is_scheduled(self, text, lang=None, slot=None):
        return False

    def pregen(self, text, lang=None, active_lang=None, slot=None):
        return None

    def play(self, text, pane_id=None):
        return None

    def stop_playback(self, reason="user_stop"):
        return None

    def stop(self, reason="stop"):
        return None

    def status(self):
        return None, None

    def elapsed(self):
        return 0.0

    def wait_idle(self, timeout=None):
        return True


class DemoWeatherSource:
    """Deterministic offline weather source with synthetic Prague readings."""

    def __init__(self, cfg, now=None):
        self.loc = cfg.get("location", {})
        self._now = now or DEMO_NOW
        self._fetched_at = self._now.replace(minute=40, second=0, microsecond=0)
        day = self._now.date()
        tz = self._now.tzinfo or DEMO_TZ
        self._snapshot = {
            "status": "ok",
            "place": self.loc.get("name", "Praha · Demo"),
            "fail": 0,
            "stale": False,
            "fetched_at": self._fetched_at,
            "current": {
                "temp": 12.2,
                "feels": 10.8,
                "precip": 0.0,
                "code": 2,
                "wind": 14.0,
            },
            "forecast": [
                {
                    "label": "+3 h",
                    "dt": datetime(day.year, day.month, day.day, 12, 0, tzinfo=tz),
                    "temp": 15.0,
                    "rain": 15,
                    "code": 2,
                    "wind": 16.0,
                },
                {
                    "label": "+6 h",
                    "dt": datetime(day.year, day.month, day.day, 15, 0, tzinfo=tz),
                    "temp": 16.0,
                    "rain": 20,
                    "code": 1,
                    "wind": 14.0,
                },
                {
                    "label": "+12 h",
                    "dt": datetime(day.year, day.month, day.day, 21, 0, tzinfo=tz),
                    "temp": 10.0,
                    "rain": 65,
                    "code": 61,
                    "wind": 19.0,
                },
                {
                    "label": "+24 h",
                    "dt": datetime(day.year, day.month, day.day, 9, 0, tzinfo=tz) + timedelta(days=1),
                    "temp": 11.0,
                    "rain": 30,
                    "code": 3,
                    "wind": 12.0,
                },
            ],
            "today": {
                "tmax": 16.0,
                "tmin": 7.0,
                "precip": 1.4,
                "sunrise": datetime(day.year, day.month, day.day, 7, 22, tzinfo=tz),
                "sunset": datetime(day.year, day.month, day.day, 18, 13, tzinfo=tz),
            },
            "nowcast": [],
        }

    def start(self):
        return None

    @property
    def fetched_at(self):
        return self._fetched_at

    def snapshot(self):
        snap = dict(self._snapshot)
        snap["current"] = dict(self._snapshot["current"])
        snap["forecast"] = [dict(row) for row in self._snapshot["forecast"]]
        snap["today"] = dict(self._snapshot["today"])
        snap["nowcast"] = list(self._snapshot["nowcast"])
        return snap


class DemoHealthSource:
    """Deterministic offline service-health source using .demo.example hosts."""

    def __init__(self, cfg, now=None):
        self._now = now or DEMO_NOW
        services = cfg.get("health", {}).get("services", [])
        base = self._now.replace(minute=41, second=52, microsecond=0)
        self._rows = []
        for idx, svc in enumerate(services):
            ok = idx < len(services) - 1 if len(services) > 1 else True
            self._rows.append({
                "name": svc["name"],
                "url": svc["url"],
                "local": bool(svc.get("local", False)),
                "ok": ok,
                "status": 200 if ok else None,
                "checked_at": base + timedelta(seconds=2 * idx),
            })

    def start(self):
        return None

    def snapshot(self):
        return [dict(row) for row in self._rows]


def _dep(base, minutes, rtype, line, headsign, *, delay_min=None, night=False,
         substitute=False, platform=None, canceled=False, trip_id=None):
    dep_dt = base + timedelta(minutes=minutes)
    return {
        "type": rtype,
        "line": line,
        "headsign": headsign,
        "minutes": minutes,
        "departure_at": dep_dt.timestamp(),
        "time": dep_dt.strftime("%H:%M"),
        "delay_min": delay_min,
        "night": night,
        "substitute": substitute,
        "platform": platform,
        "canceled": canceled,
        "trip_id": trip_id,
    }


class DemoPidSource:
    """Deterministic offline PID departures and disruptions source."""

    def __init__(self, cfg, now=None):
        p = cfg.get("pid", {})
        self._now = now or DEMO_NOW
        self._fetched_at = self._now.replace(second=0, microsecond=0)
        self.enabled = True
        self.mock = False
        self.poll = max(20, p.get("poll_departures_seconds", 45))
        self.stops = [
            {
                "name": s.get("name", ""),
                "label": s.get("label"),
                "default": bool(s.get("default")),
                "types": list(s["types"]) if s.get("types") else None,
            }
            for s in p.get("stops", [])
        ]
        if self.stops and not any(s["default"] for s in self.stops):
            self.stops[0]["default"] = True

        self._dismissed = set()
        self._active_idx = self.default_idx()
        self._visible = False
        self._routes = {"13": {"0": "Černokostelecká"}}
        self._trip_dir = {"demo-13-short": "0"}
        self._routes_fetched_at = self._fetched_at

        base = self._fetched_at
        self._departures = {
            0: [
                _dep(base, 2, 1, "A", "Depo Hostivař", platform="A", trip_id="demo-a-1"),
                _dep(base, 4, 0, "11", "Spořilov", delay_min=2, platform="1", trip_id="demo-11-1"),
                _dep(base, 5, 1, "C", "Letňany", platform="C", trip_id="demo-c-1"),
                _dep(base, 8, 0, "13", "Olšanské hřbitovy", platform="1", trip_id="demo-13-short"),
                _dep(base, 11, 3, "135", "Chodov", delay_min=3, platform="2", trip_id="demo-135-1"),
                _dep(base, 14, 0, "X11", "Náměstí Bratří Synků", substitute=True, platform="1", trip_id="demo-x11-1"),
                _dep(base, 17, 3, "135", "Florenc", platform="3", canceled=True, trip_id="demo-135-2"),
            ],
            1: [
                _dep(base, 3, 1, "B", "Černý Most", platform="B", trip_id="demo-b-1"),
                _dep(base, 6, 0, "12", "Výstaviště", delay_min=1, platform="1", trip_id="demo-12-1"),
                _dep(base, 9, 2, "S7", "Beroun", delay_min=4, platform="2", trip_id="demo-s7-1"),
                _dep(base, 12, 0, "5", "Ústřední dílny DP", platform="1", trip_id="demo-5-1"),
                _dep(base, 16, 3, "197", "Háje", platform="4", canceled=True, trip_id="demo-197-1"),
            ],
        }

        day = self._now.date()
        tz = self._now.tzinfo or DEMO_TZ
        incident_start = datetime(day.year, day.month, day.day, 8, 25, tzinfo=tz)
        planned_start_1 = datetime(day.year, day.month, day.day, 6, 0, tzinfo=tz)
        planned_start_2 = datetime(day.year, day.month, day.day, 7, 30, tzinfo=tz)
        self._alerts = [
            {
                "id": "demo-mimoradnosti-1",
                "kind": "mimoradnosti",
                "text": "DEMO: Krátkodobé omezení tramvají I. P. Pavlova – Muzeum pro zásah techniky.",
                "lines": "11, 13",
                "start": int(incident_start.timestamp()),
                "end": int((incident_start + timedelta(hours=2)).timestamp()),
                "created": incident_start,
            },
            {
                "id": "demo-vyluky-1",
                "kind": "vyluky",
                "text": "DEMO: Plánovaná údržba trati Vinohradská vodárna, zavedena náhradní linka X11.",
                "lines": "11, X11",
                "start": int(planned_start_1.timestamp()),
                "end": int((planned_start_1 + timedelta(hours=12)).timestamp()),
                "created": planned_start_1,
            },
            {
                "id": "demo-vyluky-2",
                "kind": "vyluky",
                "text": "DEMO: Dopolední výluka trati Smíchov – Radotín, zpoždění vlaků do 5 minut.",
                "lines": "S7",
                "start": int(planned_start_2.timestamp()),
                "end": int((planned_start_2 + timedelta(hours=5)).timestamp()),
                "created": planned_start_2,
            },
        ]

    def start(self):
        return None

    def set_mock(self, on=True):
        return None

    def default_idx(self):
        return next((i for i, s in enumerate(self.stops) if s.get("default")), 0)

    def set_active(self, idx):
        self._active_idx = idx

    def set_visible(self, on):
        self._visible = bool(on)

    def snapshot(self, idx):
        deps = self._departures.get(idx)
        if deps is None:
            return None, 0
        return {
            "fetched_at": self._fetched_at,
            "stale": False,
            "departures": [dict(d) for d in deps],
        }, 0

    def terminal_for(self, dep):
        if not isinstance(dep, dict):
            return None
        tid = dep.get("trip_id")
        line = dep.get("line")
        if not tid or not line:
            return None
        direction = self._trip_dir.get(tid)
        if not direction:
            return None
        return (self._routes.get(line) or {}).get(direction)

    def alerts_snapshot(self):
        return [dict(a) for a in self._alerts], True

    @property
    def alerts_complete(self):
        return True

    def alerts(self):
        return self.alerts_snapshot()[0]

    def undismissed(self):
        return [a for a in self.alerts() if a["id"] not in self._dismissed]

    def dismiss_all(self, ids):
        self._dismissed.update(ids)


def make_demo_ticker(pane_id):
    """Create a fresh Ticker positioned deterministically for a demo pane."""
    ticker = Ticker()
    if pane_id == "pid":
        ticker._incident_turn = True
    elif pane_id == "weather":
        ticker._info_i = 1
    return ticker


def render_demo_screenshots(app, out_dir, size=(800, 480)):
    """Render deterministic <skin>-<lang>-<pane>.png kiosk frames for all skins and languages."""
    os.makedirs(out_dir, exist_ok=True)
    pygame.init()
    if not pygame.font.get_init():
        pygame.font.init()
    try:
        screen = pygame.display.set_mode(size)
        has_display = True
    except pygame.error:
        screen = pygame.Surface(size)
        has_display = False

    saved_settings = dict(app.settings)
    saved_ticker = app.ticker
    shots = []
    try:
        for skin in theme.SKINS:
            for lang in DEMO_LANGS:
                app.settings["skin"] = skin
                app.settings["lang"] = lang
                app.settings["sound"] = False
                app.reader.set_lang(lang)
                for pane_id in DEMO_PANES:
                    idx = next(i for i, p in enumerate(app.panes) if p.id == pane_id)
                    app.rot.pick(idx)
                    app.ticker = make_demo_ticker(pane_id)
                    app._last_screen = None
                    app.draw(screen, app._demo_now)
                    if has_display:
                        pygame.display.flip()
                    name = f"{skin}-{lang}-{pane_id}.png"
                    pygame.image.save(screen, os.path.join(out_dir, name))
                    shots.append(name)
    finally:
        app.settings = saved_settings
        app.ctx["settings"] = app.settings
        app.reader.set_lang(app.settings.get("lang", "cs"))
        app.ticker = saved_ticker
        app._last_screen = None
        theme.apply("original")
        ui.clear_caches()
        pygame.quit()
    return shots
