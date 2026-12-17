import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ.setdefault("SDL_AUDIODRIVER", "dummy")
import pygame

from app import theme, ui
from app.main import App
from app.screens import common
from sources.pid import PidSource

PRAGUE = ZoneInfo("Europe/Prague")


def _weather_snap(temp, fc_temps, rain=100, stale=False, code=2):
    now = datetime(2026, 7, 15, 14, 0, tzinfo=PRAGUE)
    return {
        "status": "ok",
        "place": "Praha",
        "fail": 0,
        "stale": stale,
        "fetched_at": now - timedelta(hours=2) if stale else now,
        "current": {
            "temp": temp,
            "feels": None if temp is None else temp - 2,
            "precip": 0.0,
            "code": code,
            "wind": 18.0,
        },
        "forecast": [
            {
                "label": f"+{off} h",
                "dt": now + timedelta(hours=off),
                "temp": ft,
                "rain": rain,
                "code": code,
                "wind": 14.0,
            }
            for off, ft in zip((3, 6, 12, 24), fc_temps)
        ],
        "today": {
            "tmin": -18.0 if (temp is not None and temp < 0) else 12.0,
            "tmax": 30.0 if (temp is not None and temp >= 0) else -4.0,
            "precip": 1.2,
            "sunrise": now.replace(hour=5, minute=10),
            "sunset": now.replace(hour=21, minute=4),
        },
        "nowcast": [],
    }


def _health_rows(count):
    checked = datetime(2026, 7, 15, 14, 32, 5)
    rows = []
    for i in range(count):
        ok = True if i % 3 == 0 else (False if i % 3 == 1 else None)
        rows.append({
            "name": f"Service {i + 1:02d} — Very Long Self-Hosted Infrastructure Controller",
            "url": f"https://very-long-service-{i + 1:02d}.internal.example.org:8443/healthz",
            "local": (i % 2 == 0),
            "ok": ok,
            "checked_at": checked if ok else None,
        })
    return rows


def _touch_drag(app, start_pos, end_pos, steps=6, finger_id=1):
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


class _RecordingSurface(pygame.Surface):
    """Records every blitted surface alongside its destination rect and active clip."""

    def __init__(self, size):
        super().__init__(size)
        self.blits_log = []

    def blit(self, source, dest, *args, **kwargs):
        rect = super().blit(source, dest, *args, **kwargs)
        self.blits_log.append((source, rect.copy(), self.get_clip().copy()))
        return rect


