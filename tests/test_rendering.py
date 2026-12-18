import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ.setdefault("SDL_AUDIODRIVER", "dummy")
import pygame

from app import panes as panes_mod, theme, ui
from app.main import App
from app.screens import common
from app.ticker import Ticker
from sources.pid import PidSource
from tts import reader as reader_mod

PRAGUE = ZoneInfo("Europe/Prague")


def _weather_snap(temp=18.0, stale=False):
    now = datetime(2026, 7, 15, 14, 0, tzinfo=PRAGUE)
    return {
        "status": "ok",
        "place": "Praha",
        "fail": 0,
        "stale": stale,
        "fetched_at": now - timedelta(hours=2) if stale else now,
        "current": {"temp": temp, "feels": temp - 1, "precip": 0.0, "code": 2, "wind": 12.0},
        "forecast": [
            {"label": f"+{h} h", "dt": now + timedelta(hours=h), "temp": temp + i, "rain": 20, "code": 2, "wind": 10.0}
            for i, h in enumerate((3, 6, 12, 24))
        ],
        "today": {"tmin": 12.0, "tmax": 24.0, "precip": 0.0,
                  "sunrise": now.replace(hour=5, minute=10), "sunset": now.replace(hour=21, minute=4)},
        "nowcast": [],
    }


def _health_rows(count, ok_override=None):
    checked = datetime(2026, 7, 15, 14, 32, 5)
    rows = []
    for i in range(count):
        ok = ok_override if ok_override is not None else (i % 2 == 0)
        rows.append({
            "name": f"Service {i + 1:02d} — Very Long Self-Hosted Infrastructure Controller Name",
            "url": f"https://very-long-service-{i + 1:02d}.internal.example.org:8443/healthz",
            "local": (i % 2 == 0),
            "ok": ok,
            "checked_at": checked if ok else None,
        })
    return rows


def _touch_drag(app, start_pos, end_pos, steps=4, finger_id=1):
    w, h = 800.0, 480.0
    sx, sy = start_pos
    ex, ey = end_pos
    app.handle_event(pygame.event.Event(
        pygame.FINGERDOWN, finger_id=finger_id, touch_id=1, x=sx / w, y=sy / h, dx=0.0, dy=0.0
    ))
    px, py = sx, sy
    for step in range(1, steps + 1):
        nx = sx + (ex - sx) * step / steps
        ny = sy + (ey - sy) * step / steps
        app.handle_event(pygame.event.Event(
            pygame.FINGERMOTION, finger_id=finger_id, touch_id=1,
            x=nx / w, y=ny / h, dx=(nx - px) / w, dy=(ny - py) / h,
        ))
        px, py = nx, ny
    app.handle_event(pygame.event.Event(
        pygame.FINGERUP, finger_id=finger_id, touch_id=1, x=ex / w, y=ey / h, dx=0.0, dy=0.0
    ))


class _StubReader:
    def __init__(self):
        self.enabled = True
        self.lang = "cs"
        self.pane_id = None

    def set_lang(self, lang):
        self.lang = lang

    def set_enabled(self, enabled):
        self.enabled = bool(enabled)

    def pregen(self, *a, **kw):
        pass

    def available(self):
        return True

    def status(self):
        return (None, None)

    def elapsed(self):
        return 0.0

    def stop_playback(self, *a, **kw):
        pass

    def stop(self, *a, **kw):
        pass


