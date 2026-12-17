import json
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ.setdefault("SDL_AUDIODRIVER", "dummy")
import pygame

from app.main import App
from app.panes import PidPane, WeatherPane
from sources import namedays
from sources.pid import PidSource
from sources.weather import WeatherSource
from tts import reader, texts


class KioskTests(unittest.TestCase):
    def setUp(self):
        from app import ui
        ui._FONT_CACHE.clear()

    def test_header_with_nameday_and_fallback_tabs(self):
        pygame.init()
        self.addCleanup(pygame.quit)
        with tempfile.TemporaryDirectory() as folder, patch("app.main.ROOT", folder):
            cfg = json.loads(Path("config.example.json").read_text())
            app = App(cfg)
            screen = pygame.display.set_mode((800, 480))
            with patch("sources.namedays.nameday_today", return_value="Martin"), \
                 patch("app.ui.icons_available", return_value=False):
                app.draw_header(screen, datetime.now(), "weather", False)
            self.assertEqual(len(app.tab_rects), len(app.panes))

    def test_pregen_is_idle_and_whole_summary_is_reused(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            voice = root / "voice"
            voice.touch()
            calls = []
            def process(args, **kwargs):
                calls.append(args[0])
                proc = Mock(returncode=0)
                if "-f" in args:
                    Path(args[-1]).write_bytes(b"wave")
                return proc
            with patch.object(reader, "CACHE", folder), patch.object(reader, "PIPER", str(voice)), \
                 patch.dict(reader.VOICES, cs=str(voice)), patch.object(reader, "CACHE_CAP", 5), \
                 patch.object(reader.subprocess, "Popen", side_effect=process):
                old = root / "old.wav"
                old.write_bytes(b"old")
                os.utime(old, (1, 1))
                r = reader.Reader()
                text = "The first sentence is long enough. The second one is too."
                r.pregen(text)
                r.q.join()
                self.assertEqual(r.status(), (None, None))
                self.assertFalse(old.exists())
                r.play(text)
                r.q.join()
                self.assertEqual(calls, [str(voice), "aplay"])
                self.assertEqual(r.status(), (None, None))

    def test_failed_poll_respects_interval(self):
        pid = PidSource({"pid": {"stops": ["test"]}})
        pid.set_visible(True)
        pid._stop_ev = Mock()
        pid._stop_ev.is_set.side_effect = [False, False, False, True]
        with patch("sources.pid.time.monotonic", return_value=10), \
             patch("sources.pid.requests.get", side_effect=OSError) as get:
            pid._loop()
        get.assert_called_once()
        self.assertGreaterEqual(pid._next_fetch[0], 10 + pid.poll)

    def test_stale_countdowns_are_hidden(self):
        pid = PidSource({})
        pid._data[0] = {"fetched_at": datetime.now() - timedelta(hours=1),
                        "departures": [{"minutes": 1}]}
        self.assertEqual(pid.snapshot(0)[0]["departures"], [])
        self.assertTrue(pid.snapshot(0)[0]["stale"])
        self.assertEqual(len(pid._data[0]["departures"]), 1)

    def test_enabled_departures_do_not_imply_live_alerts(self):
        pid = PidSource({"pid": {"enabled": True, "api_key": "test"}})
        pane = PidPane("")
        self.assertEqual(pane.spoken_text({"reader": Mock(lang="en"), "pid": pid}),
                         "Live alerts unavailable")

    def test_live_notices_survive_acknowledgement(self):
        pid = PidSource({})
        xml = b"""<rss><channel>
            <item><guid>1</guid><title>Closure</title><lines><line>22</line></lines></item>
            <item><guid>2</guid><title>Ended</title><dateTo>10</dateTo></item>
            <item><guid>3</guid><title>Future</title><dateFrom>9000000000</dateFrom></item>
            </channel></rss>"""
        with patch("sources.pid.requests.get") as get:
            get.return_value.__enter__.return_value.iter_content.return_value = [xml]
            pid._feeds["vyluky"] = pid._fetch_alerts("vyluky")
        self.assertFalse(pid.alerts_complete)
        pid._feeds["mimoradnosti"] = []
        self.assertTrue(pid.alerts_complete)
        self.assertEqual([a["lines"] for a in pid.alerts()], ["22"])
        pid.dismiss_all(a["id"] for a in pid.undismissed())
        self.assertEqual(pid.undismissed(), [])
        self.assertIn("Closure", PidPane("").spoken_text({"pid": pid, "reader": Mock(lang="cs")}))
        self.assertIn("lines 22", PidPane("").spoken_text({"pid": pid, "reader": Mock(lang="en")}))

    def test_forecast_items_fit_each_row(self):
        class RecordingSurface(pygame.Surface):
            def blit(self, source, dest, *args, **kwargs):
                rect = super().blit(source, dest, *args, **kwargs)
                if rect.left > 344 and rect.top > 135:
                    self.items.append(rect)
                return rect

        pygame.init()
        self.addCleanup(pygame.quit)
        surface = RecordingSurface((800, 480))
        forecast = [{"label": f"+{hours} h", "dt": datetime.now(), "temp": -18,
                     "rain": 100, "code": 95} for hours in (3, 6, 12, 24)]
        snap = {"current": {"temp": -18, "feels": -20, "precip": 0, "wind": 10, "code": 95},
                "forecast": forecast, "status": "ok", "fetched_at": None, "place": "Praha"}
        ctx = {"settings": {"lang": "cs"}, "weather": Mock(), "reader": Mock(enabled=False)}
        ctx["weather"].snapshot.return_value = snap
        for icons in (True, False):
            surface.items = []
            with patch("app.ui.icons_available", return_value=icons):
                WeatherPane("").render(surface, pygame.Rect(0, 81, 800, 399), ctx)
            self.assertEqual(len(surface.items), 20)
            for start in range(0, 20, 5):
                cells = surface.items[start:start + 5]
                for left, right in zip(cells, cells[1:]):
                    self.assertLess(left.right, right.left)

    def test_calendar_holidays_and_bundled_namedays(self):
        expected = {(1, 1), (5, 1), (5, 8), (7, 5), (7, 6), (9, 28),
                    (10, 28), (11, 17), (12, 24), (12, 25), (12, 26), (4, 3), (4, 6)}
        actual = {(d.month, d.day) for i in range(365)
                  if namedays.holiday_today(d := date(2026, 1, 1) + timedelta(days=i))}
        self.assertEqual(actual, expected)
        self.assertIsNone(namedays.holiday_today(date(2026, 1, 5)))
        self.assertEqual(namedays.nameday_today(date(2026, 11, 11)), "Martin")
        self.assertIsInstance(namedays.nameday_today(date(2026, 1, 6)), str)

    def test_speech_reports_missing_weather_and_cancellations(self):
        missing = texts.weather_text({"current": {"temp": None, "feels": None}}, "en")
        self.assertIn("unavailable", missing)
        self.assertNotIn("0", missing)
        zero = texts.weather_text({"current": {"temp": 0, "feels": None}}, "en")
        self.assertIn("0 degrees", zero)
        self.assertNotIn("feels like", zero)
        for lang, word in (("en", "cancelled"), ("cs", "zrušena")):
            speech = texts.departures_text([{"line": "22", "time": "08:30", "canceled": True}], lang)
            self.assertIn(word, speech)
            self.assertNotIn("08:30", speech)

    def test_countdowns_tick_without_mutating_cached_departures(self):
        fixed = datetime(2026, 11, 10, 8, 0, 0)
        pid = PidSource({})
        source = [{"line": "22", "minutes": 2, "departure_at": (fixed + timedelta(seconds=80)).timestamp()}]
        pid._data[0] = {"fetched_at": fixed, "departures": source}
        with patch("sources.pid.datetime") as clock:
            clock.now.return_value = fixed
            self.assertEqual(pid.snapshot(0)[0]["departures"][0]["minutes"], 2)
            clock.now.return_value = fixed + timedelta(seconds=30)
            self.assertEqual(pid.snapshot(0)[0]["departures"][0]["minutes"], 1)
        self.assertEqual(source[0]["minutes"], 2)

    def test_actual_destination_precedes_usual_terminal_in_speech(self):
        speech = texts.departures_text([{"line": "A", "headsign": "Malostranská",
                                        "terminal": "Nemocnice Motol", "time": "08:30"}], "en")
        self.assertIn("Malostranská", speech)
        self.assertNotIn("Nemocnice Motol", speech)

    def test_bus_destination_uses_trip_headsign_even_without_last_position(self):
        pid = PidSource({"pid": {"stops": ["Florenc"]}})
        payload = {"departures": [
            {"route": {"type": 3, "short_name": "101"}, "trip": {"headsign": "Skalka"},
             "last_stop": {"name": None}, "departure_timestamp": {"minutes": 3}},
            {"route": {"type": 3, "short_name": "101"}, "trip": {"headsign": "Viktoria Žižkov"},
             "last_stop": {"name": "Bohdalec"}, "departure_timestamp": {"minutes": 5}},
        ]}
        with patch("sources.pid.requests.get") as get:
            get.return_value.json.return_value = payload
            pid._fetch(0)
        departures = pid.snapshot(0)[0]["departures"]
        self.assertEqual([d["headsign"] for d in departures], ["Skalka", "Viktoria Žižkov"])
        self.assertIn("Skalka", texts.departures_text(departures, "cs"))
        self.assertNotIn("Bohdalec", texts.departures_text(departures, "en"))

    def test_weather_snapshot_reused_until_failure_or_refresh(self):
        with tempfile.TemporaryDirectory() as folder:
            weather = WeatherSource({}, folder)
            first = weather.snapshot()
            self.assertIs(first, weather.snapshot())
            weather._fail += 1
            self.assertEqual(weather.snapshot()["status"], "error")


if __name__ == "__main__":
    unittest.main()
