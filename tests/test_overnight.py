"""S08 overnight departures tests: Golemio request, countdown formatting,
Original row overlap prevention, ticker, and CS/EN TTS phrasing."""
import os
import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ.setdefault("SDL_AUDIODRIVER", "dummy")

import pygame

from app import i18n, panes, ticker, ui
from app.screens import common
from sources import pid
from tts import texts


class _FakeDatetime:
    current = None

    @classmethod
    def now(cls, tz=None):
        return cls.current.astimezone(tz) if tz is not None else cls.current


class _FakeWeather:
    def snapshot(self):
        return {
            "place": "Praha",
            "status": "ok",
            "current": {"temp": 4.0, "feels": 2.0, "code": 0},
            "stale": False,
            "fetched_at": None,
        }


class _FakePid:
    def __init__(self, stops, departures_by_stop, terminals=None):
        self.enabled = True
        self.mock = False
        self.stops = stops
        self._departures = departures_by_stop
        self._terminals = terminals or {}

    def snapshot(self, idx):
        return {"fetched_at": datetime(2026, 4, 21, 0, 5), "departures": self._departures.get(idx, [])}, 0

    def alerts_snapshot(self):
        return [], True

    def terminal_for(self, dep):
        return self._terminals.get(dep.get("trip_id"))


class _TrackingFont:
    def __init__(self, real_font, tag_map, keep):
        self._font = real_font
        self._tags = tag_map
        self._keep = keep

    def size(self, text):
        return self._font.size(text)

    def get_height(self):
        return self._font.get_height()

    def render(self, text, antialias, color):
        surf = self._font.render(text, antialias, color)
        self._keep.append(surf)
        self._tags[id(surf)] = text
        return surf


class _SpySurface(pygame.Surface):
    def __init__(self, size, tag_map):
        super().__init__(size)
        self._tags = tag_map
        self.spans = []

    def blit(self, source, dest, *args, **kwargs):
        text = self._tags.get(id(source))
        if text is not None:
            x = dest.x if isinstance(dest, pygame.Rect) else dest[0]
            self.spans.append((text, int(x), int(x) + source.get_width()))
        return super().blit(source, dest, *args, **kwargs)


class OvernightPidFetchTests(unittest.TestCase):
    def test_fetch_requests_minutes_after_360_and_crosses_midnight(self):
        src = pid.PidSource({
            "pid": {
                "enabled": True,
                "api_key": "secret-token",
                "stops": [{"name": "Dejvická"}],
            }
        })
        payload = {
            "departures": [
                {
                    "route": {"type": 0, "short_name": "91", "is_night": True, "is_substitute_transport": False},
                    "departure_timestamp": {"predicted": "2026-04-21T00:59:30+02:00"},
                    "delay": {"is_available": False, "minutes": 0},
                    "trip": {"id": "t1", "headsign": "Divoká Šárka", "is_canceled": False},
                    "stop": {"platform_code": "A"},
                },
                {
                    "route": {"type": 0, "short_name": "91", "is_night": True, "is_substitute_transport": False},
                    "departure_timestamp": {"predicted": "2026-04-21T03:53:30+02:00"},
                    "delay": {"is_available": True, "minutes": 3},
                    "trip": {"id": "t2", "headsign": "Divoká Šárka", "is_canceled": False},
                    "stop": {"platform_code": "A"},
                },
                {
                    "route": {"type": 0, "short_name": "22", "is_night": False, "is_substitute_transport": False},
                    "departure_timestamp": {"scheduled": "2026-04-21T05:59:30+02:00"},
                    "delay": {"is_available": False, "minutes": 0},
                    "trip": {"id": "t3", "headsign": "Bílá Hora", "is_canceled": False},
                    "stop": {"platform_code": "B"},
                },
            ]
        }
        response = MagicMock()
        response.json.return_value = payload
        response.raise_for_status.return_value = None

        _FakeDatetime.current = datetime(2026, 4, 20, 23, 59, 30, tzinfo=pid.TZ)
        with patch.object(pid.requests, "get", return_value=response) as mock_get, \
             patch.object(pid, "datetime", _FakeDatetime):
            src._fetch(0)
            snap_before, failures_before = src.snapshot(0)
            _FakeDatetime.current = datetime(2026, 4, 21, 0, 0, 31, tzinfo=pid.TZ)
            snap_after, failures_after = src.snapshot(0)

        mock_get.assert_called_once_with(
            pid.API,
            params={"names": "Dejvická", "limit": 12, "minutesAfter": 360},
            headers={"X-Access-Token": "secret-token"},
            timeout=12,
        )
        self.assertEqual(failures_before, 0)
        self.assertEqual(failures_after, 0)
        self.assertEqual(
            [(d["line"], d["minutes"], d["time"], d["delay_min"]) for d in snap_before["departures"]],
            [("91", 60, "00:59", None), ("91", 234, "03:53", 3), ("22", 360, "05:59", None)],
        )
        self.assertEqual(
            [(d["line"], d["minutes"], d["time"]) for d in snap_after["departures"]],
            [("91", 59, "00:59"), ("91", 233, "03:53"), ("22", 359, "05:59")],
        )
        expected_cs = (
            "Odjezdy: linka devadesát jedna směr Divoká Šárka v nula padesát devět, "
            "linka devadesát jedna směr Divoká Šárka ve tři padesát tři."
        )
        expected_en = (
            "Departures: line 91 to Divoká Šárka at 00:59, "
            "line 91 to Divoká Šárka at 03:53."
        )
        self.assertEqual(texts.departures_text(snap_before["departures"], "cs"), expected_cs)
        self.assertEqual(texts.departures_text(snap_after["departures"], "cs"), expected_cs)
        self.assertEqual(texts.departures_text(snap_before["departures"], "en"), expected_en)
        self.assertEqual(texts.departures_text(snap_after["departures"], "en"), expected_en)


class CountdownAndUiFormattingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        ui.clear_caches()
        pygame.init()
        pygame.font.init()

    @classmethod
    def tearDownClass(cls):
        ui.clear_caches()

    def test_shared_countdown_helper_and_theme_common(self):
        cases = [
            (0, "cs", False, "teď"),
            (-2, "cs", False, "teď"),
            (0, "en", False, "now"),
            (1, "cs", False, "1 min"),
            (59, "cs", False, "59 min"),
            (59, "en", False, "59 min"),
            (60, "cs", False, "1 h"),
            (60, "en", False, "1 h"),
            (61, "cs", False, "1 h 1 min"),
            (120, "en", False, "2 h"),
            (234, "cs", False, "3 h 54 min"),
            (234, "en", False, "3 h 54 min"),
            (360, "cs", False, "6 h"),
            (None, "cs", False, "—"),
            (234, "cs", True, "zrušeno"),
            (234, "en", True, "cancelled"),
            (0, "en", True, "cancelled"),
        ]
        for mins, lang, canceled, expected in cases:
            self.assertEqual(i18n.format_countdown(mins, lang, canceled=canceled), expected)
            self.assertEqual(common.departure_when({"minutes": mins, "canceled": canceled}, lang), expected)

    def test_ticker_uses_compact_overnight_countdowns(self):
        stops = [{"name": "Dejvická", "label": "Dejvická"}, {"name": "Vítězné náměstí", "label": "Kulaťák"}]
        deps = {
            0: [
                {"line": "91", "headsign": "Divoká Šárka", "minutes": 234, "canceled": False},
                {"line": "22", "headsign": "Bílá Hora", "minutes": 60, "canceled": False},
            ],
            1: [
                {"line": "91", "headsign": "Radošovická", "minutes": 0, "canceled": False},
                {"line": "101", "headsign": "U Lípy", "minutes": 180, "canceled": True},
            ],
        }
        fake_pid = _FakePid(stops, deps)

        info_cs, _ = ticker.entries(_FakeWeather(), fake_pid, "cs")
        texts_cs = {item["id"]: item["text"] for item in info_cs}
        self.assertEqual(texts_cs["stop-0-0"], "Dejvická · 91 směr Divoká Šárka · 3 h 54 min")
        self.assertEqual(texts_cs["stop-0-1"], "Dejvická · 22 směr Bílá Hora · 1 h")
        self.assertEqual(texts_cs["stop-1-0"], "Kulaťák · 91 směr Radošovická · teď")
        self.assertEqual(texts_cs["stop-1-1"], "Kulaťák · 101 směr U Lípy · zrušeno")

        info_en, _ = ticker.entries(_FakeWeather(), fake_pid, "en")
        texts_en = {item["id"]: item["text"] for item in info_en}
        self.assertEqual(texts_en["stop-0-0"], "Dejvická · 91 to Divoká Šárka · 3 h 54 min")
        self.assertEqual(texts_en["stop-0-1"], "Dejvická · 22 to Bílá Hora · 1 h")
        self.assertEqual(texts_en["stop-1-0"], "Kulaťák · 91 to Radošovická · now")
        self.assertEqual(texts_en["stop-1-1"], "Kulaťák · 101 to U Lípy · cancelled")

    def _render_original_row(self, dep, terminal=None, lang="cs", width=480):
        pane = panes.DeparturesPane("Odjezdy")
        pane._pid = _FakePid([{"name": "Dejvická"}], {0: [dep]}, terminals={"trip-1": terminal} if terminal else {})
        rect = pygame.Rect(0, 0, width, 360)
        rh = pane.ROW_H
        tags = {}
        keep = []
        hf = _TrackingFont(ui.get_font(int(rh * 0.33)), tags, keep)
        mf = _TrackingFont(ui.get_font(int(rh * 0.38), bold=True), tags, keep)
        df = _TrackingFont(ui.get_font(int(rh * 0.26)), tags, keep)
        surf = _SpySurface((width, 360), tags)
        pane._render_row(surf, rect, 10, rh, dep, hf, mf, df, None, lang=lang)
        return surf.spans

    def test_original_row_prevents_overlap_with_long_headsign_terminal_and_overnight_meta(self):
        dep = {
            "type": 0,
            "line": "91",
            "headsign": "Letiště Václava Havla Terminál 1 severní odbavení",
            "minutes": 234,
            "time": "03:49",
            "delay_min": 12,
            "night": True,
            "substitute": False,
            "canceled": False,
            "trip_id": "trip-1",
        }
        spans = self._render_original_row(
            dep,
            terminal="Sídliště Petřiny – Výstaviště Holešovice",
            lang="cs",
            width=480,
        )
        by_text = {txt: (left, right) for txt, left, right in spans}
        self.assertIn("3 h 54 min", by_text)
        self.assertIn("03:49", by_text)
        self.assertIn("+12", by_text)

        right_edge = min(by_text["3 h 54 min"][0], by_text["03:49"][0], by_text["+12"][0])
        left_spans = [(txt, left, right) for txt, left, right in spans if txt not in ("3 h 54 min", "03:49", "+12")]
        self.assertTrue(left_spans)
        for txt, left, right in left_spans:
            self.assertLessEqual(right, right_edge - 12, f"left span {txt!r} ({left}..{right}) overlaps right block at {right_edge}")

        # Also check medium headsign + long terminal where both are rendered on one row.
        dep_short_head = dict(dep, headsign="Veleslavín")
        spans_both = self._render_original_row(
            dep_short_head,
            terminal="Sídliště Petřiny – Výstaviště Holešovice",
            lang="cs",
            width=480,
        )
        ordered = sorted(spans_both, key=lambda s: s[1])
        for (_, _, prev_r), (_, next_l, _) in zip(ordered, ordered[1:]):
            self.assertLessEqual(prev_r, next_l, f"overlapping spans in {ordered}")

    def test_original_row_preserves_normal_and_canceled_layout(self):
        normal_dep = {
            "type": 1,
            "line": "A",
            "headsign": "Náměstí Míru",
            "minutes": 4,
            "time": "14:32",
            "delay_min": 2,
            "night": False,
            "substitute": False,
            "canceled": False,
            "trip_id": "trip-1",
        }
        spans = self._render_original_row(normal_dep, terminal="Depo Hostivař", lang="cs", width=640)
        rendered_texts = [txt for txt, _, _ in spans]
        self.assertIn("Náměstí Míru", rendered_texts)
        self.assertIn("obvykle Depo Hostivař", rendered_texts)
        self.assertIn("4 min", rendered_texts)
        self.assertIn("14:32", rendered_texts)
        self.assertIn("+2", rendered_texts)
        ordered = sorted(spans, key=lambda s: s[1])
        for (_, _, prev_r), (_, next_l, _) in zip(ordered, ordered[1:]):
            self.assertLessEqual(prev_r, next_l)

        canceled_dep = dict(normal_dep, minutes=234, time="03:49", canceled=True, headsign="Very Long Canceled Destination Name")
        spans_c = self._render_original_row(canceled_dep, lang="en", width=480)
        rendered_c = [txt for txt, _, _ in spans_c]
        self.assertIn("cancelled", rendered_c)
        self.assertNotIn("3 h 54 min", rendered_c)
        self.assertNotIn("03:49", rendered_c)
        ordered_c = sorted(spans_c, key=lambda s: s[1])
        for (_, _, prev_r), (_, next_l, _) in zip(ordered_c, ordered_c[1:]):
            self.assertLessEqual(prev_r, next_l)