class RenderingOptimizationTests(unittest.TestCase):
    def setUp(self):
        ui.clear_caches()
        common._ICON_SURF_CACHE.clear()
        self.cfg = json.loads(Path("config.example.json").read_text())

    def tearDown(self):
        theme.apply("original")
        ui.clear_caches()
        common._ICON_SURF_CACHE.clear()
        pygame.quit()

    def _make_configured_app(self, folder, weather_snap=None, health_rows=None, alerts=None):
        with patch("app.main.Reader", _StubReader):
            app = App(self.cfg, mock_pid=False)
        app.pid._feeds = dict(alerts or {"mimoradnosti": [], "vyluky": []})
        snap = weather_snap or _weather_snap()
        app.weather.snapshot = lambda: snap
        rows = health_rows if health_rows is not None else _health_rows(5)
        app.health.snapshot = lambda: rows
        return app

    # -- P03: exact byte-for-byte pixel identity across skins, langs & transitions --
    def test_p03_pixel_identical_across_all_skins_languages_and_state_transitions(self):
        pygame.init()
        pygame.display.set_mode((800, 480))
        t_mono = 100.0

        with tempfile.TemporaryDirectory() as folder, \
             patch("app.main.ROOT", folder), \
             patch("app.ticker.time.monotonic", side_effect=lambda: t_mono), \
             patch("app.main.time.time", return_value=1_780_000_000.0):
            wsnap = _weather_snap()
            hrows = _health_rows(5)
            warm = self._make_configured_app(folder, weather_snap=wsnap, health_rows=hrows)
            warm_screen = pygame.Surface((800, 480))

            def assert_matches_cold(skin, lang, pane_idx, now_dt, speech_state, elapsed, enabled, alerts):
                cold = self._make_configured_app(folder, weather_snap=wsnap, health_rows=hrows, alerts=alerts)
                cold.settings["skin"] = skin
                cold.settings["lang"] = lang
                cold.reader.enabled = enabled
                cold.reader.status = lambda: speech_state
                cold.reader.elapsed = lambda: elapsed
                cold.rot.pick(pane_idx)
                cold_screen = pygame.Surface((800, 480))
                cold.draw(cold_screen, now_dt)
                self.assertEqual(
                    pygame.image.tobytes(warm_screen, "RGB"),
                    pygame.image.tobytes(cold_screen, "RGB"),
                    f"pixel mismatch skin={skin} lang={lang} pane={pane_idx} speech={speech_state} enabled={enabled}",
                )

            now0 = datetime(2026, 7, 15, 14, 0, 0, tzinfo=PRAGUE)
            alert_item = {"id": "mimoradnosti/a1", "kind": "mimoradnosti", "text": "Nehoda", "lines": "22"}

            for skin in theme.SKINS:
                for lang in ("cs", "en"):
                    warm.settings["skin"] = skin
                    warm.settings["lang"] = lang
                    warm.pid._feeds = {"mimoradnosti": [], "vyluky": []}
                    warm.reader.enabled = True
                    warm.reader.status = lambda: (None, None)
                    warm.reader.elapsed = lambda: 0.0
                    warm.rot.pick(0)

                    # 1. Initial + stationary repeat frames.
                    warm.draw(warm_screen, now0)
                    self.assertFalse(warm.draw(warm_screen, now0))
                    assert_matches_cold(skin, lang, 0, now0, (None, None), 0.0, True,
                                        {"mimoradnosti": [], "vyluky": []})

                    # 2. Speech state transitions: idle -> gen 0s -> gen 1s -> play -> idle -> disabled.
                    for st, el, en in (
                        (("gen", "txt"), 0.2, True),
                        (("gen", "txt"), 1.4, True),
                        (("play", "txt"), 2.0, True),
                        ((None, None), 0.0, True),
                        ((None, None), 0.0, False),
                        ((None, None), 0.0, True),
                    ):
                        warm.reader.enabled = en
                        warm.reader.status = lambda s=st: s
                        warm.reader.elapsed = lambda e=el: e
                        warm.draw(warm_screen, now0)
                        assert_matches_cold(skin, lang, 0, now0, st, el, en,
                                            {"mimoradnosti": [], "vyluky": []})

                    # 3. Alert arrival and clear.
                    for feeds in ({"mimoradnosti": [alert_item], "vyluky": []},
                                  {"mimoradnosti": [], "vyluky": []}):
                        warm.pid._feeds = feeds
                        warm.draw(warm_screen, now0)
                        assert_matches_cold(skin, lang, 0, now0, (None, None), 0.0, True, feeds)

                    # 4. Clock rollovers: +1s, +1m, next day.
                    for dt_next in (
                        datetime(2026, 7, 15, 14, 0, 1, tzinfo=PRAGUE),
                        datetime(2026, 7, 15, 14, 1, 0, tzinfo=PRAGUE),
                        datetime(2026, 7, 16, 0, 0, 0, tzinfo=PRAGUE),
                    ):
                        warm.draw(warm_screen, dt_next)
                        assert_matches_cold(skin, lang, 0, dt_next, (None, None), 0.0, True,
                                            {"mimoradnosti": [], "vyluky": []})

                    # 5. Pane switch to Health & back to Weather.
                    warm.rot.pick(3)
                    warm.draw(warm_screen, now0)
                    assert_matches_cold(skin, lang, 3, now0, (None, None), 0.0, True,
                                        {"mimoradnosti": [], "vyluky": []})

    # -- P03: explicit new surfaces always paint complete frame using cached surfaces --
    def test_p03_explicit_new_surface_always_draws_complete_frame(self):
        pygame.init()
        pygame.display.set_mode((800, 480))
        now = datetime(2026, 7, 15, 14, 0, 0, tzinfo=PRAGUE)
        t_mono = 50.0

        with tempfile.TemporaryDirectory() as folder, \
             patch("app.main.ROOT", folder), \
             patch("app.ticker.time.monotonic", side_effect=lambda: t_mono):
            app = self._make_configured_app(folder)
            app.settings["skin"] = "daylight"
            app.rot.pick(0)

            s1 = pygame.Surface((800, 480))
            self.assertTrue(app.draw(s1, now))

            # Second explicit surface at identical state must be fully painted (not blank),
            # while doing ZERO font renders because shell/pane/ticker/icon are cached.
            renders = 0
            orig_get_font = ui.get_font
            orig_render = pygame.font.Font.render

            class CountFont:
                def __init__(self, f):
                    self._f = f

                def render(self, *a, **kw):
                    nonlocal renders
                    renders += 1
                    return orig_render(self._f, *a, **kw)

                def __getattr__(self, name):
                    return getattr(self._f, name)

            s2 = pygame.Surface((800, 480))
            # Prime once with wrapped get_font then draw onto s3 to prove zero renders across explicit surfaces.
            with patch.object(ui, "get_font", side_effect=lambda *a, **kw: CountFont(orig_get_font(*a, **kw))):
                app.draw(s2, now)
                renders = 0
                s3 = pygame.Surface((800, 480))
                self.assertTrue(app.draw(s3, now))
                self.assertEqual(renders, 0)
            self.assertEqual(pygame.image.tobytes(s1, "RGB"), pygame.image.tobytes(s3, "RGB"))

    # -- P03: font render reduction across static, moving ticker, speech & 14-row Health scroll --
    def test_p03_stationary_moving_ticker_speech_and_health_scroll_font_render_reduction(self):
        pygame.init()
        pygame.display.set_mode((800, 480))
        orig_get_font = ui.get_font
        orig_get_icon = ui.get_icon_font
        orig_render = pygame.font.Font.render

        def run_workload(mode):
            total_renders = 0
            stationary_false = 0
            t_mono = 100.0
            base_dt = datetime(2026, 7, 15, 14, 0, 0, tzinfo=PRAGUE)

            class CountFont:
                def __init__(self, f):
                    self._f = f

                def render(self, *a, **kw):
                    nonlocal total_renders
                    total_renders += 1
                    return orig_render(self._f, *a, **kw)

                def __getattr__(self, name):
                    return getattr(self._f, name)

            # Single stable wrapper function across the whole run (matching a real profiler).
            font_cache = {}
            icon_cache = {}

            def wrapped_font(*a, **kw):
                f = orig_get_font(*a, **kw)
                if f not in font_cache:
                    font_cache[f] = CountFont(f)
                return font_cache[f]

            def wrapped_icon(*a, **kw):
                f = orig_get_icon(*a, **kw)
                if f is None:
                    return None
                if f not in icon_cache:
                    icon_cache[f] = CountFont(f)
                return icon_cache[f]

            with tempfile.TemporaryDirectory() as folder, \
                 patch("app.main.ROOT", folder), \
                 patch.object(ui, "get_font", wrapped_font), \
                 patch.object(ui, "get_icon_font", wrapped_icon), \
                 patch("app.ticker.time.monotonic", side_effect=lambda: t_mono), \
                 patch("app.main.time.monotonic", side_effect=lambda: t_mono):
                long_alert = {
                    "id": "mimoradnosti/long", "kind": "mimoradnosti",
                    "text": "Dlouhé mimořádné oznámení pro testování plynulého posunu spodního informačního pruhu na displeji " * 2,
                    "lines": "22",
                }
                alerts = {"mimoradnosti": [long_alert], "vyluky": []} if mode == "ticker" else {"mimoradnosti": [], "vyluky": []}
                app = self._make_configured_app(folder, health_rows=_health_rows(14), alerts=alerts)
                screen = pygame.display.set_mode((800, 480))

                ticker_pixel_moves = 0
                for skin in theme.SKINS:
                    app.settings["skin"] = skin
                    app.settings["lang"] = "cs"
                    app.rot.pick(3 if mode == "health_scroll" else 0)
                    if mode == "ticker":
                        # Force long incident onto ticker and run past the 2s hold so pixels scroll.
                        app.ticker._current = None
                        app.ticker._incident_turn = True
                        t_mono += 1.0
                    n_frames = 120 if mode == "ticker" else 60
                    prev_ticker_bytes = None
                    for frame in range(n_frames):
                        t_mono += 1.0 / 30.0
                        now_dt = base_dt + timedelta(seconds=frame / 30.0)
                        if mode == "speech":
                            st = ("gen", "txt") if frame < 40 else ("play", "txt")
                            app.reader.status = lambda s=st: s
                            app.reader.elapsed = lambda f=frame: f / 30.0
                        elif mode == "health_scroll" and frame > 0 and frame % 4 == 0:
                            cx = app.content_rect.centerx
                            _touch_drag(app, (cx, app.content_rect.bottom - 50),
                                        (cx, app.content_rect.bottom - 100), steps=2)
                        changed = app.draw(screen, now_dt)
                        if not changed:
                            stationary_false += 1
                        if mode == "ticker" and app.ticker._rect.w > 0:
                            cur_bytes = pygame.image.tobytes(screen.subsurface(app.ticker._rect), "RGB")
                            if prev_ticker_bytes is not None and cur_bytes != prev_ticker_bytes:
                                ticker_pixel_moves += 1
                            prev_ticker_bytes = cur_bytes
                        # Hit rects remain valid even on cached stationary frames.
                        self.assertGreater(app.clock_rect.w, 0)
                        self.assertEqual(len(app.tab_rects), 5)
                        self.assertGreater(app.ticker._rect.w, 0)
                        if app.ticker._current is not None:
                            self.assertIsNotNone(app.ticker.hit(app.ticker._rect.center))
                if mode == "ticker":
                    self.assertGreater(ticker_pixel_moves, 80, "moving ticker workload must genuinely scroll pixels")
            return total_renders, stationary_false

        static_renders, static_skips = run_workload("static")
        ticker_renders, _ = run_workload("ticker")
        speech_renders, _ = run_workload("speech")
        health_renders, _ = run_workload("health_scroll")

        # Across 240 frames (60 per skin × 4 skins):
        # Static frames skip redundant full redraws on Clear/Daylight/Large and keep renders tiny.
        self.assertGreater(static_skips, 150)
        self.assertLess(static_renders, 220, f"too many static renders: {static_renders}")
        self.assertLess(ticker_renders, 240, f"too many moving-ticker renders: {ticker_renders}")
        self.assertLess(speech_renders, 240, f"too many speech renders: {speech_renders}")
        # 14 long Health rows scrolled repeatedly: per-row text cache avoids re-rendering every drag!
        self.assertLess(health_renders, 360, f"too many Health scroll renders: {health_renders}")

    # -- P03: invalidation matrix (freshness, health, stop, countdown, resize, clock) --
    def test_p03_invalidation_matrix_data_freshness_stop_settings_size_and_clock(self):
        pygame.init()
        screen = pygame.display.set_mode((800, 480))
        now = datetime(2026, 7, 15, 14, 0, 0, tzinfo=PRAGUE)
        t_mono = 10.0

        with tempfile.TemporaryDirectory() as folder, \
             patch("app.main.ROOT", folder), \
             patch("app.ticker.time.monotonic", side_effect=lambda: t_mono):
            wsnap = _weather_snap(temp=20.0, stale=False)
            hrows = _health_rows(3, ok_override=True)
            app = self._make_configured_app(folder, weather_snap=wsnap, health_rows=hrows)
            app.settings["skin"] = "clear"
            app.rot.pick(0)
            self.assertTrue(app.draw(screen, now))
            # Clear Dark ignores second-only ticks when stationary.
            self.assertFalse(app.draw(screen, now + timedelta(seconds=1)))
            # Clear Dark invalidates immediately on minute rollover.
            self.assertTrue(app.draw(screen, now + timedelta(minutes=1)))
            self.assertFalse(app.draw(screen, now + timedelta(minutes=1, seconds=5)))

            # Original updates every second for its seconds display.
            app.settings["skin"] = "original"
            self.assertTrue(app.draw(screen, now))
            self.assertFalse(app.draw(screen, now))
            self.assertTrue(app.draw(screen, now + timedelta(seconds=1)))

            # Weather freshness & temperature flip invalidates immediately.
            app.settings["skin"] = "clear"
            app.draw(screen, now)
            self.assertFalse(app.draw(screen, now))
            wsnap["stale"] = True
            self.assertTrue(app.draw(screen, now))
            wsnap["current"]["temp"] = 21.0
            self.assertTrue(app.draw(screen, now))

            # Health status flip invalidates immediately.
            app.rot.pick(3)
            self.assertTrue(app.draw(screen, now))
            self.assertFalse(app.draw(screen, now))
            hrows[0]["ok"] = False
            self.assertTrue(app.draw(screen, now))

            # Departures stop change & countdown decrement invalidate immediately.
            app.pid.enabled = True
            app.pid.stops = [{"name": "Stop A", "types": None, "default": True, "label": None},
                             {"name": "Stop B", "types": None, "default": False, "label": None}]
            dep_a = {"type": 3, "line": "101", "headsign": "Skalka", "minutes": 4, "time": "14:04",
                     "delay_min": None, "night": False, "substitute": False, "platform": "A", "canceled": False}
            dep_b = dict(dep_a, line="22", headsign="Bílá Hora", minutes=6)
            app.pid._data = {
                0: {"fetched_at": datetime.now(), "departures": [dep_a]},
                1: {"fetched_at": datetime.now(), "departures": [dep_b]},
            }
            app.rot.pick(2)
            self.assertTrue(app.draw(screen, now))
            self.assertFalse(app.draw(screen, now))
            dep_a["minutes"] = 3
            self.assertTrue(app.draw(screen, now))
            app.panes[2].sub_idx = 1
            self.assertTrue(app.draw(screen, now))

            # Settings changes invalidate immediately.
            app.rot.pick(4)
            self.assertTrue(app.draw(screen, now))
            self.assertFalse(app.draw(screen, now))
            app.settings["sound"] = False
            app.reader.set_enabled(False)
            self.assertTrue(app.draw(screen, now))
            app.settings["lang"] = "en"
            self.assertTrue(app.draw(screen, now))

            # Surface resize invalidates cleanly.
            small = pygame.Surface((640, 400))
            self.assertTrue(app.draw(small, now))
            self.assertEqual(app._shell_surface.get_size(), (640, 400))
            self.assertEqual(app._pane_surface.get_size(), (640, 400))

    # -- P03: bounded caches never grow unbounded --
    def test_p03_bounded_caches_never_grow_unbounded(self):
        pygame.init()
        surf = pygame.Surface((800, 480))
        rect = pygame.Rect(0, 0, 30, 30)
        for i in range(100):
            common.icon(surf, "volume_up", 20, rect, (i % 255, (i * 3) % 255, 100))
        self.assertLessEqual(len(common._ICON_SURF_CACHE), common._ICON_SURF_CAP)

        with tempfile.TemporaryDirectory() as folder, patch("app.main.ROOT", folder):
            app = self._make_configured_app(folder)
            health_pane = app.panes[3]
            for batch in range(6):
                rows = [
                    {"name": f"Batch {batch} Svc {i}", "url": f"https://b{batch}-{i}.example.org",
                     "local": False, "ok": True, "checked_at": datetime(2026, 7, 15, 14, 0, batch)}
                    for i in range(10)
                ]
                app.health.snapshot = lambda r=rows: r
                health_pane.render(surf, pygame.Rect(0, 80, 800, 360), app.ctx)
            self.assertLessEqual(len(health_pane._row_cache), 32)

            pid_pane = app.panes[1]
            for batch in range(10):
                alerts = [
                    {"id": f"vyluky/b{batch}-{i}", "kind": "vyluky", "text": f"Alert {batch}-{i}", "lines": "22"}
                    for i in range(6)
                ]
                app.pid._feeds = {"mimoradnosti": [], "vyluky": alerts}
                pid_pane.render(surf, pygame.Rect(0, 80, 800, 360), app.ctx)
            self.assertLessEqual(len(ui._TEXT_SURF_CACHE), ui._TEXT_SURF_MAX_ENTRIES)
            self.assertLessEqual(ui._TEXT_SURF_BYTES, ui._TEXT_SURF_MAX_BYTES)
            self.assertLessEqual(health_pane._row_cache_bytes, panes_mod._ROW_CACHE_MAX_BYTES)

    # -- P03: run() loop skips stationary flips and wakes promptly on events --
    def test_p03_run_loop_skips_stationary_flips_and_wakes_on_events(self):
        with tempfile.TemporaryDirectory() as folder, patch("app.main.ROOT", folder):
            app = self._make_configured_app(folder)
            app.settings["skin"] = "clear"
            app.rot.pick(0)

            now = datetime(2026, 7, 15, 14, 0, 0, tzinfo=PRAGUE)
            t_mono = 200.0
            flips = 0
            wait_calls = []

            def fake_wait(timeout):
                wait_calls.append(timeout)
                if len(wait_calls) >= 3:
                    return pygame.event.Event(pygame.QUIT)
                return pygame.event.Event(pygame.NOEVENT)

            with patch("app.main.datetime") as dt_mock, \
                 patch("app.ticker.time.monotonic", side_effect=lambda: t_mono), \
                 patch("app.main.pygame.display.flip", side_effect=lambda: None) as flip_mock, \
                 patch("app.main.pygame.event.get", return_value=[]), \
                 patch("app.main.pygame.event.wait", side_effect=fake_wait):
                dt_mock.now.return_value = now
                app.run(fullscreen=False, size=(800, 480))
                flips = flip_mock.call_count

            # Frame 1 flips once; subsequent stationary frames skip flip and enter bounded wait(50) until QUIT wakes.
            self.assertEqual(flips, 1)
            self.assertEqual(wait_calls, [50, 50, 50])

    # -- REN-01: Health status vertical position matches S05 for both even/odd parities --
    def test_ren01_health_status_vertical_alignment_matches_s05_for_both_parities(self):
        pygame.init()
        pygame.display.set_mode((800, 480))
        rows = _health_rows(2, ok_override=True)
        seen_parities = set()

        with tempfile.TemporaryDirectory() as folder, patch("app.main.ROOT", folder):
            app = self._make_configured_app(folder, health_rows=rows)
            health_pane = app.panes[3]

            # Check actual rendered pixels across skins/heights covering both even & odd (rh, fh) parities.
            for skin, rect in (
                ("clear", pygame.Rect(0, 90, 800, 354)),
                ("daylight", pygame.Rect(104, 94, 696, 350)),
                ("large", pygame.Rect(194, 8, 598, 356)),
                ("original", pygame.Rect(0, 81, 800, 365)),
                ("clear", pygame.Rect(0, 90, 800, 215)),
            ):
                theme.apply(skin)
                surf = pygame.Surface((800, 480))
                surf.fill(theme.BG)
                health_pane._scroll = 0.0
                health_pane.render(surf, rect, app.ctx)

                # Compute exact S05 row rect and status blit coordinates.
                f_hdr = ui.get_font(max(16, int(rect.h * 0.055)) + 4, bold=True)
                top = rect.y + 10 + f_hdr.get_height() + 10
                summary_h = ui.get_font(13).get_height() + 12
                viewport_h = max(0, (rect.bottom - summary_h - 8 - 10) - top)
                fit_rh = (viewport_h - health_pane.ROW_GAP * (len(rows) - 1)) / len(rows)
                rh = max(health_pane.MIN_ROW_H, min(health_pane.MAX_ROW_H, int(fit_rh)))
                stat_f = ui.get_font(int(rh * 0.32), bold=True)
                fh = stat_f.get_height()
                seen_parities.add((rh % 2, fh % 2))

                checked_str = rows[0]["checked_at"].strftime("%H:%M:%S")
                stat_img = stat_f.render(checked_str, True, theme.DIM)
                card_w = rect.w - 24
                rr = pygame.Rect(rect.x + 12, top, card_w, rh)
                stat_x = rr.right - 16 - stat_f.size(checked_str)[0]
                s05_stat_y = rr.centery - fh // 2

                ref = pygame.Surface((stat_img.get_width(), rh))
                ref.fill(theme.PANEL)
                ref.blit(stat_img, (0, s05_stat_y - rr.y))
                actual = surf.subsurface(pygame.Rect(stat_x, rr.y, stat_img.get_width(), rh))
                self.assertEqual(
                    pygame.image.tobytes(actual, "RGB"),
                    pygame.image.tobytes(ref, "RGB"),
                    f"Health status vertical offset mismatch for skin={skin} rh={rh} fh={fh}",
                )
        # Ensure our test exercised at least even rh with odd fh (the exact REN-01 failure case) and another parity.
        self.assertIn((0, 1), seen_parities)
        self.assertGreaterEqual(len(seen_parities), 2)

    # -- REN-02: Ticker fractional motion matches S05 on both sides of zero, pauses & advances --
    def test_ren02_ticker_fractional_motion_matches_s05_both_sides_of_zero_and_advances(self):
        pygame.init()
        theme.apply("original")
        area = pygame.Rect(0, 446, 800, 34)
        long_place = "Praha — velmi dlouhý informační text pro přesné ověření posunu tickeru " * 3
        wsnap = _weather_snap(temp=19.0)
        wsnap["place"] = long_place

        class _W:
            def snapshot(self):
                return wsnap

        class _P:
            enabled = False
            mock = False
            stops = []

            def alerts_snapshot(self):
                return ([], True)

        t_mono = 10.0
        ticker = Ticker()
        warm = pygame.Surface((800, 480))
        ref = pygame.Surface((800, 480))

        def draw_s05_ref(item, elapsed):
            img = ui.get_font(18, bold=True).render(item["text"][:499] + "…" if len(item["text"]) > 500 else item["text"], True, theme.FG)
            distance = max(0, elapsed - 2) * 55
            overflow = max(0, img.get_width() - area.w + 28)
            shift = min(distance, overflow)
            ref.fill(theme.PANEL, area)
            pygame.draw.line(ref, theme.PANEL_HI, area.topleft, area.topright, 2)
            old_clip = ref.get_clip()
            ref.set_clip(old_clip.clip(area.inflate(-12, -4)))
            ref.blit(img, (area.x + 12 - shift, area.centery - img.get_height() // 2))
            ref.set_clip(old_clip)
            return overflow

        with patch("app.ticker.time.monotonic", side_effect=lambda: t_mono):
            # Initial frame (elapsed=0.0): painted and stationary during 2s hold.
            self.assertTrue(ticker.draw(warm, area, _W(), _P(), "cs", force=True))
            item = dict(ticker._current)
            overflow = draw_s05_ref(item, 0.0)
            self.assertGreater(overflow, 100)
            self.assertEqual(pygame.image.tobytes(warm.subsurface(area), "RGB"),
                             pygame.image.tobytes(ref.subsurface(area), "RGB"))
            self.assertFalse(ticker.is_scrolling())

            # Mid-hold frame (elapsed=1.0): no repaint, pixels unchanged.
            t_mono = 11.0
            self.assertFalse(ticker.draw(warm, area, _W(), _P(), "cs", force=False))

            # Fractional frames at 30 Hz crossing both sides of zero (frames 61..75: dest_x > 0, == 0, < 0).
            seen_pos = False
            seen_neg = False
            moved_frames = 0
            prev_bytes = pygame.image.tobytes(warm.subsurface(area), "RGB")
            for frame in range(61, 76):
                t_mono = 10.0 + frame / 30.0
                elapsed = t_mono - 10.0
                ticker.draw(warm, area, _W(), _P(), "cs", force=False)
                self.assertTrue(ticker.is_scrolling())
                draw_s05_ref(item, elapsed)
                cur_bytes = pygame.image.tobytes(warm.subsurface(area), "RGB")
                self.assertEqual(
                    cur_bytes,
                    pygame.image.tobytes(ref.subsurface(area), "RGB"),
                    f"Ticker pixel mismatch at frame={frame} elapsed={elapsed:.4f}",
                )
                if cur_bytes != prev_bytes:
                    moved_frames += 1
                prev_bytes = cur_bytes
                raw_x = area.x + 12 - min(max(0, elapsed - 2) * 55, overflow)
                if raw_x > 0:
                    seen_pos = True
                elif raw_x < 0:
                    seen_neg = True
            self.assertTrue(seen_pos and seen_neg)
            self.assertGreater(moved_frames, 10)

            # End pause: scroll reaches overflow, paints final position, then stops painting.
            end_scroll = 2.0 + overflow / 55.0
            t_mono = 10.0 + end_scroll + 0.5
            ticker.draw(warm, area, _W(), _P(), "cs", force=False)
            draw_s05_ref(item, end_scroll + 0.5)
            self.assertEqual(pygame.image.tobytes(warm.subsurface(area), "RGB"),
                             pygame.image.tobytes(ref.subsurface(area), "RGB"))
            self.assertFalse(ticker.is_scrolling())
            t_mono = 10.0 + end_scroll + 1.0
            self.assertFalse(ticker.draw(warm, area, _W(), _P(), "cs", force=False))

            # Advance past 5 + overflow / 55: item completes and next draw starts fresh item.
            t_mono = 10.0 + 5.0 + overflow / 55.0 + 0.1
            ticker.draw(warm, area, _W(), _P(), "cs", force=False)
            self.assertIsNone(ticker._current)
            t_mono += 0.05
            self.assertTrue(ticker.draw(warm, area, _W(), _P(), "cs", force=False))
            self.assertIsNotNone(ticker._current)

    # -- REN-03: Stationary pane reconciles _auto_pregen on recovery, failure & respects sound off --
    def test_ren03_stationary_pane_reconciles_auto_pregen_on_recovery_failure_and_respects_sound_off(self):
        pygame.init()
        screen = pygame.display.set_mode((800, 480))
        now = datetime(2026, 7, 15, 14, 0, 0, tzinfo=PRAGUE)
        t_wall = 125.0
        t_mono = 125.0

        # Part A: availability toggles False -> True -> False -> True on stationary Health pane.
        with tempfile.TemporaryDirectory() as folder, \
             patch("app.main.ROOT", folder), \
             patch("app.main.time.time", side_effect=lambda: t_wall), \
             patch("app.ticker.time.monotonic", side_effect=lambda: t_mono):
            app = self._make_configured_app(folder, health_rows=_health_rows(3, ok_override=True))
            app.settings["skin"] = "clear"
            app.rot.pick(3)

            avail = [False]
            pregen_calls = []
            render_calls = 0
            orig_render = app.panes[3].render

            def spy_render(*a, **kw):
                nonlocal render_calls
                render_calls += 1
                return orig_render(*a, **kw)

            app.panes[3].render = spy_render
            app.reader.available = lambda: avail[0]
            app.reader.pregen = lambda text, lang=None, **kw: pregen_calls.append((t_wall, text, lang, kw.get("slot")))

            # t=125 (available=False): initial render + empty pregen reconciliation.
            app.draw(screen, now)
            self.assertEqual(render_calls, 1)
            self.assertEqual(len(pregen_calls), 1)
            self.assertEqual(pregen_calls[-1][1], "")

            # t=126 (available=True): stationary (no pane render!), reconciles nonempty text.
            t_wall = 126.0
            avail[0] = True
            app.draw(screen, now)
            self.assertEqual(render_calls, 1)
            self.assertEqual(len(pregen_calls), 2)
            self.assertTrue(bool(pregen_calls[-1][1]))

            # t=127 (available=False): stationary, reconciles empty text.
            t_wall = 127.0
            avail[0] = False
            app.draw(screen, now)
            self.assertEqual(render_calls, 1)
            self.assertEqual(len(pregen_calls), 3)
            self.assertEqual(pregen_calls[-1][1], "")

            # t=128 (available=True): stationary, reconciles nonempty text again; same-second repeat does not duplicate.
            t_wall = 128.0
            avail[0] = True
            app.draw(screen, now)
            t_wall = 128.2
            app.draw(screen, now)
            self.assertEqual(render_calls, 1)
            self.assertEqual(len(pregen_calls), 4)
            self.assertTrue(bool(pregen_calls[-1][1]))

            # Sound off: advancing wall seconds does zero pregen or spoken_text calls.
            spoken_calls = 0
            orig_spoken = app.panes[3].spoken_text

            def spy_spoken(*a, **kw):
                nonlocal spoken_calls
                spoken_calls += 1
                return orig_spoken(*a, **kw)

            app.panes[3].spoken_text = spy_spoken
            app.reader.set_enabled(False)
            pregen_calls.clear()
            for sec in (130.0, 131.0, 132.0):
                t_wall = sec
                app.draw(screen, now)
            self.assertEqual(pregen_calls, [])
            self.assertEqual(spoken_calls, 0)

        # Part B: Real Reader suppresses failed bg retry during cooldown, retries without redraw once base cooldown expires, and coalesces once cached.
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            piper_bin = root / "piper"
            cs_voice = root / "kasandra.onnx"
            en_voice = root / "amy.onnx"
            cache_dir = root / "cache"
            cache_dir.mkdir()
            piper_bin.touch()
            cs_voice.touch()
            en_voice.touch()

            attempts = [0]

            class _FakeProc:
                def __init__(self, out_path, fail_now):
                    self._out = out_path
                    self._fail = fail_now
                    self.returncode = 2 if fail_now else 0
                    self.stdin = None

                def poll(self):
                    return self.returncode

                def communicate(self, input=None, timeout=None):
                    if not self._fail:
                        Path(self._out).write_bytes(b"RIFF0000WAVE")
                    return (b"", b"")

                def wait(self, timeout=None):
                    return self.returncode

                def kill(self):
                    pass

            def fake_popen(cmd, **kw):
                attempts[0] += 1
                out_path = cmd[cmd.index("-f") + 1]
                return _FakeProc(out_path, fail_now=(attempts[0] == 1))

            t_wall = 200.0
            t_reader_mono = 200.0
            with patch("app.main.ROOT", folder), \
                 patch.object(reader_mod, "PIPER", str(piper_bin)), \
                 patch.object(reader_mod, "VOICES", {"cs": str(cs_voice), "en": str(en_voice)}), \
                 patch.object(reader_mod, "CACHE", str(cache_dir)), \
                 patch.object(reader_mod.subprocess, "Popen", side_effect=fake_popen), \
                 patch("app.main.time.time", side_effect=lambda: t_wall), \
                 patch("app.ticker.time.monotonic", side_effect=lambda: t_mono):
                app = App(self.cfg, mock_pid=False)
                app.reader._clock = lambda: t_reader_mono
                app.settings["skin"] = "clear"
                app.health.snapshot = lambda: _health_rows(2, ok_override=True)
                app.weather.snapshot = lambda: _weather_snap()
                app.pid._feeds = {"mimoradnosti": [], "vyluky": []}
                app.rot.pick(3)

                render_count = [0]
                orig_r = app.panes[3].render

                def count_r(*a, **kw):
                    render_count[0] += 1
                    return orig_r(*a, **kw)

                app.panes[3].render = count_r
                try:
                    # t=200: first draw renders Health and enqueues bg job -> fails (rc=2).
                    app.draw(screen, now)
                    self.assertTrue(app.reader.wait_idle(timeout=3.0))
                    self.assertEqual(render_count[0], 1)
                    self.assertEqual(app.reader.stats["failed"], 1)
                    expected_text = app.panes[3].spoken_text(app.ctx, lang="cs")
                    self.assertFalse(app.reader.has(expected_text, "cs"))
                    self.assertEqual(attempts[0], 1)

                    # t=201: stationary draw (+1s) is suppressed by bg retry cooldown (0 pane renders, 0 extra Piper starts).
                    t_wall = 201.0
                    t_reader_mono = 201.0
                    app.draw(screen, now)
                    self.assertTrue(app.reader.wait_idle(timeout=3.0))
                    self.assertEqual(render_count[0], 1)
                    self.assertFalse(app.reader.has(expected_text, "cs"))
                    self.assertEqual(attempts[0], 1)
                    self.assertGreaterEqual(app.reader.stats["cooldown_skips"], 1)

                    # Advance controlled monotonic by exactly base cooldown: stationary draw (0 pane renders!) retries and succeeds.
                    t_reader_mono = 200.0 + reader_mod.BG_RETRY_BASE
                    t_wall = t_reader_mono
                    app.draw(screen, now)
                    self.assertTrue(app.reader.wait_idle(timeout=3.0))
                    self.assertEqual(render_count[0], 1)
                    self.assertTrue(app.reader.has(expected_text, "cs"))
                    self.assertEqual(attempts[0], 2)

                    # Subsequent stationary draws coalesce cleanly with warm cache (no extra Piper starts).
                    for delta in (1.0, 2.0):
                        t_reader_mono = 200.0 + reader_mod.BG_RETRY_BASE + delta
                        t_wall = t_reader_mono
                        app.draw(screen, now)
                    self.assertTrue(app.reader.wait_idle(timeout=3.0))
                    self.assertEqual(render_count[0], 1)
                    self.assertEqual(attempts[0], 2)
                finally:
                    app.reader.stop()

    # -- REN-04: Bounded caches cap bytes and skip oversized PID & Health rasters/keys --
    def test_ren04_bounded_caches_cap_bytes_and_skip_oversized_pid_and_health_entries(self):
        pygame.init()
        theme.apply("large")
        surf = pygame.Surface((800, 480))
        pane_rect = pygame.Rect(194, 8, 598, 356)

        with tempfile.TemporaryDirectory() as folder, patch("app.main.ROOT", folder):
            app = self._make_configured_app(folder)
            pid_pane = app.panes[1]
            # Exact mem6 scenario: 8 notices each with a 2000-char lines list, plus an ordinary notice.
            long_lines = ", ".join(f"L{k}" for k in range(450))
            self.assertGreater(len(long_lines), 2000)
            alerts = [
                {"id": "mimoradnosti/short", "kind": "mimoradnosti", "text": "Krátká nehoda", "lines": "22"},
            ] + [
                {"id": f"vyluky/huge-{i}", "kind": "vyluky", "text": f"Dlouhá výluka {i} v centru", "lines": long_lines}
                for i in range(8)
            ]
            app.pid._feeds = {"mimoradnosti": alerts[:1], "vyluky": alerts[1:]}
            surf.fill(theme.BG)
            surf.set_clip(pane_rect)
            pid_pane.render(surf, pane_rect, app.ctx)
            surf.set_clip(None)

            # Visible IDs tracked accurately, oversized detail rasters/keys NOT retained, total bytes strictly capped.
            self.assertIn("mimoradnosti/short", pid_pane._rendered_alert_ids)
            self.assertGreaterEqual(len(pid_pane._rendered_alert_ids), 3)
            self.assertLessEqual(ui._TEXT_SURF_BYTES, ui._TEXT_SURF_MAX_BYTES)
            self.assertLessEqual(len(ui._TEXT_SURF_CACHE), ui._TEXT_SURF_MAX_ENTRIES)
            for (_, cached_s, _) in ui._TEXT_SURF_CACHE:
                self.assertLessEqual(len(cached_s), ui._TEXT_SURF_MAX_STR_LEN)
            # Clipping preserved: no ink leaked outside pane_rect to the left.
            self.assertEqual(surf.get_at((pane_rect.x - 2, pane_rect.y + 80))[:3], theme.BG)

            # HealthPane with 40 rows having 2000-char names/URLs keeps row cache entries, bytes & keys bounded.
            health_pane = app.panes[3]
            huge_rows = [
                {
                    "name": f"Svc-{i}-" + ("X" * 2000),
                    "url": f"https://svc-{i}-" + ("y" * 2000) + ".example.org/health",
                    "local": (i % 2 == 0),
                    "ok": True,
                    "checked_at": datetime(2026, 7, 15, 14, 0, i % 60),
                }
                for i in range(40)
            ]
            app.health.snapshot = lambda: huge_rows
            for scroll_y in (0, 300, 600, 900, 1200):
                health_pane._scroll = float(scroll_y)
                health_pane.render(surf, pane_rect, app.ctx)
            self.assertLessEqual(len(health_pane._row_cache), panes_mod._ROW_CACHE_MAX_ENTRIES)
            self.assertLessEqual(health_pane._row_cache_bytes, panes_mod._ROW_CACHE_MAX_BYTES)
            for k_name, k_url, *_ in health_pane._row_cache:
                self.assertFalse(isinstance(k_name, str) and len(k_name) > panes_mod._ROW_CACHE_KEY_STR_MAX)
                self.assertFalse(isinstance(k_url, str) and len(k_url) > panes_mod._ROW_CACHE_KEY_STR_MAX)

    # -- REN-05: Single shared ui.text / ui.chip path under spies and real renderer --
    def test_ren05_single_shared_ui_text_and_chip_path_under_spies_and_real_renderer(self):
        pygame.init()
        theme.apply("original")
        rect = pygame.Rect(0, 81, 800, 365)

        with tempfile.TemporaryDirectory() as folder, patch("app.main.ROOT", folder):
            alerts = [
                {"id": f"vyluky/s{i}", "kind": "vyluky", "text": f"Výluka číslo {i}", "lines": "9, 22"}
                for i in range(6)
            ]
            app_real = self._make_configured_app(folder, health_rows=_health_rows(4), alerts={"mimoradnosti": [], "vyluky": alerts})
            app_spy = self._make_configured_app(folder, health_rows=_health_rows(4), alerts={"mimoradnosti": [], "vyluky": alerts})

            surf_real = pygame.Surface((800, 480))
            surf_spy = pygame.Surface((800, 480))
            text_calls = []
            chip_calls = []
            orig_text = ui.text
            orig_chip = ui.chip

            def spy_text(surf, s, font, pos, color=None):
                text_calls.append(s)
                return orig_text(surf, s, font, pos, color)

            def spy_chip(surf, s, font_size, pos, bg, fg=None, pad=(10, 6), max_width=None):
                chip_calls.append(s)
                return orig_chip(surf, s, font_size, pos, bg, fg, pad, max_width)

            # Compare PID scrolled + unscrolled under real vs spied ui.text / ui.chip.
            for scroll_y in (0, 60):
                surf_real.fill(theme.BG)
                surf_spy.fill(theme.BG)
                app_real.panes[1]._scroll = scroll_y
                app_spy.panes[1]._scroll = scroll_y
                app_real.panes[1].render(surf_real, rect, app_real.ctx)
                text_calls.clear()
                chip_calls.clear()
                with patch.object(ui, "text", side_effect=spy_text), \
                     patch.object(ui, "chip", side_effect=spy_chip):
                    app_spy.panes[1].render(surf_spy, rect, app_spy.ctx)

                self.assertEqual(pygame.image.tobytes(surf_spy, "RGB"), pygame.image.tobytes(surf_real, "RGB"))
                self.assertEqual(app_spy.panes[1]._rendered_alert_ids, app_real.panes[1]._rendered_alert_ids)
                self.assertTrue(any("Výluka číslo" in s for s in text_calls))
                self.assertTrue(any("9, 22" in s for s in text_calls))
                self.assertGreaterEqual(len(chip_calls), 1)

            # Verify Health header & summary chip go through ui.text / ui.chip too.
            surf_real.fill(theme.BG)
            surf_spy.fill(theme.BG)
            app_real.panes[3].render(surf_real, rect, app_real.ctx)
            text_calls.clear()
            chip_calls.clear()
            with patch.object(ui, "text", side_effect=spy_text), \
                 patch.object(ui, "chip", side_effect=spy_chip):
                app_spy.panes[3].render(surf_spy, rect, app_spy.ctx)
            self.assertEqual(pygame.image.tobytes(surf_spy, "RGB"), pygame.image.tobytes(surf_real, "RGB"))
            self.assertGreaterEqual(len(text_calls), 1)
            self.assertGreaterEqual(len(chip_calls), 2)


if __name__ == "__main__":
    unittest.main()
