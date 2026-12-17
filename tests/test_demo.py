import builtins
import contextlib
import io
import json
import os
import subprocess
import tempfile
import threading
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ.setdefault("SDL_AUDIODRIVER", "dummy")
import pygame
import requests

from app import demo, settings, theme, ui
from app.main import App, main
from sources.health import HealthSource
from sources.pid import PidSource
from sources.weather import WeatherSource
from tts.reader import Reader

REPO_ROOT = Path(__file__).resolve().parent.parent


def _surface_rgb_bytes(surface):
    converter = getattr(pygame.image, "tobytes", pygame.image.tostring)
    return converter(surface, "RGB")


class DemoModeTests(unittest.TestCase):
    def setUp(self):
        ui.clear_caches()
        theme.apply("original")

    def tearDown(self):
        theme.apply("original")
        ui.clear_caches()
        pygame.quit()

    def test_demo_does_not_read_or_write_private_config_or_state(self):
        with tempfile.TemporaryDirectory() as root_dir, tempfile.TemporaryDirectory() as out_dir:
            root = Path(root_dir)
            state = root / "state"
            state.mkdir()

            private_cfg = root / "config.json"
            private_cfg.write_text(
                json.dumps({
                    "location": {"name": "Private Home Town", "timezone": "Europe/Prague"},
                    "pid": {
                        "enabled": True,
                        "api_key": "PRIVATE_API_KEY_SENTINEL",
                        "stops": [{"name": "Private Home Stop"}],
                    },
                    "health": {
                        "services": [{"name": "Private NAS", "url": "http://private-host.internal/"}]
                    },
                }),
                encoding="utf-8",
            )
            private_settings = state / "settings.json"
            private_settings.write_text(
                json.dumps({"lang": "en", "sound": True, "skin": "large"}),
                encoding="utf-8",
            )
            private_weather = state / "weather.json"
            private_weather.write_text('{"sentinel": "private-weather"}', encoding="utf-8")
            private_routes = state / "pid_routes.json"
            private_routes.write_text('{"sentinel": "private-routes"}', encoding="utf-8")

            before = {
                p: p.read_bytes()
                for p in (private_cfg, private_settings, private_weather, private_routes)
            }

            root_real = os.path.realpath(root_dir)
            touched = []
            real_open = builtins.open

            def guarded_open(file, *args, **kwargs):
                if isinstance(file, (str, bytes, os.PathLike)):
                    resolved = os.path.realpath(os.fsdecode(file))
                    if resolved == root_real or resolved.startswith(root_real + os.sep):
                        touched.append(resolved)
                return real_open(file, *args, **kwargs)

            with (
                patch("app.main.ROOT", root_dir),
                patch("builtins.open", side_effect=guarded_open),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                main(["--demo", "--config", str(private_cfg), "--screenshot", out_dir])

            self.assertEqual(touched, [])
            for path, original in before.items():
                self.assertEqual(path.read_bytes(), original)

        with tempfile.TemporaryDirectory() as empty_root, tempfile.TemporaryDirectory() as out_dir:
            with (
                patch("app.main.ROOT", empty_root),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                main(["--demo", "--screenshot", out_dir])
            self.assertFalse((Path(empty_root) / "state").exists())

    def test_demo_spawns_no_threads_network_or_subprocesses(self):
        with (
            tempfile.TemporaryDirectory() as empty_root,
            tempfile.TemporaryDirectory() as out_dir,
            patch("app.main.ROOT", empty_root),
            patch.object(threading, "Thread", side_effect=AssertionError("demo must not start threads")),
            patch.object(requests, "get", side_effect=AssertionError("demo must not access network")),
            patch.object(subprocess, "Popen", side_effect=AssertionError("demo must not run subprocesses")),
        ):
            app = App(demo=True)
            try:
                app.start_sources()
                pygame.init()
                screen = pygame.display.set_mode((800, 480))
                for skin in theme.SKINS:
                    app.settings["skin"] = skin
                    for lang in demo.DEMO_LANGS:
                        app.settings["lang"] = lang
                        app.reader.set_lang(lang)
                        for idx in range(len(app.panes)):
                            app.rot.pick(idx)
                            app.draw(screen, demo.DEMO_NOW)
                app._hit(app.clock_rect.center)
            finally:
                app.close()
                ui.clear_caches()
                pygame.quit()

            with contextlib.redirect_stdout(io.StringIO()):
                main(["--demo", "--screenshot", out_dir])

    def test_demo_disables_speech_and_persists_settings_only_in_temp_dir(self):
        with tempfile.TemporaryDirectory() as empty_root, patch("app.main.ROOT", empty_root):
            app = App(demo=True)
            temp_root = app._settings_root
            try:
                self.assertEqual(app.settings, {"lang": "cs", "sound": False, "skin": "original"})
                self.assertFalse(app.reader.enabled)
                self.assertFalse(app.reader.available())
                self.assertEqual(app.reader.status(), (None, None))
                self.assertNotEqual(os.path.realpath(temp_root), os.path.realpath(empty_root))
                self.assertTrue(os.path.isdir(temp_root))

                pygame.init()
                screen = pygame.display.set_mode((800, 480))
                settings_idx = next(i for i, p in enumerate(app.panes) if p.id == "settings")
                pane = app.panes[settings_idx]
                app.rot.pick(settings_idx)
                app.draw(screen, demo.DEMO_NOW)

                app._hit(next(r.center for key, r in pane._skin_rects if key == "clear"))
                app._hit(next(r.center for code, r in pane._lang_rects if code == "en"))
                app._hit(pane._snd_rect.center)

                self.assertEqual(app.settings["skin"], "clear")
                self.assertEqual(app.settings["lang"], "en")
                self.assertFalse(app.settings["sound"])
                self.assertFalse(app.reader.enabled)
                self.assertEqual(
                    settings.load(temp_root),
                    {"lang": "en", "sound": False, "skin": "clear"},
                )
                self.assertFalse((Path(empty_root) / "state").exists())

                weather_idx = next(i for i, p in enumerate(app.panes) if p.id == "weather")
                app.rot.pick(weather_idx)
                app.draw(screen, demo.DEMO_NOW)
                self.assertEqual(app.voice_rect.size, (0, 0))
                app._hit(app.clock_rect.center)
                self.assertEqual(app.reader.status(), (None, None))
            finally:
                app.close()

            self.assertFalse(os.path.exists(temp_root))

    def test_demo_synthetic_data_is_labelled_and_coherent(self):
        app = App(demo=True)
        try:
            weather = app.weather.snapshot()
            self.assertEqual(weather["status"], "ok")
            self.assertFalse(weather["stale"])
            self.assertIn("demo", weather["place"].lower())
            self.assertEqual(len(weather["forecast"]), 4)
            self.assertTrue(all(fc["dt"] > demo.DEMO_NOW for fc in weather["forecast"]))
            self.assertLessEqual(weather["today"]["tmin"], weather["current"]["temp"])
            self.assertLessEqual(weather["current"]["temp"], weather["today"]["tmax"])
            self.assertLess(weather["today"]["sunrise"], demo.DEMO_NOW)
            self.assertLess(demo.DEMO_NOW, weather["today"]["sunset"])

            self.assertTrue(app.pid.enabled)
            self.assertFalse(app.pid.mock)
            self.assertGreaterEqual(len(app.pid.stops), 2)
            for stop in app.pid.stops:
                self.assertIn("demo", stop["name"].lower())
                self.assertIn("demo", (stop.get("label") or "").lower())

            saw_usual_terminal = False
            for idx in range(len(app.pid.stops)):
                snap, fail = app.pid.snapshot(idx)
                self.assertEqual(fail, 0)
                self.assertFalse(snap["stale"])
                deps = snap["departures"]
                self.assertTrue(deps)
                prev_min = -1
                for dep in deps:
                    expected_time = (snap["fetched_at"] + timedelta(minutes=dep["minutes"])).strftime("%H:%M")
                    self.assertEqual(dep["time"], expected_time)
                    self.assertGreaterEqual(dep["minutes"], prev_min)
                    prev_min = dep["minutes"]
                    term = app.pid.terminal_for(dep)
                    if term and term != dep["headsign"]:
                        saw_usual_terminal = True
            self.assertTrue(saw_usual_terminal)

            alerts, complete = app.pid.alerts_snapshot()
            self.assertTrue(complete)
            self.assertGreaterEqual(len(alerts), 2)
            self.assertTrue(all("DEMO" in a["text"] for a in alerts))
            kinds = {a["kind"] for a in alerts}
            self.assertEqual(kinds, {"mimoradnosti", "vyluky"})

            health = app.health.snapshot()
            self.assertGreaterEqual(len(health), 2)
            self.assertTrue(all("demo" in r["name"].lower() for r in health))
            self.assertTrue(all(".demo.example" in r["url"] for r in health))
            self.assertTrue(any(r["ok"] is True for r in health))
            self.assertTrue(any(r["ok"] is False for r in health))

            for pane in app.panes:
                if pane.manual_only:
                    continue
                for lang in demo.DEMO_LANGS:
                    text = pane.spoken_text(app.ctx, lang=lang)
                    self.assertTrue(text.strip())
        finally:
            app.close()

    def test_demo_screenshots_all_skins_langs_panes_and_deterministic(self):
        expected = {
            f"{skin}-{lang}-{pane}.png"
            for skin in theme.SKINS
            for lang in demo.DEMO_LANGS
            for pane in demo.DEMO_PANES
        }
        self.assertEqual(len(expected), 40)

        with (
            tempfile.TemporaryDirectory() as empty_root,
            tempfile.TemporaryDirectory() as dir1,
            tempfile.TemporaryDirectory() as dir2,
            patch("app.main.ROOT", empty_root),
            patch.object(threading, "Thread", side_effect=AssertionError("demo must not start threads")),
            patch.object(requests, "get", side_effect=AssertionError("demo must not access network")),
            patch.object(subprocess, "Popen", side_effect=AssertionError("demo must not run subprocesses")),
        ):
            out1 = io.StringIO()
            with contextlib.redirect_stdout(out1):
                main(["--demo", "--screenshot", dir1])
            with contextlib.redirect_stdout(io.StringIO()):
                main(["--demo", "--screenshot", dir2])

            files1 = {p.name for p in Path(dir1).iterdir()}
            files2 = {p.name for p in Path(dir2).iterdir()}
            self.assertEqual(files1, expected)
            self.assertEqual(files2, expected)
            self.assertIn("original-cs-weather.png", out1.getvalue())

            pygame.init()
            pixels = {}
            for name in sorted(expected):
                surf1 = pygame.image.load(os.path.join(dir1, name))
                surf2 = pygame.image.load(os.path.join(dir2, name))
                self.assertEqual(surf1.get_size(), (800, 480), name)
                self.assertEqual(surf2.get_size(), (800, 480), name)
                raw1 = _surface_rgb_bytes(surf1)
                raw2 = _surface_rgb_bytes(surf2)
                self.assertEqual(raw1, raw2, f"non-deterministic render: {name}")
                self.assertNotEqual(raw1, raw1[:3] * (800 * 480), f"blank render: {name}")
                pixels[name] = raw1

            skin_renders = {pixels[f"{skin}-cs-weather.png"] for skin in theme.SKINS}
            self.assertEqual(len(skin_renders), 4)
            self.assertNotEqual(pixels["original-cs-weather.png"], pixels["original-en-weather.png"])

    def test_normal_mode_and_mock_pid_preserved(self):
        cfg = json.loads((REPO_ROOT / "config.example.json").read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as root_dir, tempfile.TemporaryDirectory() as out_dir:
            (Path(root_dir) / "config.example.json").write_text(
                json.dumps(cfg), encoding="utf-8"
            )
            (Path(root_dir) / "state").mkdir()
            (Path(root_dir) / "state" / "settings.json").write_text(
                json.dumps({"lang": "cs", "sound": False, "skin": "original"}),
                encoding="utf-8",
            )
            with patch("app.main.ROOT", root_dir):
                app = App(cfg, mock_pid=True)
                try:
                    self.assertFalse(app.demo)
                    self.assertTrue(app.pid.mock)
                    self.assertIsInstance(app.weather, WeatherSource)
                    self.assertIsInstance(app.health, HealthSource)
                    self.assertIsInstance(app.pid, PidSource)
                    self.assertIsInstance(app.reader, Reader)
                finally:
                    app.reader.stop()

                with (
                    patch.object(App, "start_sources", return_value=None),
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    main(["--mock-pid", "--screenshot", out_dir])

            expected_normal = {
                "00_weather.png",
                "01_pid.png",
                "02_departures.png",
                "03_health.png",
                "04_settings.png",
                "90_pid_alert.png",
            }
            self.assertEqual({p.name for p in Path(out_dir).iterdir()}, expected_normal)


if __name__ == "__main__":
    unittest.main()