class OvernightTtsTests(unittest.TestCase):
    def test_cs_hour_minute_grammar_and_boundaries(self):
        cases = [
            ({"line": "91", "headsign": "Šárka", "minutes": 59, "time": "00:59"},
             "Odjezdy: linka devadesát jedna směr Šárka v nula padesát devět."),
            ({"line": "91", "headsign": "Šárka", "minutes": 59},
             "Odjezdy: linka devadesát jedna směr Šárka za padesát devět minut."),
            ({"line": "91", "headsign": "Šárka", "minutes": 60, "time": "01:00"},
             "Odjezdy: linka devadesát jedna směr Šárka v jednu hodinu."),
            ({"line": "91", "headsign": "Šárka", "minutes": 60},
             "Odjezdy: linka devadesát jedna směr Šárka za jednu hodinu."),
            ({"line": "91", "headsign": "Šárka", "minutes": 61},
             "Odjezdy: linka devadesát jedna směr Šárka za jednu hodinu a jednu minutu."),
            ({"line": "91", "headsign": "Šárka", "minutes": 62, "time": "01:02"},
             "Odjezdy: linka devadesát jedna směr Šárka v jednu nula dvě."),
            ({"line": "91", "headsign": "Šárka", "minutes": 62},
             "Odjezdy: linka devadesát jedna směr Šárka za jednu hodinu a dvě minuty."),
            ({"line": "91", "headsign": "Šárka", "minutes": 63},
             "Odjezdy: linka devadesát jedna směr Šárka za jednu hodinu a tři minuty."),
            ({"line": "91", "headsign": "Šárka", "minutes": 64},
             "Odjezdy: linka devadesát jedna směr Šárka za jednu hodinu a čtyři minuty."),
            ({"line": "91", "headsign": "Šárka", "minutes": 65},
             "Odjezdy: linka devadesát jedna směr Šárka za jednu hodinu a pět minut."),
            ({"line": "91", "headsign": "Šárka", "minutes": 120, "time": "02:00"},
             "Odjezdy: linka devadesát jedna směr Šárka ve dvě hodiny."),
            ({"line": "91", "headsign": "Šárka", "minutes": 120},
             "Odjezdy: linka devadesát jedna směr Šárka za dvě hodiny."),
            ({"line": "91", "headsign": "Šárka", "minutes": 180},
             "Odjezdy: linka devadesát jedna směr Šárka za tři hodiny."),
            ({"line": "91", "headsign": "Šárka", "minutes": 234, "time": "03:49"},
             "Odjezdy: linka devadesát jedna směr Šárka ve tři čtyřicet devět."),
            ({"line": "91", "headsign": "Šárka", "minutes": 234},
             "Odjezdy: linka devadesát jedna směr Šárka za tři hodiny a padesát čtyři minut."),
            ({"line": "91", "headsign": "Šárka", "minutes": 240, "time": "04:00"},
             "Odjezdy: linka devadesát jedna směr Šárka ve čtyři hodiny."),
            ({"line": "91", "headsign": "Šárka", "minutes": 240},
             "Odjezdy: linka devadesát jedna směr Šárka za čtyři hodiny."),
            ({"line": "91", "headsign": "Šárka", "minutes": 300},
             "Odjezdy: linka devadesát jedna směr Šárka za pět hodin."),
            ({"line": "91", "headsign": "Šárka", "minutes": 301, "time": "05:01"},
             "Odjezdy: linka devadesát jedna směr Šárka v pět nula jedna."),
            ({"line": "91", "headsign": "Šárka", "minutes": 360, "time": "06:00"},
             "Odjezdy: linka devadesát jedna směr Šárka v šest hodin."),
            ({"line": "91", "headsign": "Šárka", "minutes": 360},
             "Odjezdy: linka devadesát jedna směr Šárka za šest hodin."),
            ({"line": "91", "headsign": "Šárka", "minutes": 361},
             "Odjezdy: linka devadesát jedna směr Šárka za tři sta šedesát jedna minut."),
            ({"line": "91", "headsign": "Šárka", "minutes": 361, "time": "06:01"},
             "Odjezdy: linka devadesát jedna směr Šárka v šest nula jedna."),
            ({"line": "91", "headsign": "Šárka", "minutes": 10000},
             "Odjezdy: linka devadesát jedna směr Šárka za 10000 minut."),
        ]
        for dep, expected in cases:
            with self.subTest(dep=dep):
                self.assertEqual(texts.departures_text([dep], "cs"), expected)

    def test_en_hour_minute_grammar_and_boundaries(self):
        cases = [
            ({"line": "91", "headsign": "Šárka", "minutes": 59, "time": "00:59"},
             "Departures: line 91 to Šárka at 00:59."),
            ({"line": "91", "headsign": "Šárka", "minutes": 59},
             "Departures: line 91 to Šárka in 59 minutes."),
            ({"line": "91", "headsign": "Šárka", "minutes": 60, "time": "01:00"},
             "Departures: line 91 to Šárka at 01:00."),
            ({"line": "91", "headsign": "Šárka", "minutes": 60},
             "Departures: line 91 to Šárka in 1 hour."),
            ({"line": "91", "headsign": "Šárka", "minutes": 61},
             "Departures: line 91 to Šárka in 1 hour and 1 minute."),
            ({"line": "91", "headsign": "Šárka", "minutes": 62, "time": "01:02"},
             "Departures: line 91 to Šárka at 01:02."),
            ({"line": "91", "headsign": "Šárka", "minutes": 62},
             "Departures: line 91 to Šárka in 1 hour and 2 minutes."),
            ({"line": "91", "headsign": "Šárka", "minutes": 120, "time": "02:00"},
             "Departures: line 91 to Šárka at 02:00."),
            ({"line": "91", "headsign": "Šárka", "minutes": 120},
             "Departures: line 91 to Šárka in 2 hours."),
            ({"line": "91", "headsign": "Šárka", "minutes": 121},
             "Departures: line 91 to Šárka in 2 hours and 1 minute."),
            ({"line": "91", "headsign": "Šárka", "minutes": 234, "time": "03:49"},
             "Departures: line 91 to Šárka at 03:49."),
            ({"line": "91", "headsign": "Šárka", "minutes": 234},
             "Departures: line 91 to Šárka in 3 hours and 54 minutes."),
            ({"line": "91", "headsign": "Šárka", "minutes": 360, "time": "06:00"},
             "Departures: line 91 to Šárka at 06:00."),
            ({"line": "91", "headsign": "Šárka", "minutes": 360},
             "Departures: line 91 to Šárka in 6 hours."),
            ({"line": "91", "headsign": "Šárka", "minutes": 361},
             "Departures: line 91 to Šárka in 361 minutes."),
            ({"line": "91", "headsign": "Šárka", "minutes": 361, "time": "06:01"},
             "Departures: line 91 to Šárka at 06:01."),
            ({"line": "91", "headsign": "Šárka", "minutes": 10000},
             "Departures: line 91 to Šárka in 10000 minutes."),
        ]
        for dep, expected in cases:
            with self.subTest(dep=dep):
                self.assertEqual(texts.departures_text([dep], "en"), expected)

    def test_clock_time_speech_stable_across_countdown_changes(self):
        base = {"line": "91", "headsign": "Šárka", "time": "03:49"}
        expected = {
            "cs": "Odjezdy: linka devadesát jedna směr Šárka ve tři čtyřicet devět.",
            "en": "Departures: line 91 to Šárka at 03:49.",
        }
        changed = {
            "cs": "Odjezdy: linka devadesát jedna směr Šárka ve tři padesát.",
            "en": "Departures: line 91 to Šárka at 03:50.",
        }
        for lang in ("cs", "en"):
            outputs = [
                texts.departures_text([dict(base, minutes=mins)], lang)
                for mins in (234, 233, 60, 59, 0)
            ]
            self.assertEqual(outputs, [expected[lang]] * 5)
            updated = texts.departures_text([dict(base, time="03:50", minutes=234)], lang)
            self.assertEqual(updated, changed[lang])
            self.assertNotEqual(updated, expected[lang])

    def test_preserves_cancellations_malformed_and_raw_cs_historical(self):
        canceled = {"line": "91", "headsign": "Šárka", "minutes": 234, "time": "03:49", "canceled": True}
        self.assertEqual(texts.departures_text([canceled], "cs"), "Odjezdy: linka devadesát jedna je zrušena.")
        self.assertEqual(texts.departures_text([canceled], "en"), "Departures: line 91 is cancelled.")

        # Malformed minutes / times
        self.assertEqual(
            texts.departures_text([{"line": "91", "headsign": "Šárka", "minutes": "bad", "time": "03:49"}], "cs"),
            "Odjezdy: linka devadesát jedna směr Šárka ve tři čtyřicet devět.",
        )
        self.assertEqual(
            texts.departures_text([{"line": "91", "headsign": "Šárka", "minutes": "bad", "time": "03:49"}], "en"),
            "Departures: line 91 to Šárka at 03:49.",
        )
        self.assertEqual(texts.departures_text([{"line": "91", "headsign": "Šárka", "minutes": "bad"}], "cs"), "")
        self.assertEqual(texts.departures_text([{"line": "91", "headsign": "Šárka", "minutes": "bad"}], "en"), "")
        self.assertEqual(texts.departures_text([{"line": "91", "headsign": "Šárka", "minutes": True}], "cs"), "")
        self.assertEqual(texts.departures_text([{"line": "91", "headsign": "Šárka", "minutes": True}], "en"), "")
        self.assertEqual(texts.departures_text([{"line": "91", "headsign": "Šárka", "minutes": 60.5}], "cs"), "")
        self.assertEqual(texts.departures_text([{"line": "91", "headsign": "Šárka", "minutes": 60.5}], "en"), "")
        self.assertEqual(
            texts.departures_text([{"line": "91", "headsign": "Šárka", "minutes": -60}], "cs"),
            "Odjezdy: linka devadesát jedna směr Šárka za šedesát minut.",
        )
        self.assertEqual(
            texts.departures_text([{"line": "91", "headsign": "Šárka", "minutes": -60}], "en"),
            "Departures: line 91 to Šárka in 60 minutes.",
        )
        self.assertEqual(
            texts.departures_text([{"line": "91", "headsign": "Šárka", "minutes": 10, "time": "25:99"}], "cs"),
            "Odjezdy: linka devadesát jedna směr Šárka v 25:99.",
        )
        self.assertEqual(
            texts.departures_text([{"line": "91", "headsign": "Šárka", "minutes": 10, "time": "25:99"}], "en"),
            "Departures: line 91 to Šárka at 25:99.",
        )

        # Historical raw_cs=True stays unchanged
        self.assertEqual(
            texts.departures_text([{"line": "91", "headsign": "Šárka", "minutes": 234, "time": "03:49"}], "cs", raw_cs=True),
            "Odjezdy: linka 91 směr Šárka v 03:49.",
        )
        self.assertEqual(
            texts.departures_text([{"line": "91", "headsign": "Šárka", "minutes": 234}], "cs", raw_cs=True),
            "Odjezdy: linka 91 směr Šárka za 234 minut.",
        )
        self.assertEqual(
            texts.departures_text([{"line": "91", "headsign": "Šárka", "minutes": 60}], "cs", raw_cs=True),
            "Odjezdy: linka 91 směr Šárka za 60 minut.",
        )


if __name__ == "__main__":
    unittest.main()
