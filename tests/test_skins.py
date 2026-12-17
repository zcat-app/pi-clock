import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ.setdefault("SDL_AUDIODRIVER", "dummy")
import pygame

from app import settings, theme, skins
from app.main import App
from app.ticker import Ticker, entries
from sources.pid import PidSource


class SkinTests(unittest.TestCase):
    def setUp(self):
        from app import ui
        ui._FONT_CACHE.clear()

    def tearDown(self):
        theme.apply("original")
        pygame.quit()

    def test_existing_settings_default_to_original(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "state").mkdir()
            Path(folder, "state/settings.json").write_text('{"lang":"en","sound":false}')
            self.assertEqual(settings.load(folder), {"lang": "en", "sound": False, "skin": "original"})
            Path(folder, "state/settings.json").write_text('{"skin":"unknown"}')
            self.assertEqual(settings.load(folder)["skin"], "original")

    def test_switch_skins_from_settings_and_reopen_saved_choice(self):
        pygame.init()
        screen = pygame.display.set_mode((800, 480))
        cfg = json.loads(Path("config.example.json").read_text())
        with tempfile.TemporaryDirectory() as folder, patch("app.main.ROOT", folder):
            app = App(cfg, mock_pid=True)
            app.reader.set_enabled(False)
            index = next(i for i, pane in enumerate(app.panes) if pane.id == "settings")
            pane = app.panes[index]
            app.rot.pick(index)
            app.draw(screen, datetime.now(app.tz))
            for lang in ("cs", "en"):
                app.settings["lang"] = lang
                for skin in theme.SKINS:
                    app._hit(next(r.center for key, r in pane._skin_rects if key == skin))
                    app.draw(screen, datetime.now(app.tz))
                    self.assertEqual(theme.current, skin)
                    self.assertEqual(settings.load(folder)["skin"], skin)
                    self.assertEqual(len(app.tab_rects), 5)
                    for _, r in pane._skin_rects + pane._lang_rects:
                        self.assertTrue(app.content_rect.contains(r))
                    self.assertTrue(app.content_rect.contains(pane._snd_rect))
                    self.assertFalse(app.content_rect.colliderect(app.voice_rect))
                    for i, topic in enumerate(app.panes):
                        app.rot.pick(i)
                        app.draw(screen, datetime.now(app.tz))
                    app.rot.pick(index)
                    app.draw(screen, datetime.now(app.tz))

    def test_independent_navigation_and_speech_hit_targets(self):
        pygame.init()
        surface = pygame.display.set_mode((800, 480))
        cfg = json.loads(Path("config.example.json").read_text())
        cfg["pid"]["stops"] = ["One", "Two"]
        with tempfile.TemporaryDirectory() as folder, patch("app.main.ROOT", folder):
            app = App(cfg, mock_pid=True)
            app.reader.available = lambda: True
            app.reader.pregen = lambda *args, **kwargs: None
            app.reader.play = Mock()
            for skin in theme.SKINS:
                app.settings["skin"] = skin
                weather_index = next(i for i, p in enumerate(app.panes) if p.id == "weather")
                departure_index = next(i for i, p in enumerate(app.panes) if p.id == "departures")
                app.rot.pick(weather_index)
                app.draw(surface, datetime.now(app.tz))
                self.assertTrue(surface.get_rect().contains(app.voice_rect))
                for nav in app.tab_rects:
                    self.assertFalse(nav.colliderect(app.voice_rect))
                app._hit(app.tab_rects[departure_index].center)
                app.draw(surface, datetime.now(app.tz))
                self.assertEqual(app._active_pane.id, "departures")
                if app.voice_rect:
                    app._hit(app.voice_rect.center)
                    app.reader.play.assert_not_called()
                app._hit((app.content_rect.centerx, app.content_rect.top + 100))
                app.reader.play.assert_not_called()
                app._hit(app.clock_rect.center)
                app.reader.play.assert_called()
                app.reader.play.reset_mock()
                app._hit(app.tab_rects[weather_index].center)
                app.draw(surface, datetime.now(app.tz))
                self.assertEqual(app._active_pane.id, "weather")
            self.assertEqual(len({skins.get(name).__name__ for name in theme.SKINS}), 4)

    def test_sound_off_hides_speech_controls_in_every_skin(self):
        pygame.init()
        surface = pygame.display.set_mode((800, 480))
        cfg = json.loads(Path("config.example.json").read_text())
        with tempfile.TemporaryDirectory() as folder, patch("app.main.ROOT", folder):
            app = App(cfg, mock_pid=True)
            app.reader.available = lambda: True
            app.reader.set_enabled(False)
            for skin in theme.SKINS:
                app.settings["skin"] = skin
                app.rot.pick(2)
                app.draw(surface, datetime.now(app.tz))
                self.assertEqual(app.voice_rect.size, (0, 0))

    def test_clock_reads_and_stops_without_enabling_disabled_sound(self):
        pygame.init()
        surface = pygame.display.set_mode((800, 480))
        cfg = json.loads(Path("config.example.json").read_text())
        with tempfile.TemporaryDirectory() as folder, patch("app.main.ROOT", folder):
            app = App(cfg, mock_pid=True)
            app.reader.available = lambda: True
            app.reader.pregen = lambda *args, **kwargs: None
            def playing(text):
                app.reader._state = "play"
                app.reader._current = text
            app.reader.play = Mock(side_effect=playing)
            for skin in theme.SKINS:
                app.settings["skin"] = skin
                app.rot.pick(2)
                app.reader.set_enabled(True)
                app.draw(surface, datetime.now(app.tz))
                app._hit(app.clock_rect.center)
                self.assertEqual(app.reader.status()[0], "play")
                app._hit(app.clock_rect.center)
                self.assertEqual(app.reader.status(), (None, None))
                app.reader.set_enabled(False)
                app.reader.play.reset_mock()
                app.draw(surface, datetime.now(app.tz))
                app._hit(app.clock_rect.center)
                app.reader.play.assert_not_called()
                self.assertFalse(app.reader.enabled)

    def test_large_view_draws_three_full_departures(self):
        pygame.init()
        surface = pygame.display.set_mode((800, 480))
        cfg = json.loads(Path("config.example.json").read_text())
        with tempfile.TemporaryDirectory() as folder, patch("app.main.ROOT", folder):
            app = App(cfg, mock_pid=True)
            app.settings["skin"] = "large"
            app.reader.set_enabled(False)
            app.rot.pick(2)
            from app.screens import large
            labels = []
            draw_label = large.label
            def record(surf, text, size, rect, *args, **kwargs):
                result = draw_label(surf, text, size, rect, *args, **kwargs)
                labels.append((text, result, surf.get_clip().copy()))
                return result
            with patch.object(large, "label", side_effect=record):
                app.draw(surface, datetime.now(app.tz))
            destinations = [x["headsign"] for x in app.pid.snapshot(0)[0]["departures"][:3]]
            for destination in destinations:
                self.assertTrue(any(text == destination and clip.contains(rect) for text, rect, clip in labels))

    def test_settings_sections_have_padding_and_work_in_both_languages(self):
        pygame.init()
        surface = pygame.display.set_mode((800, 480))
        cfg = json.loads(Path("config.example.json").read_text())
        with tempfile.TemporaryDirectory() as folder, patch("app.main.ROOT", folder):
            app = App(cfg, mock_pid=True)
            app.reader.pregen = lambda *args, **kwargs: None
            app.settings["sound"] = False
            app.reader.set_enabled(False)
            app.rot.pick(4)
            pane = app.panes[4]
            for skin in theme.SKINS:
                app.settings["skin"] = skin
                for lang in ("cs", "en"):
                    app.settings["lang"] = lang
                    app.draw(surface, datetime.now(app.tz))
                    for section in pane._sections.values():
                        self.assertTrue(app.content_rect.contains(section))
                    for _, button in pane._skin_rects:
                        self.assertTrue(pane._sections["themes"].contains(button.inflate(24, 12)))
                    for _, button in pane._lang_rects:
                        self.assertTrue(pane._sections["language"].contains(button.inflate(24, 12)))
                    self.assertTrue(pane._sections["sound"].contains(pane._snd_rect.inflate(24, 12)))
                    sections = list(pane._sections.values())
                    for i, section in enumerate(sections):
                        self.assertFalse(any(section.colliderect(other) for other in sections[i + 1:]))
            app._hit(next(r.center for lang, r in pane._lang_rects if lang == "cs"))
            self.assertEqual(settings.load(folder)["lang"], "cs")
            app._hit(pane._snd_rect.center)
            self.assertTrue(app.reader.enabled)
            self.assertTrue(settings.load(folder)["sound"])

    def test_touch_clock_fires_once_when_sdl_also_emits_a_mouse_click(self):
        pygame.init()
        surface = pygame.display.set_mode((800, 480))
        cfg = json.loads(Path("config.example.json").read_text())
        with tempfile.TemporaryDirectory() as folder, patch("app.main.ROOT", folder):
            app = App(cfg, mock_pid=True)
            app.reader.available = lambda: True
            app.reader.pregen = lambda *args, **kwargs: None
            app.reader.play = Mock()
            app.rot.pick(2)
            app.draw(surface, datetime.now(app.tz))
            point = app.clock_rect.center
            app.handle_event(pygame.event.Event(pygame.MOUSEBUTTONDOWN, button=1, pos=point, touch=True))
            app.handle_event(pygame.event.Event(pygame.FINGERDOWN, x=point[0]/800, y=point[1]/480))
            app.handle_event(pygame.event.Event(pygame.FINGERUP, x=point[0]/800, y=point[1]/480))
            app.reader.play.assert_called_once()

    def test_ticker_has_two_directions_per_stop_and_only_current_incidents(self):
        pid = PidSource({"pid": {"stops": ["One", "Two"]}})
        pid.set_mock(True)
        weather = Mock()
        weather.snapshot.return_value = {"place": "Prague", "current": {"temp": 3, "feels": 1, "code": 0}}
        info, emergencies = entries(weather, pid, "en")
        departures = [x for x in info if x["pane"] == "departures"]
        self.assertEqual(len(departures), 4)
        self.assertEqual([x["stop"] for x in departures], [0, 0, 1, 1])
        self.assertTrue(all(" to " in x["text"] for x in departures))
        pid.set_mock(False)
        pid._feeds = {"mimoradnosti": [{"id": "now", "kind": "mimoradnosti", "text": "Incident"}],
                      "vyluky": [{"id": "planned", "kind": "vyluky", "text": "Closure"}]}
        _, emergencies = entries(weather, pid, "en")
        self.assertEqual([x["id"] for x in emergencies], ["now"])

    def test_ticker_opens_the_requested_stop_on_first_activation(self):
        pygame.init()
        screen = pygame.display.set_mode((800, 480))
        cfg = json.loads(Path("config.example.json").read_text())
        cfg["pid"]["stops"] = ["One", "Two"]
        with tempfile.TemporaryDirectory() as folder, patch("app.main.ROOT", folder):
            app = App(cfg, mock_pid=True)
            app.reader.set_enabled(False)
            app.ticker._rect = pygame.Rect(0, 432, 598, 48)
            app.ticker._current = dict(id="stop-1-0", pane="departures", stop=1)
            app._hit((20, 450))
            app.draw(screen, datetime.now(app.tz))
            pane = next(p for p in app.panes if p.id == "departures")
            self.assertEqual(pane.sub_idx, 1)
            self.assertEqual(app.pid._active_idx, 1)

    def test_ticker_changes_language_and_alternates_incidents(self):
        pygame.init()
        surface = pygame.Surface((800, 48))
        ticker = Ticker()
        area = surface.get_rect()
        weather = Mock()
        weather.snapshot.return_value = {"place": "Prague", "current": {"temp": 3, "code": 0}}
        pid = PidSource({})
        pid._feeds = {"mimoradnosti": [{"id": "incident", "text": "Brief", "kind": "mimoradnosti"}],
                      "vyluky": []}
        with patch("app.ticker.time.monotonic", return_value=0):
            ticker.draw(surface, area, weather, pid, "cs")
            self.assertIn("jasno", ticker._current["text"])
            ticker.draw(surface, area, weather, pid, "en")
            self.assertIn("clear sky", ticker._current["text"])
        with patch("app.ticker.time.monotonic", return_value=10):
            ticker.draw(surface, area, weather, pid, "en")
            ticker.draw(surface, area, weather, pid, "en")
            self.assertTrue(ticker._current["emergency"])

    def test_all_stop_polls_keep_failure_backoff_independent(self):
        pid = PidSource({"pid": {"stops": ["One", "Two"]}})
        pid._stop_ev = Mock()
        pid._stop_ev.is_set.side_effect = [False, False, False, True]
        with patch("sources.pid.time.monotonic", return_value=10), patch.object(pid, "_fetch") as fetch:
            pid._loop()
        self.assertEqual([c.args[0] for c in fetch.call_args_list], [0, 1])
        self.assertGreater(pid._next_fetch[0], 10)
        self.assertGreater(pid._next_fetch[1], 10)


if __name__ == "__main__":
    unittest.main()