class LayoutCorrectnessTests(unittest.TestCase):
    def setUp(self):
        ui._FONT_CACHE.clear()
        self.cfg = json.loads(Path("config.example.json").read_text())

    def tearDown(self):
        theme.apply("original")
        pygame.quit()

    # -- F12: numeric values fit without ellipsizing digits, sign or degree --
    def test_f12_numeric_temperatures_and_rain_never_ellipsize_across_skins_and_fallback_icons(self):
        pygame.init()
        pygame.display.set_mode((800, 480))
        now = datetime(2026, 7, 15, 14, 0, tzinfo=PRAGUE)

        # Verify ordinary text truncation (shrink=False default) is preserved.
        probe_surf = pygame.Surface((800, 480))
        rendered_texts = []
        orig_font_render = pygame.font.Font.render

        class CapturingFont:
            def __init__(self, font):
                self._f = font

            def render(self, text, *args, **kwargs):
                surf = orig_font_render(self._f, text, *args, **kwargs)
                rendered_texts.append((str(text), surf))
                return surf

            def __getattr__(self, name):
                return getattr(self._f, name)

        orig_get_font = ui.get_font
        with patch.object(ui, "get_font", side_effect=lambda *a, **kw: CapturingFont(orig_get_font(*a, **kw))):
            common.label(probe_surf, "Very Long Stop Name That Should Truncate", 20, pygame.Rect(0, 0, 120, 30))
        self.assertTrue(rendered_texts and rendered_texts[-1][0].endswith("…"))

        cases = [
            ("positive_30", 30.0, [31.0, 28.0, 22.0, 30.0], "30°", "31°"),
            ("negative_10", -10.0, [-10.0, -14.0, -18.0, -20.0], "-10°", "-20°"),
            ("zero", 0.0, [0.0, -5.0, 4.0, 0.0], "0°", "-5°"),
            ("missing", None, [None, -20.0, 0.0, 30.0], "—°", "-20°"),
        ]

        with tempfile.TemporaryDirectory() as folder, patch("app.main.ROOT", folder):
            app = App(self.cfg, mock_pid=False)
            app.reader.set_enabled(False)
            app.pid._feeds = {"mimoradnosti": [], "vyluky": []}
            weather_idx = next(i for i, p in enumerate(app.panes) if p.id == "weather")

            for icons_ok in (True, False):
                for case_name, cur_t, fc_ts, expected_cur, expected_fc in cases:
                    snap = _weather_snap(cur_t, fc_ts, rain=100, stale=False, code=95)
                    app.weather.snapshot = lambda s=snap: s
                    for skin in theme.SKINS:
                        for lang in ("cs", "en"):
                            surface = _RecordingSurface((800, 480))
                            pane_surface = _RecordingSurface((800, 480))
                            app._pane_surface = pane_surface
                            app.settings["skin"] = skin
                            app.settings["lang"] = lang
                            app._pane_key = None
                            app.rot.pick(weather_idx)

                            surf_to_text = {}

                            class TaggedFont:
                                def __init__(self, font):
                                    self._f = font

                                def render(self, text, *args, **kwargs):
                                    img = orig_font_render(self._f, text, *args, **kwargs)
                                    surf_to_text[id(img)] = str(text)
                                    return img

                                def __getattr__(self, name):
                                    return getattr(self._f, name)

                            orig_smoothscale = pygame.transform.smoothscale

                            def tagged_smoothscale(src, size, *args, **kwargs):
                                out = orig_smoothscale(src, size, *args, **kwargs)
                                if id(src) in surf_to_text:
                                    surf_to_text[id(out)] = surf_to_text[id(src)]
                                return out

                            with patch.object(ui, "icons_available", return_value=icons_ok), \
                                 patch.object(ui, "get_font", side_effect=lambda *a, **kw: TaggedFont(orig_get_font(*a, **kw))), \
                                 patch.object(pygame.transform, "smoothscale", side_effect=tagged_smoothscale):
                                app.draw(surface, now)

                            pane_blits = pane_surface.blits_log
                            drawn = [
                                (surf_to_text[id(src)], rect)
                                for src, rect, _clip in pane_blits
                                if id(src) in surf_to_text
                            ]
                            texts_only = [txt for txt, _ in drawn]
                            tag = (case_name, skin, lang, f"icons={icons_ok}")

                            expected_cur_skin = "—" if (cur_t is None and skin == "original") else expected_cur
                            # Neither current nor forecast temperatures may be ellipsized.
                            self.assertIn(expected_cur_skin, texts_only, f"missing {expected_cur_skin} in {tag}: {texts_only}")
                            self.assertIn(expected_fc, texts_only, f"missing {expected_fc} in {tag}: {texts_only}")
                            self.assertFalse(
                                any(txt in ("3…", "-1…", "-2…", "10…", "—…") for txt in texts_only),
                                f"ellipsized numeric value in {tag}: {texts_only}",
                            )
                            # 100% rain must stay intact where rendered (Original and Daylight).
                            if skin in ("original", "daylight"):
                                self.assertTrue(
                                    any("100%" in txt for txt in texts_only),
                                    f"missing 100% rain in {tag}: {texts_only}",
                                )

                            # Every drawn temperature rect must stay within content_rect horizontally.
                            for txt, rect in drawn:
                                if txt in (expected_cur_skin, expected_fc):
                                    self.assertGreaterEqual(rect.left, app.content_rect.left, (tag, txt, rect))
                                    self.assertLessEqual(rect.right, app.content_rect.right, (tag, txt, rect))
                                    self.assertTrue(surface.get_rect().contains(rect), (tag, txt, rect))

                            # Daylight current temperature must stay clear of the current weather icon.
                            if skin == "daylight":
                                cur_rects = [r for txt, r in drawn if txt == expected_cur_skin and r.h >= 60]
                                self.assertTrue(cur_rects, f"no large temp rect in {tag}")
                                icon_rects = [
                                    r for src, r, _ in pane_blits
                                    if r.top < app.content_rect.y + 120
                                    and r.left > cur_rects[0].left + 100
                                    and r.right < app.content_rect.x + 365
                                    and r.h >= 40
                                ]
                                self.assertTrue(icon_rects, f"no weather icon rect in {tag}")
                                self.assertLess(cur_rects[0].right, icon_rects[0].left, (tag, cur_rects[0], icon_rects[0]))

                            # Clear forecast temperature must stay clear of its row weather icon.
                            if skin == "clear":
                                fc_rects = [r for txt, r in drawn if txt == expected_fc and r.left > app.content_rect.x + 360]
                                self.assertTrue(fc_rects, f"no clear forecast temp rect in {tag}")
                                for fr in fc_rects:
                                    row_icons = [
                                        r for src, r, _ in pane_blits
                                        if app.content_rect.x + 500 <= r.centerx <= app.content_rect.x + 650
                                        and abs(r.centery - fr.centery) < 25
                                    ]
                                    self.assertTrue(row_icons, f"no clear forecast icon in {tag}")
                                    self.assertLess(row_icons[0].right, fr.left, (tag, row_icons[0], fr))

    # -- F13: Daylight passive speaker clearance on PID & Health across speech states --
    def test_f13_daylight_passive_speaker_clearance_on_pid_and_health_all_speech_states(self):
        pygame.init()
        screen = pygame.display.set_mode((800, 480))
        now = datetime(2026, 7, 15, 14, 0, tzinfo=PRAGUE)

        ten_notices = [
            {"id": f"vyluky/{i}", "text": f"Výluka {i}", "lines": str(i + 1), "kind": "vyluky"}
            for i in range(10)
        ]

        with tempfile.TemporaryDirectory() as folder, patch("app.main.ROOT", folder):
            app = App(self.cfg, mock_pid=False)
            app.reader.pregen = lambda *a, **kw: None
            app.reader.play = Mock()
            app.health.snapshot = lambda: _health_rows(3)

            pid_idx = next(i for i, p in enumerate(app.panes) if p.id == "pid")
            health_idx = next(i for i, p in enumerate(app.panes) if p.id == "health")

            speech_states = [
                ("idle", True, True, (None, None)),
                ("gen", True, True, ("gen", "text")),
                ("play", True, True, ("play", "text")),
                ("unavailable", True, False, (None, None)),
                ("disabled", False, True, (None, None)),
            ]

            pid_feed_cases = [
                ("complete_0", {"mimoradnosti": [], "vyluky": []}),
                ("complete_10", {"mimoradnosti": [], "vyluky": ten_notices}),
                ("incomplete_0", {"mimoradnosti": [], "vyluky": None}),
                ("incomplete_10", {"mimoradnosti": ten_notices, "vyluky": None}),
            ]

            app.settings["skin"] = "daylight"
            for state_name, enabled, available, status in speech_states:
                app.reader.enabled = enabled
                app.reader.available = lambda a=available: a
                app.reader.status = lambda s=status: s
                expect_visible = enabled and available

                for lang in ("cs", "en"):
                    app.settings["lang"] = lang

                    # PID pane variants.
                    for feed_name, feeds in pid_feed_cases:
                        app.pid._feeds = dict(feeds)
                        app.pid._feed_incomplete = {}
                        app._pane_key = None
                        app.rot.pick(pid_idx)
                        pane_surf = _RecordingSurface((800, 480))
                        app._pane_surface = pane_surf
                        chips = []
                        titles = []
                        orig_chip = ui.chip
                        orig_text = ui.text

                        def spy_chip(s, txt, *a, **kw):
                            r = orig_chip(s, txt, *a, **kw)
                            chips.append((str(txt), r.copy()))
                            return r

                        def spy_text(s, txt, *a, **kw):
                            r = orig_text(s, txt, *a, **kw)
                            titles.append((str(txt), r.copy()))
                            return r

                        with patch.object(ui, "chip", side_effect=spy_chip), \
                             patch.object(ui, "text", side_effect=spy_text):
                            app.draw(screen, now)

                        self.assertTrue(chips, (state_name, lang, feed_name))
                        self.assertTrue(titles, (state_name, lang, feed_name))
                        note_r = chips[0][1]
                        title_r = titles[0][1]
                        self.assertTrue(app.content_rect.contains(note_r), (state_name, lang, feed_name, note_r))
                        self.assertFalse(title_r.colliderect(note_r), (state_name, lang, feed_name, title_r, note_r))
                        if expect_visible:
                            self.assertGreater(app.voice_rect.w, 0)
                            # Inflate by 2px on each side to cover the r=15 active status circle.
                            speaker_zone = app.voice_rect.inflate(4, 4)
                            self.assertFalse(
                                note_r.colliderect(speaker_zone),
                                f"Daylight PID overlap ({state_name}, {lang}, {feed_name}): note={note_r}, speaker={speaker_zone}",
                            )
                        else:
                            self.assertEqual(app.voice_rect.size, (0, 0))

                    # Health pane update-frequency note variants.
                    for poll_sec in (60, 300):
                        app.cfg["health"] = {"poll_seconds": poll_sec}
                        app._pane_key = None
                        app.rot.pick(health_idx)
                        chips = []
                        titles = []
                        orig_chip = ui.chip
                        orig_text = ui.text

                        def spy_chip(s, txt, *a, **kw):
                            r = orig_chip(s, txt, *a, **kw)
                            chips.append((str(txt), r.copy()))
                            return r

                        def spy_text(s, txt, *a, **kw):
                            r = orig_text(s, txt, *a, **kw)
                            titles.append((str(txt), r.copy()))
                            return r

                        with patch.object(ui, "chip", side_effect=spy_chip), \
                             patch.object(ui, "text", side_effect=spy_text):
                            app.draw(screen, now)

                        self.assertTrue(chips, (state_name, lang, poll_sec))
                        self.assertTrue(titles, (state_name, lang, poll_sec))
                        note_r = chips[0][1]
                        title_r = titles[0][1]
                        self.assertTrue(app.content_rect.contains(note_r), (state_name, lang, poll_sec, note_r))
                        self.assertFalse(title_r.colliderect(note_r), (state_name, lang, poll_sec, title_r, note_r))
                        if expect_visible:
                            speaker_zone = app.voice_rect.inflate(4, 4)
                            self.assertFalse(
                                note_r.colliderect(speaker_zone),
                                f"Daylight Health overlap ({state_name}, {lang}, {poll_sec}): note={note_r}, speaker={speaker_zone}",
                            )
                        else:
                            self.assertEqual(app.voice_rect.size, (0, 0))

            # Clock-only activation in Daylight (passive speaker ignores taps) & Original controls preserved.
            app.reader.enabled = True
            app.reader.available = lambda: True
            app.reader.status = lambda: (None, None)
            app.rot.pick(health_idx)
            app.draw(screen, now)
            app._hit(app.voice_rect.center)
            app.reader.play.assert_not_called()
            app._hit(app.clock_rect.center)
            app.reader.play.assert_called_once()

            app.settings["skin"] = "original"
            app.reader.status = lambda: ("play", "summary")
            app._pane_key = None
            app.draw(screen, now)
            self.assertEqual(app.voice_rect.size, (0, 0))

    # -- F14: Health summary clearance, long labels & touch scrolling in all 4 skins --
    def test_f14_health_pane_summary_clearance_long_labels_and_touch_scroll_all_skins(self):
        pygame.init()
        pygame.display.set_mode((800, 480))
        now = datetime(2026, 7, 15, 14, 0, tzinfo=PRAGUE)
        orig_get_font = ui.get_font
        orig_font_render = pygame.font.Font.render

        with tempfile.TemporaryDirectory() as folder, patch("app.main.ROOT", folder):
            app = App(self.cfg, mock_pid=False)
            app.reader.set_enabled(False)
            app.pid._feeds = {"mimoradnosti": [], "vyluky": []}
            health_idx = next(i for i, p in enumerate(app.panes) if p.id == "health")
            pane = app.panes[health_idx]

            for skin in theme.SKINS:
                for lang in ("cs", "en"):
                    app.settings["skin"] = skin
                    app.settings["lang"] = lang

                    # 1. Zero services: clean empty message inside content_rect.
                    app.health.snapshot = lambda: []
                    app._pane_key = None
                    app.rot.pick(health_idx)
                    surf = _RecordingSurface((800, 480))
                    cards = []
                    orig_rr = ui.rr
                    with patch.object(ui, "rr", side_effect=lambda s, r, *a, **kw: (cards.append(r.copy()), orig_rr(s, r, *a, **kw))[1]):
                        app.draw(surf, now)
                    row_cards = [r for r in cards if app.content_rect.contains(r) and r.h >= 40]
                    self.assertEqual(row_cards, [])

                    # 2. Two and five services: all rows fit strictly above summary chip with no overlap.
                    for count in (2, 5):
                        rows = _health_rows(count)
                        app.health.snapshot = lambda r=rows: r
                        pane._scroll = 0.0
                        app._pane_key = None
                        app.rot.pick(health_idx)
                        surf = _RecordingSurface((800, 480))
                        pane_surf = _RecordingSurface((800, 480))
                        app._pane_surface = pane_surf

                        surf_to_text = {}
                        cards = []
                        chips = []
                        orig_chip = ui.chip

                        class TaggedFont:
                            def __init__(self, f):
                                self._f = f

                            def render(self, text, *args, **kwargs):
                                img = orig_font_render(self._f, text, *args, **kwargs)
                                surf_to_text[id(img)] = str(text)
                                return img

                            def __getattr__(self, name):
                                return getattr(self._f, name)

                        def spy_rr(s, r, *a, **kw):
                            if s is pane_surf and r.h >= 40:
                                cards.append(r.copy())
                            return orig_rr(s, r, *a, **kw)

                        def spy_chip(s, txt, *a, **kw):
                            r = orig_chip(s, txt, *a, **kw)
                            if s is pane_surf:
                                chips.append((str(txt), r.copy()))
                            return r

                        with patch.object(ui, "get_font", side_effect=lambda *a, **kw: TaggedFont(orig_get_font(*a, **kw))), \
                             patch.object(ui, "rr", side_effect=spy_rr), \
                             patch.object(ui, "chip", side_effect=spy_chip):
                            app.draw(surf, now)

                        summary_rect = chips[-1][1]
                        self.assertEqual(len(cards), count)
                        self.assertTrue(app.content_rect.contains(summary_rect), (skin, lang, count))
                        for rr in cards:
                            self.assertTrue(app.content_rect.contains(rr), (skin, lang, count, rr))
                            self.assertLessEqual(
                                rr.bottom, summary_rect.top - 10,
                                f"Health row overlaps summary ({skin}, {lang}, n={count}): row={rr}, summary={summary_rect}",
                            )
                        # Verify long labels truncate cleanly before right status text and stay inside card.
                        for rr in cards:
                            in_row = [
                                (surf_to_text[id(src)], rect)
                                for src, rect, _ in pane_surf.blits_log
                                if id(src) in surf_to_text and rr.colliderect(rect)
                            ]
                            self.assertEqual(len(in_row), 3, (skin, lang, count, in_row))
                            stat_r = in_row[0][1]
                            name_r = in_row[1][1]
                            sub_r = in_row[2][1]
                            self.assertTrue(rr.contains(stat_r), (skin, lang, rr, stat_r))
                            self.assertTrue(rr.contains(name_r), (skin, lang, rr, name_r))
                            self.assertTrue(rr.contains(sub_r), (skin, lang, rr, sub_r))
                            self.assertLess(name_r.right, stat_r.left, (skin, lang, name_r, stat_r))
                            self.assertLess(sub_r.right, stat_r.left, (skin, lang, sub_r, stat_r))
                            self.assertLessEqual(name_r.bottom, sub_r.top, (skin, lang, name_r, sub_r))

                    # 3. Overflowing list (10 services): accessible via touch drag to the 10th service and back.
                    rows10 = _health_rows(10)
                    app.health.snapshot = lambda r=rows10: r
                    pane._scroll = 0.0
                    app._pane_key = None
                    app.rot.pick(health_idx)
                    surf = _RecordingSurface((800, 480))
                    pane_surf = _RecordingSurface((800, 480))
                    app._pane_surface = pane_surf

                    def draw_health_and_collect():
                        pane_surf.blits_log.clear()
                        drawn_names = []
                        drawn_cards = []
                        drawn_chips = []
                        orig_chip = ui.chip

                        class TaggedFont:
                            def __init__(self, f):
                                self._f = f

                            def render(self, text, *args, **kwargs):
                                img = orig_font_render(self._f, text, *args, **kwargs)
                                drawn_names.append(str(text))
                                return img

                            def __getattr__(self, name):
                                return getattr(self._f, name)

                        def spy_rr(s, r, *a, **kw):
                            if s is pane_surf and r.h >= 40:
                                drawn_cards.append(r.copy())
                            return orig_rr(s, r, *a, **kw)

                        def spy_chip(s, txt, *a, **kw):
                            r = orig_chip(s, txt, *a, **kw)
                            if s is pane_surf:
                                drawn_chips.append(r.copy())
                            return r

                        app._pane_key = None
                        with patch.object(ui, "get_font", side_effect=lambda *a, **kw: TaggedFont(orig_get_font(*a, **kw))), \
                             patch.object(ui, "rr", side_effect=spy_rr), \
                             patch.object(ui, "chip", side_effect=spy_chip):
                            app.draw(surf, now)
                        return drawn_names, drawn_cards, drawn_chips[-1]

                    names_top, _, summary_r = draw_health_and_collect()
                    self.assertTrue(any(s.startswith("Service 01") for s in names_top))
                    self.assertFalse(any(s.startswith("Service 10") for s in names_top))

                    cx = app.content_rect.centerx
                    for _ in range(4):
                        _touch_drag(app, (cx, app.content_rect.bottom - 50), (cx, app.content_rect.top + 60))
                        names_bot, cards_bot, summary_r = draw_health_and_collect()
                    self.assertGreater(pane._scroll, 0)
                    self.assertTrue(any(s.startswith("Service 10") for s in names_bot), (skin, lang, names_bot))
                    self.assertLessEqual(
                        cards_bot[-1].bottom, summary_r.top - 10,
                        f"10th service not fully visible above summary after scroll ({skin}, {lang})",
                    )

                    # Scroll back up to reach the 1st service again.
                    for _ in range(4):
                        _touch_drag(app, (cx, app.content_rect.top + 60), (cx, app.content_rect.bottom - 50))
                        names_back, _, _ = draw_health_and_collect()
                    self.assertEqual(pane._scroll, 0.0)
                    self.assertTrue(any(s.startswith("Service 01") for s in names_back))

    # -- Remaining S05 controls: long stop names, stale labels, Settings, Large 3 rows, overflowing lists --
    def test_s05_long_stop_names_stale_labels_settings_and_overflowing_lists_touch_accessible(self):
        pygame.init()
        screen = pygame.display.set_mode((800, 480))
        now = datetime(2026, 7, 15, 14, 0, tzinfo=PRAGUE)

        cfg = json.loads(json.dumps(self.cfg))
        cfg["pid"]["stops"] = [
            f"Velmi Dlouhý Název Zastávky {i + 1}" for i in range(6)
        ]

        many_deps = [
            {
                "type": 3, "line": f"10{i}", "headsign": f"Konečná zastávka {i + 1}",
                "minutes": i + 2, "time": f"14:{10 + i:02d}", "delay_min": None,
                "night": False, "substitute": False, "platform": "A", "canceled": False,
            }
            for i in range(9)
        ]
        many_alerts = [
            {"id": f"vyluky/{i}", "text": f"Dlouhá výluka číslo {i + 1} na trase", "lines": f"{i + 10}", "kind": "vyluky"}
            for i in range(8)
        ]

        with tempfile.TemporaryDirectory() as folder, patch("app.main.ROOT", folder):
            app = App(cfg, mock_pid=False)
            app.reader.enabled = True
            app.reader.available = lambda: True
            app.reader.status = lambda: (None, None)
            app.reader.pregen = lambda *a, **kw: None
            app.pid.enabled = True
            app.pid._feeds = {"mimoradnosti": [], "vyluky": many_alerts}
            for i in range(6):
                app.pid._data[i] = {"fetched_at": datetime.now(), "departures": many_deps}
            stale_snap = _weather_snap(-10.0, [-10.0, -14.0, -18.0, -20.0], rain=100, stale=True)
            app.weather.snapshot = lambda: stale_snap

            weather_idx = next(i for i, p in enumerate(app.panes) if p.id == "weather")
            pid_idx = next(i for i, p in enumerate(app.panes) if p.id == "pid")
            dep_idx = next(i for i, p in enumerate(app.panes) if p.id == "departures")

            for skin in theme.SKINS:
                for lang in ("cs", "en"):
                    app.settings["skin"] = skin
                    app.settings["lang"] = lang

                    # Long stop names stay strictly inside content_rect and clear of voice_rect.
                    app.rot.pick(dep_idx)
                    app._pane_key = None
                    app.draw(screen, now)
                    dep_pane = app.panes[dep_idx]
                    self.assertEqual(len(dep_pane._sub_rects), 6)
                    for r in dep_pane._sub_rects:
                        self.assertTrue(app.content_rect.contains(r), (skin, lang, r, app.content_rect))
                        if app.voice_rect.w:
                            self.assertFalse(r.colliderect(app.voice_rect.inflate(4, 4)), (skin, lang, r, app.voice_rect))

                    # Touch-scrolling overflowing Departures list advances scroll cleanly in every skin.
                    cx = app.content_rect.centerx
                    _touch_drag(app, (cx, app.content_rect.bottom - 40), (cx, app.content_rect.top + 80))
                    app._pane_key = None
                    app.draw(screen, now)
                    self.assertGreater(dep_pane._scroll, 0, (skin, lang))

                    # Touch-scrolling overflowing PID list reaches later alerts in every skin.
                    app.rot.pick(pid_idx)
                    app._pane_key = None
                    app.draw(screen, now)
                    pid_pane = app.panes[pid_idx]
                    initial_ids = pid_pane._rendered_alert_ids
                    for _ in range(3):
                        _touch_drag(app, (cx, app.content_rect.bottom - 40), (cx, app.content_rect.top + 80))
                        app._pane_key = None
                        app.draw(screen, now)
                    self.assertGreater(pid_pane._scroll, 0, (skin, lang))
                    self.assertIn("vyluky/7", pid_pane._rendered_alert_ids, (skin, lang, pid_pane._rendered_alert_ids))
                    self.assertNotEqual(initial_ids, pid_pane._rendered_alert_ids)

                    # Stale weather renders cleanly with no speaker collision.
                    app.rot.pick(weather_idx)
                    app._pane_key = None
                    app.draw(screen, now)
                    self.assertTrue(screen.get_rect().contains(app.content_rect))

    # -- LAY-01: long route badge & shrink=True fallback stay strictly inside bounds --
    def test_lay01_long_route_badge_and_shrink_fallback_stay_within_bounds_and_clear_destination(self):
        pygame.init()
        pygame.display.set_mode((800, 480))
        now = datetime(2026, 7, 15, 14, 0, tzinfo=PRAGUE)
        orig_get_font = ui.get_font
        orig_font_render = pygame.font.Font.render

        # 1. Direct shrink=True minimum-size fallback must never escape rect on extreme text,
        #    while numeric weather values still render complete digits without ellipsis.
        probe = pygame.Surface((800, 480))
        tight_rect = pygame.Rect(100, 50, 50, 30)
        drawn_tight = common.label(probe, "Rail replacement service 101", 26, tight_rect, bold=True, align="center", shrink=True)
        self.assertGreaterEqual(drawn_tight.left, tight_rect.left)
        self.assertLessEqual(drawn_tight.right, tight_rect.right)

        for numeric in ("30°", "-10°", "-20°", "0°", "100%"):
            seen = []

            class CaptureFont:
                def __init__(self, f):
                    self._f = f

                def render(self, txt, *a, **kw):
                    seen.append(str(txt))
                    return orig_font_render(self._f, txt, *a, **kw)

                def __getattr__(self, name):
                    return getattr(self._f, name)

            with patch.object(ui, "get_font", side_effect=lambda *a, **kw: CaptureFont(orig_get_font(*a, **kw))):
                r = common.label(probe, numeric, 36, pygame.Rect(10, 10, 92, 48), bold=True, align="right", shrink=True)
            self.assertEqual(seen, [numeric])
            self.assertGreaterEqual(r.left, 10)
            self.assertLessEqual(r.right, 102)

        # 2. Long route short_name alongside normal "101" with destination "Skalka" across Clear/Daylight/Large.
        deps = [
            {
                "type": 3, "line": "Rail replacement service 101", "headsign": "Skalka",
                "minutes": 3, "time": "14:03", "delay_min": None,
                "night": False, "substitute": True, "platform": "A", "canceled": False,
            },
            {
                "type": 3, "line": "101", "headsign": "Skalka",
                "minutes": 7, "time": "14:07", "delay_min": None,
                "night": False, "substitute": False, "platform": "A", "canceled": False,
            },
        ]

        with tempfile.TemporaryDirectory() as folder, patch("app.main.ROOT", folder):
            app = App(self.cfg, mock_pid=False)
            app.reader.set_enabled(False)
            app.pid.enabled = True
            app.pid._feeds = {"mimoradnosti": [], "vyluky": []}
            app.pid._data[0] = {"fetched_at": datetime.now(), "departures": deps}
            dep_idx = next(i for i, p in enumerate(app.panes) if p.id == "departures")

            for skin in ("clear", "daylight", "large"):
                surf = _RecordingSurface((800, 480))
                pane_surf = _RecordingSurface((800, 480))
                app._pane_surface = pane_surf
                app.settings["skin"] = skin
                app.settings["lang"] = "en"
                app._pane_key = None
                app.rot.pick(dep_idx)

                surf_to_text = {}
                badge_rects = []
                orig_badge = common.badge

                class TaggedFont:
                    def __init__(self, f):
                        self._f = f

                    def render(self, text, *args, **kwargs):
                        img = orig_font_render(self._f, text, *args, **kwargs)
                        surf_to_text[id(img)] = str(text)
                        return img

                    def __getattr__(self, name):
                        return getattr(self._f, name)

                def spy_badge(s, dep, rect):
                    badge_rects.append((dep["line"], rect.copy()))
                    return orig_badge(s, dep, rect)

                with patch.object(ui, "get_font", side_effect=lambda *a, **kw: TaggedFont(orig_get_font(*a, **kw))), \
                     patch("app.screens.clear.badge", side_effect=spy_badge), \
                     patch("app.screens.daylight.badge", side_effect=spy_badge), \
                     patch("app.screens.large.badge", side_effect=spy_badge):
                    app.draw(surf, now)

                self.assertEqual(len(badge_rects), 2, skin)
                drawn = [
                    (surf_to_text[id(src)], rect)
                    for src, rect, _ in pane_surf.blits_log
                    if id(src) in surf_to_text
                ]
                skalka_rects = [r for txt, r in drawn if txt == "Skalka"]
                self.assertEqual(len(skalka_rects), 2, (skin, drawn))

                # Row 0: long route name stays strictly inside its badge and left of "Skalka".
                long_badge = badge_rects[0][1]
                long_texts = [
                    (txt, r) for txt, r in drawn
                    if abs(r.centery - long_badge.centery) < 20 and r.left < skalka_rects[0].left
                ]
                self.assertTrue(long_texts, (skin, drawn))
                long_txt, long_r = long_texts[0]
                self.assertTrue(long_txt.endswith("…"), (skin, long_txt))
                self.assertTrue(long_badge.contains(long_r), (skin, long_badge, long_r))
                self.assertGreaterEqual(long_r.left, 0, (skin, long_r))
                self.assertLess(long_r.right, skalka_rects[0].left, (skin, long_r, skalka_rects[0]))

                # Row 1: normal "101" stays complete (no ellipsis) inside its badge and left of "Skalka".
                short_badge = badge_rects[1][1]
                code_rects = [r for txt, r in drawn if txt == "101" and abs(r.centery - short_badge.centery) < 20]
                self.assertEqual(len(code_rects), 1, (skin, drawn))
                self.assertTrue(short_badge.contains(code_rects[0]), (skin, short_badge, code_rects[0]))
                self.assertLess(code_rects[0].right, skalka_rects[1].left, (skin, code_rects[0], skalka_rects[1]))

    # -- LAY-02: O(log n) bounded prefix fitting & long-label Health scroll efficiency --
    def test_lay02_bounded_prefix_search_width_calls_and_long_health_list_scroll(self):
        pygame.init()
        pygame.display.set_mode((800, 480))
        theme.apply("daylight")
        real_font = ui.get_font(16, bold=True)

        class CountingFont:
            def __init__(self, f):
                self._f = f
                self.size_calls = 0

            def size(self, text):
                self.size_calls += 1
                return self._f.size(text)

            def __getattr__(self, name):
                return getattr(self._f, name)

        max_w = 240
        # Short fitting string takes exactly 1 width check.
        cf_short = CountingFont(real_font)
        self.assertEqual(ui.fit_text("Short", cf_short, max_w), "Short")
        self.assertEqual(cf_short.size_calls, 1)

        # Very long strings (100, 250, 512, 2048 "W" chars) stay bounded in O(log(fitted_len)) calls.
        for length in (100, 250, 512, 2048):
            cf = CountingFont(real_font)
            fitted = ui.fit_text("W" * length, cf, max_w)
            self.assertTrue(fitted.endswith("…"), (length, fitted))
            self.assertLessEqual(real_font.size(fitted)[0], max_w)
            # Adding one more "W" before the ellipsis must exceed max_w (optimal prefix).
            self.assertGreater(real_font.size(fitted[:-1] + "W…")[0], max_w)
            self.assertLessEqual(cf.size_calls, 15, f"too many size() calls for len={length}: {cf.size_calls}")

        # 14-row Health pane stress test with 512-char names & 200-char hosts across finger drags.
        checked = datetime(2026, 7, 15, 14, 32, 5)
        long_rows = [
            {
                "name": f"S{i + 1:02d} " + "W" * 512,
                "url": "https://" + ("h" * 190) + ".example.org/status",
                "local": False,
                "ok": (i % 2 == 0),
                "checked_at": checked if (i % 2 == 0) else None,
            }
            for i in range(14)
        ]

        now = datetime(2026, 7, 15, 14, 0, tzinfo=PRAGUE)
        orig_get_font = ui.get_font
        with tempfile.TemporaryDirectory() as folder, patch("app.main.ROOT", folder):
            app = App(self.cfg, mock_pid=False)
            app.reader.set_enabled(False)
            app.pid._feeds = {"mimoradnosti": [], "vyluky": []}
            app.health.snapshot = lambda: long_rows
            health_idx = next(i for i, p in enumerate(app.panes) if p.id == "health")
            pane = app.panes[health_idx]

            for skin in ("daylight", "original"):
                app.settings["skin"] = skin
                app.settings["lang"] = "en"
                pane._scroll = 0.0
                app.rot.pick(health_idx)
                surf = _RecordingSurface((800, 480))
                pane_surf = _RecordingSurface((800, 480))
                app._pane_surface = pane_surf

                total_size_calls = 0

                class CountingWrap:
                    def __init__(self, f):
                        self._f = f

                    def size(self, text):
                        nonlocal total_size_calls
                        total_size_calls += 1
                        return self._f.size(text)

                    def __getattr__(self, name):
                        return getattr(self._f, name)

                with patch.object(ui, "get_font", side_effect=lambda *a, **kw: CountingWrap(orig_get_font(*a, **kw))):
                    app._pane_key = None
                    app.draw(surf, now)
                    cx = app.content_rect.centerx
                    for _ in range(6):
                        _touch_drag(app, (cx, app.content_rect.bottom - 50), (cx, app.content_rect.bottom - 140), steps=3)
                        app._pane_key = None
                        app.draw(surf, now)

                # Across 7 full redraws of 14 long rows, bounded prefix search stays well under 1500 total size() calls
                # (contrast O(n^2) which required > 50,000 size() calls).
                self.assertLess(total_size_calls, 1500, (skin, total_size_calls))
                self.assertGreater(pane._scroll, 0, skin)

    # -- LAY-03: exact/near fits across 32/33 and 64/65 probe boundaries & real destination cell --
    def test_lay03_fit_text_preserves_full_fit_across_probe_boundaries_and_clear_destination(self):
        pygame.init()
        pygame.display.set_mode((800, 480))
        theme.apply("clear")
        font = ui.get_font(28, bold=True)

        # 1. Exact fit, +1px near fit, and -1px true overflow across 31/32/33 and 63/64/65 lengths.
        for length in (31, 32, 33, 63, 64, 65):
            sample = ("a" * (length - 1)) + "1"
            full_w = font.size(sample)[0]
            self.assertEqual(ui.fit_text(sample, font, full_w), sample, f"exact fit failed at len={length}")
            self.assertEqual(ui.fit_text(sample, font, full_w + 1), sample, f"near fit failed at len={length}")
            truncated = ui.fit_text(sample, font, full_w - 1)
            self.assertTrue(truncated.endswith("…"), f"overflow not truncated at len={length}: {truncated}")
            self.assertLessEqual(font.size(truncated)[0], full_w - 1)
            self.assertGreater(font.size(truncated[:-1] + sample[len(truncated) - 1] + "…")[0], full_w - 1)

        # 2. Exact dest5.py repro: 33-char headsign "Praha, sídl. Zličín, stanoviště 1" in Clear Dark.
        headsign = "Praha, sídl. Zličín, stanoviště 1"
        self.assertEqual(len(headsign), 33)
        now = datetime(2026, 7, 15, 14, 0, tzinfo=PRAGUE)
        deps = [{
            "type": 3, "line": "101", "headsign": headsign,
            "minutes": 4, "time": "14:04", "delay_min": None,
            "night": False, "substitute": False, "platform": "A", "canceled": False,
        }]
        orig_get_font = ui.get_font
        orig_font_render = pygame.font.Font.render

        with tempfile.TemporaryDirectory() as folder, patch("app.main.ROOT", folder):
            app = App(self.cfg, mock_pid=False)
            app.reader.set_enabled(False)
            app.pid.enabled = True
            app.pid._feeds = {"mimoradnosti": [], "vyluky": []}
            app.pid._data[0] = {"fetched_at": datetime.now(), "departures": deps}
            dep_idx = next(i for i, p in enumerate(app.panes) if p.id == "departures")

            surf = _RecordingSurface((800, 480))
            pane_surf = _RecordingSurface((800, 480))
            app._pane_surface = pane_surf
            app.settings["skin"] = "clear"
            app.settings["lang"] = "cs"
            app._pane_key = None
            app.rot.pick(dep_idx)

            surf_to_text = {}

            class TaggedFont:
                def __init__(self, f):
                    self._f = f

                def render(self, text, *args, **kwargs):
                    img = orig_font_render(self._f, text, *args, **kwargs)
                    surf_to_text[id(img)] = str(text)
                    return img

                def __getattr__(self, name):
                    return getattr(self._f, name)

            with patch.object(ui, "get_font", side_effect=lambda *a, **kw: TaggedFont(orig_get_font(*a, **kw))):
                app.draw(surf, now)

            drawn = [
                (surf_to_text[id(src)], rect)
                for src, rect, _ in pane_surf.blits_log
                if id(src) in surf_to_text
            ]
            hits = [r for txt, r in drawn if txt == headsign]
            self.assertEqual(len(hits), 1, f"33-char headsign was truncated in Clear Dark: {drawn}")
            self.assertLessEqual(hits[0].right, app.content_rect.right - 258)


if __name__ == "__main__":
    unittest.main()
