import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ.setdefault("SDL_AUDIODRIVER", "dummy")
import pygame

from app import theme
from app.main import App
from app.ticker import entries as ticker_entries
from sources.pid import PidSource
from sources.weather import WeatherSource
from tts import reader, texts


PRAGUE = ZoneInfo("Europe/Prague")


def _make_payload(
    start_local_dt,
    hours=72,
    temp_now=5.0,
    feels_now=2.0,
    precip_now=0.0,
    wind_now=10.0,
    code_now=0,
    daily_days=3,
    hour_temp_fn=None,
    minutely_rain_offsets=(),
):
    """Build a deterministic Open-Meteo-shaped payload in Prague local time."""
    tz = start_local_dt.tzinfo or PRAGUE
    start_utc = start_local_dt.astimezone(timezone.utc)
    h_time, h_temp, h_rain, h_code, h_wind = [], [], [], [], []
    for h in range(hours):
        dt_local = (start_utc + timedelta(hours=h)).astimezone(tz)
        h_time.append(dt_local.strftime("%Y-%m-%dT%H:%M"))
        h_temp.append(hour_temp_fn(h, dt_local) if hour_temp_fn else float(10 + (h % 24)))
        h_rain.append((h * 10) % 100)
        h_code.append(0 if h % 2 == 0 else 2)
        h_wind.append(8.0)

    d_time, d_max, d_min, d_precip, d_rise, d_set = [], [], [], [], [], []
    base_date = start_local_dt.date()
    for d in range(daily_days):
        day = base_date + timedelta(days=d)
        ds = day.isoformat()
        d_time.append(ds)
        d_min.append(float(1 + d * 2))
        d_max.append(float(8 + d * 4))
        d_precip.append(float(d))
        d_rise.append(f"{ds}T07:{5 + d:02d}")
        d_set.append(f"{ds}T16:{25 - d:02d}")

    m_time, m_precip = [], []
    for step in range(16):
        dt_local = (start_utc + timedelta(minutes=15 * step)).astimezone(tz)
        m_time.append(dt_local.strftime("%Y-%m-%dT%H:%M"))
        m_precip.append(0.4 if step in minutely_rain_offsets else 0.0)

    return {
        "current": {
            "temperature_2m": temp_now,
            "apparent_temperature": feels_now,
            "precipitation": precip_now,
            "weather_code": code_now,
            "wind_speed_10m": wind_now,
        },
        "hourly": {
            "time": h_time,
            "temperature_2m": h_temp,
            "precipitation_probability": h_rain,
            "weather_code": h_code,
            "wind_speed_10m": h_wind,
        },
        "daily": {
            "time": d_time,
            "temperature_2m_max": d_max,
            "temperature_2m_min": d_min,
            "precipitation_sum": d_precip,
            "sunrise": d_rise,
            "sunset": d_set,
        },
        "minutely_15": {
            "time": m_time,
            "precipitation": m_precip,
        },
    }


class FrozenWeatherClock:
    """Drop-in replacement for datetime in sources.weather supporting datetime.now(tz)."""

    def __init__(self, current_utc):
        self.current_utc = current_utc

    def now(self, tz=None):
        if tz is not None:
            return self.current_utc.astimezone(tz)
        # Simulate a UTC host when naive datetime.now() is called.
        return self.current_utc.replace(tzinfo=None)

    def fromisoformat(self, s):
        return datetime.fromisoformat(s)


