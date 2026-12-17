"""Deterministic isolated unit tests for E04 departure pronunciation normalization."""

import ast
import copy
import inspect
import sys
import unittest

from experiments import e02_fragments as e02
from experiments import e04_pronunciation as e04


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
    }


class E04PronunciationTests(unittest.TestCase):
    def test_pure_stdlib_and_no_cli_or_production_imports(self):
        tree = ast.parse(inspect.getsource(e04))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        self.assertTrue(imported.issubset(sys.stdlib_module_names))
        self.assertFalse({"app", "sources", "tts", "experiments", "argparse", "subprocess"} & imported)
        self.assertFalse(hasattr(e04, "main"))

    def test_e02_fixtures_bilingual_parity_and_immutability(self):
        cases = e02.build_e02_cases(e02.DEFAULT_CASES, ("cs", "en"))
        self.assertEqual(len(cases), len(e02.DEFAULT_CASES) * 2)
        by_key = {(c["case_id"], c["lang"]): c for c in cases}

        for case in cases:
            deps = case["departures"]
            snapshot = copy.deepcopy(deps)
            lang = case["lang"]
            speak_delay = case["speak_delay"]

            orig = e02.format_whole_departures(deps, lang, speak_delay=speak_delay)
            norm = e04.normalize(deps, lang, speak_delay=speak_delay)

            self.assertEqual(deps, snapshot)
            self.assertEqual(bool(norm), bool(orig))
            self.assertEqual(orig, case["whole_text"])
            # Standard E02 fixtures contain only normal lines, 24h times, and minute/delay counts.
            self.assertFalse(any(ch.isdigit() for ch in norm), msg=f"{case['case_id']}:{lang} -> {norm!r}")

        self.assertEqual(
            e04.normalize(by_key[("e01_anchor", "cs")]["departures"], "cs"),
            "Odjezdy: linka A směr Náměstí Míru ve čtrnáct třicet dva, "
            "linka dvacet dva směr Karlovo náměstí ve čtrnáct třicet pět.",
        )
        self.assertEqual(
            e04.normalize(by_key[("e01_anchor", "en")]["departures"], "en"),
            "Departures: line A to Náměstí Míru at fourteen thirty-two, "
            "line twenty-two to Karlovo náměstí at fourteen thirty-five.",
        )
        self.assertEqual(
            e04.normalize(by_key[("unseen_line", "cs")]["departures"], "cs"),
            "Odjezdy: linka dvacet dva směr Karlovo náměstí ve čtrnáct třicet pět, "
            "linka sto třicet pět směr Florenc ve čtrnáct čtyřicet dva.",
        )
        self.assertEqual(
            e04.normalize(by_key[("unseen_line", "en")]["departures"], "en"),
            "Departures: line twenty-two to Karlovo náměstí at fourteen thirty-five, "
            "line one hundred thirty-five to Florenc at fourteen forty-two.",
        )
        self.assertEqual(
            e04.normalize(by_key[("cancellation", "cs")]["departures"], "cs"),
            "Odjezdy: linka sto jedna je zrušena, linka dvacet dva směr Bílá Hora ve čtrnáct čtyřicet.",
        )
        self.assertEqual(
            e04.normalize(by_key[("cancellation", "en")]["departures"], "en"),
            "Departures: line one hundred one is cancelled, line twenty-two to Bílá Hora at fourteen forty.",
        )
        self.assertEqual(
            e04.normalize(by_key[("delayed_trip", "cs")]["departures"], "cs", speak_delay=True),
            "Odjezdy: linka A směr Náměstí Míru ve čtrnáct třicet dva, "
            "linka dvacet dva směr Karlovo náměstí ve čtrnáct čtyřicet, zpoždění pět minut.",
        )
        self.assertEqual(
            e04.normalize(by_key[("delayed_trip", "en")]["departures"], "en", speak_delay=True),
            "Departures: line A to Náměstí Míru at fourteen thirty-two, "
            "line twenty-two to Karlovo náměstí at fourteen forty, five minutes delayed.",
        )
        # Same delayed fixture with speak_delay=False must omit delay clause (matches partial_time_change).
        self.assertEqual(
            e04.normalize(by_key[("delayed_trip", "cs")]["departures"], "cs", speak_delay=False),
            e04.normalize(by_key[("partial_time_change", "cs")]["departures"], "cs", speak_delay=False),
        )
        self.assertEqual(
            e04.normalize(by_key[("minutes_inflections_a", "cs")]["departures"], "cs"),
            "Odjezdy: linka A směr Náměstí Míru za jednu minutu, "
            "linka dvacet dva směr Karlovo náměstí za dvě minuty.",
        )
        self.assertEqual(
            e04.normalize(by_key[("minutes_inflections_a", "en")]["departures"], "en"),
            "Departures: line A to Náměstí Míru in one minute, "
            "line twenty-two to Karlovo náměstí in two minutes.",
        )
        self.assertEqual(
            e04.normalize(by_key[("minutes_inflections_b", "cs")]["departures"], "cs"),
            "Odjezdy: linka A směr Nemocnice Motol za čtyři minuty, "
            "linka dvacet dva směr Karlovo náměstí za pět minut.",
        )
        self.assertEqual(
            e04.normalize(by_key[("minutes_inflections_b", "en")]["departures"], "en"),
            "Departures: line A to Nemocnice Motol in four minutes, "
            "line twenty-two to Karlovo náměstí in five minutes.",
        )

    def test_24_hour_boundary_times_and_real_unpadded_hours(self):
        cases = [
            ("00:00", "v nula hodin", "at zero hundred"),
            ("00:05", "v nula nula pět", "at zero oh five"),
            ("00:30", "v nula třicet", "at zero thirty"),
            ("01:00", "v jednu hodinu", "at zero one hundred"),
            ("01:01", "v jednu nula jedna", "at zero one oh one"),
            ("02:00", "ve dvě hodiny", "at zero two hundred"),
            ("02:02", "ve dvě nula dvě", "at zero two oh two"),
            ("04:00", "ve čtyři hodiny", "at zero four hundred"),
            ("09:05", "v devět nula pět", "at zero nine oh five"),
            ("14:00", "ve čtrnáct hodin", "at fourteen hundred"),
            ("14:05", "ve čtrnáct nula pět", "at fourteen oh five"),
            ("14:32", "ve čtrnáct třicet dva", "at fourteen thirty-two"),
            ("21:00", "ve dvacet jedna hodin", "at twenty-one hundred"),
            ("23:59", "ve dvacet tři padesát devět", "at twenty-three fifty-nine"),
        ]
        for raw_time, exp_cs, exp_en in cases:
            deps = [_dep(line="A", headsign="Florenc", time=raw_time, minutes=9)]
            self.assertEqual(e04.normalize(deps, "cs"), f"Odjezdy: linka A směr Florenc {exp_cs}.")
            self.assertEqual(e04.normalize(deps, "en"), f"Departures: line A to Florenc {exp_en}.")

        # Real unpadded single-digit hours must match their zero-padded equivalents.
        for unpadded, padded in (("0:00", "00:00"), ("1:01", "01:01"), ("2:02", "02:02"), ("7:30", "07:30"), ("9:05", "09:05")):
            for lang in ("cs", "en"):
                self.assertEqual(
                    e04.normalize([_dep(line="A", headsign="Florenc", time=unpadded)], lang),
                    e04.normalize([_dep(line="A", headsign="Florenc", time=padded)], lang),
                    msg=f"{unpadded} vs {padded} ({lang})",
                )

    def test_minute_and_delay_grammatical_forms(self):
        minute_cases = [
            (0, "za nula minut", "in zero minutes"),
            (1, "za jednu minutu", "in one minute"),
            (2, "za dvě minuty", "in two minutes"),
            (4, "za čtyři minuty", "in four minutes"),
            (5, "za pět minut", "in five minutes"),
            (11, "za jedenáct minut", "in eleven minutes"),
            (21, "za dvacet jedna minut", "in twenty-one minutes"),
        ]
        for mins, exp_cs, exp_en in minute_cases:
            deps = [_dep(line="A", headsign="Florenc", time=None, minutes=mins)]
            self.assertEqual(e04.normalize(deps, "cs"), f"Odjezdy: linka A směr Florenc {exp_cs}.")
            self.assertEqual(e04.normalize(deps, "en"), f"Departures: line A to Florenc {exp_en}.")

        delay_cases = [
            (1, "zpoždění jedna minuta", "one minute delayed"),
            (2, "zpoždění dvě minuty", "two minutes delayed"),
            (4, "zpoždění čtyři minuty", "four minutes delayed"),
            (5, "zpoždění pět minut", "five minutes delayed"),
            (11, "zpoždění jedenáct minut", "eleven minutes delayed"),
            (21, "zpoždění dvacet jedna minut", "twenty-one minutes delayed"),
        ]
        for delay, exp_cs, exp_en in delay_cases:
            deps = [_dep(line="A", headsign="Florenc", time="14:32", delay_min=delay)]
            self.assertEqual(
                e04.normalize(deps, "cs", speak_delay=True),
                f"Odjezdy: linka A směr Florenc ve čtrnáct třicet dva, {exp_cs}.",
            )
            self.assertEqual(
                e04.normalize(deps, "en", speak_delay=True),
                f"Departures: line A to Florenc at fourteen thirty-two, {exp_en}.",
            )
            # With speak_delay=False, delay must never be emitted.
            self.assertEqual(
                e04.normalize(deps, "cs", speak_delay=False),
                "Odjezdy: linka A směr Florenc ve čtrnáct třicet dva.",
            )

        # Non-positive or missing delays never emit a delay clause even when speak_delay=True.
        for non_pos in (None, 0, -3):
            deps = [_dep(line="A", headsign="Florenc", time=None, minutes=5, delay_min=non_pos)]
            self.assertEqual(e04.normalize(deps, "cs", speak_delay=True), "Odjezdy: linka A směr Florenc za pět minut.")
            self.assertEqual(e04.normalize(deps, "en", speak_delay=True), "Departures: line A to Florenc in five minutes.")

    def test_lines_leading_zeros_letters_headsigns_and_unknowns(self):
        line_cases = [
            ("0", "nula", "zero"),
            ("1", "jedna", "one"),
            ("2", "dva", "two"),
            ("22", "dvacet dva", "twenty-two"),
            ("101", "sto jedna", "one hundred one"),
            ("135", "sto třicet pět", "one hundred thirty-five"),
            ("A", "A", "A"),
            ("AE", "AE", "AE"),
            ("S1", "S jedna", "S one"),
            ("X22", "X dvacet dva", "X twenty-two"),
            ("R10", "R deset", "R ten"),
            # Leading-zero IDs preserved verbatim (never collapsed via int()).
            ("00", "00", "00"),
            ("01", "01", "01"),
            ("02", "02", "02"),
            ("007", "007", "007"),
            ("S01", "S01", "S01"),
            # Unknown / non-standard / out-of-range tokens preserved verbatim.
            ("12A", "12A", "12A"),
            ("101/2", "101/2", "101/2"),
            ("N-1", "N-1", "N-1"),
            ("?", "?", "?"),
            ("10000", "10000", "10000"),
            ("\u0662\u0662", "\u0662\u0662", "\u0662\u0662"),
        ]
        for raw_line, exp_cs, exp_en in line_cases:
            deps = [_dep(line=raw_line, headsign="Florenc", time="14:32")]
            self.assertEqual(e04.normalize(deps, "cs"), f"Odjezdy: linka {exp_cs} směr Florenc ve čtrnáct třicet dva.")
            self.assertEqual(e04.normalize(deps, "en"), f"Departures: line {exp_en} to Florenc at fourteen thirty-two.")

        # Structured-field guarantee: digits and time-like tokens inside headsign are NEVER rewritten.
        tricky_headsign = "Terminál 1 / Linka 22 14:32 (01:01, 5 minut)"
        deps = [_dep(line="101", headsign=tricky_headsign, time="14:32")]
        self.assertEqual(
            e04.normalize(deps, "cs"),
            f"Odjezdy: linka sto jedna směr {tricky_headsign} ve čtrnáct třicet dva.",
        )
        self.assertEqual(
            e04.normalize(deps, "en"),
            f"Departures: line one hundred one to {tricky_headsign} at fourteen thirty-two.",
        )

        # Invalid/unknown clock-time tokens are preserved verbatim (no invented data).
        for bad_time in ("24:00", "25:10", "14:60", "14:5", "001:00", "14:32:00", "soon", "~14:32"):
            deps = [_dep(line="A", headsign="Florenc", time=bad_time)]
            self.assertEqual(e04.normalize(deps, "cs"), f"Odjezdy: linka A směr Florenc v {bad_time}.")
            self.assertEqual(e04.normalize(deps, "en"), f"Departures: line A to Florenc at {bad_time}.")

    def test_cancellations_untimed_trips_slicing_and_missing_headsign(self):
        # Empty and untimed trips return "".
        self.assertEqual(e04.normalize([], "cs"), "")
        self.assertEqual(e04.normalize([_dep(line="22", time=None, minutes=None)], "cs"), "")
        self.assertEqual(e04.normalize([_dep(line="22", time=None, minutes=None)], "en"), "")

        # Slicing parity with format_whole_departures: only deps[:2] are considered.
        two_untimed_then_timed = [
            _dep(line="1", time=None, minutes=None),
            _dep(line="2", time=None, minutes=None),
            _dep(line="22", time="14:32"),
        ]
        self.assertEqual(e02.format_whole_departures(two_untimed_then_timed, "cs"), "")
        self.assertEqual(e04.normalize(two_untimed_then_timed, "cs"), "")

        untimed_then_timed = [_dep(line="1", time=None, minutes=None), _dep(line="22", headsign="", time="14:32")]
        self.assertEqual(e02.format_whole_departures(untimed_then_timed, "cs"), "Odjezdy: linka 22 v 14:32.")
        self.assertEqual(e04.normalize(untimed_then_timed, "cs"), "Odjezdy: linka dvacet dva ve čtrnáct třicet dva.")
        self.assertEqual(e04.normalize(untimed_then_timed, "en"), "Departures: line twenty-two at fourteen thirty-two.")

        # Three timed trips announce only the first two.
        three_timed = [
            _dep(line="A", headsign="Můstek", time="14:32"),
            _dep(line="22", headsign="Bílá Hora", time="14:35"),
            _dep(line="135", headsign="Florenc", time="14:40"),
        ]
        self.assertNotIn("Florenc", e04.normalize(three_timed, "cs"))
        self.assertNotIn("Florenc", e04.normalize(three_timed, "en"))

        # Untimed cancelled trip IS announced and omits headsign, timing, and delay even with speak_delay=True.
        canceled_full = [_dep(line="01", headsign="U Lípy", time="14:32", minutes=5, delay_min=7, canceled=True)]
        canceled_untimed = [_dep(line="101", headsign="U Lípy", time=None, minutes=None, delay_min=4, canceled=True)]
        for lang, exp_full, exp_untimed in (
            ("cs", "Odjezdy: linka 01 je zrušena.", "Odjezdy: linka sto jedna je zrušena."),
            ("en", "Departures: line 01 is cancelled.", "Departures: line one hundred one is cancelled."),
        ):
            self.assertEqual(e04.normalize(canceled_full, lang, speak_delay=True), exp_full)
            self.assertEqual(e04.normalize(canceled_untimed, lang, speak_delay=True), exp_untimed)
            self.assertTrue(bool(e02.format_whole_departures(canceled_untimed, lang, speak_delay=True)))

        with self.assertRaises(ValueError):
            e04.normalize(three_timed, "de")

    def test_oversize_numeric_line_ids_preserved_without_int_limit(self):
        huge_num = "1" * 4301
        huge_prefixed = "S" + huge_num
        for raw_line in (huge_num, huge_prefixed, "10000", "S10000"):
            deps = [_dep(line=raw_line, headsign="", time="11:11")]
            self.assertEqual(e04.normalize(deps, "cs"), f"Odjezdy: linka {raw_line} v jedenáct jedenáct.")
            self.assertEqual(e04.normalize(deps, "en"), f"Departures: line {raw_line} at eleven eleven.")

        # Four-digit upper boundary still spells out cleanly.
        self.assertEqual(
            e04.normalize([_dep(line="9999", headsign="", time="11:11")], "cs"),
            "Odjezdy: linka devět tisíc devět set devadesát devět v jedenáct jedenáct.",
        )
        self.assertEqual(
            e04.normalize([_dep(line="S9999", headsign="", time="11:11")], "en"),
            "Departures: line S nine thousand nine hundred ninety-nine at eleven eleven.",
        )

    def test_delay_and_minutes_validation_ignores_invalid_values(self):
        # Supported positive integral values and ASCII integer strings for delay_min.
        valid_delays = [
            (1, "zpoždění jedna minuta", "one minute delayed"),
            (5.0, "zpoždění pět minut", "five minutes delayed"),
            ("1", "zpoždění jedna minuta", "one minute delayed"),
            (" 5 ", "zpoždění pět minut", "five minutes delayed"),
            ("+2", "zpoždění dvě minuty", "two minutes delayed"),
            ("05", "zpoždění pět minut", "five minutes delayed"),
        ]
        for raw_delay, exp_cs, exp_en in valid_delays:
            deps = [_dep(line="22", headsign="", time="12:34", delay_min=raw_delay)]
            self.assertEqual(
                e04.normalize(deps, "cs", speak_delay=True),
                f"Odjezdy: linka dvacet dva ve dvanáct třicet čtyři, {exp_cs}.",
                msg=repr(raw_delay),
            )
            self.assertEqual(
                e04.normalize(deps, "en", speak_delay=True),
                f"Departures: line twenty-two at twelve thirty-four, {exp_en}.",
                msg=repr(raw_delay),
            )

        # Invalid, non-integral, non-finite, huge, or non-positive optional delays are ignored while keeping the trip.
        ignored_delays = [
            "unknown", "", "   ", "2.5", "5.0", "inf", "-inf", "nan", "1e2",
            "1" * 4301, "\u0665",
            float("inf"), float("-inf"), float("nan"), 2.5, 0.0, -1.0, 1e308,
            0, -3, 10**5000, True, False, None, [], {},
        ]
        for idx, bad_delay in enumerate(ignored_delays):
            deps = [_dep(line="22", headsign="", time="12:34", delay_min=bad_delay)]
            self.assertEqual(
                e04.normalize(deps, "cs", speak_delay=True),
                "Odjezdy: linka dvacet dva ve dvanáct třicet čtyři.",
                msg=f"ignored_delay[{idx}] ({type(bad_delay).__name__})",
            )
            self.assertEqual(
                e04.normalize(deps, "en", speak_delay=True),
                "Departures: line twenty-two at twelve thirty-four.",
                msg=f"ignored_delay[{idx}] ({type(bad_delay).__name__})",
            )

        # Malformed minutes values are treated as untimed without crashing; valid string/integral floats work.
        for bad_min in ("unknown", float("inf"), float("nan"), 2.5, "1" * 4301, 10**5000, True):
            deps = [
                _dep(line="A", headsign="Florenc", time=None, minutes=bad_min),
                _dep(line="22", headsign="", time="12:34"),
            ]
            self.assertEqual(e04.normalize(deps, "cs"), "Odjezdy: linka dvacet dva ve dvanáct třicet čtyři.")
            self.assertEqual(e04.normalize(deps, "en"), "Departures: line twenty-two at twelve thirty-four.")

        self.assertEqual(
            e04.normalize([_dep(line="A", headsign="", time=None, minutes=" 1 "), _dep(line="22", headsign="", time=None, minutes=2.0)], "cs"),
            "Odjezdy: linka A za jednu minutu, linka dvacet dva za dvě minuty.",
        )
        self.assertEqual(
            e04.normalize([_dep(line="A", headsign="", time=None, minutes=" 1 "), _dep(line="22", headsign="", time=None, minutes=2.0)], "en"),
            "Departures: line A in one minute, line twenty-two in two minutes.",
        )
