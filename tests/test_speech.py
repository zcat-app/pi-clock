import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import requests

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ.setdefault("SDL_AUDIODRIVER", "dummy")
import pygame

from app import theme
from app.main import App
from tts import reader


class FakeClock:
    def __init__(self, now=100.0):
        self.now = float(now)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds
        return self.now


class FakeProc:
    """Deterministic fake subprocess supporting blocking gates, kills, timeouts, and late exits."""

    def __init__(self, args, factory, gate=None, returncode=0, raise_timeout=False, ignore_kill=False):
        self.args = list(args)
        self.factory = factory
        self.gate = gate
        self.target_rc = returncode
        self.raise_timeout = raise_timeout
        self.ignore_kill = ignore_kill
        self.returncode = None
        self.killed = False
        self.reaped = False
        self._exited = False
        self.stdin_text = None
        self.started = threading.Event()
        self.finished = threading.Event()
        self._kill_event = threading.Event()
        self.is_piper = "-f" in self.args
        self.tmp_path = self.args[-1] if self.is_piper else None
        self.wav_path = self.args[-1] if not self.is_piper else None

    def _mark_exit(self):
        if not self._exited:
            self._exited = True
            self.reaped = True
            self.finished.set()
            self.factory._on_exit(self)

    def poll(self):
        return self.returncode

    def kill(self):
        self.killed = True
        self._kill_event.set()

    def communicate(self, input_bytes=None, timeout=None):
        if input_bytes is not None:
            self.stdin_text = input_bytes.decode("utf-8")
        self.started.set()
        if self.raise_timeout:
            self.raise_timeout = False
            raise subprocess.TimeoutExpired(self.args, timeout or 120)
        if self.gate is not None:
            while not self.gate.is_set():
                if self._kill_event.is_set() and not self.ignore_kill:
                    break
                self.gate.wait(0.005)
        if self.returncode is None:
            if self.killed and not self.ignore_kill:
                self.returncode = -9
            else:
                self.returncode = self.target_rc
                if self.is_piper and self.returncode == 0 and self.tmp_path:
                    Path(self.tmp_path).write_bytes(b"RIFF" + (self.stdin_text or "").encode("utf-8"))
        self._mark_exit()
        return b"", b""

    def wait(self, timeout=None):
        self.started.set()
        if self.gate is not None:
            while not self.gate.is_set():
                if self._kill_event.is_set() and not self.ignore_kill:
                    break
                self.gate.wait(0.005)
        if self.returncode is None:
            self.returncode = -9 if (self.killed and not self.ignore_kill) else self.target_rc
        self._mark_exit()
        return self.returncode


class FakePopenFactory:
    """Tracks Piper and aplay invocations, concurrency, and per-call test behaviors."""

    def __init__(self):
        self.lock = threading.Lock()
        self.piper_procs = []
        self.aplay_procs = []
        self.piper_events = []
        self.aplay_events = []
        self.active_piper = 0
        self.max_concurrent_piper = 0
        self._piper_behaviors = []
        self._aplay_behaviors = []

    def queue_piper(self, **kwargs):
        with self.lock:
            self._piper_behaviors.append(kwargs)

    def queue_aplay(self, **kwargs):
        with self.lock:
            self._aplay_behaviors.append(kwargs)

    def _on_exit(self, proc):
        with self.lock:
            if proc.is_piper:
                self.active_piper -= 1

    def __call__(self, args, **kwargs):
        is_piper = "-f" in args
        with self.lock:
            if is_piper:
                cfg = self._piper_behaviors.pop(0) if self._piper_behaviors else {}
                if cfg.get("raise_oserror"):
                    raise OSError("piper spawn failed")
                self.active_piper += 1
                if self.active_piper > self.max_concurrent_piper:
                    self.max_concurrent_piper = self.active_piper
                proc = FakeProc(args, self, **cfg)
                self.piper_procs.append(proc)
                self.piper_events.append(proc.started)
                return proc
            cfg = self._aplay_behaviors.pop(0) if self._aplay_behaviors else {}
            if cfg.get("raise_oserror"):
                raise OSError("aplay spawn failed")
            proc = FakeProc(args, self, **cfg)
            self.aplay_procs.append(proc)
            self.aplay_events.append(proc.started)
            return proc