class WeatherCorrectnessTests(unittest.TestCase):
    def setUp(self):
        from app import ui
        ui._FONT_CACHE.clear()
        self.cfg = json.loads(Path("config.example.json").read_text())
        self.cfg["location"]["name"] = "Praha"
        self.cfg["location"]["timezone"] = "Europe/Prague"
        self.cfg["weather"] = {"poll_minutes": 30, "offsets_hours": [3, 6, 12, 24]}

    def tearDown(self):
        theme.apply("original")
        pygame.quit()

    # -- F06: UTC host vs Prague, summer/winter, DST transitions, legacy cache --
    def test_f06_host_utc_vs_prague_summer_and_winter_freshness_and_display_time(self):
        cases = (
            ("summer", datetime(2026, 7, 15, 12, 0, 0, tzinfo=timezone.utc), "14:00"),
            ("winter", datetime(2026, 1, 15, 12, 0, 0, tzinfo=timezone.utc), "13:00"),
        )
        old_tz = os.environ.get("TZ")
        try:
            for host_tz in ("UTC", "Europe/Prague"):
                os.environ["TZ"] = host_tz
                if hasattr(time, "tzset"):
                    time.tzset()
                for season, fetch_utc, expected_hhmm in cases:
                    with self.subTest(host_tz=host_tz, season=season), tempfile.TemporaryDirectory() as folder:
                        clock = FrozenWeatherClock(fetch_utc)
                        payload = _make_payload(fetch_utc.astimezone(PRAGUE))
                        with patch("sources.weather.datetime", clock), \
                             patch("sources.weather.requests.get") as get:
                            get.return_value.json.return_value = payload
                            w = WeatherSource(self.cfg, folder)
                            w._fetch_once()

                            # Persisted cache must store aware UTC instant.
                            saved = json.loads((Path(folder) / "weather.json").read_text(encoding="utf-8"))
                            self.assertTrue(saved["fetched_at"].endswith("+00:00"))

                            # 5 min later: fresh and formatted in configured Prague timezone.
                            clock.current_utc = fetch_utc + timedelta(minutes=5)
                            snap = w.snapshot()
                            self.assertFalse(snap["stale"])
                            self.assertEqual(snap["fetched_at"].strftime("%H:%M"), expected_hhmm)
                            self.assertEqual(snap["fetched_at"].tzinfo, PRAGUE)

                            # Exact 3 * poll (90 min) boundary: still fresh.
                            clock.current_utc = fetch_utc + timedelta(minutes=90)
                            self.assertFalse(w.snapshot()["stale"])

                            # 90 min + 1 s: transitions immediately to stale.
                            clock.current_utc = fetch_utc + timedelta(minutes=90, seconds=1)
                            self.assertTrue(w.snapshot()["stale"])
        finally:
            if old_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old_tz
            if hasattr(time, "tzset"):
                time.tzset()

    def test_f06_dst_spring_forward_freshness_and_hourly_offsets(self):
        # Prague springs forward 2026-03-29 02:00 -> 03:00 (CET +01 -> CEST +02).
        start_local = datetime(2026, 3, 29, 0, 0, tzinfo=PRAGUE)  # 2026-03-28 23:00 UTC
        fetch_utc = datetime(2026, 3, 29, 0, 30, tzinfo=timezone.utc)  # 01:30+01:00
        # Distinct temp per UTC hour index so we verify exact real elapsed hour selection.
        payload = _make_payload(start_local, hours=36, hour_temp_fn=lambda h, dt: float(100 + h))
        # Inject a non-existent spring-forward local gap entry to verify safe rejection.
        payload["hourly"]["time"].insert(2, "2026-03-29T02:30")
        payload["hourly"]["temperature_2m"].insert(2, 999.0)
        payload["hourly"]["precipitation_probability"].insert(2, 0)
        payload["hourly"]["weather_code"].insert(2, 0)
        payload["hourly"]["wind_speed_10m"].insert(2, 0.0)

        with tempfile.TemporaryDirectory() as folder:
            clock = FrozenWeatherClock(fetch_utc)
            with patch("sources.weather.datetime", clock), \
                 patch("sources.weather.requests.get") as get:
                get.return_value.json.return_value = payload
                w = WeatherSource(self.cfg, folder)
                w._fetch_once()

                # At 01:30 UTC (03:30+02:00 Prague): only 60 real minutes elapsed -> must be FRESH!
                clock.current_utc = datetime(2026, 3, 29, 1, 30, tzinfo=timezone.utc)
                snap = w.snapshot()
                self.assertFalse(snap["stale"])
                self.assertEqual(snap["fetched_at"].strftime("%H:%M"), "01:30")

                # At 00:00 UTC (01:00+01:00 Prague): +3 h = 03:00 UTC = 05:00+02:00 (not 04:00!).
                clock.current_utc = datetime(2026, 3, 29, 0, 0, tzinfo=timezone.utc)
                snap0 = w.snapshot()
                by_label = {fc["label"]: fc for fc in snap0["forecast"]}
                self.assertEqual(by_label["+3 h"]["dt"].strftime("%H:%M"), "05:00")
                self.assertEqual(by_label["+3 h"]["temp"], 104.0)  # 23:00 UTC + 4h = 03:00 UTC
                self.assertTrue(all(fc["temp"] != 999.0 for fc in snap0["forecast"]))

    def test_f06_dst_fall_back_freshness_and_repeated_hour_resolution(self):
        # Prague falls back 2026-10-25 03:00 -> 02:00 (CEST +02 -> CET +01).
        start_local = datetime(2026, 10, 25, 0, 0, tzinfo=PRAGUE)  # 2026-10-24 22:00 UTC
        cfg = json.loads(json.dumps(self.cfg))
        cfg["weather"]["offsets_hours"] = [2, 3, 4]

        # h=0: 00:00+02 (22Z), h=1: 01:00+02 (23Z), h=2: 02:00+02 (00Z, 11C),
        # h=3: 02:00+01 (01Z, 9C), h=4: 03:00+01 (02Z, 7C).
        temps = {2: 11.0, 3: 9.0, 4: 7.0}
        payload = _make_payload(start_local, hours=12, hour_temp_fn=lambda h, dt: temps.get(h, 5.0))
        # Confirm payload actually contains duplicate naive "2026-10-25T02:00".
        self.assertEqual(payload["hourly"]["time"][2], "2026-10-25T02:00")
        self.assertEqual(payload["hourly"]["time"][3], "2026-10-25T02:00")

        with tempfile.TemporaryDirectory() as folder:
            fetch_utc = datetime(2026, 10, 25, 0, 15, tzinfo=timezone.utc)  # 02:15+02:00 (fold=0)
            clock = FrozenWeatherClock(fetch_utc)
            with patch("sources.weather.datetime", clock), \
                 patch("sources.weather.requests.get") as get:
                get.return_value.json.return_value = payload
                w = WeatherSource(cfg, folder)
                w._fetch_once()

                # Check chronological fold disambiguation at 00:00+02:00 (22:00 UTC).
                clock.current_utc = datetime(2026, 10, 24, 22, 0, tzinfo=timezone.utc)
                by_label = {fc["label"]: fc for fc in w.snapshot()["forecast"]}
                self.assertEqual(by_label["+2 h"]["temp"], 11.0)
                self.assertEqual(by_label["+2 h"]["dt"].fold, 0)
                self.assertEqual(by_label["+3 h"]["temp"], 9.0)
                self.assertEqual(by_label["+3 h"]["dt"].fold, 1)
                self.assertEqual(by_label["+4 h"]["temp"], 7.0)
                self.assertEqual(by_label["+4 h"]["dt"].strftime("%H:%M"), "03:00")

                # At 01:50 UTC (02:50+01:00 fold=1): 95 real minutes elapsed (> 90 min) -> STALE!
                clock.current_utc = datetime(2026, 10, 25, 1, 50, tzinfo=timezone.utc)
                self.assertTrue(w.snapshot()["stale"])

    def test_f06_legacy_naive_cache_handled_conservatively_and_recovers(self):
        now_utc = datetime(2026, 7, 15, 12, 5, tzinfo=timezone.utc)
        payload = _make_payload(now_utc.astimezone(PRAGUE))
        with tempfile.TemporaryDirectory() as folder:
            # Write legacy cache with naive fetched_at timestamp (unknown host TZ).
            (Path(folder) / "weather.json").write_text(json.dumps({
                "fetched_at": "2026-07-15T12:00:00",
                "raw": payload,
            }), encoding="utf-8")
            clock = FrozenWeatherClock(now_utc)
            with patch("sources.weather.datetime", clock):
                w = WeatherSource(self.cfg, folder)
                snap = w.snapshot()
                self.assertEqual(snap["status"], "ok")
                self.assertTrue(snap["stale"])
                self.assertIsNone(snap["fetched_at"])
                self.assertIsNotNone(snap["current"])

                # Recovery via online fetch rewrites aware UTC cache and clears stale flag.
                with patch("sources.weather.requests.get") as get:
                    get.return_value.json.return_value = payload
                    w._fetch_once()
                fresh = w.snapshot()
                self.assertFalse(fresh["stale"])
                self.assertEqual(fresh["fetched_at"].strftime("%H:%M"), "14:05")

    # -- F07: midnight rollover, local date selection, partial daily ----------
    def test_f07_midnight_rollover_selects_next_day_and_omits_missing_daily(self):
        # Fetch at 2026-11-10 23:50+01:00 (22:50 UTC).
        fetch_local = datetime(2026, 11, 10, 23, 50, tzinfo=PRAGUE)
        fetch_utc = fetch_local.astimezone(timezone.utc)
        payload = _make_payload(fetch_local, hours=48, daily_days=2)

        with tempfile.TemporaryDirectory() as folder:
            clock = FrozenWeatherClock(fetch_utc)
            with patch("sources.weather.datetime", clock), \
                 patch("sources.weather.requests.get") as get:
                get.return_value.json.return_value = payload
                w = WeatherSource(self.cfg, folder)
                w._fetch_once()

                # At 23:50 on Nov 10 -> daily row 0 (Nov 10: 1..8C, 07:05..16:25).
                snap_before = w.snapshot()
                self.assertEqual(snap_before["today"]["tmin"], 1.0)
                self.assertEqual(snap_before["today"]["tmax"], 8.0)
                self.assertEqual(snap_before["today"]["sunrise"].strftime("%H:%M"), "07:05")

                # At 00:10 on Nov 11 (20 min later, fresh!) -> daily row 1 (Nov 11: 3..12C, 07:06..16:24).
                clock.current_utc = fetch_utc + timedelta(minutes=20)
                snap_after = w.snapshot()
                self.assertFalse(snap_after["stale"])
                self.assertEqual(snap_after["today"]["tmin"], 3.0)
                self.assertEqual(snap_after["today"]["tmax"], 12.0)
                self.assertEqual(snap_after["today"]["sunrise"].strftime("%H:%M"), "07:06")
                self.assertEqual(snap_after["today"]["sunset"].strftime("%H:%M"), "16:24")

                # On Nov 13 (absent date) -> today omitted (None).
                clock.current_utc = datetime(2026, 11, 13, 10, 0, tzinfo=timezone.utc)
                snap_absent = w.snapshot()
                self.assertTrue(snap_absent["stale"])
                self.assertIsNone(snap_absent["today"])

    # -- F08: out-of-coverage hourly, multi-day outage, recovery, 0 vs None --
    def test_f08_expired_and_out_of_coverage_hourly_rejected_not_clamped_and_recovers(self):
        # 2-day payload starting 2026-11-10 00:00+01:00 (48 hours -> ends Nov 11 23:00+01:00).
        day1 = datetime(2026, 11, 10, 0, 0, tzinfo=PRAGUE)
        payload_2d = _make_payload(day1, hours=48, daily_days=2, minutely_rain_offsets=(1, 2))
        fetch_utc = datetime(2026, 11, 10, 11, 0, tzinfo=timezone.utc)  # 12:00+01:00

        with tempfile.TemporaryDirectory() as folder:
            clock = FrozenWeatherClock(fetch_utc)
            with patch("sources.weather.datetime", clock), \
                 patch("sources.weather.requests.get") as get:
                get.return_value.json.return_value = payload_2d
                w = WeatherSource(self.cfg, folder)
                w._fetch_once()

                # On Nov 11 at 14:00+01:00: +3h (17:00) and +6h (20:00) exist,
                # while +12h (Nov 12 02:00) and +24h (Nov 12 14:00) are out of coverage!
                clock.current_utc = datetime(2026, 11, 11, 13, 0, tzinfo=timezone.utc)
                snap = w.snapshot()
                self.assertTrue(snap["stale"])
                labels = [fc["label"] for fc in snap["forecast"]]
                self.assertEqual(labels, ["+3 h", "+6 h"])
                self.assertEqual([fc["dt"].strftime("%H:%M") for fc in snap["forecast"]], ["17:00", "20:00"])

                # Multi-day outage (Nov 14): all hourly & nowcast expired, today absent.
                clock.current_utc = datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)
                outage = w.snapshot()
                self.assertTrue(outage["stale"])
                self.assertEqual(outage["forecast"], [])
                self.assertEqual(outage["nowcast"], [])
                self.assertIsNone(outage["today"])
                self.assertIsNotNone(outage["current"])

                # Recovery fetch on Nov 14 restores all 4 offsets, today, and fresh state.
                fresh_payload = _make_payload(clock.current_utc.astimezone(PRAGUE), hours=72, daily_days=3)
                get.return_value.json.return_value = fresh_payload
                w._fetch_once()
                recovered = w.snapshot()
                self.assertFalse(recovered["stale"])
                self.assertEqual([fc["label"] for fc in recovered["forecast"]], ["+3 h", "+6 h", "+12 h", "+24 h"])
                self.assertIsNotNone(recovered["today"])

    def test_f08_zero_values_preserved_and_missing_values_never_fabricated(self):
        now_utc = datetime(2026, 12, 16, 11, 0, tzinfo=timezone.utc)  # 12:00+01:00
        # Real zeros everywhere.
        zero_payload = _make_payload(
            now_utc.astimezone(PRAGUE),
            temp_now=0.0, feels_now=0.0, precip_now=0.0, wind_now=0.0, code_now=0,
            hour_temp_fn=lambda h, dt: 0.0,
        )
        zero_payload["hourly"]["precipitation_probability"] = [0] * len(zero_payload["hourly"]["time"])
        zero_payload["daily"]["temperature_2m_min"] = [0.0, 0.0, 0.0]
        zero_payload["daily"]["temperature_2m_max"] = [0.0, 0.0, 0.0]
        zero_payload["daily"]["precipitation_sum"] = [0.0, 0.0, 0.0]

        with tempfile.TemporaryDirectory() as folder:
            clock = FrozenWeatherClock(now_utc)
            with patch("sources.weather.datetime", clock), \
                 patch("sources.weather.requests.get") as get:
                get.return_value.json.return_value = zero_payload
                w = WeatherSource(self.cfg, folder)
                w._fetch_once()
                snap = w.snapshot()
                self.assertEqual(snap["current"]["temp"], 0.0)
                self.assertEqual(snap["current"]["feels"], 0.0)
                self.assertEqual(snap["current"]["precip"], 0.0)
                self.assertEqual(snap["current"]["wind"], 0.0)
                self.assertEqual(snap["current"]["code"], 0)
                self.assertEqual(snap["today"]["tmin"], 0.0)
                self.assertEqual(snap["today"]["tmax"], 0.0)
                self.assertEqual(snap["forecast"][0]["temp"], 0.0)
                self.assertEqual(snap["forecast"][0]["rain"], 0)
                self.assertIn("0 degrees", texts.weather_text(snap, "en"))
                self.assertIn("feels like 0", texts.weather_text(snap, "en"))
                self.assertIn("0 stupňů", texts.weather_text(snap, "cs"))

                # Missing fields must stay None (never fabricated as 0.0).
                partial_payload = {
                    "current": {"temperature_2m": 0.0, "weather_code": 0},
                    "hourly": {
                        "time": zero_payload["hourly"]["time"],
                        "temperature_2m": [0.0] * 4,  # truncated before +6/+12/+24
                        "weather_code": [0] * 4,
                    },
                    "daily": {
                        "time": [now_utc.astimezone(PRAGUE).date().isoformat()],
                        "temperature_2m_min": [0.0],
                        "temperature_2m_max": [4.0],
                        # sunrise/sunset omitted
                    },
                }
                get.return_value.json.return_value = partial_payload
                w._fetch_once()
                psnap = w.snapshot()
                self.assertEqual(psnap["current"]["temp"], 0.0)
                self.assertIsNone(psnap["current"]["feels"])
                self.assertIsNone(psnap["current"]["precip"])
                self.assertIsNone(psnap["current"]["wind"])
                self.assertEqual([fc["label"] for fc in psnap["forecast"]], ["+3 h"])
                self.assertIsNone(psnap["forecast"][0]["rain"])
                self.assertEqual(psnap["today"]["tmin"], 0.0)
                self.assertEqual(psnap["today"]["tmax"], 4.0)
                self.assertIsNone(psnap["today"]["sunrise"])
                self.assertIsNone(psnap["today"]["sunset"])

    def test_f08_malformed_responses_and_offline_startup(self):
        now_utc = datetime(2026, 12, 16, 11, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as folder:
            clock = FrozenWeatherClock(now_utc)
            with patch("sources.weather.datetime", clock):
                # 1. Corrupt cache JSON on startup -> offline empty state without crashing.
                (Path(folder) / "weather.json").write_text("{not-json", encoding="utf-8")
                w = WeatherSource(self.cfg, folder)
                self.assertEqual(w.snapshot()["status"], "empty")
                self.assertIsNone(w.snapshot()["current"])

                # 2. Failed fetch -> offline error state.
                with patch("sources.weather.requests.get", side_effect=OSError("offline")):
                    w._fetch_once()
                self.assertEqual(w.snapshot()["status"], "error")
                self.assertEqual(w.snapshot()["fail"], 1)

                # 3. Malformed payload (missing current) increments fail without poisoning good data.
                good = _make_payload(now_utc.astimezone(PRAGUE), temp_now=11.0)
                with patch("sources.weather.requests.get") as get:
                    get.return_value.json.return_value = good
                    w._fetch_once()
                    self.assertEqual(w.snapshot()["current"]["temp"], 11.0)

                    get.return_value.json.return_value = {"error": True, "reason": "bad"}
                    w._fetch_once()
                    self.assertEqual(w.snapshot()["fail"], 1)
                    self.assertEqual(w.snapshot()["current"]["temp"], 11.0)

                    get.return_value.json.return_value = {"current": {"temperature_2m": "bad"}}
                    w._fetch_once()
                    self.assertEqual(w.snapshot()["fail"], 2)
                    self.assertEqual(w.snapshot()["current"]["temp"], 11.0)

    # -- F08: stale presentation across all 4 themes, ticker & bilingual speech --
    def test_f08_stale_marked_in_all_four_themes_ticker_and_speech_then_recovers(self):
        pygame.init()
        screen = pygame.display.set_mode((800, 480))
        fetch_utc = datetime(2026, 7, 15, 12, 0, tzinfo=timezone.utc)  # 14:00 Prague
        payload = _make_payload(fetch_utc.astimezone(PRAGUE), temp_now=21.0, feels_now=20.0, code_now=0)

        with tempfile.TemporaryDirectory() as folder, patch("app.main.ROOT", folder):
            clock = FrozenWeatherClock(fetch_utc)
            with patch("sources.weather.datetime", clock), \
                 patch("sources.weather.requests.get") as get:
                get.return_value.json.return_value = payload
                app = App(self.cfg, mock_pid=False)
                app.reader.set_enabled(False)
                app.pid._feeds = {"mimoradnosti": [], "vyluky": []}
                app.weather._fetch_once()
                clock.current_utc = fetch_utc + timedelta(minutes=10)

                from app import ui as ui_mod
                from app.screens import common as common_mod

                def render_and_collect(skin, lang):
                    app.settings["skin"] = skin
                    app.settings["lang"] = lang
                    app.reader.lang = lang
                    app._pane_key = None
                    drawn = []
                    orig_chip = ui_mod.chip
                    orig_label = common_mod.label

                    def spy_chip(surf, s, *args, **kwargs):
                        r = orig_chip(surf, s, *args, **kwargs)
                        drawn.append((str(s), r.copy()))
                        return r

                    def spy_label(surf, val, *args, **kwargs):
                        r = orig_label(surf, val, *args, **kwargs)
                        drawn.append((str(val), r.copy()))
                        return r

                    with patch.object(ui_mod, "chip", side_effect=spy_chip), \
                         patch.object(common_mod, "label", side_effect=spy_label), \
                         patch("app.screens.clear.label", side_effect=spy_label), \
                         patch("app.screens.daylight.label", side_effect=spy_label), \
                         patch("app.screens.large.label", side_effect=spy_label):
                        app.rot.pick(0)
                        app.draw(screen, clock.current_utc.astimezone(PRAGUE))
                    return drawn

                # 1. Fresh state: no stale note in any skin, ticker, or speech.
                for lang, marker in (("cs", "neaktuální"), ("en", "stale")):
                    info, _ = ticker_entries(app.weather, PidSource({}), lang)
                    self.assertNotIn(marker, info[0]["text"].lower())
                    self.assertNotIn(marker, texts.weather_text(app.weather.snapshot(), lang).lower())
                    for skin in theme.SKINS:
                        drawn = render_and_collect(skin, lang)
                        self.assertFalse(any(marker in s.lower() for s, _ in drawn), (skin, lang, drawn))

                # 2. Stale state (+2 h): stale marker visible in ALL 4 skins, ticker & cs/en speech.
                clock.current_utc = fetch_utc + timedelta(hours=2)
                for lang, expected in (("cs", "neaktuální od 14:00"), ("en", "stale since 14:00")):
                    info, _ = ticker_entries(app.weather, PidSource({}), lang)
                    self.assertIn(expected, info[0]["text"].lower())
                    speech = texts.weather_text(app.weather.snapshot(), lang)
                    self.assertIn("neaktuální data od 14:00" if lang == "cs" else "stale data since 14:00",
                                  speech.lower())
                    for skin in theme.SKINS:
                        drawn = render_and_collect(skin, lang)
                        matches = [r for s, r in drawn if expected in s.lower()]
                        self.assertTrue(matches, f"Missing stale indicator in skin={skin}, lang={lang}")
                        for r in matches:
                            self.assertTrue(app.content_rect.contains(r), (skin, lang, r, app.content_rect))
                            self.assertFalse(r.colliderect(app.voice_rect), (skin, lang, r, app.voice_rect))

                # 3. Legacy naive cache (stale with fetched_at=None): still clearly marked in all 4 skins.
                app.weather._fetched_at = None
                app.weather._snapshot_key = None
                for lang, expected in (("cs", "neaktuální data"), ("en", "stale data")):
                    info, _ = ticker_entries(app.weather, PidSource({}), lang)
                    self.assertIn(expected, info[0]["text"].lower())
                    self.assertIn(expected, texts.weather_text(app.weather.snapshot(), lang).lower())
                    for skin in theme.SKINS:
                        drawn = render_and_collect(skin, lang)
                        self.assertTrue(any(expected in s.lower() for s, _ in drawn), (skin, lang))

                # 4. Recovery refresh restores ordinary fresh presentation everywhere.
                fresh_payload = _make_payload(clock.current_utc.astimezone(PRAGUE), temp_now=22.0, feels_now=21.0)
                get.return_value.json.return_value = fresh_payload
                app.weather._fetch_once()
                for lang, marker in (("cs", "neaktuální"), ("en", "stale")):
                    info, _ = ticker_entries(app.weather, PidSource({}), lang)
                    self.assertNotIn(marker, info[0]["text"].lower())
                    self.assertNotIn(marker, texts.weather_text(app.weather.snapshot(), lang).lower())
                    for skin in theme.SKINS:
                        drawn = render_and_collect(skin, lang)
                        self.assertFalse(any(marker in s.lower() for s, _ in drawn), (skin, lang))

    def test_f08_stale_speech_does_not_reuse_fresh_cached_wav(self):
        fetch_utc = datetime(2026, 7, 15, 12, 0, tzinfo=timezone.utc)  # 14:00 Prague
        payload = _make_payload(fetch_utc.astimezone(PRAGUE), temp_now=5.0, feels_now=2.0, code_now=0)
        played_wavs = []
        generated_texts = []

        def fake_popen(args, **kwargs):
            proc = Mock(returncode=0)
            if "-f" in args:
                tmp = args[-1]
                def comm(inp=None, timeout=None):
                    generated_texts.append(inp.decode("utf-8"))
                    Path(tmp).write_bytes(b"RIFF" + (inp or b""))
                    return b"", b""
                proc.communicate = comm
            else:
                played_wavs.append(args[-1])
            return proc

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            piper_bin = root / "piper"
            cs_voice = root / "kasandra.onnx"
            en_voice = root / "en_US-amy-medium.onnx"
            cache_dir = root / "tts"
            piper_bin.touch()
            cs_voice.touch()
            en_voice.touch()
            cache_dir.mkdir()

            clock = FrozenWeatherClock(fetch_utc + timedelta(minutes=5))
            with patch("sources.weather.datetime", clock), \
                 patch("sources.weather.requests.get") as get, \
                 patch.object(reader, "CACHE", str(cache_dir)), \
                 patch.object(reader, "PIPER", str(piper_bin)), \
                 patch.dict(reader.VOICES, cs=str(cs_voice), en=str(en_voice)), \
                 patch.object(reader.subprocess, "Popen", side_effect=fake_popen):
                get.return_value.json.return_value = payload
                w = WeatherSource(self.cfg, folder)
                w._fetch_once()
                r = reader.Reader()

                for lang in ("cs", "en"):
                    r.set_lang(lang)
                    # Warm fresh WAV cache.
                    clock.current_utc = fetch_utc + timedelta(minutes=5)
                    fresh_txt = texts.weather_text(w.snapshot(), lang)
                    r.pregen(fresh_txt, lang, slot=("weather", None, lang))
                    self.assertTrue(r.wait_idle(2.0))
                    fresh_wav = r._wav(fresh_txt, lang)
                    self.assertTrue(os.path.exists(fresh_wav))

                    # Advance past 3 * poll -> same weather payload is now stale!
                    clock.current_utc = fetch_utc + timedelta(hours=2)
                    stale_txt = texts.weather_text(w.snapshot(), lang)
                    self.assertNotEqual(stale_txt, fresh_txt)
                    self.assertIn("Neaktuální" if lang == "cs" else "Stale", stale_txt)

                    played_wavs.clear()
                    r.play(stale_txt, pane_id="weather")
                    self.assertTrue(r.wait_idle(2.0))
                    self.assertTrue(played_wavs)
                    self.assertNotEqual(played_wavs[0], fresh_wav)
                    spoken_audio = " ".join(
                        Path(p).read_bytes()[4:].decode("utf-8") for p in played_wavs
                    )
                    self.assertEqual(spoken_audio, stale_txt)
                    self.assertTrue(
                        spoken_audio.startswith("Neaktuální data od " if lang == "cs" else "Stale data since "),
                        spoken_audio,
                    )
                    self.assertTrue(any(("Neaktuální" if lang == "cs" else "Stale") in g for g in generated_texts))

                r.set_enabled(False)
                self.assertTrue(r.wait_idle(2.0))

    # -- W-01: strict usable hourly coverage bounds, endpoints, gaps & truncation --
    def test_w01_hourly_coverage_boundaries_endpoints_gaps_and_truncated_arrays(self):
        # 48-hour payload: 2026-07-01 00:00+02:00 through 2026-07-02 23:00+02:00.
        start_local = datetime(2026, 7, 1, 0, 0, tzinfo=PRAGUE)
        payload = _make_payload(start_local, hours=48, daily_days=2)
        fetch_utc = datetime(2026, 7, 1, 10, 0, tzinfo=timezone.utc)

        with tempfile.TemporaryDirectory() as folder:
            clock = FrozenWeatherClock(fetch_utc)
            with patch("sources.weather.datetime", clock), \
                 patch("sources.weather.requests.get") as get:
                get.return_value.json.return_value = payload
                w = WeatherSource(self.cfg, folder)
                w._fetch_once()

                # Exact end endpoint: 2026-07-01 23:00+02 -> +24h = 2026-07-02 23:00+02 (last sample).
                clock.current_utc = datetime(2026, 7, 1, 23, 0, tzinfo=PRAGUE).astimezone(timezone.utc)
                snap_end = w.snapshot()
                self.assertEqual([fc["label"] for fc in snap_end["forecast"]], ["+3 h", "+6 h", "+12 h", "+24 h"])
                self.assertEqual(snap_end["forecast"][-1]["dt"].strftime("%H:%M"), "23:00")

                # Past last usable sample (23:10, 23:20, 23:30, 23:50): +24h must NEVER clamp to 23:00,
                # while within-coverage offsets still round to the nearest hour.
                for minute, exp_3h in ((10, "02:00"), (20, "02:00"), (30, "02:00"), (50, "03:00")):
                    clock.current_utc = datetime(2026, 7, 1, 23, minute, tzinfo=PRAGUE).astimezone(timezone.utc)
                    snap = w.snapshot()
                    by_label = {fc["label"]: fc for fc in snap["forecast"]}
                    self.assertNotIn("+24 h", by_label, f"+24 h clamped at 23:{minute:02d}")
                    self.assertEqual(list(by_label.keys()), ["+3 h", "+6 h", "+12 h"])
                    self.assertEqual(by_label["+3 h"]["dt"].strftime("%H:%M"), exp_3h)

                # Start boundary: series starts at 15:00+02 -> target 14:45 rejected, exact 15:00 accepted.
                late_start = _make_payload(datetime(2026, 7, 1, 15, 0, tzinfo=PRAGUE), hours=36, daily_days=2)
                get.return_value.json.return_value = late_start
                clock.current_utc = datetime(2026, 7, 1, 11, 45, tzinfo=PRAGUE).astimezone(timezone.utc)
                w._fetch_once()
                self.assertNotIn("+3 h", [fc["label"] for fc in w.snapshot()["forecast"]])
                self.assertIn("+6 h", [fc["label"] for fc in w.snapshot()["forecast"]])

                clock.current_utc = datetime(2026, 7, 1, 12, 0, tzinfo=PRAGUE).astimezone(timezone.utc)
                by_label = {fc["label"]: fc for fc in w.snapshot()["forecast"]}
                self.assertIn("+3 h", by_label)
                self.assertEqual(by_label["+3 h"]["dt"].strftime("%H:%M"), "15:00")

                # Mid-series gap: remove 15:00 -> target 15:00 rejected despite being within [first, last].
                gapped = _make_payload(start_local, hours=48, daily_days=2)
                gap_idx = gapped["hourly"]["time"].index("2026-07-01T15:00")
                for key in ("time", "temperature_2m", "precipitation_probability", "weather_code", "wind_speed_10m"):
                    gapped["hourly"][key].pop(gap_idx)
                get.return_value.json.return_value = gapped
                clock.current_utc = datetime(2026, 7, 1, 12, 0, tzinfo=PRAGUE).astimezone(timezone.utc)
                w._fetch_once()
                labels = [fc["label"] for fc in w.snapshot()["forecast"]]
                self.assertNotIn("+3 h", labels)
                self.assertEqual(labels, ["+6 h", "+12 h", "+24 h"])

                # Truncated value arrays: time has 48h, but temp/code end at index 3 (03:00).
                trunc = _make_payload(start_local, hours=48, daily_days=2)
                trunc["hourly"]["temperature_2m"] = trunc["hourly"]["temperature_2m"][:4]
                trunc["hourly"]["weather_code"] = trunc["hourly"]["weather_code"][:4]
                get.return_value.json.return_value = trunc
                clock.current_utc = datetime(2026, 7, 1, 0, 0, tzinfo=PRAGUE).astimezone(timezone.utc)
                w._fetch_once()
                self.assertEqual([fc["label"] for fc in w.snapshot()["forecast"]], ["+3 h"])

                clock.current_utc = datetime(2026, 7, 1, 0, 10, tzinfo=PRAGUE).astimezone(timezone.utc)
                self.assertEqual(w.snapshot()["forecast"], [])

    def test_w01_same_minute_expiry_matches_cold_reconstruction_without_per_second_rebuilds(self):
        start_local = datetime(2026, 7, 1, 0, 0, tzinfo=PRAGUE)
        payload = _make_payload(start_local, hours=48, daily_days=2)
        fetch_utc = datetime(2026, 7, 1, 10, 0, tzinfo=timezone.utc)

        with tempfile.TemporaryDirectory() as folder:
            clock = FrozenWeatherClock(fetch_utc)
            with patch("sources.weather.datetime", clock), \
                 patch("sources.weather.requests.get") as get:
                get.return_value.json.return_value = payload
                w = WeatherSource(self.cfg, folder)
                w._fetch_once()

                builds = 0
                orig_build = w._build_snapshot

                def count_build(*args, **kwargs):
                    nonlocal builds
                    builds += 1
                    return orig_build(*args, **kwargs)

                w._build_snapshot = count_build

                # 1. End-of-coverage +24 h at 23:00:00 -> +1s/+30s/+59s/+60s vs cold instance.
                endpoint = datetime(2026, 7, 1, 23, 0, 0, tzinfo=PRAGUE).astimezone(timezone.utc)
                for sec, expect_24h in ((0, True), (0, True), (1, False), (30, False), (59, False)):
                    clock.current_utc = endpoint + timedelta(seconds=sec)
                    live = w.snapshot()
                    cold = WeatherSource(self.cfg, folder).snapshot()
                    self.assertEqual(live["forecast"], cold["forecast"], f"mismatch at +{sec}s")
                    labels = [fc["label"] for fc in live["forecast"]]
                    self.assertEqual("+24 h" in labels, expect_24h, f"+{sec}s labels={labels}")
                # Exactly 2 rebuilds inside the 23:00 minute: once at +0s and once at +1s.
                self.assertEqual(builds, 2)

                clock.current_utc = endpoint + timedelta(seconds=60)
                live_60 = w.snapshot()
                cold_60 = WeatherSource(self.cfg, folder).snapshot()
                self.assertEqual(live_60["forecast"], cold_60["forecast"])
                self.assertNotIn("+24 h", [fc["label"] for fc in live_60["forecast"]])
                self.assertEqual(builds, 3)

                # 2. Ordinary minute control: 14:12:00..14:12:59 builds once and serves cached hits.
                builds = 0
                mid = datetime(2026, 7, 1, 14, 12, 0, tzinfo=PRAGUE).astimezone(timezone.utc)
                for sec in (0, 1, 15, 30, 45, 59):
                    clock.current_utc = mid + timedelta(seconds=sec)
                    live = w.snapshot()
                    cold = WeatherSource(self.cfg, folder).snapshot()
                    self.assertEqual(live["forecast"], cold["forecast"])
                self.assertEqual(builds, 1)

                # 3. Same-minute gap tolerance boundary: remove 15:00 (+3h at 11:30:00 -> 11:30:01).
                gapped = _make_payload(start_local, hours=48, daily_days=2)
                gap_idx = gapped["hourly"]["time"].index("2026-07-01T15:00")
                for key in ("time", "temperature_2m", "precipitation_probability", "weather_code", "wind_speed_10m"):
                    gapped["hourly"][key].pop(gap_idx)
                get.return_value.json.return_value = gapped
                clock.current_utc = fetch_utc
                w._fetch_once()
                builds = 0

                gap_edge = datetime(2026, 7, 1, 11, 30, 0, tzinfo=PRAGUE).astimezone(timezone.utc)
                for sec, expect_3h in ((0, True), (1, False), (30, False), (59, False)):
                    clock.current_utc = gap_edge + timedelta(seconds=sec)
                    live = w.snapshot()
                    cold = WeatherSource(self.cfg, folder).snapshot()
                    self.assertEqual(live["forecast"], cold["forecast"], f"gap mismatch at +{sec}s")
                    labels = [fc["label"] for fc in live["forecast"]]
                    self.assertEqual("+3 h" in labels, expect_3h, f"gap +{sec}s labels={labels}")
                self.assertEqual(builds, 2)

                # Re-entering coverage after gap at 12:29:59 -> 12:30:00 matches cold instance.
                for ts, expect_3h in (
                    (datetime(2026, 7, 1, 12, 29, 59, tzinfo=PRAGUE).astimezone(timezone.utc), False),
                    (datetime(2026, 7, 1, 12, 30, 0, tzinfo=PRAGUE).astimezone(timezone.utc), True),
                ):
                    clock.current_utc = ts
                    live = w.snapshot()
                    cold = WeatherSource(self.cfg, folder).snapshot()
                    self.assertEqual(live["forecast"], cold["forecast"])
                    self.assertEqual("+3 h" in [fc["label"] for fc in live["forecast"]], expect_3h)

                # 4. Same-minute truncated value array boundary (03:00 last usable -> +3h at 00:00:00 vs +1s).
                trunc = _make_payload(start_local, hours=48, daily_days=2)
                trunc["hourly"]["temperature_2m"] = trunc["hourly"]["temperature_2m"][:4]
                trunc["hourly"]["weather_code"] = trunc["hourly"]["weather_code"][:4]
                get.return_value.json.return_value = trunc
                clock.current_utc = start_local.astimezone(timezone.utc)
                w._fetch_once()
                builds = 0

                for sec, expect_3h in ((0, True), (1, False), (30, False), (59, False)):
                    clock.current_utc = start_local.astimezone(timezone.utc) + timedelta(seconds=sec)
                    live = w.snapshot()
                    cold = WeatherSource(self.cfg, folder).snapshot()
                    self.assertEqual(live["forecast"], cold["forecast"], f"trunc mismatch at +{sec}s")
                    self.assertEqual("+3 h" in [fc["label"] for fc in live["forecast"]], expect_3h)
                self.assertEqual(builds, 2)

    # -- W-02: future cache timestamps treated conservatively & consistent invalidation --
    def test_w02_future_cache_timestamp_is_stale_invalidates_and_recovers(self):
        base_payload = _make_payload(datetime(2026, 7, 1, 0, 0, tzinfo=PRAGUE), hours=48, daily_days=2)
        read_utc = datetime(2026, 7, 1, 21, 50, tzinfo=timezone.utc)

        for label, future_iso in (
            ("hours_ahead", "2026-07-02T00:00:00+00:00"),
            ("decade_ahead", "2036-07-02T00:00:00+00:00"),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as folder:
                (Path(folder) / "weather.json").write_text(json.dumps({
                    "fetched_at": future_iso,
                    "raw": base_payload,
                }), encoding="utf-8")
                clock = FrozenWeatherClock(read_utc)
                with patch("sources.weather.datetime", clock):
                    w = WeatherSource(self.cfg, folder)
                    snap = w.snapshot()
                    self.assertEqual(snap["status"], "ok")
                    self.assertTrue(snap["stale"])
                    self.assertIsNone(snap["fetched_at"])
                    self.assertIn("stale data", texts.weather_text(snap, "en").lower())
                    self.assertIn("neaktuální data", texts.weather_text(snap, "cs").lower())

                    # Recovery via online fetch resets fetched_at to now and clears stale.
                    with patch("sources.weather.requests.get") as get:
                        get.return_value.json.return_value = base_payload
                        w._fetch_once()
                    rec = w.snapshot()
                    self.assertFalse(rec["stale"])
                    self.assertEqual(rec["fetched_at"].strftime("%H:%M"), "23:50")

        # Verify cache invalidation consistency when clock crosses negative -> 0 -> 90m -> 90m+1s.
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "weather.json").write_text(json.dumps({
                "fetched_at": "2026-07-02T00:00:00+00:00",
                "raw": base_payload,
            }), encoding="utf-8")
            clock = FrozenWeatherClock(datetime(2026, 7, 1, 23, 59, 59, tzinfo=timezone.utc))
            with patch("sources.weather.datetime", clock):
                w = WeatherSource(self.cfg, folder)
                self.assertTrue(w.snapshot()["stale"])
                self.assertIsNone(w.snapshot()["fetched_at"])

                clock.current_utc = datetime(2026, 7, 2, 0, 0, 0, tzinfo=timezone.utc)
                fresh = w.snapshot()
                self.assertFalse(fresh["stale"])
                self.assertEqual(fresh["fetched_at"].strftime("%H:%M"), "02:00")

                clock.current_utc = datetime(2026, 7, 2, 1, 30, 0, tzinfo=timezone.utc)
                self.assertFalse(w.snapshot()["stale"])

                clock.current_utc = datetime(2026, 7, 2, 1, 30, 1, tzinfo=timezone.utc)
                stale = w.snapshot()
                self.assertTrue(stale["stale"])
                self.assertEqual(stale["fetched_at"].strftime("%H:%M"), "02:00")

    # -- W-03: huge JSON integers and year 0001/9999 timestamps never crash --
    def test_w03_overflow_numbers_and_extreme_timestamps_never_crash_or_poison_restart(self):
        now_utc = datetime(2026, 7, 1, 10, 0, tzinfo=timezone.utc)  # 12:00+02:00 Prague
        good_payload = _make_payload(now_utc.astimezone(PRAGUE), hours=48, daily_days=2, minutely_rain_offsets=(1,))

        # 1. Huge 10**400 ints and extreme year 0001/9999 timestamps in payload fields.
        tricky = json.loads(json.dumps(good_payload))
        tricky["hourly"]["temperature_2m"][3] = 10**400  # +3h temp overflows float; code remains valid
        tricky["hourly"]["time"].insert(0, "0001-01-01T00:00")
        tricky["hourly"]["temperature_2m"].insert(0, 5.0)
        tricky["hourly"]["precipitation_probability"].insert(0, 0)
        tricky["hourly"]["weather_code"].insert(0, 0)
        tricky["hourly"]["wind_speed_10m"].insert(0, 1.0)
        tricky["hourly"]["time"].append("0001-01-01T00:00+02:00")
        tricky["hourly"]["temperature_2m"].append(5.0)
        tricky["hourly"]["precipitation_probability"].append(0)
        tricky["hourly"]["weather_code"].append(0)
        tricky["hourly"]["wind_speed_10m"].append(1.0)
        tricky["hourly"]["time"].append("9999-12-31T23:30+00:00")
        tricky["hourly"]["temperature_2m"].append(5.0)
        tricky["hourly"]["precipitation_probability"].append(0)
        tricky["hourly"]["weather_code"].append(0)
        tricky["hourly"]["wind_speed_10m"].append(1.0)
        tricky["daily"]["temperature_2m_max"][0] = 10**400
        tricky["daily"]["sunrise"][0] = "0001-01-01T00:00"
        tricky["minutely_15"]["time"].insert(0, "0001-01-01T00:00+02:00")
        tricky["minutely_15"]["precipitation"].insert(0, 10**400)

        with tempfile.TemporaryDirectory() as folder:
            clock = FrozenWeatherClock(now_utc)
            with patch("sources.weather.datetime", clock), \
                 patch("sources.weather.requests.get") as get:
                get.return_value.json.return_value = tricky
                w = WeatherSource(self.cfg, folder)
                w._fetch_once()
                snap = w.snapshot()
                self.assertEqual(snap["status"], "ok")
                self.assertFalse(snap["stale"])
                by_label = {fc["label"]: fc for fc in snap["forecast"]}
                self.assertIsNone(by_label["+3 h"]["temp"])
                self.assertIsNotNone(by_label["+3 h"]["code"])
                self.assertIsNotNone(by_label["+6 h"]["temp"])
                self.assertIsNone(snap["today"]["tmax"])
                self.assertIsNotNone(snap["today"]["tmin"])
                self.assertIsNone(snap["today"]["sunrise"])

                # Restarting from the persisted cache must not crash.
                w_restarted = WeatherSource(self.cfg, folder)
                self.assertEqual(w_restarted.snapshot()["status"], "ok")

                # Overflow int as sole current field is rejected without poisoning good data or cache.
                get.return_value.json.return_value = {"current": {"temperature_2m": 10**400}}
                w._fetch_once()
                self.assertEqual(w.snapshot()["fail"], 1)
                self.assertEqual(w.snapshot()["current"]["temp"], 5.0)
                w_after_bad = WeatherSource(self.cfg, folder)
                self.assertEqual(w_after_bad.snapshot()["current"]["temp"], 5.0)

        # 2. Extreme cache fetched_at instants (year 9999 UTC and year 0001 +02:00) on startup.
        for label, bad_fetched in (
            ("year_9999_utc", "9999-12-31T23:30:00+00:00"),
            ("year_0001_plus02", "0001-01-01T00:00:00+02:00"),
        ):
            with self.subTest(cache_instant=label), tempfile.TemporaryDirectory() as folder:
                (Path(folder) / "weather.json").write_text(json.dumps({
                    "fetched_at": bad_fetched,
                    "raw": good_payload,
                }), encoding="utf-8")
                clock = FrozenWeatherClock(now_utc)
                with patch("sources.weather.datetime", clock):
                    w = WeatherSource(self.cfg, folder)
                    snap = w.snapshot()
                    self.assertEqual(snap["status"], "ok")
                    self.assertTrue(snap["stale"])
                    self.assertIsNone(snap["fetched_at"])
                    self.assertEqual(snap["current"]["temp"], 5.0)

                    # Recovery refresh overwrites cache cleanly so subsequent restart is fresh.
                    with patch("sources.weather.requests.get") as get:
                        get.return_value.json.return_value = good_payload
                        w._fetch_once()
                    self.assertFalse(w.snapshot()["stale"])
                    w_restarted = WeatherSource(self.cfg, folder)
                    self.assertFalse(w_restarted.snapshot()["stale"])
                    self.assertEqual(w_restarted.snapshot()["fetched_at"].strftime("%H:%M"), "12:00")


if __name__ == "__main__":
    unittest.main()
