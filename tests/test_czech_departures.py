"""Focused deterministic regression tests for S07 Czech departure pronunciation."""

import ast
import copy
import inspect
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

from app import panes as panes_mod
from app import theme, ui
from app.main import App
from app.ticker import entries as ticker_entries
from experiments import e01_persistent_piper as e01
from experiments import e02_fragments as e02
from experiments import e03_hybrid as e03
from experiments import e04_pronunciation as e04
from sources import pid as pid_mod
from tests.test_speech import FakePopenFactory
from tts import reader as reader_mod
from tts import texts


def _dep(
    *,
    line="22",
    headsign="Karlovo náměstí",
    time=None,
    minutes=None,
    delay_min=None,
    canceled=False,
):
    return {
        "type": 0,
        "line": line,
        "headsign": headsign,
        "time": time,
        "minutes": minutes,
        "delay_min": delay_min,
        "canceled": canceled,
        "night": False,
        "substitute": False,
    }


class S07CzechDeparturePronunciationTests(unittest.TestCase):
    def setUp(self):
        ui._FONT_CACHE.clear()

    def tearDown(self):
        theme.apply("original")
        pygame.quit()

    def test_no_runtime_experiment_imports_in_production_modules(self):
        for mod in (texts, reader_mod, panes_mod):
            tree = ast.parse(inspect.getsource(mod))
            imported = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imported.update(alias.name.split(".")[0] for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imported.add(node.module.split(".")[0])
            self.assertNotIn("experiments", imported, msg=f"{mod.__name__} must not import experiments")

    def test_e04_czech_parity_on_all_e02_fixtures_mock_data_and_all_1440_clock_minutes(self):
        cases = e02.build_e02_cases(e02.DEFAULT_CASES, ("cs",))
        for case in cases:
            deps = case["departures"]
            snapshot = copy.deepcopy(deps)
            actual = texts.departures_text(deps, "cs")
            expected = e04.normalize(deps, "cs", speak_delay=False)
            self.assertEqual(actual, expected, msg=case["case_id"])
            self.assertEqual(deps, snapshot)
            # Production must never speak delays even when delay_min is populated.
            self.assertNotIn("zpoždění", actual, msg=case["case_id"])

        # Mock departures match E04 Czech without spoken delays.
        self.assertEqual(
            texts.departures_text(pid_mod._MOCK_DEPARTURES, "cs"),
            e04.normalize(pid_mod._MOCK_DEPARTURES, "cs", speak_delay=False),
        )

        # Every single minute of the 24-hour clock (1,440 values) matches E04 Czech and is distinct.
        seen = set()
        for hour in range(24):
            for minute in range(60):
                hhmm = f"{hour:02d}:{minute:02d}"
                deps = [_dep(line="A", headsign="Florenc", time=hhmm, minutes=9)]
                actual = texts.departures_text(deps, "cs")
                expected = e04.normalize(deps, "cs", speak_delay=False)
                self.assertEqual(actual, expected, msg=hhmm)
                seen.add(actual)
        self.assertEqual(len(seen), 1440)

        # Unpadded single-digit hours match their zero-padded equivalents and E04.
        for unpadded, padded in (("0:00", "00:00"), ("1:01", "01:01"), ("2:02", "02:02"), ("7:30", "07:30"), ("9:05", "09:05")):
            deps_u = [_dep(line="A", headsign="Florenc", time=unpadded)]
            deps_p = [_dep(line="A", headsign="Florenc", time=padded)]
            self.assertEqual(texts.departures_text(deps_u, "cs"), texts.departures_text(deps_p, "cs"))
            self.assertEqual(texts.departures_text(deps_u, "cs"), e04.normalize(deps_u, "cs", speak_delay=False))

    def test_czech_routes_cancellations_countdowns_headsigns_unknowns_and_semantics(self):
        # Route IDs, leading zeros, unknown tokens, and >4300-digit safety.
        huge_num = "1" * 4301
        huge_prefixed = "S" + huge_num
        line_cases = [
            ("0", "nula"),
            ("1", "jedna"),
            ("2", "dva"),
            ("22", "dvacet dva"),
            ("101", "sto jedna"),
            ("135", "sto třicet pět"),
            ("9999", "devět tisíc devět set devadesát devět"),
            ("A", "A"),
            ("AE", "AE"),
            ("S1", "S jedna"),
            ("X22", "X dvacet dva"),
            ("R10", "R deset"),
            ("S9999", "S devět tisíc devět set devadesát devět"),
            ("00", "00"),
            ("01", "01"),
            ("02", "02"),
            ("007", "007"),
            ("S01", "S01"),
            ("12A", "12A"),
            ("101/2", "101/2"),
            ("N-1", "N-1"),
            ("?", "?"),
            ("10000", "10000"),
            ("S10000", "S10000"),
            (huge_num, huge_num),
            (huge_prefixed, huge_prefixed),
            ("\u0662\u0662", "\u0662\u0662"),
        ]
        for raw_line, expected_line in line_cases:
            deps = [_dep(line=raw_line, headsign="Florenc", time="14:32")]
            actual = texts.departures_text(deps, "cs")
            self.assertEqual(actual, f"Odjezdy: linka {expected_line} směr Florenc ve čtrnáct třicet dva.")
            self.assertEqual(actual, e04.normalize(deps, "cs", speak_delay=False))

        # Cancellations: spoken line ID, no headsign/time/delay, announced even when untimed.
        cancel_cases = [
            ([_dep(line="101", headsign="U Lípy", time="14:32", minutes=5, delay_min=7, canceled=True)],
             "Odjezdy: linka sto jedna je zrušena."),
            ([_dep(line="01", headsign="U Lípy", time=None, minutes=None, delay_min=4, canceled=True)],
             "Odjezdy: linka 01 je zrušena."),
            ([_dep(line="S1", headsign="Kolín", time=None, minutes=None, canceled=True)],
             "Odjezdy: linka S jedna je zrušena."),
        ]
        for deps, expected in cancel_cases:
            self.assertEqual(texts.departures_text(deps, "cs"), expected)
            self.assertEqual(texts.departures_text(deps, "cs"), e04.normalize(deps, "cs", speak_delay=False))

        # Countdowns and grammatical forms (including negative/string/integral float/huge).
        minute_cases = [
            (0, "za nula minut"),
            (1, "za jednu minutu"),
            (2, "za dvě minuty"),
            (3, "za tři minuty"),
            (4, "za čtyři minuty"),
            (5, "za pět minut"),
            (11, "za jedenáct minut"),
            (21, "za dvacet jedna minut"),
            (-2, "za dvě minuty"),
            (" 1 ", "za jednu minutu"),
            (2.0, "za dvě minuty"),
            (10000, "za 10000 minut"),
        ]
        for mins, expected_when in minute_cases:
            deps = [_dep(line="A", headsign="Florenc", time=None, minutes=mins)]
            actual = texts.departures_text(deps, "cs")
            self.assertEqual(actual, f"Odjezdy: linka A směr Florenc {expected_when}.")
            self.assertEqual(actual, e04.normalize(deps, "cs", speak_delay=False))

        # Malformed minutes are treated as untimed without crashing.
        for bad_min in ("unknown", float("inf"), float("-inf"), float("nan"), 2.5, "1" * 4301, 10**5000, True, [], {}):
            deps = [
                _dep(line="A", headsign="Florenc", time=None, minutes=bad_min),
                _dep(line="22", headsign="", time="12:34"),
            ]
            self.assertEqual(texts.departures_text(deps, "cs"), "Odjezdy: linka dvacet dva ve dvanáct třicet čtyři.")
            self.assertEqual(texts.departures_text(deps, "cs"), e04.normalize(deps, "cs", speak_delay=False))

        # Embedded digits/times/units inside headsign are preserved verbatim; terminal/last_stop ignored.
        tricky_headsign = "Terminál 1 / Linka 22 14:32 (01:01, 5 minut)"
        deps_tricky = [{
            **_dep(line="101", headsign=tricky_headsign, time="14:32", delay_min=9),
            "terminal": "Depo Hostivař",
            "last_stop": "Bohdalec",
        }]
        self.assertEqual(
            texts.departures_text(deps_tricky, "cs"),
            f"Odjezdy: linka sto jedna směr {tricky_headsign} ve čtrnáct třicet dva.",
        )

        # Invalid/unknown clock-time tokens preserved verbatim; whitespace-only time falls back to minutes.
        for bad_time in ("24:00", "25:10", "14:60", "14:5", "001:00", "14:32:00", "soon", "~14:32"):
            deps = [_dep(line="A", headsign="Florenc", time=bad_time)]
            self.assertEqual(texts.departures_text(deps, "cs"), f"Odjezdy: linka A směr Florenc v {bad_time}.")
            self.assertEqual(texts.departures_text(deps, "cs"), e04.normalize(deps, "cs", speak_delay=False))
        self.assertEqual(
            texts.departures_text([_dep(line="22", headsign="", time="   ", minutes=2)], "cs"),
            "Odjezdy: linka dvacet dva za dvě minuty.",
        )

        # First-two trip semantics, time priority, untimed skipping, empty input, and no spoken delays.
        self.assertEqual(texts.departures_text([], "cs"), "")
        self.assertEqual(texts.departures_text(None, "cs"), "")
        self.assertEqual(texts.departures_text([_dep(line="22", time=None, minutes=None)], "cs"), "")
        two_untimed_then_timed = [
            _dep(line="1", time=None, minutes=None),
            _dep(line="2", time=None, minutes=None),
            _dep(line="22", time="14:32"),
        ]
        self.assertEqual(texts.departures_text(two_untimed_then_timed, "cs"), "")
        three_timed = [
            _dep(line="A", headsign="Můstek", time="14:32", minutes=1, delay_min=5),
            _dep(line="22", headsign="Bílá Hora", time="14:35", minutes=2, delay_min="invalid"),
            _dep(line="135", headsign="Florenc", time="14:40", minutes=3),
        ]
        self.assertEqual(
            texts.departures_text(three_timed, "cs"),
            "Odjezdy: linka A směr Můstek ve čtrnáct třicet dva, linka dvacet dva směr Bílá Hora ve čtrnáct třicet pět.",
        )

    def test_english_departures_stay_byte_identical_to_r01_control(self):
        # All E02 fixtures in English remain byte-identical to R01 whole_text (without experimental delay).
        cases = e02.build_e02_cases(e02.DEFAULT_CASES, ("en",))
        by_id = {c["case_id"]: c for c in cases}
        for case in cases:
            deps = case["departures"]
            expected_r01 = e02.format_whole_departures(deps, "en", speak_delay=False)
            actual = texts.departures_text(deps, "en")
            self.assertEqual(actual, expected_r01, msg=case["case_id"])
            self.assertEqual(actual, texts.departures_text(deps, "en", raw_cs=True), msg=case["case_id"])
            self.assertNotIn("delayed", actual, msg=case["case_id"])

        self.assertEqual(
            texts.departures_text(by_id["e01_anchor"]["departures"], "en"),
            "Departures: line A to Náměstí Míru at 14:32, line 22 to Karlovo náměstí at 14:35.",
        )
        self.assertEqual(
            texts.departures_text(by_id["cancellation"]["departures"], "en"),
            "Departures: line 101 is cancelled, line 22 to Bílá Hora at 14:40.",
        )
        self.assertEqual(
            texts.departures_text(by_id["minutes_inflections_a"]["departures"], "en"),
            "Departures: line A to Náměstí Míru in 1 minute, line 22 to Karlovo náměstí in 2 minutes.",
        )
        self.assertEqual(
            texts.departures_text(by_id["minutes_inflections_b"]["departures"], "en"),
            "Departures: line A to Nemocnice Motol in 4 minutes, line 22 to Karlovo náměstí in 5 minutes.",
        )

        extra_cases = [
            [],
            pid_mod._MOCK_DEPARTURES,
            [_dep(line="01", headsign="Terminál 1", time="00:00", minutes=1)],
            [_dep(line="S1", headsign="", time="01:01")],
            [_dep(line="135", headsign="Florenc", time="23:59", delay_min=6)],
            [_dep(line="22", headsign="Bílá Hora", time=None, minutes=0)],
            [_dep(line="22", headsign="Bílá Hora", time=None, minutes=21)],
            [_dep(line="1", time=None, minutes=None), _dep(line="22", headsign="", time="14:32")],
            [_dep(line="1", time=None, minutes=None), _dep(line="2", time=None, minutes=None), _dep(line="22", time="14:32")],
        ]
        for deps in extra_cases:
            self.assertEqual(
                texts.departures_text(deps, "en"),
                e02.format_whole_departures(deps, "en", speak_delay=False),
            )

    def test_kiosk_departures_pane_pregen_and_clock_tap_use_s07_cs_and_unchanged_en(self):
        pygame.init()
        screen = pygame.display.set_mode((800, 480))
        cfg = json.loads(Path("config.example.json").read_text())
        cfg["pid"]["enabled"] = True
        cfg["pid"]["api_key"] = "test-key"
        cfg["pid"]["stops"] = [{"name": "Náměstí Míru", "default": True}]

        anchor = e01._synthetic_departures(False)
        expected_cs = (
            "Odjezdy: linka A směr Náměstí Míru ve čtrnáct třicet dva, "
            "linka dvacet dva směr Karlovo náměstí ve čtrnáct třicet pět."
        )
        expected_en = (
            "Departures: line A to Náměstí Míru at 14:32, "
            "line 22 to Karlovo náměstí at 14:35."
        )

        factory = FakePopenFactory()
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            piper_bin = root / "piper"
            cs_voice = root / "kasandra.onnx"
            en_voice = root / "en_US-amy-medium.onnx"
            cache_dir = root / "tts_cache"
            piper_bin.touch()
            cs_voice.touch()
            en_voice.touch()
            cache_dir.mkdir()

            with patch.object(reader_mod, "CACHE", str(cache_dir)), \
                 patch.object(reader_mod, "PIPER", str(piper_bin)), \
                 patch.dict(reader_mod.VOICES, cs=str(cs_voice), en=str(en_voice)), \
                 patch.object(reader_mod.subprocess, "Popen", side_effect=factory), \
                 patch("app.main.ROOT", folder):
                app = App(cfg, mock_pid=False)
                app.pid._feeds = {"mimoradnosti": [], "vyluky": []}
                app.pid._data[0] = {"fetched_at": datetime.now(), "departures": [dict(d) for d in anchor]}
                dep_idx = next(i for i, p in enumerate(app.panes) if p.id == "departures")
                dep_pane = app.panes[dep_idx]

                # Direct kiosk DeparturesPane.spoken_text in CS and EN.
                self.assertEqual(dep_pane.spoken_text(app.ctx, lang="cs"), expected_cs)
                self.assertEqual(dep_pane.spoken_text(app.ctx, lang="en"), expected_en)

                # Ticker remains untouched compact display formatting (digits, minutes).
                weather_mock = Mock()
                weather_mock.snapshot.return_value = {"status": "empty", "place": "Praha", "current": None, "fail": 0}
                info_cs, _ = ticker_entries(weather_mock, app.pid, "cs")
                dep_ticker = [item["text"] for item in info_cs if item["pane"] == "departures"]
                self.assertTrue(any("22 směr Karlovo náměstí" in txt for txt in dep_ticker))

                # Actual kiosk draw -> _auto_pregen + clock tap in Czech.
                now = datetime(2026, 12, 17, 14, 30, tzinfo=app.tz)
                app._pick_pane(dep_idx)
                app.draw(screen, now)
                self.assertTrue(app.reader.wait_idle(2.0))
                self.assertIn(expected_cs, [p.stdin_text for p in factory.piper_procs])
                app._hit(app.clock_rect.center)
                self.assertTrue(app.reader.wait_idle(2.0))
                self.assertEqual(factory.aplay_procs[-1].wav_path, app.reader._wav(expected_cs, "cs"))

                # Switch kiosk language to English -> _auto_pregen + clock tap send unchanged English text.
                app.settings["lang"] = "en"
                app.reader.set_lang("en")
                app._pane_key = None
                app.draw(screen, now)
                self.assertTrue(app.reader.wait_idle(2.0))
                self.assertIn(expected_en, [p.stdin_text for p in factory.piper_procs])
                app._hit(app.clock_rect.center)
                self.assertTrue(app.reader.wait_idle(2.0))
                self.assertEqual(factory.aplay_procs[-1].wav_path, app.reader._wav(expected_en, "en"))

                # Countdown-only snapshot through DeparturesPane uses S07 Czech and unchanged English.
                fixed = datetime(2026, 12, 17, 14, 30, 0)
                app.pid._data[0] = {
                    "fetched_at": fixed,
                    "departures": [
                        {**anchor[0], "time": None, "minutes": 1},
                        {**anchor[1], "time": None, "minutes": 2},
                    ],
                }
                with patch("sources.pid.datetime") as pid_dt:
                    pid_dt.now.return_value = fixed
                    self.assertEqual(
                        dep_pane.spoken_text(app.ctx, lang="cs"),
                        "Odjezdy: linka A směr Náměstí Míru za jednu minutu, "
                        "linka dvacet dva směr Karlovo náměstí za dvě minuty.",
                    )
                    self.assertEqual(
                        dep_pane.spoken_text(app.ctx, lang="en"),
                        "Departures: line A to Náměstí Míru in 1 minute, "
                        "line 22 to Karlovo náměstí in 2 minutes.",
                    )
                app.reader.set_enabled(False)
                self.assertTrue(app.reader.wait_idle(2.0))

    def test_historical_e01_to_e04_controls_remain_reproducible(self):
        r01_anchor_cs = "Odjezdy: linka A směr Náměstí Míru v 14:32, linka 22 směr Karlovo náměstí v 14:35."
        r01_anchor_en = "Departures: line A to Náměstí Míru at 14:32, line 22 to Karlovo náměstí at 14:35."
        r01_cancel_cs = "Odjezdy: linka 101 je zrušena, linka 22 směr Bílá Hora v 14:40."
        r01_cancel_en = "Departures: line 101 is cancelled, line 22 to Bílá Hora at 14:40."

        e01_by_key = {(c["case_id"], c["lang"]): c for c in e01.build_r01_cases(("departures", "departures_cancel"), ("cs", "en"))}
        self.assertEqual(e01_by_key[("departures", "cs")]["text"], r01_anchor_cs)
        self.assertEqual(e01_by_key[("departures", "en")]["text"], r01_anchor_en)
        self.assertEqual(e01_by_key[("departures_cancel", "cs")]["text"], r01_cancel_cs)
        self.assertEqual(e01_by_key[("departures_cancel", "en")]["text"], r01_cancel_en)

        e02_by_key = {(c["case_id"], c["lang"]): c for c in e02.build_e02_cases(e02.DEFAULT_CASES, ("cs", "en"))}
        self.assertEqual(e02_by_key[("e01_anchor", "cs")]["whole_text"], r01_anchor_cs)
        self.assertEqual(e02_by_key[("e01_anchor", "en")]["whole_text"], r01_anchor_en)
        self.assertEqual(e02_by_key[("cancellation", "cs")]["whole_text"], r01_cancel_cs)
        self.assertEqual(e02_by_key[("cancellation", "en")]["whole_text"], r01_cancel_en)
        self.assertEqual(
            e02_by_key[("minutes_inflections_a", "cs")]["whole_text"],
            "Odjezdy: linka A směr Náměstí Míru za 1 minutu, linka 22 směr Karlovo náměstí za 2 minuty.",
        )

        e03_by_key = {(c["case_id"], c["lang"]): c for c in e03.build_cases(("e01_anchor", "cancellation"), ("cs", "en"))}
        self.assertEqual(e03_by_key[("e01_anchor", "cs")]["whole_text"], r01_anchor_cs)
        self.assertEqual(e03_by_key[("cancellation", "cs")]["whole_text"], r01_cancel_cs)

        # Production Czech differs from historical R01 control and matches E04 exactly.
        anchor_deps = e02_by_key[("e01_anchor", "cs")]["departures"]
        self.assertNotEqual(texts.departures_text(anchor_deps, "cs"), r01_anchor_cs)
        self.assertEqual(texts.departures_text(anchor_deps, "cs"), e04.normalize(anchor_deps, "cs", speak_delay=False))


if __name__ == "__main__":
    unittest.main()