class SpeechLifecycleTests(unittest.TestCase):
    def setUp(self):
        from app import ui
        ui._FONT_CACHE.clear()
        self.cfg = json.loads(Path("config.example.json").read_text())
        self.cfg["pid"]["enabled"] = True
        self.cfg["pid"]["api_key"] = "test-key"
        self.cfg["pid"]["stops"] = [
            {"name": "Stop Zero", "default": True},
            {"name": "Stop One", "default": False},
        ]

    def tearDown(self):
        theme.apply("original")
        pygame.quit()

    def _setup_fake_voices(self, root):
        piper_bin = root / "piper"
        cs_voice = root / "kasandra.onnx"
        en_voice = root / "en_US-amy-medium.onnx"
        cache_dir = root / "tts_cache"
        piper_bin.touch()
        cs_voice.touch()
        en_voice.touch()
        cache_dir.mkdir()
        return piper_bin, cs_voice, en_voice, cache_dir

    def _patch_reader_env(self, root, factory, cache_cap=200 * 1024 * 1024):
        piper_bin, cs_voice, en_voice, cache_dir = self._setup_fake_voices(root)
        return (
            patch.object(reader, "CACHE", str(cache_dir)),
            patch.object(reader, "CACHE_CAP", cache_cap),
            patch.object(reader, "PIPER", str(piper_bin)),
            patch.dict(reader.VOICES, cs=str(cs_voice), en=str(en_voice)),
            patch.object(reader.subprocess, "Popen", side_effect=factory),
        )

    def _wait_for_len(self, seq, count, timeout=2.0):
        deadline = threading.Event()
        import time
        end = time.monotonic() + timeout
        while len(seq) < count and time.monotonic() < end:
            deadline.wait(0.005)
        self.assertGreaterEqual(len(seq), count, f"Timed out waiting for {count} entries, got {len(seq)}")

    def _set_weather(self, app, temp=5, feels=2, wind=10, code=0):
        app.weather._raw = {
            "current": {
                "temperature_2m": temp,
                "apparent_temperature": feels,
                "precipitation": 0.0,
                "weather_code": code,
                "wind_speed_10m": wind,
            },
            "hourly": {},
            "daily": {},
            "minutely_15": {},
        }
        app.weather._fetched_at = datetime(2026, 12, 16, 12, 0)
        app.weather._snapshot_key = None

    # -- V01: slow background synthesis across rotations & foreground hold ---
    def test_v01_slow_background_job_survives_multiple_automatic_rotations_and_reused_on_tap(self):
        pygame.init()
        screen = pygame.display.set_mode((800, 480))
        clock = FakeClock(0.0)
        factory = FakePopenFactory()
        slow_gate = threading.Event()
        factory.queue_piper(gate=slow_gate)

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            p1, p2, p3, p4, p5 = self._patch_reader_env(root, factory)
            with p1, p2, p3, p4, p5, patch("app.main.ROOT", folder):
                app = App(self.cfg, mock_pid=False)
                app.rot._clock = clock
                app.rot.last = clock()
                app.pid._feeds = {"mimoradnosti": [], "vyluky": []}
                self._set_weather(app, temp=5, feels=2, wind=10, code=0)
                app._last_wf = app.weather.fetched_at  # exercise WeatherPane._auto_pregen directly

                # Render Weather at t=0 -> starts slow background Piper #1.
                app.draw(screen, datetime(2026, 12, 16, 12, 0, tzinfo=app.tz))
                self._wait_for_len(factory.piper_procs, 1)
                proc0 = factory.piper_procs[0]
                self.assertTrue(proc0.started.wait(2.0))
                self.assertEqual(app.reader.status(), (None, None))
                weather_text = app.panes[0].spoken_text(app.ctx, lang="cs")
                self.assertEqual(proc0.stdin_text, weather_text)

                # Rotate automatically across multiple full dwell intervals while Piper #1 runs.
                visited = []
                for t in (25.0, 45.0, 60.0, 80.0, 105.0, 125.0):
                    clock.now = t
                    app.draw(screen, datetime(2026, 12, 16, 12, 0, int(t) % 60, tzinfo=app.tz))
                    visited.append(app._active_pane.id)
                    self.assertFalse(proc0.killed, f"Automatic rotation at t={t} killed background Piper")

                self.assertEqual(visited, ["pid", "departures", "health", "weather", "pid", "departures"])
                self.assertEqual(len(factory.piper_procs), 1)

                # Release Piper #1 -> finishes once, publishes WAV, no .tmp leftovers.
                slow_gate.set()
                self.assertTrue(app.reader.wait_idle(2.0))
                self.assertTrue(app.reader.has(weather_text, "cs"))
                self.assertEqual(list((root / "tts_cache").glob("*.tmp")), [])
                starts_before_tap = len(factory.piper_procs)

                # Return to Weather and tap clock -> instant whole-summary cache hit, 0 new Piper starts.
                app._pick_pane(0)
                app.draw(screen, datetime(2026, 12, 16, 12, 2, tzinfo=app.tz))
                app._hit(app.clock_rect.center)
                self.assertTrue(app.reader.wait_idle(2.0))
                self.assertEqual(len(factory.piper_procs), starts_before_tap)
                self.assertEqual(len(factory.aplay_procs), 1)
                self.assertEqual(factory.aplay_procs[0].wav_path, app.reader._wav(weather_text, "cs"))
                self.assertEqual(factory.max_concurrent_piper, 1)

    def test_v01_foreground_speech_holds_active_pane_across_dwell_boundary(self):
        pygame.init()
        screen = pygame.display.set_mode((800, 480))
        clock = FakeClock(0.0)
        factory = FakePopenFactory()
        play_gate = threading.Event()
        factory.queue_aplay(gate=play_gate)

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            p1, p2, p3, p4, p5 = self._patch_reader_env(root, factory)
            with p1, p2, p3, p4, p5, patch("app.main.ROOT", folder):
                app = App(self.cfg, mock_pid=False)
                app.rot._clock = clock
                app.rot.last = clock()
                app.pid._feeds = {"mimoradnosti": [], "vyluky": []}
                self._set_weather(app, temp=7, feels=5, wind=8, code=1)
                app._last_wf = app.weather.fetched_at

                # Pre-warm cache so tap goes straight to gated aplay.
                text = app.panes[0].spoken_text(app.ctx, lang="cs")
                Path(app.reader._wav(text, "cs")).write_bytes(b"RIFFwarm")

                app.draw(screen, datetime(2026, 12, 16, 12, 0, tzinfo=app.tz))
                app._hit(app.clock_rect.center)
                self._wait_for_len(factory.aplay_procs, 1)
                self.assertTrue(factory.aplay_procs[0].started.wait(2.0))
                self.assertEqual(app.reader.status()[0], "play")

                # Jump past manual 60s timeout + 25s dwell while foreground playback still runs.
                clock.now = 95.0
                app.draw(screen, datetime(2026, 12, 16, 12, 1, 35, tzinfo=app.tz))
                self.assertEqual(app._active_pane.id, "weather")

                # Finish playback -> after normal dwell, auto-rotation resumes cleanly.
                play_gate.set()
                self.assertTrue(app.reader.wait_idle(2.0))
                clock.now = 120.0
                app.draw(screen, datetime(2026, 12, 16, 12, 2, 0, tzinfo=app.tz))
                self.assertEqual(app._active_pane.id, "pid")
                app.reader.set_enabled(False)
                self.assertTrue(app.reader.wait_idle(2.0))

    def test_v01_promotion_of_inflight_background_job_without_restart(self):
        factory = FakePopenFactory()
        bg_gate = threading.Event()
        factory.queue_piper(gate=bg_gate)

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            p1, p2, p3, p4, p5 = self._patch_reader_env(root, factory)
            with p1, p2, p3, p4, p5:
                r = reader.Reader()
                text = "First sentence is long enough. Second sentence is also long enough."
                r.pregen(text, "cs", slot=("weather", None, "cs"))
                self._wait_for_len(factory.piper_procs, 1)
                proc = factory.piper_procs[0]
                self.assertTrue(proc.started.wait(2.0))
                self.assertEqual(r.status(), (None, None))

                # User taps clock for the exact same summary while Piper is still running.
                r.play(text, pane_id="weather")
                self.assertEqual(r.status(), ("gen", text))
                self.assertFalse(proc.killed)
                self.assertEqual(r.stats["promoted"], 1)

                # Release Piper -> finishes once, publishes whole-summary WAV, plays immediately.
                bg_gate.set()
                self.assertTrue(r.wait_idle(2.0))
                self.assertEqual(len(factory.piper_procs), 1)
                self.assertEqual(len(factory.aplay_procs), 1)
                self.assertEqual(factory.aplay_procs[0].wav_path, r._wav(text, "cs"))
                self.assertEqual(r.status(), (None, None))
                self.assertTrue(r.has(text, "cs"))
                self.assertEqual(factory.max_concurrent_piper, 1)

    def test_v01_promoted_job_cancelled_before_completion_never_plays(self):
        factory = FakePopenFactory()
        bg_gate = threading.Event()
        factory.queue_piper(gate=bg_gate)

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            p1, p2, p3, p4, p5 = self._patch_reader_env(root, factory)
            with p1, p2, p3, p4, p5:
                r = reader.Reader()
                text = "Promoted then cancelled summary."
                r.pregen(text, "cs", slot=("weather", None, "cs"))
                self._wait_for_len(factory.piper_procs, 1)
                proc = factory.piper_procs[0]
                self.assertTrue(proc.started.wait(2.0))

                r.play(text, pane_id="weather")
                self.assertEqual(r.status(), ("gen", text))
                r.stop_playback(reason="user_stop")
                self.assertEqual(r.status(), (None, None))
                self.assertTrue(proc.killed)

                bg_gate.set()
                self.assertTrue(r.wait_idle(2.0))
                self.assertEqual(len(factory.aplay_procs), 0)
                self.assertFalse(r.has(text, "cs"))
                self.assertEqual(list((root / "tts_cache").glob("*.tmp")), [])

    # -- F05: late completion, stop-change paths, sound off ------------------
    def test_f05_late_completion_never_plays_or_clears_newer_speech(self):
        factory = FakePopenFactory()
        old_gate = threading.Event()
        new_gate = threading.Event()
        # Old Piper ignores kill and exits late with returncode=0!
        factory.queue_piper(gate=old_gate, returncode=0, ignore_kill=True)
        factory.queue_piper(gate=new_gate, returncode=0)

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            p1, p2, p3, p4, p5 = self._patch_reader_env(root, factory)
            with p1, p2, p3, p4, p5:
                r = reader.Reader()
                r.play("Old stop zero summary.", pane_id="departures")
                self._wait_for_len(factory.piper_procs, 1)
                self.assertTrue(factory.piper_procs[0].started.wait(2.0))

                # Newer speech supersedes while old Piper is still blocked.
                r.play("New stop one summary.", pane_id="departures")
                self.assertEqual(r.status(), ("pending", "New stop one summary."))

                # Old Piper exits late with rc=0 -> must NOT play and must NOT clear newer speech!
                old_gate.set()
                self._wait_for_len(factory.piper_procs, 2)
                self.assertTrue(factory.piper_procs[1].started.wait(2.0))
                self.assertEqual(r.status(), ("gen", "New stop one summary."))
                self.assertEqual(len(factory.aplay_procs), 0)

                # Release newer Piper -> only newer stop audio plays.
                new_gate.set()
                self.assertTrue(r.wait_idle(2.0))
                self.assertEqual(len(factory.aplay_procs), 1)
                self.assertEqual(factory.aplay_procs[0].wav_path, r._wav("New stop one summary.", "cs"))
                self.assertEqual(r.status(), (None, None))
                self.assertEqual(factory.max_concurrent_piper, 1)

    def _run_stop_change_cancel_matrix(self):
        screen = pygame.display.set_mode((800, 480))
        factory = FakePopenFactory()

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            p1, p2, p3, p4, p5 = self._patch_reader_env(root, factory)
            with p1, p2, p3, p4, p5, patch("app.main.ROOT", folder):
                app = App(self.cfg, mock_pid=False)
                now = datetime(2026, 12, 16, 12, 0, tzinfo=app.tz)
                app.pid._feeds = {"mimoradnosti": [], "vyluky": []}
                app.pid._data[0] = {
                    "fetched_at": datetime.now(),
                    "departures": [{"type": 0, "line": "22", "headsign": "Stop Zero Dest",
                                    "minutes": 3, "time": "12:03", "delay_min": None,
                                    "night": False, "substitute": False, "canceled": False}],
                }
                app.pid._data[1] = {
                    "fetched_at": datetime.now(),
                    "departures": [{"type": 3, "line": "101", "headsign": "Stop One Dest",
                                    "minutes": 5, "time": "12:05", "delay_min": None,
                                    "night": False, "substitute": False, "canceled": False}],
                }
                dep_idx = next(i for i, p in enumerate(app.panes) if p.id == "departures")
                dep_pane = app.panes[dep_idx]

                def start_dep_speech():
                    # Drain any incidental background warming scheduled by draw() before clearing WAV (SP-05).
                    self.assertTrue(app.reader.wait_idle(2.0))
                    gate = threading.Event()
                    factory.queue_piper(gate=gate)
                    txt = dep_pane.spoken_text(app.ctx, lang=app.reader.lang)
                    wav = Path(app.reader._wav(txt, app.reader.lang))
                    if wav.exists():
                        wav.unlink()
                    before = len(factory.piper_procs)
                    app._hit(app.clock_rect.center)
                    self._wait_for_len(factory.piper_procs, before + 1)
                    proc = factory.piper_procs[-1]
                    self.assertTrue(proc.started.wait(2.0))
                    self.assertEqual(app.reader.status()[0], "gen")
                    return proc, gate

                # Open Departures stop 0.
                app._pick_pane(dep_idx)
                app.draw(screen, now)
                self.assertEqual(dep_pane.sub_idx, 0)

                # 1a. Tapping the SAME sub-tab (stop 0) must NOT cancel active speech.
                proc, gate = start_dep_speech()
                app._hit(dep_pane._sub_rects[0].center)
                self.assertFalse(proc.killed)
                self.assertEqual(app.reader.status()[0], "gen")

                # 1b. Tapping a DIFFERENT sub-tab (stop 0 -> stop 1) MUST cancel foreground speech.
                app._hit(dep_pane._sub_rects[1].center)
                self.assertEqual(dep_pane.sub_idx, 1)
                self.assertTrue(proc.killed)
                self.assertEqual(app.reader.status(), (None, None))
                gate.set()
                self.assertTrue(app.reader.wait_idle(2.0))

                # 2a. Ticker tap to SAME stop (stop 1) must NOT cancel active speech.
                app.draw(screen, now)
                proc, gate = start_dep_speech()
                app.ticker._rect = pygame.Rect(0, 446, 800, 34)
                app.ticker._current = dict(id="stop-1-0", pane="departures", stop=1, emergency=False)
                app._hit((40, 460))
                self.assertFalse(proc.killed)
                self.assertEqual(app.reader.status()[0], "gen")

                # 2b. Ticker tap to DIFFERENT stop (stop 1 -> stop 0) MUST cancel foreground speech.
                app.ticker._current = dict(id="stop-0-0", pane="departures", stop=0, emergency=False)
                app._hit((40, 460))
                self.assertEqual(dep_pane.sub_idx, 0)
                self.assertTrue(proc.killed)
                self.assertEqual(app.reader.status(), (None, None))
                gate.set()
                self.assertTrue(app.reader.wait_idle(2.0))

                # 3. Default-stop reset via Departures main tab (stop 1 -> default stop 0) MUST cancel!
                app.draw(screen, now)
                app._hit(dep_pane._sub_rects[1].center)
                app.draw(screen, now)
                self.assertEqual(dep_pane.sub_idx, 1)
                proc, gate = start_dep_speech()
                app._hit(app.tab_rects[dep_idx].center)
                self.assertEqual(dep_pane.sub_idx, 0)
                self.assertTrue(proc.killed)
                self.assertEqual(app.reader.status(), (None, None))
                gate.set()
                self.assertTrue(app.reader.wait_idle(2.0))

                # 4. Default-stop reset via keyboard '3' (stop 1 -> default stop 0) MUST cancel!
                app.draw(screen, now)
                app._hit(dep_pane._sub_rects[1].center)
                app.draw(screen, now)
                proc, gate = start_dep_speech()
                app.handle_event(pygame.event.Event(pygame.KEYDOWN, key=pygame.K_3))
                self.assertEqual(dep_pane.sub_idx, 0)
                self.assertTrue(proc.killed)
                self.assertEqual(app.reader.status(), (None, None))
                gate.set()
                self.assertTrue(app.reader.wait_idle(2.0))

                # 5. Default-stop reset via direct rot.pick(dep_idx) MUST cancel!
                app.draw(screen, now)
                app._hit(dep_pane._sub_rects[1].center)
                app.draw(screen, now)
                proc, gate = start_dep_speech()
                app.rot.pick(dep_idx)
                self.assertEqual(dep_pane.sub_idx, 0)
                self.assertTrue(proc.killed)
                self.assertEqual(app.reader.status(), (None, None))
                gate.set()
                self.assertTrue(app.reader.wait_idle(2.0))

                # 6. Manual pane change (tab click to Weather) MUST cancel foreground speech!
                app.draw(screen, now)
                proc, gate = start_dep_speech()
                app._hit(app.tab_rects[0].center)
                self.assertTrue(proc.killed)
                self.assertEqual(app.reader.status(), (None, None))
                gate.set()
                self.assertTrue(app.reader.wait_idle(2.0))

                # 7. Repeated clock tap MUST cancel foreground speech without draining background work!
                app._pick_pane(dep_idx)
                app.draw(screen, now)
                proc, gate = start_dep_speech()
                app.reader.pregen("Keep this background job.", "cs", slot=("health", None, "cs"))
                app._hit(app.clock_rect.center)
                self.assertTrue(proc.killed)
                self.assertEqual(app.reader.status(), (None, None))
                gate.set()
                self.assertTrue(app.reader.wait_idle(2.0))
                self.assertTrue(app.reader.has("Keep this background job.", "cs"))

                # 8. Language change MUST cancel foreground speech!
                proc, gate = start_dep_speech()
                app.reader.set_lang("en")
                self.assertTrue(proc.killed)
                self.assertEqual(app.reader.status(), (None, None))
                gate.set()
                self.assertTrue(app.reader.wait_idle(2.0))

                # No old cancelled speech ever played through aplay!
                self.assertEqual(len(factory.aplay_procs), 0)
                app.reader.set_enabled(False)
                self.assertTrue(app.reader.wait_idle(2.0))

    def test_f05_every_stop_change_and_manual_cancel_path(self):
        pygame.init()
        self._run_stop_change_cancel_matrix()

    def test_sp05_stop_change_cancel_matrix_deterministic_under_low_switchinterval(self):
        pygame.init()
        old_interval = sys.getswitchinterval()
        sys.setswitchinterval(0.00001)
        try:
            for _ in range(10):
                self._run_stop_change_cancel_matrix()
        finally:
            sys.setswitchinterval(old_interval)

    def test_f05_sound_off_stops_all_work_and_suppresses_new_work(self):
        factory = FakePopenFactory()
        bg_gate = threading.Event()
        # Even if Piper ignores kill and exits late with rc=0, sound off must suppress publishing.
        factory.queue_piper(gate=bg_gate, returncode=0, ignore_kill=True)

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            p1, p2, p3, p4, p5 = self._patch_reader_env(root, factory)
            with p1, p2, p3, p4, p5:
                r = reader.Reader()
                r.pregen("First background.", "cs", slot=("weather", None, "cs"))
                self._wait_for_len(factory.piper_procs, 1)
                self.assertTrue(factory.piper_procs[0].started.wait(2.0))
                r.pregen("Second queued.", "cs", slot=("health", None, "cs"))

                # Turn sound off -> kills active job, drains pending slots, suppresses new work.
                r.set_enabled(False)
                self.assertTrue(factory.piper_procs[0].killed)
                r.pregen("Should not run.", "cs", slot=("pid", None, "cs"))
                r.play("Should not play.", pane_id="weather")
                self.assertEqual(r.status(), (None, None))

                bg_gate.set()
                self.assertTrue(r.wait_idle(2.0))
                self.assertEqual(len(factory.piper_procs), 1)
                self.assertEqual(len(factory.aplay_procs), 0)
                self.assertFalse(r.has("First background.", "cs"))
                self.assertFalse(r.has("Second queued.", "cs"))
                self.assertEqual(list((root / "tts_cache").glob("*.tmp")), [])

                # Re-enabling sound allows fresh work to succeed cleanly.
                r.set_enabled(True)
                r.pregen("Recovered after sound on.", "cs", slot=("weather", None, "cs"))
                self.assertTrue(r.wait_idle(2.0))
                self.assertTrue(r.has("Recovered after sound on.", "cs"))

    # -- P01: coalescing, replacement, dedup, priority, pipelining, LRU ------
    def test_p01_pending_replacement_on_cold_warm_cache_and_empty_updates(self):
        factory = FakePopenFactory()
        blocker = threading.Event()
        factory.queue_piper(gate=blocker)

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            p1, p2, p3, p4, p5 = self._patch_reader_env(root, factory)
            with p1, p2, p3, p4, p5:
                r = reader.Reader()
                # Occupy worker with blocker job so pending slots can be coalesced/replaced.
                r.pregen("Blocker job.", "cs", slot=("weather", None, "cs"))
                self._wait_for_len(factory.piper_procs, 1)
                self.assertTrue(factory.piper_procs[0].started.wait(2.0))

                # 1. Cold replacement: v1 -> v2 on same slot -> only v2 runs.
                slot_cold = ("departures", 0, "cs")
                r.pregen("Dep zero v1.", "cs", slot=slot_cold)
                r.pregen("Dep zero v2.", "cs", slot=slot_cold)

                # 2. Warm-cache replacement: pending cold text replaced by already-cached text -> dropped!
                slot_warm = ("departures", 1, "cs")
                Path(r._wav("Already cached dep.", "cs")).write_bytes(b"RIFFcached")
                r.pregen("Obsolete dep one.", "cs", slot=slot_warm)
                r.pregen("Already cached dep.", "cs", slot=slot_warm)

                # 3. Empty-update replacement: pending cold text replaced by "" -> dropped!
                slot_empty = ("pid", None, "cs")
                r.pregen("Obsolete alert text.", "cs", slot=slot_empty)
                r.pregen("", "cs", slot=slot_empty)

                blocker.set()
                self.assertTrue(r.wait_idle(2.0))
                synthesized = [p.stdin_text for p in factory.piper_procs]
                self.assertEqual(synthesized, ["Blocker job.", "Dep zero v2."])
                self.assertFalse(r.has("Dep zero v1.", "cs"))
                self.assertFalse(r.has("Obsolete dep one.", "cs"))
                self.assertFalse(r.has("Obsolete alert text.", "cs"))

    def test_p01_deduplicates_identical_audio_across_slots_and_inflight(self):
        factory = FakePopenFactory()
        blocker = threading.Event()
        factory.queue_piper(gate=blocker)

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            p1, p2, p3, p4, p5 = self._patch_reader_env(root, factory)
            with p1, p2, p3, p4, p5:
                r = reader.Reader()
                r.pregen("In-flight same text.", "cs", slot=("weather", None, "cs"))
                self._wait_for_len(factory.piper_procs, 1)
                self.assertTrue(factory.piper_procs[0].started.wait(2.0))

                # Same text while in-flight -> deduplicated.
                r.pregen("In-flight same text.", "cs", slot=("health", None, "cs"))
                # Two different pending slots with identical audio -> synthesized once.
                r.pregen("Duplicate pending audio.", "cs", slot=("departures", 0, "cs"))
                r.pregen("Duplicate pending audio.", "cs", slot=("departures", 1, "cs"))

                blocker.set()
                self.assertTrue(r.wait_idle(2.0))
                synthesized = [p.stdin_text for p in factory.piper_procs]
                self.assertEqual(synthesized, ["In-flight same text.", "Duplicate pending audio."])

    def test_p01_priority_user_playback_preempts_then_primary_fifo_then_secondary_fifo(self):
        factory = FakePopenFactory()
        blocker = threading.Event()
        factory.queue_piper(gate=blocker)

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            p1, p2, p3, p4, p5 = self._patch_reader_env(root, factory)
            with p1, p2, p3, p4, p5:
                r = reader.Reader()
                r.pregen("BG zero primary.", "cs", slot=("weather", None, "cs"))
                self._wait_for_len(factory.piper_procs, 1)
                self.assertTrue(factory.piper_procs[0].started.wait(2.0))

                # Enqueue interleaved secondary (en) and primary (cs) jobs.
                r.pregen("SEC one.", "en", slot=("weather", None, "en"))
                r.pregen("PRI one.", "cs", slot=("pid", None, "cs"))
                r.pregen("SEC two.", "en", slot=("health", None, "en"))
                r.pregen("PRI two.", "cs", slot=("health", None, "cs"))

                # User playback preempts unrelated BG zero immediately and runs first!
                r.play("User playback urgent.", pane_id="departures")
                self.assertTrue(factory.piper_procs[0].killed)
                blocker.set()
                self.assertTrue(r.wait_idle(2.0))

                # Verify exact order: preempted BG zero (killed), then User playback,
                # then re-queued BG zero (earliest seq) + primary FIFO, then secondary FIFO!
                completed = [p.stdin_text for p in factory.piper_procs if not p.killed]
                self.assertEqual(
                    completed,
                    [
                        "User playback urgent.",
                        "BG zero primary.",
                        "PRI one.",
                        "PRI two.",
                        "SEC one.",
                        "SEC two.",
                    ],
                )
                self.assertEqual(len(factory.aplay_procs), 1)
                self.assertEqual(factory.max_concurrent_piper, 1)

    def test_p01_language_switch_reprioritizes_pending_secondary_ahead_of_old_primary(self):
        factory = FakePopenFactory()
        blocker = threading.Event()
        factory.queue_piper(gate=blocker)

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            p1, p2, p3, p4, p5 = self._patch_reader_env(root, factory)
            with p1, p2, p3, p4, p5:
                r = reader.Reader()
                r.pregen("Running cs job.", "cs", slot=("weather", None, "cs"))
                self._wait_for_len(factory.piper_procs, 1)
                self.assertTrue(factory.piper_procs[0].started.wait(2.0))

                r.pregen("Pending cs job.", "cs", slot=("health", None, "cs"))
                r.pregen("Pending en job.", "en", slot=("health", None, "en"))
                # Switch active language to English -> drops obsolete pending cs job and runs pending en job!
                r.set_lang("en")
                self.assertFalse(r.is_scheduled("Pending cs job.", "cs", slot=("health", None, "cs")))
                self.assertTrue(r.is_scheduled("Pending en job.", "en", slot=("health", None, "en")))
                blocker.set()
                self.assertTrue(r.wait_idle(2.0))

                synthesized = [p.stdin_text for p in factory.piper_procs]
                self.assertEqual(synthesized, ["Running cs job.", "Pending en job."])
                self.assertFalse(r.has("Pending cs job.", "cs"))
                self.assertTrue(r.has("Pending en job.", "en"))

    def test_p01_cold_play_preserves_sentence_pipelining_and_lru_cache_cap(self):
        factory = FakePopenFactory()
        aplay1_gate = threading.Event()
        factory.queue_aplay(gate=aplay1_gate)

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            p1, p2, p3, p4, p5 = self._patch_reader_env(root, factory, cache_cap=40)
            with p1, p2, p3, p4, p5:
                old = root / "tts_cache" / "oldest.wav"
                old.write_bytes(b"0" * 35)
                os.utime(old, (1, 1))

                r = reader.Reader()
                text = "First sentence is long enough. Second sentence is also long enough."
                r.play(text, pane_id="weather")

                # Clause 1 starts playing WHILE clause 2 generates (pipelining!).
                self._wait_for_len(factory.aplay_procs, 1)
                self.assertTrue(factory.aplay_procs[0].started.wait(2.0))
                self._wait_for_len(factory.piper_procs, 2)
                self.assertTrue(factory.piper_procs[1].finished.wait(2.0))
                self.assertIsNone(factory.aplay_procs[0].returncode)

                aplay1_gate.set()
                self.assertTrue(r.wait_idle(2.0))
                self.assertEqual(len(factory.aplay_procs), 2)
                self.assertFalse(old.exists())
                self.assertEqual(list((root / "tts_cache").glob("*.tmp")), [])

    # -- V01 / P01: timeout, synthesis failure, OSError recovery -------------
    def test_v01_timeout_failure_and_oserror_cleanup_and_recovery(self):
        factory = FakePopenFactory()
        factory.queue_piper(raise_timeout=True)
        factory.queue_piper(returncode=2)
        factory.queue_piper(raise_oserror=True)
        factory.queue_piper(returncode=0)

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            p1, p2, p3, p4, p5 = self._patch_reader_env(root, factory)
            with p1, p2, p3, p4, p5:
                r = reader.Reader()
                text = "Recoverable weather summary."

                # 1. Timeout -> killed, tmp cleaned, foreground state cleared, timeout counted.
                r.play(text, pane_id="weather")
                self.assertTrue(r.wait_idle(2.0))
                self.assertEqual(r.status(), (None, None))
                self.assertEqual(r.stats["timeouts"], 1)
                self.assertEqual(r.stats["cancelled"], 0)
                self.assertFalse(r.has(text, "cs"))
                self.assertEqual(list((root / "tts_cache").glob("*.tmp")), [])

                # 2. Non-zero exit -> counted as failed (distinct from cancelled), no WAV published.
                r.pregen(text, "cs", slot=("weather", None, "cs"))
                self.assertTrue(r.wait_idle(2.0))
                self.assertEqual(r.stats["failed"], 1)
                self.assertEqual(r.stats["cancelled"], 0)
                self.assertFalse(r.has(text, "cs"))
                self.assertEqual(list((root / "tts_cache").glob("*.tmp")), [])

                # 3. Spawn OSError -> counted as failed, foreground state cleared.
                r.play(text, pane_id="weather")
                self.assertTrue(r.wait_idle(2.0))
                self.assertEqual(r.status(), (None, None))
                self.assertEqual(r.stats["failed"], 2)

                # 4. Subsequent attempt for the same text recovers cleanly and plays!
                r.play(text, pane_id="weather")
                self.assertTrue(r.wait_idle(2.0))
                self.assertTrue(r.has(text, "cs"))
                self.assertEqual(len(factory.aplay_procs), 1)
                self.assertEqual(r.stats["published"], 1)
                self.assertEqual(r.status(), (None, None))

    def test_app_pregen_all_preserves_active_lang_and_warms_only_active_language(self):
        factory = FakePopenFactory()
        blocker = threading.Event()
        factory.queue_piper(gate=blocker)

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            p1, p2, p3, p4, p5 = self._patch_reader_env(root, factory)
            with p1, p2, p3, p4, p5, patch("app.main.ROOT", folder):
                app = App(self.cfg, mock_pid=False)
                self._set_weather(app, temp=10, feels=8, wind=5, code=0)
                app.pid._feeds = {"mimoradnosti": [], "vyluky": []}

                app.pregen_all()
                self.assertEqual(app.reader.lang, "cs")
                self.assertEqual(app.settings["lang"], "cs")
                self._wait_for_len(factory.piper_procs, 1)
                blocker.set()
                self.assertTrue(app.reader.wait_idle(2.0))

                # App.pregen_all() warms ONLY the selected active language (cs).
                voices = [os.path.basename(p.args[p.args.index("-m") + 1]) for p in factory.piper_procs]
                self.assertGreaterEqual(len(voices), 2)
                self.assertTrue(all(v == "kasandra.onnx" for v in voices))
                en_weather = app.panes[0].spoken_text(app.ctx, lang="en")
                self.assertFalse(app.reader.has(en_weather, "en"))

    def test_auto_pregen_drops_pending_slot_when_pane_becomes_empty_or_warm(self):
        pygame.init()
        screen = pygame.display.set_mode((800, 480))
        factory = FakePopenFactory()
        blocker = threading.Event()
        factory.queue_piper(gate=blocker)

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            p1, p2, p3, p4, p5 = self._patch_reader_env(root, factory)
            with p1, p2, p3, p4, p5, patch("app.main.ROOT", folder):
                app = App(self.cfg, mock_pid=False)
                now = datetime(2026, 12, 16, 12, 0, tzinfo=app.tz)
                app.pid._feeds = {"mimoradnosti": [], "vyluky": []}

                # Occupy worker with blocker background job.
                app.reader.pregen("Blocker.", "cs", slot=("weather", None, "cs"))
                self._wait_for_len(factory.piper_procs, 1)
                self.assertTrue(factory.piper_procs[0].started.wait(2.0))

                # Render Departures stop 0 with cold data -> queued on ("departures", 0, "cs").
                dep_idx = next(i for i, p in enumerate(app.panes) if p.id == "departures")
                dep_pane = app.panes[dep_idx]
                app._pick_pane(dep_idx)
                t1 = datetime.now()
                app.pid._data[0] = {
                    "fetched_at": t1,
                    "departures": [{"type": 0, "line": "22", "headsign": "Stale Trip",
                                    "minutes": 4, "time": "12:04", "delay_min": None,
                                    "night": False, "substitute": False, "canceled": False}],
                }
                app.draw(screen, now)
                stale_txt = dep_pane.spoken_text(app.ctx, lang="cs")
                self.assertTrue(app.reader.is_scheduled(stale_txt, "cs", slot=("departures", 0, "cs")))

                # Departures become empty on next refresh -> pending slot must be dropped!
                app.pid._data[0] = {"fetched_at": datetime.now(), "departures": []}
                app._pane_key = None
                app.draw(screen, now)
                self.assertFalse(app.reader.is_scheduled(stale_txt, "cs", slot=("departures", 0, "cs")))

                # Now queue another cold departure, then refresh to an already warm-cached departure -> dropped!
                app.pid._data[0] = {
                    "fetched_at": datetime.now(),
                    "departures": [{"type": 0, "line": "9", "headsign": "Stale Trip 2",
                                    "minutes": 5, "time": "12:05", "delay_min": None,
                                    "night": False, "substitute": False, "canceled": False}],
                }
                app._pane_key = None
                app.draw(screen, now)
                stale_txt2 = dep_pane.spoken_text(app.ctx, lang="cs")
                self.assertTrue(app.reader.is_scheduled(stale_txt2, "cs", slot=("departures", 0, "cs")))

                app.pid._data[0] = {
                    "fetched_at": datetime.now(),
                    "departures": [{"type": 0, "line": "5", "headsign": "Warm Trip",
                                    "minutes": 6, "time": "12:06", "delay_min": None,
                                    "night": False, "substitute": False, "canceled": False}],
                }
                warm_txt = dep_pane.spoken_text(app.ctx, lang="cs")
                Path(app.reader._wav(warm_txt, "cs")).write_bytes(b"RIFFwarm")
                app._pane_key = None
                app.draw(screen, now)
                self.assertFalse(app.reader.is_scheduled(stale_txt2, "cs", slot=("departures", 0, "cs")))

                blocker.set()
                self.assertTrue(app.reader.wait_idle(2.0))
                self.assertEqual([p.stdin_text for p in factory.piper_procs], ["Blocker."])
                self.assertFalse(app.reader.has(stale_txt, "cs"))
                self.assertFalse(app.reader.has(stale_txt2, "cs"))

    def test_settings_language_and_sound_controls_cancel_and_reprioritize(self):
        pygame.init()
        screen = pygame.display.set_mode((800, 480))
        factory = FakePopenFactory()

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            p1, p2, p3, p4, p5 = self._patch_reader_env(root, factory)
            with p1, p2, p3, p4, p5, patch("app.main.ROOT", folder):
                app = App(self.cfg, mock_pid=False)
                now = datetime(2026, 12, 16, 12, 0, tzinfo=app.tz)
                self._set_weather(app, temp=9, feels=7, wind=6, code=0)
                app.pid._feeds = {"mimoradnosti": [], "vyluky": []}
                settings_idx = next(i for i, p in enumerate(app.panes) if p.id == "settings")
                settings_pane = app.panes[settings_idx]

                # Open Settings, render controls, then turn sound OFF while a bg job is running.
                bg_gate = threading.Event()
                factory.queue_piper(gate=bg_gate)
                app._pick_pane(settings_idx)
                app.draw(screen, now)
                self._wait_for_len(factory.piper_procs, 1)
                self.assertTrue(factory.piper_procs[0].started.wait(2.0))

                # Toggle sound OFF via Settings UI -> cancels running bg job & suppresses work.
                app._hit(settings_pane._snd_rect.center)
                self.assertFalse(app.reader.enabled)
                self.assertTrue(factory.piper_procs[0].killed)
                bg_gate.set()
                self.assertTrue(app.reader.wait_idle(2.0))

                # Toggle sound ON and switch language cs -> en via Settings UI -> warms English first.
                en_gate = threading.Event()
                factory.queue_piper(gate=en_gate)
                app._hit(settings_pane._snd_rect.center)
                self.assertTrue(app.reader.enabled)
                app._hit(next(r.center for code, r in settings_pane._lang_rects if code == "en"))
                self.assertEqual(app.reader.lang, "en")
                en_gate.set()
                self.assertTrue(app.reader.wait_idle(2.0))
                en_weather = app.panes[0].spoken_text(app.ctx, lang="en")
                self.assertTrue(app.reader.has(en_weather, "en"))
                app.reader.set_enabled(False)
                self.assertTrue(app.reader.wait_idle(2.0))

    # -- SP-01..SP-04 regression tests ---------------------------------------
    def test_sp01_promotion_boundary_plays_exactly_once_before_and_after_close(self):
        # Side A: play() arrives after WAV publication but BEFORE _run_bg closes promotable.
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            factory = FakePopenFactory()
            p1, p2, p3, p4, p5 = self._patch_reader_env(root, factory)
            with p1, p2, p3, p4, p5:
                r = reader.Reader()
                in_prune = threading.Event()
                release_prune = threading.Event()
                orig_prune = r._prune_cache

                def gated_prune():
                    orig_prune()
                    in_prune.set()
                    release_prune.wait(2.0)

                r._prune_cache = gated_prune
                text = "Boundary before close."
                r.pregen(text, "cs", slot=("weather", None, "cs"))
                self.assertTrue(in_prune.wait(2.0))
                # WAV is already published, _run_bg has not yet closed promotion -> promotes!
                r.play(text, pane_id="weather")
                self.assertEqual(r.stats["promoted"], 1)
                release_prune.set()
                self.assertTrue(r.wait_idle(2.0))
                self.assertEqual(len(factory.piper_procs), 1)
                self.assertEqual(len(factory.aplay_procs), 1)
                self.assertEqual(factory.aplay_procs[0].wav_path, r._wav(text, "cs"))

        # Side B: play() arrives AFTER _run_bg closes promotable and BEFORE _worker clears _running_job.
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            factory = FakePopenFactory()
            p1, p2, p3, p4, p5 = self._patch_reader_env(root, factory)
            with p1, p2, p3, p4, p5:
                r = reader.Reader()
                after_run_bg = threading.Event()
                release_worker = threading.Event()
                orig_run_bg = r._run_bg

                def gated_run_bg(job):
                    orig_run_bg(job)
                    after_run_bg.set()
                    release_worker.wait(2.0)

                r._run_bg = gated_run_bg
                text = "Boundary after close."
                r.pregen(text, "cs", slot=("weather", None, "cs"))
                self.assertTrue(after_run_bg.wait(2.0))
                # _running_job is still set, promotable is False -> queued as ordinary foreground work!
                self.assertIsNotNone(r._running_job)
                self.assertFalse(r._running_job["promotable"])
                r.play(text, pane_id="weather")
                self.assertEqual(r.stats["promoted"], 0)
                self.assertEqual(r.status(), ("pending", text))
                release_worker.set()
                self.assertTrue(r.wait_idle(2.0))
                self.assertEqual(len(factory.piper_procs), 1)
                self.assertEqual(len(factory.aplay_procs), 1)
                self.assertEqual(factory.aplay_procs[0].wav_path, r._wav(text, "cs"))
                self.assertEqual(r.status(), (None, None))

    def test_sp02_preempted_obsolete_work_not_resurrected_and_shared_slot_preserved(self):
        cases = ("empty", "warm", "replaced", "unchanged", "shared_other_slot")
        for mode in cases:
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                factory = FakePopenFactory()
                gate_a = threading.Event()
                factory.queue_piper(gate=gate_a)
                p1, p2, p3, p4, p5 = self._patch_reader_env(root, factory)
                with p1, p2, p3, p4, p5:
                    r = reader.Reader()
                    slot1 = ("departures", 0, "cs")
                    slot2 = ("departures", 1, "cs")
                    Path(r._wav("Cached playback C.", "cs")).write_bytes(b"RIFFc")
                    Path(r._wav("Warm replacement W.", "cs")).write_bytes(b"RIFFw")

                    r.pregen("Running job A.", "cs", slot=slot1)
                    self._wait_for_len(factory.piper_procs, 1)
                    self.assertTrue(factory.piper_procs[0].started.wait(2.0))

                    if mode == "empty":
                        r.pregen("", "cs", slot=slot1)
                    elif mode == "warm":
                        r.pregen("Warm replacement W.", "cs", slot=slot1)
                    elif mode == "replaced":
                        r.pregen("Cold replacement B.", "cs", slot=slot1)
                    elif mode == "shared_other_slot":
                        r.pregen("Running job A.", "cs", slot=slot2)
                        r.pregen("", "cs", slot=slot1)
                    # mode == "unchanged": leave slot1 wanting A

                    # Preempt A with cached foreground playback C.
                    r.play("Cached playback C.", pane_id="weather")
                    gate_a.set()
                    self.assertTrue(r.wait_idle(2.0))

                    self.assertEqual(len(factory.aplay_procs), 1)
                    self.assertEqual(factory.aplay_procs[0].wav_path, r._wav("Cached playback C.", "cs"))
                    completed_bg = [p.stdin_text for p in factory.piper_procs if not p.killed]
                    if mode in ("empty", "warm"):
                        self.assertEqual(completed_bg, [])
                        self.assertEqual(len(factory.piper_procs), 1)
                    elif mode == "replaced":
                        self.assertEqual(completed_bg, ["Cold replacement B."])
                    else:
                        # unchanged and shared_other_slot both still want A -> A resumes once.
                        self.assertEqual(completed_bg, ["Running job A."])

    def test_sp03_auto_pregen_reconciles_minute_boundary_warm_cache_and_return_to_running_key(self):
        pygame.init()
        screen = pygame.display.set_mode((800, 480))
        factory = FakePopenFactory()
        blocker = threading.Event()
        factory.queue_piper(gate=blocker)

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            p1, p2, p3, p4, p5 = self._patch_reader_env(root, factory)
            with p1, p2, p3, p4, p5, patch("app.main.ROOT", folder):
                app = App(self.cfg, mock_pid=False)
                app.pid._feeds = {"mimoradnosti": [], "vyluky": []}
                fixed = datetime(2026, 12, 16, 12, 0, 0)
                dep_at = (fixed + timedelta(seconds=110)).timestamp()
                app.pid._data[0] = {
                    "fetched_at": fixed,
                    "departures": [{
                        "type": 0, "line": "22", "headsign": "Malostranská",
                        "minutes": 2, "departure_at": dep_at, "time": None,
                        "delay_min": None, "night": False, "substitute": False, "canceled": False,
                    }],
                }
                dep_idx = next(i for i, p in enumerate(app.panes) if p.id == "departures")
                dep_pane = app.panes[dep_idx]
                app._pick_pane(dep_idx)

                # Occupy worker with running WeatherPane temp=5 job (same fetched_at).
                weather_pane = app.panes[0]
                self._set_weather(app, temp=5, feels=2, wind=10, code=0)
                app._last_wf = app.weather.fetched_at
                running_txt = weather_pane.spoken_text(app.ctx, lang="cs")
                weather_pane._auto_pregen(app.ctx, ("w", app.weather.fetched_at, "cs"))
                self._wait_for_len(factory.piper_procs, 1)
                self.assertTrue(factory.piper_procs[0].started.wait(2.0))

                with patch("sources.pid.datetime") as pid_dt:
                    # At t=0: 2 minutes remaining (cold) -> queued on ("departures", 0, "cs").
                    pid_dt.now.return_value = fixed
                    app.draw(screen, datetime(2026, 12, 16, 12, 0, 0, tzinfo=app.tz))
                    txt_2min = dep_pane.spoken_text(app.ctx, lang="cs")
                    self.assertIn("za dvě minuty", txt_2min)
                    self.assertTrue(app.reader.is_scheduled(txt_2min, "cs", slot=("departures", 0, "cs")))

                    # At t=+60s (SAME fetched_at!): 1 minute remaining, pre-cached on disk!
                    pid_dt.now.return_value = fixed + timedelta(seconds=60)
                    txt_1min = dep_pane.spoken_text(app.ctx, lang="cs")
                    self.assertIn("za jednu minutu", txt_1min)
                    Path(app.reader._wav(txt_1min, "cs")).write_bytes(b"RIFF1min")
                    app._pane_key = None
                    app.draw(screen, datetime(2026, 12, 16, 12, 1, 0, tzinfo=app.tz))
                    # Stale 2-minute pending job MUST be removed despite unchanged fetched_at!
                    self.assertFalse(app.reader.is_scheduled(txt_2min, "cs", slot=("departures", 0, "cs")))

                # Update Weather to temp=6 (same fetched_at) -> queues cold B via _auto_pregen().
                self._set_weather(app, temp=6, feels=3, wind=10, code=0)
                temp_b_txt = weather_pane.spoken_text(app.ctx, lang="cs")
                weather_pane._auto_pregen(app.ctx, ("w", app.weather.fetched_at, "cs"))
                self.assertTrue(app.reader.is_scheduled(temp_b_txt, "cs", slot=("weather", None, "cs")))

                # Return Weather to temp=5 (same fetched_at!) -> _auto_pregen() reconciles and drops B!
                self._set_weather(app, temp=5, feels=2, wind=10, code=0)
                weather_pane._auto_pregen(app.ctx, ("w", app.weather.fetched_at, "cs"))
                self.assertFalse(app.reader.is_scheduled(temp_b_txt, "cs", slot=("weather", None, "cs")))

                blocker.set()
                self.assertTrue(app.reader.wait_idle(2.0))
                self.assertEqual([p.stdin_text for p in factory.piper_procs], [running_txt])
                self.assertFalse(app.reader.has(txt_2min, "cs"))
                self.assertFalse(app.reader.has(temp_b_txt, "cs"))
                app.reader.set_enabled(False)
                self.assertTrue(app.reader.wait_idle(2.0))

    def test_sp04_real_child_killed_and_reaped_on_communicate_oserror_and_timeout(self):
        real_popen = subprocess.Popen
        spawned_real = []
        max_live = [0]
        call_num = [0]

        def tracked_popen(args, **kwargs):
            call_num[0] += 1
            live_before = sum(1 for p in spawned_real if p.poll() is None)
            self.assertEqual(live_before, 0, "Previous child was still alive before next launch!")
            idx = call_num[0]
            if idx in (1, 2):
                # Spawn a real sleeping child process and inject communicate failure/timeout.
                proc = real_popen(
                    [sys.executable, "-c", "import time; time.sleep(60)"],
                    stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                spawned_real.append(proc)
                live_now = sum(1 for p in spawned_real if p.poll() is None)
                max_live[0] = max(max_live[0], live_now)
                if idx == 1:
                    def fail_io(*a, **kw):
                        raise OSError("injected broken pipe after spawn")
                    proc.communicate = fail_io
                else:
                    orig_comm = proc.communicate
                    raised = [False]
                    def fail_timeout(*a, **kw):
                        if not raised[0]:
                            raised[0] = True
                            raise subprocess.TimeoutExpired(args, 120)
                        return orig_comm(*a, **kw)
                    proc.communicate = fail_timeout
                return proc
            # Third launch: real quick success writing valid output to tmp path.
            tmp_out = args[-1]
            proc = real_popen(
                [sys.executable, "-c", "import sys; open(sys.argv[1], 'wb').write(b'RIFFok')", tmp_out],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            spawned_real.append(proc)
            live_now = sum(1 for p in spawned_real if p.poll() is None)
            max_live[0] = max(max_live[0], live_now)
            return proc

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            piper_bin, cs_voice, en_voice, cache_dir = self._setup_fake_voices(root)
            try:
                with patch.object(reader, "CACHE", str(cache_dir)), \
                     patch.object(reader, "PIPER", str(piper_bin)), \
                     patch.dict(reader.VOICES, cs=str(cs_voice), en=str(en_voice)), \
                     patch.object(reader.subprocess, "Popen", side_effect=tracked_popen):
                    r = reader.Reader()
                    # 1. Non-timeout OSError during communicate -> child must be killed & reaped.
                    r.pregen("Slot one fails io.", "cs", slot=("weather", None, "cs"))
                    self.assertTrue(r.wait_idle(5.0))
                    self.assertEqual(len(spawned_real), 1)
                    self.assertIsNotNone(spawned_real[0].poll())
                    self.assertEqual(list(cache_dir.glob("*.tmp")), [])

                    # 2. Timeout during communicate -> child must be killed & reaped.
                    r.pregen("Slot two times out.", "cs", slot=("health", None, "cs"))
                    self.assertTrue(r.wait_idle(5.0))
                    self.assertEqual(len(spawned_real), 2)
                    self.assertIsNotNone(spawned_real[1].poll())
                    self.assertEqual(list(cache_dir.glob("*.tmp")), [])

                    # 3. Recovery on third slot succeeds cleanly with max 1 live child throughout.
                    r.pregen("Slot three recovers.", "cs", slot=("pid", None, "cs"))
                    self.assertTrue(r.wait_idle(5.0))
                    self.assertEqual(len(spawned_real), 3)
                    self.assertEqual(spawned_real[2].poll(), 0)
                    self.assertTrue(r.has("Slot three recovers.", "cs"))
                    self.assertEqual(max_live[0], 1)
                    self.assertEqual(list(cache_dir.glob("*.tmp")), [])
                    r.set_enabled(False)
                    self.assertTrue(r.wait_idle(2.0))
            finally:
                for p in spawned_real:
                    if p.poll() is None:
                        p.kill()
                        p.wait(timeout=5)

    # -- S10 speech efficiency regression tests ------------------------------
    def test_s10_startup_pid_and_health_readiness_suppresses_pregen_but_preserves_playback_and_fakes(self):
        pygame.init()
        screen = pygame.display.set_mode((800, 480))
        factory = FakePopenFactory()
        cfg = json.loads(json.dumps(self.cfg))
        cfg["health"]["services"] = [
            {"name": "Svc A", "url": "http://127.0.0.1:1", "local": True},
            {"name": "Svc B", "url": "http://127.0.0.1:2", "local": False},
        ]

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            p1, p2, p3, p4, p5 = self._patch_reader_env(root, factory)
            with p1, p2, p3, p4, p5, patch("app.main.ROOT", folder):
                app = App(cfg, mock_pid=False)
                now = datetime(2026, 12, 16, 12, 0, tzinfo=app.tz)
                pid_idx = next(i for i, p in enumerate(app.panes) if p.id == "pid")
                health_idx = next(i for i, p in enumerate(app.panes) if p.id == "health")
                pid_pane = app.panes[pid_idx]
                health_pane = app.panes[health_idx]

                # Before first PID poll and while health ok is None: pregen_all suppresses both.
                self.assertFalse(app.pid.alerts_ready)
                app.pregen_all()
                self.assertTrue(app.reader.wait_idle(2.0))
                self.assertEqual(len(factory.piper_procs), 0)

                # Active draws and 1s ticks on PID and Health also suppress pregen while unready.
                wall = [1700000000.0]
                with patch("time.time", side_effect=lambda: wall[0]):
                    app._pick_pane(pid_idx)
                    app.draw(screen, now)
                    wall[0] += 1.0
                    app.draw(screen, now)
                    pid_pane._auto_pregen(app.ctx, None)
                    self.assertTrue(app.reader.wait_idle(2.0))
                    self.assertEqual(len(factory.piper_procs), 0)

                    # Foreground playback is NOT gated by readiness.
                    unavail_txt = pid_pane.spoken_text(app.ctx, lang="cs")
                    app._hit(app.clock_rect.center)
                    self.assertTrue(app.reader.wait_idle(2.0))
                    self.assertEqual([p.stdin_text for p in factory.piper_procs], [unavail_txt])
                    self.assertEqual(len(factory.aplay_procs), 1)
                    Path(app.reader._wav(unavail_txt, "cs")).unlink()

                    # Actual failed poll marks alerts_ready=True and warms alerts_unavailable.
                    with patch("sources.pid.requests.get", side_effect=requests.ConnectionError("offline")):
                        app.pid._poll_alerts_once()
                    self.assertTrue(app.pid.alerts_ready)
                    self.assertEqual(app.pid.alerts_snapshot(), ([], False))
                    app.pregen_all()
                    self.assertTrue(app.reader.wait_idle(2.0))
                    self.assertTrue(app.reader.has(unavail_txt, "cs"))
                    starts_after_pid = len(factory.piper_procs)

                    # Health stays suppressed while all or any service has ok=None across render + ticks.
                    app._pick_pane(health_idx)
                    app.draw(screen, now)
                    wall[0] += 1.0
                    app.draw(screen, now)
                    app.health._statuses["Svc A"] = {
                        "ok": True, "status": 200, "local": True,
                        "url": "http://127.0.0.1:1", "checked_at": datetime.now(),
                    }
                    app.draw(screen, now)
                    wall[0] += 1.0
                    app.draw(screen, now)
                    app.pregen_all()
                    self.assertTrue(app.reader.wait_idle(2.0))
                    self.assertEqual(len(factory.piper_procs), starts_after_pid)

                    # Foreground playback on Health still works while one service is ok=None.
                    partial_health_txt = health_pane.spoken_text(app.ctx, lang="cs")
                    app._hit(app.clock_rect.center)
                    self.assertTrue(app.reader.wait_idle(2.0))
                    self.assertEqual(factory.piper_procs[-1].stdin_text, partial_health_txt)
                    self.assertEqual(len(factory.aplay_procs), 2)

                    # Once all services have non-None ok (True/False), background warming runs.
                    app.health._statuses["Svc B"] = {
                        "ok": False, "status": None, "local": False,
                        "url": "http://127.0.0.1:2", "checked_at": datetime.now(),
                    }
                    full_health_txt = health_pane.spoken_text(app.ctx, lang="cs")
                    wall[0] += 1.0
                    app.draw(screen, now)
                    self.assertTrue(app.reader.wait_idle(2.0))
                    self.assertTrue(app.reader.has(full_health_txt, "cs"))

                # Demo mode and simple fakes without alerts_ready remain ready.
                app.pid.set_mock(True)
                self.assertTrue(app.pid.alerts_ready)
                self.assertTrue(pid_pane.pregen_ready({"pid": object()}))
                class FakeHealth:
                    def snapshot(self):
                        return [{"name": "Fake", "ok": True}]
                self.assertTrue(health_pane.pregen_ready({"health": FakeHealth()}))
                app.reader.set_enabled(False)
                self.assertTrue(app.reader.wait_idle(2.0))

    def test_s10_bg_retry_cooldown_exponential_bounded_cancellation_fg_bypass_and_reset(self):
        factory = FakePopenFactory()
        clock = FakeClock(100.0)
        cancel_gate = threading.Event()
        # Fail #1 (rc=2), success on unrelated key, fail #2 (timeout), fail #3 (OSError),
        # then cancel_gate bg job + fg play + re-queued cancelled job, then fg bypass success,
        # then fail after reset.
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            p1, p2, p3, p4, p5 = self._patch_reader_env(root, factory)
            with p1, p2, p3, p4, p5:
                r = reader.Reader()
                r._clock = clock
                text_a = "Failing summary alpha."
                text_b = "Healthy summary beta."
                text_c = "Cancelled summary gamma."
                key_a = r._audio_key(text_a, "cs")

                # 1. Background non-zero exit triggers base cooldown.
                factory.queue_piper(returncode=2)
                r.pregen(text_a, "cs", slot=("weather", None, "cs"))
                self.assertTrue(r.wait_idle(2.0))
                self.assertEqual(r.stats["failed"], 1)
                self.assertEqual(len(factory.piper_procs), 1)

                # Retry before base cooldown expires is suppressed; unrelated key still runs.
                clock.advance(reader.BG_RETRY_BASE - 1.0)
                r.pregen(text_a, "cs", slot=("weather", None, "cs"))
                r.pregen(text_b, "cs", slot=("health", None, "cs"))
                self.assertTrue(r.wait_idle(2.0))
                self.assertEqual(len(factory.piper_procs), 2)
                self.assertEqual(factory.piper_procs[1].stdin_text, text_b)
                self.assertGreaterEqual(r.stats["cooldown_skips"], 1)

                # 2. Once base cooldown expires, retry runs; timeout doubles cooldown (2x base).
                clock.advance(1.0)
                factory.queue_piper(raise_timeout=True)
                r.pregen(text_a, "cs", slot=("weather", None, "cs"))
                self.assertTrue(r.wait_idle(2.0))
                self.assertEqual(r.stats["timeouts"], 1)
                self.assertEqual(len(factory.piper_procs), 3)

                clock.advance(reader.BG_RETRY_BASE)
                r.pregen(text_a, "cs", slot=("weather", None, "cs"))
                self.assertTrue(r.wait_idle(2.0))
                self.assertEqual(len(factory.piper_procs), 3)

                # 3. After 2x base, retry runs; OSError doubles again, and delay is bounded by BG_RETRY_MAX.
                clock.advance(reader.BG_RETRY_BASE)
                factory.queue_piper(raise_oserror=True)
                r.pregen(text_a, "cs", slot=("weather", None, "cs"))
                self.assertTrue(r.wait_idle(2.0))
                self.assertEqual(r.stats["failed"], 2)
                self.assertEqual(r._bg_cooldowns[key_a]["failures"], 3)
                with r._cond:
                    r._bg_cooldowns[key_a]["failures"] = 12
                    r._record_cooldown_locked(key_a)
                    bounded_delay = r._bg_cooldowns[key_a]["until"] - clock()
                self.assertLessEqual(bounded_delay, reader.BG_RETRY_MAX)
                self.assertEqual(bounded_delay, reader.BG_RETRY_MAX)

                # 4. Cancellation (preemption) does NOT trigger cooldown.
                factory.queue_piper(gate=cancel_gate)
                r.pregen(text_c, "cs", slot=("pid", None, "cs"))
                self._wait_for_len(factory.piper_procs, 4)
                self.assertTrue(factory.piper_procs[3].started.wait(2.0))
                r.play("Urgent interrupt.", pane_id="departures")
                cancel_gate.set()
                self.assertTrue(r.wait_idle(2.0))
                self.assertNotIn(r._audio_key(text_c, "cs"), r._bg_cooldowns)
                self.assertTrue(r.has(text_c, "cs"))

                # 5. Foreground play bypasses active cooldown and success resets backoff to base.
                starts_before_fg = len(factory.piper_procs)
                r.play(text_a, pane_id="weather")
                self.assertTrue(r.wait_idle(2.0))
                self.assertEqual(len(factory.piper_procs), starts_before_fg + 1)
                self.assertTrue(r.has(text_a, "cs"))
                self.assertNotIn(key_a, r._bg_cooldowns)

                # Removing WAV and failing once restarts at base cooldown, not max.
                Path(r._wav(text_a, "cs")).unlink()
                factory.queue_piper(returncode=1)
                r.pregen(text_a, "cs", slot=("weather", None, "cs"))
                self.assertTrue(r.wait_idle(2.0))
                self.assertEqual(r._bg_cooldowns[key_a]["failures"], 1)
                self.assertEqual(r._bg_cooldowns[key_a]["until"] - clock(), reader.BG_RETRY_BASE)

    def test_s10_bg_cooldown_covers_makedirs_and_replace_cleanup_and_excludes_cancel_and_playback(self):
        factory = FakePopenFactory()
        clock = FakeClock(100.0)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            p1, p2, p3, p4, p5 = self._patch_reader_env(root, factory)
            with p1, p2, p3, p4, p5:
                r = reader.Reader()
                r._clock = clock
                cache_dir = root / "tts_cache"

                # 1. os.makedirs OSError records cooldown once and suppresses retries across 5 ticks.
                text_mkdir = "Mkdir failing summary."
                key_mkdir = r._audio_key(text_mkdir, "cs")
                mkdir_calls = [0]

                def fail_makedirs(*a, **kw):
                    mkdir_calls[0] += 1
                    raise OSError("cache dir unavailable")

                with patch.object(reader.os, "makedirs", side_effect=fail_makedirs):
                    for _ in range(5):
                        r.pregen(text_mkdir, "cs", slot=("weather", None, "cs"))
                        self.assertTrue(r.wait_idle(2.0))
                        clock.advance(1.0)
                self.assertEqual(mkdir_calls[0], 1)
                self.assertEqual(r.stats["failed"], 1)
                self.assertEqual(r._bg_cooldowns[key_mkdir]["failures"], 1)
                self.assertEqual(r._bg_cooldowns[key_mkdir]["until"], 100.0 + reader.BG_RETRY_BASE)
                self.assertNotIn(("weather", None, "cs"), r._slot_pins)
                self.assertEqual(len(factory.piper_procs), 0)
                self.assertEqual(list(cache_dir.glob("*.tmp")), [])

                # 2. os.replace OSError records cooldown once, cleans up .tmp, suppresses retries, then recovers.
                text_replace = "Replace failing summary."
                key_replace = r._audio_key(text_replace, "cs")
                replace_calls = [0]
                t_replace = clock()

                def fail_replace(*a, **kw):
                    replace_calls[0] += 1
                    raise OSError("replace failed")

                with patch.object(reader.os, "replace", side_effect=fail_replace):
                    for _ in range(5):
                        r.pregen(text_replace, "cs", slot=("health", None, "cs"))
                        self.assertTrue(r.wait_idle(2.0))
                        clock.advance(1.0)
                self.assertEqual(replace_calls[0], 1)
                self.assertEqual(len(factory.piper_procs), 1)
                self.assertEqual(r.stats["published"], 0)
                self.assertEqual(r.stats["failed"], 2)
                self.assertEqual(r._bg_cooldowns[key_replace]["failures"], 1)
                self.assertEqual(r._bg_cooldowns[key_replace]["until"], t_replace + reader.BG_RETRY_BASE)
                self.assertFalse(r.has(text_replace, "cs"))
                self.assertNotIn(("health", None, "cs"), r._slot_pins)
                self.assertEqual(list(cache_dir.glob("*.tmp")), [])

                # Once cooldown expires and os.replace works again, retry succeeds cleanly.
                clock.now = t_replace + reader.BG_RETRY_BASE
                r.pregen(text_replace, "cs", slot=("health", None, "cs"))
                self.assertTrue(r.wait_idle(2.0))
                self.assertTrue(r.has(text_replace, "cs"))
                self.assertNotIn(key_replace, r._bg_cooldowns)
                self.assertEqual(r.stats["published"], 1)
                self.assertEqual(list(cache_dir.glob("*.tmp")), [])

                # 3. Cancelled bg communicate OSError does NOT record cooldown or increment failed.
                text_cancel = "Cancelled broken pipe summary."
                key_cancel = r._audio_key(text_cancel, "cs")
                cancel_gate = threading.Event()
                factory.queue_piper(gate=cancel_gate)

                def broken_pipe_on_kill_popen(args, **kw):
                    proc = factory(args, **kw)
                    if "-f" in args:
                        orig_comm = proc.communicate

                        def comm_raise_on_kill(input_bytes=None, timeout=None):
                            orig_comm(input_bytes, timeout=timeout)
                            if proc.killed:
                                raise OSError("broken pipe after kill")
                            return b"", b""

                        proc.communicate = comm_raise_on_kill
                    return proc

                failed_before_cancel = r.stats["failed"]
                with patch.object(reader.subprocess, "Popen", side_effect=broken_pipe_on_kill_popen):
                    r.pregen(text_cancel, "cs", slot=("pid", None, "cs"))
                    self._wait_for_len(factory.piper_procs, 3)
                    self.assertTrue(factory.piper_procs[2].started.wait(2.0))
                    r.stop(reason="test_cancel")
                    cancel_gate.set()
                    self.assertTrue(r.wait_idle(2.0))
                self.assertEqual(r.stats["failed"], failed_before_cancel)
                self.assertGreaterEqual(r.stats["cancelled"], 1)
                self.assertNotIn(key_cancel, r._bg_cooldowns)
                self.assertEqual(list(cache_dir.glob("*.tmp")), [])

                # 4. Playback (aplay) OSError on promoted bg job does NOT record synthesis cooldown.
                text_play_err = "Promoted playback error summary."
                key_play_err = r._audio_key(text_play_err, "cs")
                play_gate = threading.Event()
                factory.queue_piper(gate=play_gate)
                factory.queue_aplay(raise_oserror=True)
                r.pregen(text_play_err, "cs", slot=("departures", 0, "cs"))
                self._wait_for_len(factory.piper_procs, 4)
                self.assertTrue(factory.piper_procs[3].started.wait(2.0))
                r.play(text_play_err, pane_id="departures")
                play_gate.set()
                self.assertTrue(r.wait_idle(2.0))
                self.assertTrue(r.has(text_play_err, "cs"))
                self.assertNotIn(key_play_err, r._bg_cooldowns)
                self.assertEqual(r.status(), (None, None))
                self.assertEqual(r.stats["failed"], failed_before_cancel + 1)

    def test_s10_app_language_switch_drops_obsolete_pending_language(self):
        pygame.init()
        screen = pygame.display.set_mode((800, 480))
        factory = FakePopenFactory()
        blocker = threading.Event()
        factory.queue_piper(gate=blocker)

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            p1, p2, p3, p4, p5 = self._patch_reader_env(root, factory)
            with p1, p2, p3, p4, p5, patch("app.main.ROOT", folder):
                app = App(self.cfg, mock_pid=False)
                now = datetime(2026, 12, 16, 12, 0, tzinfo=app.tz)
                self._set_weather(app, temp=11, feels=9, wind=4, code=0)
                app.pid._feeds = {"mimoradnosti": [], "vyluky": []}
                settings_idx = next(i for i, p in enumerate(app.panes) if p.id == "settings")
                settings_pane = app.panes[settings_idx]

                # Render Settings -> weather refresh triggers pregen_all() in Czech.
                app._pick_pane(settings_idx)
                app.draw(screen, now)
                self._wait_for_len(factory.piper_procs, 1)
                self.assertTrue(factory.piper_procs[0].started.wait(2.0))
                pid_cs_txt = app.panes[1].spoken_text(app.ctx, lang="cs")
                self.assertTrue(app.reader.is_scheduled(pid_cs_txt, "cs", slot=("pid", None, "cs")))

                # Switch language cs -> en while Czech Weather is running: pending Czech PID is dropped!
                app._hit(next(r.center for code, r in settings_pane._lang_rects if code == "en"))
                self.assertEqual(app.reader.lang, "en")
                self.assertFalse(app.reader.is_scheduled(pid_cs_txt, "cs", slot=("pid", None, "cs")))

                blocker.set()
                self.assertTrue(app.reader.wait_idle(2.0))
                # Only the already-running Czech job + English summaries ran; pending Czech PID never ran.
                self.assertFalse(app.reader.has(pid_cs_txt, "cs"))
                self.assertTrue(app.reader.has(app.panes[0].spoken_text(app.ctx, lang="en"), "en"))
                self.assertTrue(app.reader.has(app.panes[1].spoken_text(app.ctx, lang="en"), "en"))
                app.reader.set_enabled(False)
                self.assertTrue(app.reader.wait_idle(2.0))

    def test_s10_prune_pins_active_summaries_on_cache_hit_releases_obsolete_and_enforces_hard_cap(self):
        factory = FakePopenFactory()
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            # Cap fits 2 files of ~30 bytes each, not 3.
            p1, p2, p3, p4, p5 = self._patch_reader_env(root, factory, cache_cap=65)
            with p1, p2, p3, p4, p5:
                r = reader.Reader()
                active_txt = "Active weather summary ok."   # RIFF + 26 = 30 bytes
                stale_txt = "Stale unpinned summary ok."    # RIFF + 26 = 30 bytes
                new_txt = "Brand new departure ready."      # RIFF + 26 = 30 bytes
                newest_txt = "Newest summary beats cap!!"   # RIFF + 26 = 30 bytes

                active_wav = Path(r._wav(active_txt, "cs"))
                stale_wav = Path(r._wav(stale_txt, "cs"))
                active_wav.write_bytes(b"RIFF" + active_txt.encode("utf-8"))
                stale_wav.write_bytes(b"RIFF" + stale_txt.encode("utf-8"))
                os.utime(active_wav, (1, 1))
                os.utime(stale_wav, (500, 500))

                # Cache hits pin active summary in memory without extra os.utime disk writes.
                with patch.object(reader.os, "utime") as mock_utime:
                    r.pregen(active_txt, "cs", slot=("weather", None, "cs"))
                    r.play(active_txt, pane_id="weather")
                    self.assertTrue(r.wait_idle(2.0))
                    self.assertEqual(mock_utime.call_count, 0)

                # Publishing new_txt triggers prune: unpinned newer stale_wav evicted before pinned older active_wav.
                r.pregen(new_txt, "cs", slot=("departures", 0, "cs"))
                self.assertTrue(r.wait_idle(2.0))
                self.assertTrue(active_wav.exists())
                self.assertTrue(Path(r._wav(new_txt, "cs")).exists())
                self.assertFalse(stale_wav.exists())

                # Releasing weather pin allows active_wav to be evicted on next publish.
                r.pregen("", "cs", slot=("weather", None, "cs"))
                r.pregen(newest_txt, "cs", slot=("pid", None, "cs"))
                self.assertTrue(r.wait_idle(2.0))
                self.assertFalse(active_wav.exists())
                self.assertTrue(Path(r._wav(new_txt, "cs")).exists())
                self.assertTrue(Path(r._wav(newest_txt, "cs")).exists())

                # Hard cap enforced even when all files are pinned, protecting newest last.
                with patch.object(reader, "CACHE_CAP", 35):
                    overflow_txt = "Final newest summary cap!!"  # 30 bytes
                    r.pregen(overflow_txt, "cs", slot=("health", None, "cs"))
                    self.assertTrue(r.wait_idle(2.0))
                    wav_files = list((root / "tts_cache").glob("*.wav"))
                    total_bytes = sum(f.stat().st_size for f in wav_files)
                    self.assertLessEqual(total_bytes, 35)
                    self.assertEqual(wav_files, [Path(r._wav(overflow_txt, "cs"))])

    def test_s10_cold_multi_sentence_reuses_cached_parts_in_fg_and_bg_preserving_whole_and_promotion(self):
        factory = FakePopenFactory()
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            p1, p2, p3, p4, p5 = self._patch_reader_env(root, factory)
            with p1, p2, p3, p4, p5:
                r = reader.Reader()
                text = "First sentence is long enough. Second sentence is also long enough."
                parts = reader._split_sentences(text)
                self.assertEqual(len(parts), 2)

                # 1. Cold foreground play synthesizes and caches sentence parts.
                r.play(text, pane_id="weather")
                self.assertTrue(r.wait_idle(2.0))
                self.assertEqual(len(factory.piper_procs), 2)
                self.assertEqual(len(factory.aplay_procs), 2)
                self.assertFalse(Path(r._wav(text, "cs")).exists())
                self.assertTrue(all(Path(r._wav(p, "cs")).exists() for p in parts))
                self.assertTrue(r.has(text, "cs"))

                # 2. Background pregen sees cached parts -> 0 duplicate Piper synthesis.
                r.pregen(text, "cs", slot=("weather", None, "cs"))
                self.assertTrue(r.wait_idle(2.0))
                self.assertEqual(len(factory.piper_procs), 2)

                # 3. Subsequent foreground play reuses both cached parts -> 0 new Piper starts.
                r.play(text, pane_id="weather")
                self.assertTrue(r.wait_idle(2.0))
                self.assertEqual(len(factory.piper_procs), 2)
                self.assertEqual(len(factory.aplay_procs), 4)

                # 4. Shared first sentence + new second sentence reuses cached part 1 -> only 1 Piper start.
                text2 = "First sentence is long enough. Brand new second sentence arrives."
                r.play(text2, pane_id="weather")
                self.assertTrue(r.wait_idle(2.0))
                self.assertEqual(len(factory.piper_procs), 3)
                self.assertEqual(factory.piper_procs[2].stdin_text, "Brand new second sentence arrives.")
                self.assertEqual(len(factory.aplay_procs), 6)

                # 5. Pending bg job dropped by worker when parts become cached via foreground play.
                blocker = threading.Event()
                factory.queue_piper(gate=blocker)
                text3 = "Third summary opening clause. Third summary closing clause."
                r.pregen("Worker blocker text.", "cs", slot=("health", None, "cs"))
                self._wait_for_len(factory.piper_procs, 4)
                self.assertTrue(factory.piper_procs[3].started.wait(2.0))
                r.pregen(text3, "cs", slot=("pid", None, "cs"))
                self.assertTrue(r.is_scheduled(text3, "cs", slot=("pid", None, "cs")))
                r.play(text3, pane_id="pid")
                blocker.set()
                self.assertTrue(r.wait_idle(2.0))
                # Worker synthesized blocker (killed), text3's 2 parts, and re-queued blocker — never whole text3!
                synth_texts = [p.stdin_text for p in factory.piper_procs[4:]]
                self.assertNotIn(text3, synth_texts)
                self.assertEqual(synth_texts[:2], reader._split_sentences(text3))

                # 6. Whole-file hit still plays as a single file with 0 Piper starts.
                whole_txt = "Whole file cached first clause. Whole file cached second clause."
                Path(r._wav(whole_txt, "cs")).write_bytes(b"RIFFwhole")
                starts_before = len(factory.piper_procs)
                aplays_before = len(factory.aplay_procs)
                r.play(whole_txt, pane_id="weather")
                self.assertTrue(r.wait_idle(2.0))
                self.assertEqual(len(factory.piper_procs), starts_before)
                self.assertEqual(len(factory.aplay_procs), aplays_before + 1)
                self.assertEqual(factory.aplay_procs[-1].wav_path, r._wav(whole_txt, "cs"))


if __name__ == "__main__":
    unittest.main()
