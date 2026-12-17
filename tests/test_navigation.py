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

from app import theme
from app.main import App, Rotator
from app.panes import build_panes


class FakeClock:
    def __init__(self, now=100.0):
        self.now = float(now)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds
        return self.now


class NavigationRotationTests(unittest.TestCase):
    def setUp(self):
        from app import ui
        ui._FONT_CACHE.clear()
        self.cfg = json.loads(Path("config.example.json").read_text())
        self.cfg["pid"]["stops"] = ["One", "Two"]

    def tearDown(self):
        theme.apply("original")
        pygame.quit()

    def _make_app(self, clock=None, mock_pid=True):
        app = App(self.cfg, mock_pid=mock_pid)
        if clock is not None:
            app.rot._clock = clock
            app.rot.last = clock()
        app.reader.available = lambda: True
        app.reader.pregen = lambda *args, **kwargs: None
        return app

    def _step_cycle(self, rot, clock, steps, alerts_fn):
        trace = [rot.active(alerts_fn()).id]
        for _ in range(steps):
            dwell = rot.panes[rot.i].dwell
            clock.advance(dwell)
            trace.append(rot.active(alerts_fn()).id)
        return trace

    # -- F01: rotation cycles, persistent closures, arriving incidents -------
    def test_f01_two_full_normal_cycles_without_alerts_and_settings_stays_manual(self):
        clock = FakeClock(0.0)
        panes = build_panes(self.cfg)
        rot = Rotator(panes, 60, clock=clock)
        trace = self._step_cycle(rot, clock, 8, lambda: [])
        self.assertEqual(
            trace,
            ["weather", "pid", "departures", "health",
             "weather", "pid", "departures", "health", "weather"],
        )
        self.assertNotIn("settings", trace)
        self.assertEqual(rot.last_transition, "auto")

    def test_f01_persistent_closure_completes_two_full_cycles_without_starvation(self):
        clock = FakeClock(0.0)
        panes = build_panes(self.cfg)
        rot = Rotator(panes, 60, clock=clock)
        closure = [{"id": "vyluky/closure-1", "kind": "vyluky", "text": "Planned closure"}]

        trace = self._step_cycle(rot, clock, 8, lambda: closure)
        self.assertEqual(
            trace,
            ["weather", "pid", "departures", "health",
             "weather", "pid", "departures", "health", "weather"],
        )
        self.assertEqual(trace.count("weather"), 3)
        self.assertEqual(trace.count("health"), 2)
        self.assertNotIn("settings", trace)

    def test_f01_arriving_incident_interrupts_and_resumes_normal_position(self):
        clock = FakeClock(0.0)
        panes = build_panes(self.cfg)
        rot = Rotator(panes, 60, clock=clock)
        closure = {"id": "vyluky/closure-1", "kind": "vyluky", "text": "Planned closure"}
        incident = {"id": "mimoradnosti/inc-2", "kind": "mimoradnosti", "text": "New incident"}
        alerts = [closure]

        # Normal progress: weather -> pid (sees closure) -> departures
        trace = [rot.active(alerts).id]
        for expected in ("pid", "departures"):
            clock.advance(rot.panes[rot.i].dwell)
            trace.append(rot.active(alerts).id)
            self.assertEqual(trace[-1], expected)

        # New incident arrives while on departures; after departures dwell,
        # rotator must jump to pid and then resume at health (not departures).
        alerts = [closure, incident]
        for _ in range(9):
            clock.advance(rot.panes[rot.i].dwell)
            trace.append(rot.active(alerts).id)

        self.assertEqual(
            trace,
            [
                "weather", "pid", "departures",
                "pid", "health", "weather", "pid", "departures", "health",
                "weather", "pid", "departures",
            ],
        )
        self.assertNotIn("settings", trace)

    def test_f01_boolean_alerts_legacy_call_does_not_starve_weather_or_health(self):
        clock = FakeClock(0.0)
        panes = build_panes(self.cfg)
        rot = Rotator(panes, 60, clock=clock)
        # Start on departures to force an out-of-order alert interruption.
        rot.i = 2
        rot.last = clock()
        trace = [rot.active(False).id]
        for _ in range(6):
            clock.advance(rot.panes[rot.i].dwell)
            trace.append(rot.active(True).id)
        self.assertEqual(
            trace,
            ["departures", "pid", "health", "weather", "pid", "departures", "health"],
        )

    def test_f01_automatic_visit_does_not_acknowledge_and_tab_key_ack_preserves_notices(self):
        pygame.init()
        screen = pygame.display.set_mode((800, 480))
        clock = FakeClock(0.0)
        with tempfile.TemporaryDirectory() as folder, patch("app.main.ROOT", folder):
            app = self._make_app(clock=clock, mock_pid=False)
            app.pid._feeds = {
                "mimoradnosti": [],
                "vyluky": [{"id": "vyluky/1", "kind": "vyluky", "text": "Persistent closure", "lines": "22"}],
            }
            app.draw(screen, datetime(2026, 12, 16, 12, 0, tzinfo=app.tz))
            self.assertEqual(app._active_pane.id, "weather")
            self.assertEqual([a["id"] for a in app.pid.undismissed()], ["vyluky/1"])

            # Automatic visit to PID must NOT acknowledge notices.
            clock.advance(app.panes[0].dwell)
            app.draw(screen, datetime(2026, 12, 16, 12, 0, 25, tzinfo=app.tz))
            self.assertEqual(app._active_pane.id, "pid")
            self.assertEqual([a["id"] for a in app.pid.undismissed()], ["vyluky/1"])

            # Ticker navigation to PID opens PID without auto-acknowledging.
            clock.advance(app.panes[1].dwell)
            app.draw(screen, datetime(2026, 12, 16, 12, 0, 45, tzinfo=app.tz))
            self.assertEqual(app._active_pane.id, "departures")
            app.ticker._rect = pygame.Rect(0, 446, 800, 34)
            app.ticker._current = dict(id="vyluky/1", pane="pid", stop=None, emergency=True)
            app._hit((50, 460))
            app.draw(screen, datetime(2026, 12, 16, 12, 0, 46, tzinfo=app.tz))
            self.assertEqual(app._active_pane.id, "pid")
            self.assertEqual([a["id"] for a in app.pid.undismissed()], ["vyluky/1"])

            # Explicit tab tap acknowledges undismissed notices while keeping notice in alerts().
            pid_idx = next(i for i, p in enumerate(app.panes) if p.id == "pid")
            app._hit(app.tab_rects[pid_idx].center)
            self.assertEqual(app.pid.undismissed(), [])
            self.assertEqual([a["id"] for a in app.pid.alerts()], ["vyluky/1"])

            # A new incident re-arms highlight and key '2' acknowledges it too.
            app.pid._feeds["mimoradnosti"] = [
                {"id": "mimoradnosti/2", "kind": "mimoradnosti", "text": "Fresh incident", "lines": "9"}
            ]
            self.assertEqual([a["id"] for a in app.pid.undismissed()], ["mimoradnosti/2"])
            app.handle_event(pygame.event.Event(pygame.KEYDOWN, key=pygame.K_2))
            self.assertEqual(app.pid.undismissed(), [])
            self.assertEqual(len(app.pid.alerts()), 2)

    def test_f01_manual_pick_clears_pending_resume_position(self):
        clock = FakeClock(0.0)
        panes = build_panes(self.cfg)
        rot = Rotator(panes, 60, clock=clock)
        rot.i = 3  # health
        rot.last = clock()
        clock.advance(rot.panes[3].dwell)
        # Interrupts to pid with _resume_i = weather (0)
        self.assertEqual(rot.active(["mimoradnosti/1"]).id, "pid")
        # User manually picks departures (2)
        rot.pick(2)
        clock.advance(60 + rot.panes[2].dwell)
        # Must continue from departures -> health (not stale weather)
        self.assertEqual(rot.active(["mimoradnosti/1"]).id, "health")

    def _spy_visible_text(self, clock):
        """Record (time, text, drawn_rect, clip_rect) for ui.text draws intersecting the active clip."""
        from app import panes as panes_mod

        visible_draws = []
        orig_text = panes_mod.ui.text

        def spy_text(surf, s, font, pos, color=None):
            drawn = orig_text(surf, s, font, pos, color)
            clip = surf.get_clip().copy()
            if clip.colliderect(drawn):
                visible_draws.append((clock.now, s, drawn.copy(), clip))
            return drawn

        return patch.object(panes_mod.ui, "text", side_effect=spy_text), visible_draws

    def test_nav01_incident_arrival_at_44_99_45_and_45_01_interrupts_at_60_and_resumes_health(self):
        pygame.init()
        screen = pygame.display.set_mode((800, 480))
        incident = {
            "id": "mimoradnosti/late-1",
            "kind": "mimoradnosti",
            "text": "Late arriving incident",
            "lines": "22",
        }
        for arrival_t in (44.99, 45.0, 45.01):
            with self.subTest(arrival_t=arrival_t):
                clock = FakeClock(0.0)
                text_patch, visible_draws = self._spy_visible_text(clock)
                with tempfile.TemporaryDirectory() as folder, \
                     patch("app.main.ROOT", folder), \
                     patch("app.main.time.monotonic", side_effect=clock), \
                     patch("app.main.time.time", side_effect=clock), \
                     text_patch:
                    app = self._make_app(clock=clock, mock_pid=False)
                    app.reader.set_enabled(False)
                    app.pid._feeds = {"mimoradnosti": [], "vyluky": []}

                    def draw_at(t):
                        clock.now = float(t)
                        app.draw(screen, datetime(2026, 12, 16, 12, 0, int(t) % 60, tzinfo=app.tz))
                        return app._active_pane.id

                    def drawn_at(t, needle):
                        return any(ts == t and needle in s for ts, s, _, _ in visible_draws)

                    # Weather at 0 -> PID at 25 -> cached empty PID frame at 44.1.
                    self.assertEqual(draw_at(0.0), "weather")
                    self.assertEqual(draw_at(25.0), "pid")
                    self.assertEqual(draw_at(44.1), "pid")
                    self.assertEqual(app._pane_visible_alerts, ())

                    if arrival_t == 44.99:
                        app.pid._feeds["mimoradnosti"] = [incident]
                        # Same wall second (44): cached empty PID frame reused.
                        self.assertEqual(draw_at(44.99), "pid")
                        self.assertFalse(drawn_at(44.99, "Late arriving incident"))
                        self.assertEqual(app._pane_visible_alerts, ())
                        self.assertEqual(draw_at(45.0), "departures")
                    elif arrival_t == 45.0:
                        app.pid._feeds["mimoradnosti"] = [incident]
                        self.assertEqual(draw_at(45.0), "departures")
                        self.assertFalse(drawn_at(45.0, "Late arriving incident"))
                    else:
                        self.assertEqual(draw_at(45.0), "departures")
                        app.pid._feeds["mimoradnosti"] = [incident]
                        self.assertEqual(draw_at(45.01), "departures")

                    # Next eligible dwell boundary (60s): must interrupt to PID and visibly draw title.
                    self.assertEqual(draw_at(60.0), "pid")
                    self.assertTrue(drawn_at(60.0, "Late arriving incident"))
                    self.assertEqual(app._pane_visible_alerts, ("mimoradnosti/late-1",))

                    # Resume normal rotation at Health (80s), then full fair cycle without repeat interrupts.
                    tail = [draw_at(t) for t in (80.0, 100.0, 125.0, 145.0, 160.0, 180.0)]
                    self.assertEqual(tail, ["health", "weather", "pid", "departures", "health", "weather"])
                    self.assertEqual([a["id"] for a in app.pid.undismissed()], ["mimoradnosti/late-1"])

    def test_nav01_incident_rendered_mid_pid_visit_does_not_reinterrupt(self):
        pygame.init()
        screen = pygame.display.set_mode((800, 480))
        clock = FakeClock(0.0)
        incident = {
            "id": "mimoradnosti/mid-1",
            "kind": "mimoradnosti",
            "text": "Mid-visit incident",
            "lines": "9",
        }
        text_patch, visible_draws = self._spy_visible_text(clock)
        with tempfile.TemporaryDirectory() as folder, \
             patch("app.main.ROOT", folder), \
             patch("app.main.time.monotonic", side_effect=clock), \
             patch("app.main.time.time", side_effect=clock), \
             text_patch:
            app = self._make_app(clock=clock, mock_pid=False)
            app.reader.set_enabled(False)
            app.pid._feeds = {"mimoradnosti": [], "vyluky": []}

            def draw_at(t):
                clock.now = float(t)
                app.draw(screen, datetime(2026, 12, 16, 12, 0, int(t) % 60, tzinfo=app.tz))
                return app._active_pane.id

            self.assertEqual(draw_at(0.0), "weather")
            self.assertEqual(draw_at(25.0), "pid")
            # New wall second (30 != 25): PID visibly draws the new incident title.
            app.pid._feeds["mimoradnosti"] = [incident]
            self.assertEqual(draw_at(30.0), "pid")
            self.assertTrue(any(ts == 30.0 and "Mid-visit incident" in s for ts, s, _, _ in visible_draws))
            self.assertEqual(app._pane_visible_alerts, ("mimoradnosti/mid-1",))

            # Since it was visibly drawn on PID, rotation continues normally without redundant interrupt.
            tail = [draw_at(t) for t in (45.0, 60.0, 80.0, 105.0, 125.0, 140.0)]
            self.assertEqual(tail, ["departures", "health", "weather", "pid", "departures", "health"])
            self.assertEqual([a["id"] for a in app.pid.undismissed()], ["mimoradnosti/mid-1"])

    def test_nav01_cached_frame_with_persistent_closure_still_interrupts_for_new_incident_at_44_99(self):
        pygame.init()
        screen = pygame.display.set_mode((800, 480))
        clock = FakeClock(0.0)
        closure = {"id": "vyluky/closure-1", "kind": "vyluky", "text": "Persistent closure", "lines": "22"}
        incident = {"id": "mimoradnosti/new-2", "kind": "mimoradnosti", "text": "New incident", "lines": "9"}
        text_patch, visible_draws = self._spy_visible_text(clock)
        with tempfile.TemporaryDirectory() as folder, \
             patch("app.main.ROOT", folder), \
             patch("app.main.time.monotonic", side_effect=clock), \
             patch("app.main.time.time", side_effect=clock), \
             text_patch:
            app = self._make_app(clock=clock, mock_pid=False)
            app.reader.set_enabled(False)
            app.pid._feeds = {"mimoradnosti": [], "vyluky": [closure]}

            def draw_at(t):
                clock.now = float(t)
                app.draw(screen, datetime(2026, 12, 16, 12, 0, int(t) % 60, tzinfo=app.tz))
                return app._active_pane.id

            self.assertEqual(draw_at(0.0), "weather")
            self.assertEqual(draw_at(25.0), "pid")
            self.assertEqual(draw_at(44.1), "pid")
            self.assertTrue(any(ts == 44.1 and "Persistent closure" in s for ts, s, _, _ in visible_draws))
            self.assertEqual(app._pane_visible_alerts, ("vyluky/closure-1",))

            # Incident arrives during same wall second (44): cached PID frame has only closure-1.
            app.pid._feeds["mimoradnosti"] = [incident]
            self.assertEqual(draw_at(44.99), "pid")
            self.assertFalse(any(ts == 44.99 and "New incident" in s for ts, s, _, _ in visible_draws))
            self.assertEqual(app._pane_visible_alerts, ("vyluky/closure-1",))
            self.assertEqual(draw_at(45.0), "departures")

            # Must interrupt at 60s, visibly draw both alerts, then resume Health and fair normal cycles.
            self.assertEqual(draw_at(60.0), "pid")
            self.assertTrue(any(ts == 60.0 and "New incident" in s for ts, s, _, _ in visible_draws))
            self.assertTrue(any(ts == 60.0 and "Persistent closure" in s for ts, s, _, _ in visible_draws))
            self.assertEqual(app._pane_visible_alerts, ("mimoradnosti/new-2", "vyluky/closure-1"))
            tail = [draw_at(t) for t in (80.0, 100.0, 125.0, 145.0, 160.0)]
            self.assertEqual(tail, ["health", "weather", "pid", "departures", "health"])
            self.assertEqual(
                [a["id"] for a in app.pid.undismissed()],
                ["mimoradnosti/new-2", "vyluky/closure-1"],
            )

    def test_nav03_scrolled_and_unscrolled_pid_paired_visibility_and_interruption(self):
        pygame.init()
        screen = pygame.display.set_mode((800, 480))
        closures = [
            {"id": f"vyluky/c{i}", "kind": "vyluky", "text": f"Closure {i}", "lines": str(i + 1)}
            for i in range(12)
        ]
        incident = {
            "id": "mimoradnosti/inc-top",
            "kind": "mimoradnosti",
            "text": "Urgent tram incident",
            "lines": "22",
        }

        for scrolled in (True, False):
            with self.subTest(scrolled=scrolled):
                clock = FakeClock(0.0)
                text_patch, visible_draws = self._spy_visible_text(clock)
                with tempfile.TemporaryDirectory() as folder, \
                     patch("app.main.ROOT", folder), \
                     patch("app.main.time.monotonic", side_effect=clock), \
                     patch("app.main.time.time", side_effect=clock), \
                     text_patch:
                    app = self._make_app(clock=clock, mock_pid=False)
                    app.reader.set_enabled(False)
                    app.pid._feeds = {"mimoradnosti": [], "vyluky": list(closures)}

                    def draw_at(t):
                        clock.now = float(t)
                        app.draw(screen, datetime(2026, 12, 16, 12, 0, int(t) % 60, tzinfo=app.tz))
                        return app._active_pane.id

                    def visible_titles_at(t):
                        return [s for ts, s, _, _ in visible_draws if ts == t]

                    # Draw initial frame so tab_rects exist, then manually open PID at t=0 (acknowledging 12 closures).
                    self.assertEqual(draw_at(0.0), "weather")
                    pid_idx = next(i for i, p in enumerate(app.panes) if p.id == "pid")
                    app._hit(app.tab_rects[pid_idx].center)
                    self.assertEqual(app.pid.undismissed(), [])
                    self.assertEqual(draw_at(0.0), "pid")

                    if scrolled:
                        # At 0.5 s perform two finger drags y=390 -> 180 (420 px total scroll).
                        clock.now = 0.5
                        for fid in (11, 12):
                            app.handle_event(pygame.event.Event(
                                pygame.FINGERDOWN, touch_id=1, finger_id=fid, x=0.5, y=390 / 480
                            ))
                            app.handle_event(pygame.event.Event(
                                pygame.FINGERMOTION, touch_id=1, finger_id=fid, x=0.5, y=180 / 480,
                                dx=0.0, dy=-210 / 480,
                            ))
                            app.handle_event(pygame.event.Event(
                                pygame.FINGERUP, touch_id=1, finger_id=fid, x=0.5, y=180 / 480
                            ))
                        self.assertEqual(app.panes[pid_idx]._scroll, 420.0)
                        self.assertEqual(draw_at(0.5), "pid")

                    # At 2.0 s prepend a single unread incident.
                    app.pid._feeds["mimoradnosti"] = [incident]
                    self.assertEqual(draw_at(2.0), "pid")
                    titles_at_2 = visible_titles_at(2.0)

                    if scrolled:
                        # Incident is above the viewport; clipped extra row below viewport is excluded too.
                        self.assertNotIn("Urgent tram incident", titles_at_2)
                        self.assertIn("Closure 4", titles_at_2)
                        self.assertNotIn("Closure 8", titles_at_2)
                        self.assertNotIn("mimoradnosti/inc-top", app._pane_visible_alerts)
                        self.assertNotIn("vyluky/c8", app._pane_visible_alerts)
                        self.assertNotIn("mimoradnosti/inc-top", app.rot._interrupted_alerts)

                        # Manual idle ends at 60.5 s; PID dwells 20 s -> Departures at 80.5 s.
                        self.assertEqual(draw_at(60.5), "pid")
                        self.assertEqual(draw_at(80.5), "departures")

                        # At 95.5 s unseen incident must interrupt, reset scroll, and visibly draw title.
                        self.assertEqual(draw_at(95.5), "pid")
                        self.assertEqual(app.panes[pid_idx]._scroll, 0)
                        self.assertIn("Urgent tram incident", visible_titles_at(95.5))
                        self.assertIn("mimoradnosti/inc-top", app._pane_visible_alerts)

                        # Resume Health at 115.5 s, then normal fair cycles with no repeat interruption.
                        tail = [draw_at(t) for t in (115.5, 135.5, 160.5, 180.5, 195.5, 215.5)]
                        self.assertEqual(tail, ["health", "weather", "pid", "departures", "health", "weather"])
                    else:
                        # Unscrolled control: incident title IS visibly drawn at 2.0 s.
                        self.assertIn("Urgent tram incident", titles_at_2)
                        self.assertIn("mimoradnosti/inc-top", app._pane_visible_alerts)
                        self.assertNotIn("vyluky/c11", app._pane_visible_alerts)
                        self.assertIn("mimoradnosti/inc-top", app.rot._interrupted_alerts)

                        # Manual idle ends at 60.0 s; Departures at 80.0 s; Health at 95.0 s (no duplicate interrupt).
                        self.assertEqual(draw_at(60.0), "pid")
                        self.assertEqual(draw_at(80.0), "departures")
                        tail = [draw_at(t) for t in (95.0, 115.0, 140.0, 160.0, 175.0, 195.0)]
                        self.assertEqual(tail, ["health", "weather", "pid", "departures", "health", "weather"])

                    self.assertEqual([a["id"] for a in app.pid.undismissed()], ["mimoradnosti/inc-top"])

    def test_nav03_large_unread_feed_preserves_fairness_across_cycles(self):
        pygame.init()
        screen = pygame.display.set_mode((800, 480))
        clock = FakeClock(0.0)
        closures = [
            {"id": f"vyluky/u{i}", "kind": "vyluky", "text": f"Unread closure {i}", "lines": str(i + 1)}
            for i in range(12)
        ]
        with tempfile.TemporaryDirectory() as folder, \
             patch("app.main.ROOT", folder), \
             patch("app.main.time.monotonic", side_effect=clock), \
             patch("app.main.time.time", side_effect=clock):
            app = self._make_app(clock=clock, mock_pid=False)
            app.reader.set_enabled(False)
            app.pid._feeds = {"mimoradnosti": [], "vyluky": closures}

            trace = []
            for t in (0.0, 25.0, 45.0, 60.0, 80.0, 105.0, 125.0, 140.0, 160.0):
                clock.now = t
                app.draw(screen, datetime(2026, 12, 16, 12, 0, int(t) % 60, tzinfo=app.tz))
                trace.append(app._active_pane.id)

            self.assertEqual(
                trace,
                ["weather", "pid", "departures", "health",
                 "weather", "pid", "departures", "health", "weather"],
            )
            self.assertEqual(len(app.pid.undismissed()), 12)

    # -- F02: monotonic timing & idle deadline refresh -----------------------
    def test_f02_uses_monotonic_clock_ignoring_wall_clock_jumps(self):
        mono = FakeClock(1000.0)
        wall = [50000.0]
        with patch("app.main.time.monotonic", side_effect=mono), \
             patch("app.main.time.time", side_effect=lambda: wall[0]):
            rot = Rotator(build_panes(self.cfg), 60)
            rot.pick(4)  # settings, manual_until = 1060
            # Jump wall clock wildly backwards and forwards.
            wall[0] = 10.0
            mono.advance(59.0)
            self.assertEqual(rot.active([]).id, "settings")
            wall[0] = 999999.0
            self.assertEqual(rot.active([]).id, "settings")
            mono.advance(1.0)
            self.assertEqual(rot.active([]).id, "weather")

    def test_f02_settings_interaction_at_59s_keeps_settings_at_61s_then_exits(self):
        pygame.init()
        screen = pygame.display.set_mode((800, 480))
        clock = FakeClock(0.0)
        with tempfile.TemporaryDirectory() as folder, patch("app.main.ROOT", folder):
            app = self._make_app(clock=clock)
            app.reader.set_enabled(False)
            app.pid.dismiss_all(a["id"] for a in app.pid.undismissed())
            settings_idx = next(i for i, p in enumerate(app.panes) if p.id == "settings")
            pane = app.panes[settings_idx]

            # Enter Settings at t=0 (idle timeout = 60s).
            app.rot.pick(settings_idx)
            app.draw(screen, datetime(2026, 12, 16, 12, 0, tzinfo=app.tz))
            self.assertEqual(app._active_pane.id, "settings")

            # Tap theme button at t=59 -> refreshes idle deadline to 119s.
            clock.advance(59.0)
            app._hit(next(r.center for key, r in pane._skin_rects if key == "clear"))
            clock.advance(2.0)  # t=61
            app.draw(screen, datetime(2026, 12, 16, 12, 1, 1, tzinfo=app.tz))
            self.assertEqual(app._active_pane.id, "settings")

            # Tap language button at t=118 -> refreshes idle deadline to 178s.
            clock.advance(57.0)  # t=118
            app._hit(next(r.center for code, r in pane._lang_rects if code == "en"))
            clock.advance(2.0)  # t=120
            app.draw(screen, datetime(2026, 12, 16, 12, 2, tzinfo=app.tz))
            self.assertEqual(app._active_pane.id, "settings")

            # Tap sound button at t=177 -> refreshes idle deadline to 237s.
            clock.advance(57.0)  # t=177
            app._hit(pane._snd_rect.center)
            clock.advance(2.0)  # t=179
            app.draw(screen, datetime(2026, 12, 16, 12, 2, 59, tzinfo=app.tz))
            self.assertEqual(app._active_pane.id, "settings")

            # After full 60s of inactivity (t=237), Settings exits immediately.
            clock.advance(58.0)  # t=237
            app.draw(screen, datetime(2026, 12, 16, 12, 3, 57, tzinfo=app.tz))
            self.assertEqual(app._active_pane.id, "weather")
            self.assertEqual(app.rot.last_transition, "auto")

    def test_f02_stop_selection_and_scrolling_refresh_idle_deadline(self):
        pygame.init()
        screen = pygame.display.set_mode((800, 480))
        clock = FakeClock(0.0)
        with tempfile.TemporaryDirectory() as folder, patch("app.main.ROOT", folder):
            app = self._make_app(clock=clock)
            app.reader.set_enabled(False)
            app.pid.dismiss_all(a["id"] for a in app.pid.undismissed())
            dep_idx = next(i for i, p in enumerate(app.panes) if p.id == "departures")
            pane = app.panes[dep_idx]

            app.rot.pick(dep_idx)
            app.draw(screen, datetime(2026, 12, 16, 12, 0, tzinfo=app.tz))

            # Select second stop at t=59 -> refreshes deadline to 119.
            clock.advance(59.0)
            app._hit(pane._sub_rects[1].center)
            self.assertEqual(pane.sub_idx, 1)
            clock.advance(2.0)  # t=61
            app.draw(screen, datetime(2026, 12, 16, 12, 1, 1, tzinfo=app.tz))
            self.assertEqual(app._active_pane.id, "departures")

            # Vertical finger drag at t=118 -> scrolls and refreshes deadline to 178.
            clock.advance(57.0)  # t=118
            app.handle_event(pygame.event.Event(pygame.FINGERDOWN, touch_id=1, finger_id=10, x=0.5, y=0.7))
            app.handle_event(pygame.event.Event(pygame.FINGERMOTION, touch_id=1, finger_id=10, x=0.5, y=0.5, dx=0.0, dy=-0.2))
            app.handle_event(pygame.event.Event(pygame.FINGERUP, touch_id=1, finger_id=10, x=0.5, y=0.5))
            self.assertGreater(pane._scroll, 0)
            clock.advance(2.0)  # t=120
            app.draw(screen, datetime(2026, 12, 16, 12, 2, tzinfo=app.tz))
            self.assertEqual(app._active_pane.id, "departures")

            # After 60s idle (t=178) + dwell (15s -> t=193), auto-rotation resumes to health.
            clock.advance(58.0 + pane.dwell)  # t=193
            app.draw(screen, datetime(2026, 12, 16, 12, 3, 13, tzinfo=app.tz))
            self.assertEqual(app._active_pane.id, "health")

    def test_f02_pid_scroll_and_clock_speech_refresh_idle_deadline(self):
        pygame.init()
        screen = pygame.display.set_mode((800, 480))
        clock = FakeClock(0.0)
        with tempfile.TemporaryDirectory() as folder, patch("app.main.ROOT", folder):
            app = self._make_app(clock=clock, mock_pid=False)
            app.reader.play = Mock()
            app.pid._feeds = {
                "mimoradnosti": [
                    {"id": f"mimoradnosti/{i}", "kind": "mimoradnosti", "text": f"Incident {i}", "lines": str(i)}
                    for i in range(8)
                ],
                "vyluky": [],
            }
            app.pid.dismiss_all(a["id"] for a in app.pid.undismissed())
            pid_idx = next(i for i, p in enumerate(app.panes) if p.id == "pid")
            pid_pane = app.panes[pid_idx]
            app.rot.pick(pid_idx)
            app.draw(screen, datetime(2026, 12, 16, 12, 0, tzinfo=app.tz))

            # Scroll PID alerts at t=59 -> refreshes idle deadline to 119.
            clock.advance(59.0)
            app.handle_event(pygame.event.Event(pygame.FINGERDOWN, touch_id=1, finger_id=7, x=0.5, y=0.7))
            app.handle_event(pygame.event.Event(pygame.FINGERMOTION, touch_id=1, finger_id=7, x=0.5, y=0.45, dx=0.0, dy=-0.25))
            app.handle_event(pygame.event.Event(pygame.FINGERUP, touch_id=1, finger_id=7, x=0.5, y=0.45))
            self.assertGreater(pid_pane._scroll, 0)
            self.assertEqual(app.rot.manual_until, 119.0)

            # Active clock tap at t=118 -> calls read_aloud and refreshes idle deadline to 178.
            clock.advance(59.0)  # t=118
            app._hit(app.clock_rect.center)
            app.reader.play.assert_called_once()
            self.assertEqual(app.rot.manual_until, 178.0)

            # Disabled sound clock tap at t=177 -> no-op, must not refresh deadline.
            app.reader.set_enabled(False)
            app.reader.play.reset_mock()
            clock.advance(59.0)  # t=177
            app._hit(app.clock_rect.center)
            app.reader.play.assert_not_called()
            self.assertEqual(app.rot.manual_until, 178.0)

    def test_f02_passive_indicator_and_empty_tap_do_not_refresh_idle_deadline(self):
        pygame.init()
        screen = pygame.display.set_mode((800, 480))
        clock = FakeClock(0.0)
        with tempfile.TemporaryDirectory() as folder, patch("app.main.ROOT", folder):
            app = self._make_app(clock=clock)
            app.settings["skin"] = "clear"
            app.reader.play = Mock()
            settings_idx = next(i for i, p in enumerate(app.panes) if p.id == "settings")

            # In Settings, clock tap is inactive and must not extend idle.
            app.rot.pick(settings_idx)
            app.draw(screen, datetime(2026, 12, 16, 12, 0, tzinfo=app.tz))
            clock.advance(59.0)
            app._hit(app.clock_rect.center)
            app._hit((app.content_rect.right - 2, app.content_rect.bottom - 2))
            clock.advance(1.0)  # t=60
            app.draw(screen, datetime(2026, 12, 16, 12, 1, tzinfo=app.tz))
            self.assertNotEqual(app._active_pane.id, "settings")

            # On Weather in Clear Dark, passive voice indicator must not trigger speech or extend idle.
            app.rot.pick(0)
            app.draw(screen, datetime(2026, 12, 16, 12, 1, tzinfo=app.tz))
            deadline = app.rot.manual_until
            clock.advance(30.0)
            app._hit(app.voice_rect.center)
            app.reader.play.assert_not_called()
            self.assertEqual(app.rot.manual_until, deadline)

    # -- F03: touch gestures, axes, release displacement, multifinger, mouse -
    def test_f03_horizontal_swipe_with_motion_or_release_displacement_does_not_tap_or_scroll(self):
        pygame.init()
        screen = pygame.display.set_mode((800, 480))
        with tempfile.TemporaryDirectory() as folder, patch("app.main.ROOT", folder):
            app = self._make_app()
            app.reader.play = Mock()
            dep_idx = next(i for i, p in enumerate(app.panes) if p.id == "departures")
            app.rot.pick(dep_idx)
            app.draw(screen, datetime(2026, 12, 16, 12, 0, tzinfo=app.tz))
            dep_pane = app.panes[dep_idx]
            clock_x = app.clock_rect.centerx / 800
            clock_y = app.clock_rect.centery / 480

            # Horizontal swipe with motion events starting on clock.
            app.handle_event(pygame.event.Event(pygame.FINGERDOWN, touch_id=1, finger_id=1, x=clock_x, y=clock_y))
            app.handle_event(pygame.event.Event(
                pygame.FINGERMOTION, touch_id=1, finger_id=1, x=clock_x + 0.25, y=clock_y + 0.01, dx=0.25, dy=0.01
            ))
            app.handle_event(pygame.event.Event(
                pygame.FINGERUP, touch_id=1, finger_id=1, x=clock_x + 0.25, y=clock_y + 0.01
            ))
            app.reader.play.assert_not_called()
            self.assertEqual(dep_pane._scroll, 0.0)

            # Horizontal swipe with release displacement only (no FINGERMOTION).
            app.handle_event(pygame.event.Event(pygame.FINGERDOWN, touch_id=1, finger_id=2, x=clock_x, y=clock_y))
            app.handle_event(pygame.event.Event(pygame.FINGERUP, touch_id=1, finger_id=2, x=clock_x + 0.20, y=clock_y))
            app.reader.play.assert_not_called()
            self.assertEqual(dep_pane._scroll, 0.0)

    def test_f03_vertical_drag_scrolls_without_tapping_even_if_returned_to_start(self):
        pygame.init()
        screen = pygame.display.set_mode((800, 480))
        with tempfile.TemporaryDirectory() as folder, patch("app.main.ROOT", folder):
            app = self._make_app()
            app.reader.play = Mock()
            dep_idx = next(i for i, p in enumerate(app.panes) if p.id == "departures")
            app.rot.pick(dep_idx)
            app.draw(screen, datetime(2026, 12, 16, 12, 0, tzinfo=app.tz))
            dep_pane = app.panes[dep_idx]

            # Drag down then back up to start point over clock: must scroll, must not tap.
            cx = app.clock_rect.centerx / 800
            cy = app.clock_rect.centery / 480
            app.handle_event(pygame.event.Event(pygame.FINGERDOWN, touch_id=1, finger_id=3, x=cx, y=cy))
            app.handle_event(pygame.event.Event(pygame.FINGERMOTION, touch_id=1, finger_id=3, x=cx, y=cy + 0.15, dx=0.0, dy=0.15))
            app.handle_event(pygame.event.Event(pygame.FINGERMOTION, touch_id=1, finger_id=3, x=cx, y=cy, dx=0.0, dy=-0.15))
            self.assertGreater(dep_pane._scroll, 0)
            app.handle_event(pygame.event.Event(pygame.FINGERUP, touch_id=1, finger_id=3, x=cx, y=cy))
            app.reader.play.assert_not_called()

    def test_f03_second_finger_ignored_while_primary_finger_active(self):
        pygame.init()
        screen = pygame.display.set_mode((800, 480))
        with tempfile.TemporaryDirectory() as folder, patch("app.main.ROOT", folder):
            app = self._make_app()
            app.reader.play = Mock()
            app.rot.pick(2)
            app.draw(screen, datetime(2026, 12, 16, 12, 0, tzinfo=app.tz))
            dep_pane = app.panes[2]

            cx = app.clock_rect.centerx / 800
            cy = app.clock_rect.centery / 480
            tab0 = app.tab_rects[0].center

            # Primary finger touches down on clock.
            app.handle_event(pygame.event.Event(pygame.FINGERDOWN, touch_id=1, finger_id=1, x=cx, y=cy))
            # Secondary finger touches down on Weather tab, drags vertically, and lifts -> all ignored.
            app.handle_event(pygame.event.Event(pygame.FINGERDOWN, touch_id=1, finger_id=2, x=tab0[0] / 800, y=tab0[1] / 480))
            app.handle_event(pygame.event.Event(pygame.FINGERMOTION, touch_id=1, finger_id=2, x=tab0[0] / 800, y=0.6, dx=0.0, dy=-0.3))
            app.handle_event(pygame.event.Event(pygame.FINGERUP, touch_id=1, finger_id=2, x=tab0[0] / 800, y=tab0[1] / 480))
            self.assertEqual(app.rot.panes[app.rot.i].id, "departures")
            self.assertEqual(dep_pane._scroll, 0.0)
            app.reader.play.assert_not_called()

            # Primary finger lifts within tolerance -> triggers clock speech once.
            app.handle_event(pygame.event.Event(pygame.FINGERUP, touch_id=1, finger_id=1, x=cx + 0.005, y=cy))
            app.reader.play.assert_called_once()

    def test_f03_ordinary_mouse_and_duplicate_sdl_suppression_across_all_four_themes(self):
        pygame.init()
        screen = pygame.display.set_mode((800, 480))
        with tempfile.TemporaryDirectory() as folder, patch("app.main.ROOT", folder):
            app = self._make_app()
            app.reader.play = Mock()
            for skin in theme.SKINS:
                app.settings["skin"] = skin
                for lang in ("cs", "en"):
                    app.settings["lang"] = lang
                    app.rot.pick(0)  # weather
                    app.draw(screen, datetime(2026, 12, 16, 12, 0, tzinfo=app.tz))

                    # Ordinary mouse click on Departures tab works.
                    dep_tab = app.tab_rects[2].center
                    app.handle_event(pygame.event.Event(pygame.MOUSEBUTTONDOWN, button=1, pos=dep_tab, touch=False))
                    app.draw(screen, datetime(2026, 12, 16, 12, 0, 1, tzinfo=app.tz))
                    self.assertEqual(app._active_pane.id, "departures")

                    # Horizontal swipe over clock never triggers speech.
                    app.reader.play.reset_mock()
                    pt = app.clock_rect.center
                    app.handle_event(pygame.event.Event(pygame.FINGERDOWN, touch_id=1, finger_id=4, x=pt[0] / 800, y=pt[1] / 480))
                    app.handle_event(pygame.event.Event(pygame.FINGERUP, touch_id=1, finger_id=4, x=min(0.99, pt[0] / 800 + 0.2), y=pt[1] / 480))
                    app.reader.play.assert_not_called()

                    # Duplicate SDL synthetic mouse + native finger tap on clock fires once.
                    app.handle_event(pygame.event.Event(pygame.MOUSEBUTTONDOWN, button=1, pos=pt, touch=True))
                    app.handle_event(pygame.event.Event(pygame.FINGERDOWN, touch_id=1, finger_id=5, x=pt[0] / 800, y=pt[1] / 480))
                    app.handle_event(pygame.event.Event(pygame.FINGERUP, touch_id=1, finger_id=5, x=pt[0] / 800, y=pt[1] / 480))
                    app.reader.play.assert_called_once()

                    # Passive speaker indicator (present in Clear/Daylight/Large) never triggers speech.
                    if app.voice_rect.size != (0, 0):
                        app.reader.play.reset_mock()
                        app.handle_event(pygame.event.Event(pygame.MOUSEBUTTONDOWN, button=1, pos=app.voice_rect.center, touch=False))
                        app.reader.play.assert_not_called()

    # -- F04: reliable exit with queued trailing events ----------------------
    def test_f04_quit_escape_and_q_stop_batch_even_with_trailing_events(self):
        pygame.init()
        screen = pygame.display.set_mode((800, 480))
        with tempfile.TemporaryDirectory() as folder, patch("app.main.ROOT", folder):
            app = self._make_app()
            app.reader.play = Mock()
            app.rot.pick(0)
            app.draw(screen, datetime(2026, 12, 16, 12, 0, tzinfo=app.tz))
            clock_pt = app.clock_rect.center

            exit_events = [
                pygame.event.Event(pygame.QUIT),
                pygame.event.Event(pygame.KEYDOWN, key=pygame.K_ESCAPE),
                pygame.event.Event(pygame.KEYDOWN, key=pygame.K_q),
            ]
            for ev in exit_events:
                batch = [
                    ev,
                    pygame.event.Event(pygame.MOUSEMOTION, pos=(10, 10), rel=(1, 1), buttons=(0, 0, 0)),
                    pygame.event.Event(pygame.MOUSEBUTTONDOWN, button=1, pos=clock_pt, touch=False),
                ]
                self.assertFalse(app.process_events(batch))
                app.reader.play.assert_not_called()

    def test_f04_app_run_exits_reliably_when_quit_or_key_followed_by_motion(self):
        with tempfile.TemporaryDirectory() as folder, patch("app.main.ROOT", folder):
            for exit_ev in (
                pygame.event.Event(pygame.QUIT),
                pygame.event.Event(pygame.KEYDOWN, key=pygame.K_ESCAPE),
                pygame.event.Event(pygame.KEYDOWN, key=pygame.K_q),
            ):
                app = self._make_app()
                batches = [[
                    exit_ev,
                    pygame.event.Event(pygame.MOUSEMOTION, pos=(5, 5), rel=(1, 0), buttons=(0, 0, 0)),
                ]]
                with patch("app.main.pygame.event.get", side_effect=batches), \
                     patch.object(app, "draw") as draw_mock:
                    app.run(fullscreen=False, size=(800, 480))
                draw_mock.assert_not_called()

    # -- S02 hook: automatic vs manual navigation distinction ----------------
    def test_s02_hook_distinguishes_manual_and_automatic_navigation(self):
        pygame.init()
        screen = pygame.display.set_mode((800, 480))
        clock = FakeClock(0.0)
        with tempfile.TemporaryDirectory() as folder, patch("app.main.ROOT", folder):
            app = self._make_app(clock=clock, mock_pid=False)
            app.pid._feeds = {"mimoradnosti": [], "vyluky": []}
            transitions = []
            orig = app._on_pane_change

            def record(old_pane, new_pane, manual):
                transitions.append((old_pane.id, new_pane.id, manual))
                orig(old_pane, new_pane, manual)

            app._on_pane_change = record
            app.draw(screen, datetime(2026, 12, 16, 12, 0, tzinfo=app.tz))

            # Automatic dwell advance -> manual=False
            clock.advance(app.panes[0].dwell)
            app.draw(screen, datetime(2026, 12, 16, 12, 0, 25, tzinfo=app.tz))
            self.assertEqual(transitions[-1], ("weather", "pid", False))
            self.assertFalse(app._last_nav_manual)

            # Manual tab click -> manual=True
            app._hit(app.tab_rects[2].center)
            app.draw(screen, datetime(2026, 12, 16, 12, 0, 26, tzinfo=app.tz))
            self.assertEqual(transitions[-1], ("pid", "departures", True))
            self.assertTrue(app._last_nav_manual)

            # Manual keyboard navigation -> manual=True
            app.handle_event(pygame.event.Event(pygame.KEYDOWN, key=pygame.K_5))
            app.draw(screen, datetime(2026, 12, 16, 12, 0, 27, tzinfo=app.tz))
            self.assertEqual(transitions[-1], ("departures", "settings", True))
            self.assertTrue(app._last_nav_manual)

            # Automatic Settings idle exit -> manual=False
            clock.advance(60.0)
            app.draw(screen, datetime(2026, 12, 16, 12, 1, 27, tzinfo=app.tz))
            self.assertEqual(transitions[-1], ("settings", "weather", False))
            self.assertFalse(app._last_nav_manual)


if __name__ == "__main__":
    unittest.main()
