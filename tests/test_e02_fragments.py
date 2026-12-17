"""Deterministic isolated regression tests for E02 reusable speech fragments."""

import contextlib
import io
import json
import os
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

from experiments import e01_persistent_piper as e01
from experiments import e02_fragments as e02
from tests.test_e01_persistent_piper import _setup_fake_piper_env
from tts import reader as reader_mod
from tts import texts as texts_mod


class E02FragmentsTests(unittest.TestCase):
    def test_bilingual_fixtures_e01_anchor_control_parity_and_inflections(self):
        cases = e02.build_e02_cases(e02.DEFAULT_CASES, ("cs", "en"), strategy="phrase")
        self.assertEqual(len(cases), len(e02.DEFAULT_CASES) * 2)
        self.assertTrue(all(c["fixture"] is True for c in cases))
        by_key = {(c["case_id"], c["lang"]): c for c in cases}

        e01_cases = {(c["case_id"], c["lang"]): c for c in e01.build_r01_cases(("departures", "departures_cancel"), ("cs", "en"))}
        for lang in ("cs", "en"):
            self.assertEqual(by_key[("e01_anchor", lang)]["whole_text"], e01_cases[("departures", lang)]["text"])
            self.assertEqual(by_key[("fully_cached_repeat", lang)]["whole_text"], e01_cases[("departures", lang)]["text"])
            self.assertEqual(by_key[("cancellation", lang)]["whole_text"], e01_cases[("departures_cancel", lang)]["text"])

        for c in cases:
            if c["r01_texts_compatible"]:
                self.assertEqual(c["whole_text"], texts_mod.departures_text(c["departures"], c["lang"], raw_cs=True))
                if c["lang"] == "en":
                    self.assertEqual(c["whole_text"], texts_mod.departures_text(c["departures"], "en"))

        self.assertIn("zpoždění 5 minut", by_key[("delayed_trip", "cs")]["whole_text"])
        self.assertIn("Zpoždění 5 minut.", [p["text"] for p in by_key[("delayed_trip", "cs")]["phrases"]])
        self.assertIn("5 minutes delayed", by_key[("delayed_trip", "en")]["whole_text"])
        self.assertIn("5 minutes delayed.", [p["text"] for p in by_key[("delayed_trip", "en")]["phrases"]])

        cs_min_a = [p["text"] for p in by_key[("minutes_inflections_a", "cs")]["phrases"]]
        cs_min_b = [p["text"] for p in by_key[("minutes_inflections_b", "cs")]["phrases"]]
        en_min_a = [p["text"] for p in by_key[("minutes_inflections_a", "en")]["phrases"]]
        en_min_b = [p["text"] for p in by_key[("minutes_inflections_b", "en")]["phrases"]]
        for expected, bucket in (
            ("za 1 minutu.", cs_min_a), ("za 2 minuty.", cs_min_a),
            ("za 4 minuty.", cs_min_b), ("za 5 minut.", cs_min_b),
            ("in 1 minute.", en_min_a), ("in 2 minutes.", en_min_a),
            ("in 4 minutes.", en_min_b), ("in 5 minutes.", en_min_b),
        ):
            self.assertIn(expected, bucket)

        zero_dep = [{"line": "22", "headsign": "Karlovo náměstí", "time": None, "minutes": 0, "canceled": False}]
        self.assertIn("za 0 minut.", [p["text"] for p in e02.plan_phrases(zero_dep, "cs")])
        self.assertIn("in 0 minutes.", [p["text"] for p in e02.plan_phrases(zero_dep, "en")])
        self.assertEqual(len(e02.plan_phrases(e01._synthetic_departures(False), "cs", strategy="trip")), 3)

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = e02.main(["list-cases", "--langs", "cs,en"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(len(payload["cases"]), len(cases))
        self.assertEqual(payload["manifest_sha256"], e01.sha256_json(cases))

    def test_individual_phrase_steps_durable_cache_and_readonly_assemble(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            piper_bin, espeak_dir, voices = _setup_fake_piper_env(root)
            out_dir = root / "out"
            cache_dir = root / "durable_cache"
            case = e02.build_e02_cases(("e01_anchor",), ("cs",))[0]

            with patch.dict(os.environ, {"FAKE_PIPER_SLOW_DELAY": "0.01", "FAKE_PIPER_LOAD_DELAY": "0.01"}):
                with contextlib.redirect_stdout(io.StringIO()):
                    rc_miss = e02.main([
                        "assemble-case", "--lang", "cs", "--case", "e01_anchor",
                        "--piper", piper_bin, "--espeak", espeak_dir,
                        "--voice-cs", voices["cs"], "--voice-en", voices["en"],
                        "--out-dir", str(out_dir), "--cache-dir", str(cache_dir),
                        "--no-thermal-guard", "--allow-live-piper",
                    ])
                self.assertEqual(rc_miss, 1)

                for idx in range(case["phrase_count"]):
                    buf = io.StringIO()
                    with contextlib.redirect_stdout(buf):
                        rc = e02.main([
                            "synth-phrase", "--lang", "cs", "--case", "e01_anchor",
                            "--phrase-index", str(idx), "--step-id", f"p{idx}",
                            "--piper", piper_bin, "--espeak", espeak_dir,
                            "--voice-cs", voices["cs"], "--voice-en", voices["en"],
                            "--out-dir", str(out_dir), "--cache-dir", str(cache_dir),
                            "--no-thermal-guard", "--allow-live-piper",
                        ])
                    self.assertEqual(rc, 0)
                    self.assertFalse(json.loads(buf.getvalue())["cache_hit"])

                hit_res = e02.run_phrase_step(
                    lang="cs", text=case["phrases"][0]["text"],
                    piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices,
                    cache_dir=cache_dir, out_dir=out_dir, step_id="p0_hit",
                )
                self.assertTrue(hit_res["cache_hit"])
                self.assertEqual(hit_res["generation_count"], 0)
                self.assertEqual(hit_res["bytes_written"], 0)

                with contextlib.redirect_stdout(io.StringIO()):
                    rc_asm = e02.main([
                        "assemble-case", "--lang", "cs", "--case", "e01_anchor",
                        "--trial-id", "asm_anchor_cs",
                        "--piper", piper_bin, "--espeak", espeak_dir,
                        "--voice-cs", voices["cs"], "--voice-en", voices["en"],
                        "--out-dir", str(out_dir), "--cache-dir", str(cache_dir),
                        "--no-thermal-guard", "--allow-live-piper",
                    ])
                self.assertEqual(rc_asm, 0)

            rec = json.loads((out_dir / "trials" / "asm_anchor_cs.json").read_text(encoding="utf-8"))
            self.assertEqual(rec["status"], "ok")
            frag = rec["measurements"]["fragments_short_lived"]
            self.assertEqual(frag["generation_count"], 0)
            self.assertEqual(frag["cache_hits"], case["phrase_count"])

            step_summary = e02.summarize_results(out_dir)
            self.assertEqual(step_summary["phrase_step_count"], case["phrase_count"] + 1)
            self.assertEqual(step_summary["benchmark_trial_count"], 1)

            with wave.open(frag["wav"]["path"], "rb") as awf:
                asm_pcm = awf.readframes(awf.getnframes())
                frame_bytes = awf.getnchannels() * awf.getsampwidth()
            for idx, jb in enumerate(frag["join"]["join_boundaries"]):
                with wave.open(frag["phrases"][idx]["wav"]["path"], "rb") as pwf:
                    expected_pcm = pwf.readframes(pwf.getnframes())
                self.assertEqual(asm_pcm[jb["start_frame"] * frame_bytes : jb["end_frame"] * frame_bytes], expected_pcm)
                if jb["pause_after_frames"] > 0:
                    pause_slice = asm_pcm[
                        jb["end_frame"] * frame_bytes : (jb["end_frame"] + jb["pause_after_frames"]) * frame_bytes
                    ]
                    self.assertEqual(pause_slice, b"\x00" * (jb["pause_after_frames"] * frame_bytes))

    # -- E02-01: Consistent guard-free timing across whole, cold/partial fragments, and steps --
    def test_e02_01_slow_guard_excluded_consistently_and_recorded_separately(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            piper_bin, espeak_dir, voices = _setup_fake_piper_env(root)
            out_dir = root / "out_guard_timing"
            cache_dir = root / "cache"
            guard_delay = 0.12
            guard_calls = [0]

            class _SlowGuard(e01.CoexistenceGuard):
                def check_before_load(self, exclude_pids=None):
                    guard_calls[0] += 1
                    time.sleep(guard_delay)
                    return {"waited_thermal_s": 0.0, "waited_live_piper_s": 0.0, "telemetry": {}}

            guard = _SlowGuard(max_temp_c=None, check_live_piper=False)
            anchor = e02.build_e02_cases(("e01_anchor",), ("cs",))[0]
            partial = e02.build_e02_cases(("partial_time_change",), ("cs",))[0]

            with patch.dict(os.environ, {"FAKE_PIPER_SLOW_DELAY": "0.01", "FAKE_PIPER_LOAD_DELAY": "0.01"}):
                # 1. Cold pair: 1 guard call for whole + 5 guard calls for fragments.
                t0 = time.monotonic()
                cold_res = e02.run_case_trial(
                    trial_id="cold_pair", mode="pair", case=anchor,
                    piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices,
                    out_dir=out_dir, cache_dir=cache_dir, cache_policy="reuse", guard=guard,
                )
                cold_outer = time.monotonic() - t0
                self.assertEqual(cold_res["status"], "ok")
                self.assertEqual(guard_calls[0], 6)
                w = cold_res["measurements"]["whole_short_lived"]
                f = cold_res["measurements"]["fragments_short_lived"]
                self.assertGreaterEqual(w["boundaries"]["guard_wait_s"], guard_delay * 0.85)
                self.assertGreaterEqual(f["boundaries"]["guard_wait_s"], guard_delay * 5 * 0.85)
                # Guard wait MUST be excluded from reported readiness timings!
                sum_phrases = sum(ev["phrase_ready_s"] for ev in f["phrases"])
                self.assertAlmostEqual(f["boundaries"]["all_phrases_ready_s"], sum_phrases, delta=0.01)
                self.assertAlmostEqual(
                    f["boundaries"]["assembled_ready_s"],
                    f["boundaries"]["all_phrases_ready_s"] + f["boundaries"]["concat_s"],
                    delta=0.01,
                )
                self.assertGreaterEqual(
                    cold_outer - (w["boundaries"]["completion_s"] + f["boundaries"]["assembled_ready_s"]),
                    guard_delay * 6 * 0.80,
                )

                # 2. Partial fragments (4 hits, 1 miss): exactly 1 guard call, excluded from readiness.
                guard_calls[0] = 0
                t1 = time.monotonic()
                part_res = e02.run_case_trial(
                    trial_id="partial_frag", mode="fragments_short_lived", case=partial,
                    piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices,
                    out_dir=out_dir, cache_dir=cache_dir, cache_policy="reuse", guard=guard,
                )
                part_outer = time.monotonic() - t1
                self.assertEqual(part_res["status"], "ok")
                self.assertEqual(guard_calls[0], 1)
                pf = part_res["measurements"]["fragments_short_lived"]
                self.assertGreaterEqual(pf["boundaries"]["guard_wait_s"], guard_delay * 0.85)
                self.assertGreaterEqual(part_outer - pf["boundaries"]["assembled_ready_s"], guard_delay * 0.80)

                # 3. Standalone synth-phrase miss: guard wait recorded separately and excluded from completion_s.
                guard_calls[0] = 0
                t2 = time.monotonic()
                step_res = e02.run_phrase_step(
                    lang="cs", text="v 15:00.", piper_bin=piper_bin, espeak_dir=espeak_dir,
                    voices=voices, cache_dir=cache_dir, out_dir=out_dir, step_id="slow_guard_step", guard=guard,
                )
                step_outer = time.monotonic() - t2
                self.assertEqual(step_res["status"], "ok")
                self.assertEqual(guard_calls[0], 1)
                self.assertGreaterEqual(step_res["boundaries"]["guard_wait_s"], guard_delay * 0.85)
                self.assertGreaterEqual(step_outer - step_res["boundaries"]["completion_s"], guard_delay * 0.80)

    # -- E02-02: Workload separation in summary JSON & Markdown --
    def test_e02_02_summary_separates_cache_states_strategies_pauses_and_groups_repeats(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            piper_bin, espeak_dir, voices = _setup_fake_piper_env(root)
            out_dir = root / "out_mix"
            cache_dir = root / "cache"
            c_phrase_def = e02.build_e02_cases(("e01_anchor",), ("cs",), strategy="phrase")[0]
            c_phrase_p0 = e02.build_e02_cases(
                ("e01_anchor",), ("cs",), strategy="phrase",
                pauses_ms={"after_intro_ms": 0, "within_trip_ms": 0, "between_trips_ms": 0},
            )[0]
            c_trip = e02.build_e02_cases(("e01_anchor",), ("cs",), strategy="trip")[0]

            with patch.dict(os.environ, {"FAKE_PIPER_SLOW_DELAY": "0.01", "FAKE_PIPER_LOAD_DELAY": "0.01"}):
                # Two comparable cold runs (fresh cache -> both 5 gen / 0 hits) MUST group together (n=2).
                e02.run_case_trial(
                    trial_id="cold_1", mode="pair", case=c_phrase_def, piper_bin=piper_bin,
                    espeak_dir=espeak_dir, voices=voices, out_dir=out_dir, cache_policy="fresh",
                )
                e02.run_case_trial(
                    trial_id="cold_2", mode="pair", case=c_phrase_def, piper_bin=piper_bin,
                    espeak_dir=espeak_dir, voices=voices, out_dir=out_dir, cache_policy="fresh",
                )
                # Populate durable cache then replay same e01_anchor (0 gen / 5 hits -> fully_cached, NOT cold!).
                e02.run_case_trial(
                    trial_id="warm_seed", mode="fragments_short_lived", case=c_phrase_def, piper_bin=piper_bin,
                    espeak_dir=espeak_dir, voices=voices, out_dir=out_dir, cache_dir=cache_dir, cache_policy="reuse",
                )
                e02.run_case_trial(
                    trial_id="warm_replay", mode="pair", case=c_phrase_def, piper_bin=piper_bin,
                    espeak_dir=espeak_dir, voices=voices, out_dir=out_dir, cache_dir=cache_dir, cache_policy="reuse",
                )
                # Different pause config & different strategy MUST get distinct summary rows.
                e02.run_case_trial(
                    trial_id="pause0_replay", mode="fragments_short_lived", case=c_phrase_p0, piper_bin=piper_bin,
                    espeak_dir=espeak_dir, voices=voices, out_dir=out_dir, cache_dir=cache_dir, cache_policy="reuse",
                )
                e02.run_case_trial(
                    trial_id="trip_cold", mode="fragments_short_lived", case=c_trip, piper_bin=piper_bin,
                    espeak_dir=espeak_dir, voices=voices, out_dir=out_dir, cache_dir=cache_dir, cache_policy="reuse",
                )

            summary = e02.summarize_results(out_dir)
            cases = summary["cases"]
            k_cold = "cs:e01_anchor:phrase:p120-40-180:cold:MMMMM"
            k_full = "cs:e01_anchor:phrase:p120-40-180:fully_cached:HHHHH"
            k_p0 = "cs:e01_anchor:phrase:p0-0-0:fully_cached:HHHHH"
            k_trip = "cs:e01_anchor:trip:p120-40-180:partial:HMM"  # Odjezdy. hit from phrase cache; 2 trip clauses miss!
            self.assertEqual(set(cases.keys()), {k_cold, k_full, k_p0, k_trip})
            self.assertEqual(cases[k_cold]["trial_count"], 3)  # cold_1, cold_2, warm_seed (all MMMMM)
            self.assertEqual(cases[k_cold]["generation_count"], 5)
            self.assertEqual(cases[k_cold]["cache_hits"], 0)
            self.assertEqual(cases[k_full]["trial_count"], 1)
            self.assertEqual(cases[k_full]["observed_cache_state"], "fully_cached")
            self.assertEqual(cases[k_full]["generation_count"], 0)
            self.assertEqual(cases[k_full]["cache_hits"], 5)

            md = (out_dir / "summary.md").read_text(encoding="utf-8")
            self.assertIn("cold (`MMMMM`)", md)
            self.assertIn("fully_cached (`HHHHH`)", md)
            self.assertIn("5 / 0", md)
            self.assertIn("0 / 5", md)
            self.assertIn("phrase (0/0/0)", md)
            self.assertIn("trip (120/40/180)", md)

    def test_reuse_progression_cold_partial_fully_cached_new_destination_and_rubric(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            piper_bin, espeak_dir, voices = _setup_fake_piper_env(root)
            out_dir = root / "out"

            with patch.dict(os.environ, {"FAKE_PIPER_SLOW_DELAY": "0.01", "FAKE_PIPER_LOAD_DELAY": "0.01"}), \
                 contextlib.redirect_stdout(io.StringIO()):
                rc = e02.main([
                    "run-sequence", "--mode", "pair", "--langs", "cs,en",
                    "--piper", piper_bin, "--espeak", espeak_dir,
                    "--voice-cs", voices["cs"], "--voice-en", voices["en"],
                    "--out-dir", str(out_dir), "--no-thermal-guard", "--allow-live-piper",
                ])
            self.assertEqual(rc, 0)

            summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["benchmark_trial_count"], len(e02.DEFAULT_CASES) * 2)
            self.assertEqual(summary["rejected_trials"], [])
            self.assertEqual(summary["contaminated_trials"], [])
            self.assertEqual(summary["listener_feedback_status"], "pending")

            by_lang_case = {(row["lang"], row["case_id"]): row for row in summary["cases"].values()}
            expected = {
                "e01_anchor": ("cold", 5, 0),
                "partial_time_change": ("partial", 1, 4),
                "fully_cached_repeat": ("fully_cached", 0, 5),
                "new_destination_opposite": ("partial", 1, 4),
                "unseen_line": ("partial", 2, 3),
                "cancellation": ("partial", 1, 3),
                "delayed_trip": ("partial", 1, 5),
                "minutes_inflections_a": ("partial", 2, 3),
                "minutes_inflections_b": ("partial", 3, 2),
            }
            for lang in ("cs", "en"):
                for cid, (exp_state, exp_gen, exp_hits) in expected.items():
                    row = by_lang_case[(lang, cid)]
                    self.assertEqual(row["observed_cache_state"], exp_state, msg=f"{lang}:{cid}")
                    self.assertEqual(row["generation_count"], exp_gen, msg=f"{lang}:{cid}")
                    self.assertEqual(row["cache_hits"], exp_hits, msg=f"{lang}:{cid}")

            # Verify fresh policy guarantees 0 disk hits even when durable cache is fully warm.
            anchor_cs = e02.build_e02_cases(("e01_anchor",), ("cs",))[0]
            with patch.dict(os.environ, {"FAKE_PIPER_SLOW_DELAY": "0.01", "FAKE_PIPER_LOAD_DELAY": "0.01"}):
                fresh_res = e02.run_case_trial(
                    trial_id="fresh_check", mode="fragments_short_lived", case=anchor_cs,
                    piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices,
                    out_dir=out_dir, cache_policy="fresh",
                )
            self.assertEqual(fresh_res["status"], "ok")
            self.assertEqual(fresh_res["measurements"]["fragments_short_lived"]["cache_hits"], 0)
            self.assertEqual(fresh_res["measurements"]["fragments_short_lived"]["generation_count"], 5)

            rubric = Path(summary["listening_rubric_path"]).read_text(encoding="utf-8")
            for heading in ("Intelligibility", "Pronunciation", "Rhythm", "Joins", "pending"):
                self.assertIn(heading, rubric)

    # -- E02-03: Strict record integrity on resume & summary, plus malformed JSON resilience --
    def test_e02_03_integrity_rejects_tampered_join_case_fingerprint_and_malformed_json(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            piper_bin, espeak_dir, voices = _setup_fake_piper_env(root)
            out_dir = root / "out_int"
            case = e02.build_e02_cases(("e01_anchor",), ("cs",))[0]

            with patch.dict(os.environ, {"FAKE_PIPER_SLOW_DELAY": "0.01", "FAKE_PIPER_LOAD_DELAY": "0.01"}):
                fresh_ok = e02.run_case_trial(
                    trial_id="fresh_ok", mode="pair", case=case, piper_bin=piper_bin,
                    espeak_dir=espeak_dir, voices=voices, out_dir=out_dir, cache_policy="fresh",
                )
                self.assertEqual(fresh_ok["status"], "ok")
                # Normal replay with --resume returns valid cached fresh trial without re-running!
                replayed = e02.run_case_trial(
                    trial_id="fresh_ok", mode="pair", case=case, piper_bin=piper_bin,
                    espeak_dir=espeak_dir, voices=voices, out_dir=out_dir, cache_policy="fresh", resume=True,
                )
                self.assertEqual(
                    replayed["measurements"]["fragments_short_lived"]["wav"]["path"],
                    fresh_ok["measurements"]["fragments_short_lived"]["wav"]["path"],
                )

            # 1. Reversed join_boundaries MUST fail validation.
            t_rev = json.loads(json.dumps(fresh_ok))
            t_rev["measurements"]["fragments_short_lived"]["join"]["join_boundaries"].reverse()
            self.assertTrue(e02.validate_trial_record(t_rev, check_disk=True))

            # 2. Tampered case whole_text (even keeping stored fingerprint untouched) MUST fail validation & resume!
            t_txt = json.loads(json.dumps(fresh_ok))
            t_txt["case"]["whole_text"] = "Nonsense text."
            self.assertTrue(e02.validate_trial_record(t_txt, check_disk=True))
            trial_file = out_dir / "trials" / "fresh_ok.json"
            e01.atomic_write_json(trial_file, t_txt)
            self.assertEqual(e02.summarize_results(out_dir)["benchmark_trial_count"], 0)
            with patch.dict(os.environ, {"FAKE_PIPER_SLOW_DELAY": "0.01", "FAKE_PIPER_LOAD_DELAY": "0.01"}):
                fixed = e02.run_case_trial(
                    trial_id="fresh_ok", mode="pair", case=case, piper_bin=piper_bin,
                    espeak_dir=espeak_dir, voices=voices, out_dir=out_dir, cache_policy="fresh", resume=True,
                )
            self.assertEqual(fixed["case"]["whole_text"], case["whole_text"])
            self.assertNotEqual(
                fixed["measurements"]["fragments_short_lived"]["wav"]["path"],
                fresh_ok["measurements"]["fragments_short_lived"]["wav"]["path"],
            )

            # 3. Tampered join offset / pause / cache_key / fingerprint MUST fail validation.
            for mutate in (
                lambda r: r["measurements"]["fragments_short_lived"]["join"]["join_boundaries"][1].__setitem__("start_frame", 0),
                lambda r: r["measurements"]["fragments_short_lived"]["join"]["join_boundaries"][0].__setitem__("pause_after_ms", 999),
                lambda r: r["measurements"]["fragments_short_lived"]["phrases"][0].__setitem__("cache_key", "0" * 64),
                lambda r: r.__setitem__("request_fingerprint", "f" * 64),
            ):
                bad = json.loads(json.dumps(fixed))
                mutate(bad)
                self.assertTrue(e02.validate_trial_record(bad, check_disk=True))

            # 4. Malformed JSON records (list, string, null, bad nested types) MUST be rejected without crashing!
            (out_dir / "trials" / "malformed_list.json").write_text("[]", encoding="utf-8")
            (out_dir / "trials" / "malformed_str.json").write_text('"oops"', encoding="utf-8")
            (out_dir / "trials" / "malformed_nested.json").write_text(
                json.dumps({"trial_id": "bad", "kind": "e02_benchmark", "status": "ok", "provenance": "not-a-dict"}),
                encoding="utf-8",
            )
            (out_dir / "steps").mkdir(exist_ok=True)
            (out_dir / "steps" / "malformed_step.json").write_text("null", encoding="utf-8")
            s = e02.summarize_results(out_dir)
            self.assertEqual(s["benchmark_trial_count"], 1)
            self.assertEqual(len(s["rejected_trials"]), 4)

    def test_e02_03_metric_reconciliation_and_sibling_isolation(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            piper_bin, espeak_dir, voices = _setup_fake_piper_env(root)
            out_dir = root / "out_sib"
            cache_dir = root / "cache"
            case = e02.build_e02_cases(("e01_anchor",), ("cs",))[0]

            with patch.dict(os.environ, {"FAKE_PIPER_SLOW_DELAY": "0.01", "FAKE_PIPER_LOAD_DELAY": "0.01"}):
                cold_pair = e02.run_case_trial(
                    trial_id="cold_pair", mode="pair", case=case, piper_bin=piper_bin,
                    espeak_dir=espeak_dir, voices=voices, out_dir=out_dir, cache_dir=cache_dir, cache_policy="reuse",
                )
                valid_replay = e02.run_case_trial(
                    trial_id="valid_replay", mode="pair", case=case, piper_bin=piper_bin,
                    espeak_dir=espeak_dir, voices=voices, out_dir=out_dir, cache_dir=cache_dir, cache_policy="reuse",
                )
                valid_step = e02.run_phrase_step(
                    lang="cs", text="Odjezdy.", piper_bin=piper_bin, espeak_dir=espeak_dir,
                    voices=voices, cache_dir=cache_dir, out_dir=out_dir, step_id="valid_step",
                )
                valid_chk = e02.run_safety_check(
                    "format_guard", piper_bin=piper_bin, espeak_dir=espeak_dir,
                    voices=voices, out_dir=out_dir,
                )
            self.assertEqual(cold_pair["status"], "ok")
            self.assertEqual(valid_replay["status"], "ok")
            self.assertEqual(valid_step["status"], "ok")
            self.assertTrue(valid_chk["passed"])

            cold_path = out_dir / "trials" / "cold_pair.json"
            mutations = [
                ("list_mode", lambda r: r.update(mode=[])),
                ("object_mode", lambda r: r.update(mode={})),
                ("unexpected_arm", lambda r: r["measurements"].update(extra={})),
                ("missing_child_cpu", lambda r: r["measurements"]["fragments_short_lived"].pop("child_cpu_s")),
                ("bad_framerate_type", lambda r: r["measurements"]["fragments_short_lived"]["wav"].__setitem__("framerate", "abc")),
                ("negative_bytes", lambda r: r["measurements"]["fragments_short_lived"].__setitem__("bytes_written", -123)),
                ("inflated_assembled_ready", lambda r: r["measurements"]["fragments_short_lived"]["boundaries"].update(
                    {"assembled_ready_s": 1000.0, "completion_s": 1000.0}
                )),
                ("nonfinite_cpu", lambda r: r["measurements"]["whole_short_lived"].__setitem__("child_cpu_s", float("inf"))),
                ("bad_thermal_temp", lambda r: r["thermal_after"].__setitem__("temp_c", "hot")),
                ("phrase_cpu_mismatch", lambda r: r["measurements"]["fragments_short_lived"].__setitem__("child_cpu_s", 99.0)),
            ]
            for name, mutate in mutations:
                edited = json.loads(json.dumps(cold_pair))
                mutate(edited)
                self.assertTrue(e02.validate_trial_record(edited, check_disk=True), msg=name)
                if name != "nonfinite_cpu":
                    e01.atomic_write_json(cold_path, edited)
                    s = e02.summarize_results(out_dir)
                    self.assertEqual(s["benchmark_trial_count"], 1, msg=name)
                    self.assertEqual(len(s["rejected_trials"]), 1, msg=name)
                    self.assertEqual(s["rejected_trials"][0]["trial_id"], "cold_pair", msg=name)
                    self.assertIn("cs:e01_anchor:phrase:p120-40-180:fully_cached:HHHHH", s["cases"], msg=name)

            # Resume MUST reject tampered cold_pair and re-run cleanly!
            with patch.dict(os.environ, {"FAKE_PIPER_SLOW_DELAY": "0.01", "FAKE_PIPER_LOAD_DELAY": "0.01"}):
                recovered = e02.run_case_trial(
                    trial_id="cold_pair", mode="pair", case=case, piper_bin=piper_bin,
                    espeak_dir=espeak_dir, voices=voices, out_dir=out_dir, cache_dir=cache_dir,
                    cache_policy="reuse", resume=True,
                )
            self.assertEqual(recovered["status"], "ok")

            # Tampered step & check records (missing/wrong-type metrics) are rejected while valid siblings remain!
            bad_step = json.loads(json.dumps(valid_step))
            bad_step["step_id"] = "bad_step"
            bad_step["bytes_written"] = -5
            e01.atomic_write_json(out_dir / "steps" / "bad_step.json", bad_step)

            bad_chk = json.loads(json.dumps(valid_chk))
            bad_chk["trial_id"] = "check_bad_wall"
            bad_chk["wall_s"] = "not-a-number"
            e01.atomic_write_json(out_dir / "trials" / "check_bad_wall.json", bad_chk)

            s_final = e02.summarize_results(out_dir)
            self.assertEqual(s_final["benchmark_trial_count"], 2)
            self.assertEqual(s_final["phrase_step_count"], 1)
            self.assertEqual(s_final["check_trial_count"], 1)
            self.assertEqual(len(s_final["rejected_trials"]), 2)

    # -- E02-04: Cancel during cache hit inspect_wav AND cancel_during no-start path --
    def test_e02_04_cancel_during_cache_hit_and_cancel_during_requires_confirmed_start(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            piper_bin, espeak_dir, voices = _setup_fake_piper_env(root)
            cache_dir = root / "cache"
            out_dir = root / "out_cancel"

            with patch.dict(os.environ, {"FAKE_PIPER_SLOW_DELAY": "0.01", "FAKE_PIPER_LOAD_DELAY": "0.01"}):
                # Seed cache entry first.
                seed = e02.run_phrase_step(
                    lang="cs", text="Odjezdy.", piper_bin=piper_bin, espeak_dir=espeak_dir,
                    voices=voices, cache_dir=cache_dir,
                )
                self.assertFalse(seed["cache_hit"])

                # 1. Cancel DURING inspect_wav on a cache HIT MUST raise RequestCancelledError (not ok!).
                cancel_ev = threading.Event()
                in_inspect = threading.Event()
                release_inspect = threading.Event()
                orig_inspect = e01.inspect_wav

                def blocking_inspect(path):
                    info = orig_inspect(path)
                    in_inspect.set()
                    release_inspect.wait(timeout=15.0)
                    return info

                hit_outcome: dict = {}
                with patch.object(e01, "inspect_wav", side_effect=blocking_inspect):
                    def _hit_worker():
                        try:
                            hit_outcome["res"] = e02.run_phrase_step(
                                lang="cs", text="Odjezdy.", piper_bin=piper_bin, espeak_dir=espeak_dir,
                                voices=voices, cache_dir=cache_dir, cancel_event=cancel_ev,
                            )
                        except e01.RequestCancelledError as exc:
                            hit_outcome["cancelled"] = str(exc)

                    th = threading.Thread(target=_hit_worker, daemon=True)
                    th.start()
                    self.assertTrue(in_inspect.wait(timeout=15.0))
                    cancel_ev.set()
                    release_inspect.set()
                    th.join(timeout=15.0)

                self.assertIn("cancelled", hit_outcome)
                self.assertNotIn("res", hit_outcome)
                # Valid cache entry must remain intact after cancelled read!
                self.assertTrue(Path(seed["wav"]["path"]).is_file())

                # 2. cancel_during MUST fail when worker never confirms active start (no-start path).
                class _SlowWaitGuard(e01.CoexistenceGuard):
                    def check_before_load(self, exclude_pids=None):
                        time.sleep(0.25)
                        return {"waited_thermal_s": 0.0, "waited_live_piper_s": 0.0, "telemetry": {}}

                no_start = e02.run_safety_check(
                    "cancel_during", piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices,
                    out_dir=out_dir, start_wait_s=0.05, guard=_SlowWaitGuard(max_temp_c=None, check_live_piper=False),
                )
                self.assertFalse(no_start["passed"])
                self.assertEqual(no_start["status"], "failed")
                self.assertFalse(no_start["details"]["worker_started"])
                self.assertFalse(no_start["details"]["follow_up_ok"])

            # 3. Normal run-checks passes all four checks via CLI.
            out_ok = root / "out_checks_ok"
            with patch.dict(os.environ, {"FAKE_PIPER_SLOW_LEN": "50", "FAKE_PIPER_SLOW_DELAY": "0.4", "FAKE_PIPER_LOAD_DELAY": "0.01"}), \
                 contextlib.redirect_stdout(io.StringIO()):
                rc = e02.main([
                    "run-checks", "--piper", piper_bin, "--espeak", espeak_dir,
                    "--voice-cs", voices["cs"], "--voice-en", voices["en"],
                    "--out-dir", str(out_ok), "--no-thermal-guard", "--allow-live-piper",
                ])
            self.assertEqual(rc, 0)
            summary = e02.summarize_results(out_ok)
            self.assertEqual(summary["check_trial_count"], len(e02.CHECKS))
            for chk in e02.CHECKS:
                self.assertTrue(summary["checks"][chk]["passed"])

            # 4. Restored r1 regression: cancel during offline inspect_wav right before atomic cache publish -> zero cache leak!
            pub_cache = root / "inspect_cancel_publish_cache"
            pub_cancel_ev = threading.Event()
            pub_in_inspect = threading.Event()
            pub_release = threading.Event()
            orig_inspect2 = e01.inspect_wav

            def blocking_pub_inspect(path):
                info = orig_inspect2(path)
                pub_in_inspect.set()
                pub_release.wait(timeout=15.0)
                return info

            pub_outcome: dict = {}
            with patch.dict(os.environ, {"FAKE_PIPER_SLOW_DELAY": "0.01", "FAKE_PIPER_LOAD_DELAY": "0.01"}), \
                 patch.object(e01, "inspect_wav", side_effect=blocking_pub_inspect):
                def _pub_run():
                    try:
                        pub_outcome["res"] = e02.run_phrase_step(
                            lang="cs", text="Odjezdy.", piper_bin=piper_bin, espeak_dir=espeak_dir,
                            voices=voices, cache_dir=pub_cache, cancel_event=pub_cancel_ev,
                        )
                    except e01.RequestCancelledError as exc:
                        pub_outcome["cancelled"] = str(exc)

                th2 = threading.Thread(target=_pub_run, daemon=True)
                th2.start()
                self.assertTrue(pub_in_inspect.wait(timeout=15.0))
                pub_cancel_ev.set()
                pub_release.set()
                th2.join(timeout=15.0)

            self.assertIn("cancelled", pub_outcome)
            self.assertEqual(list(pub_cache.iterdir()), [])

    # -- E02-05: espeak_data_sha256, malformed nested metadata, readonly non-mutating, no repeated hashing --
    def test_e02_05_invalidation_espeak_data_malformed_nested_meta_readonly_and_hash_reuse(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            piper_bin, espeak_dir, voices = _setup_fake_piper_env(root)
            phontab = Path(espeak_dir) / "phontab"
            phontab.write_bytes(b"espeak-phoneme-table-v1")
            cache_dir = root / "cache"

            with patch.dict(os.environ, {"FAKE_PIPER_SLOW_DELAY": "0.01", "FAKE_PIPER_LOAD_DELAY": "0.01"}):
                r1 = e02.run_phrase_step(
                    lang="cs", text="Odjezdy.", piper_bin=piper_bin, espeak_dir=espeak_dir,
                    voices=voices, cache_dir=cache_dir,
                )
                self.assertFalse(r1["cache_hit"])
                key1 = r1["cache_key"]
                wav_p = Path(r1["wav"]["path"])
                meta_p = cache_dir / f"{key1}.meta.json"

                # 1. Replacing meta["model_identity"] with a JSON string MUST NOT raise AttributeError;
                #    under readonly it returns miss WITHOUT mutating files; under reuse it invalidates & recovers!
                corrupt_meta = json.loads(meta_p.read_text(encoding="utf-8"))
                corrupt_meta["model_identity"] = "not-a-dict-string"
                meta_p.write_text(json.dumps(corrupt_meta), encoding="utf-8")

                with self.assertRaises(e01.TrialValidationError):
                    e02.run_phrase_step(
                        lang="cs", text="Odjezdy.", piper_bin=piper_bin, espeak_dir=espeak_dir,
                        voices=voices, cache_dir=cache_dir, cache_policy="readonly",
                    )
                # Readonly MUST NOT delete corrupt cache files!
                self.assertTrue(wav_p.is_file())
                self.assertTrue(meta_p.is_file())

                r_rec = e02.run_phrase_step(
                    lang="cs", text="Odjezdy.", piper_bin=piper_bin, espeak_dir=espeak_dir,
                    voices=voices, cache_dir=cache_dir, cache_policy="reuse",
                )
                self.assertFalse(r_rec["cache_hit"])
                self.assertEqual(r_rec["invalidation_reason"], "corrupt_meta")

                # 2. Truncated WAV -> invalidated as corrupt_wav without crashing.
                wav_p.write_bytes(b"RIFF\x00\x00")
                r_trunc = e02.run_phrase_step(
                    lang="cs", text="Odjezdy.", piper_bin=piper_bin, espeak_dir=espeak_dir,
                    voices=voices, cache_dir=cache_dir,
                )
                self.assertFalse(r_trunc["cache_hit"])
                self.assertEqual(r_trunc["invalidation_reason"], "corrupt_wav")

                # 3. Changing espeak pronunciation data in place invalidates model_identity -> new key, no stale hit!
                phontab.write_bytes(b"espeak-phoneme-table-v2")
                r_espeak = e02.run_phrase_step(
                    lang="cs", text="Odjezdy.", piper_bin=piper_bin, espeak_dir=espeak_dir,
                    voices=voices, cache_dir=cache_dir,
                )
                self.assertNotEqual(r_espeak["cache_key"], key1)
                self.assertFalse(r_espeak["cache_hit"])
                self.assertNotEqual(
                    r_espeak["model_identity"]["espeak_data_sha256"],
                    r1["model_identity"]["espeak_data_sha256"],
                )

                # 4. Pair trial with 5 phrases hashes espeak_dir ONCE (via provenance), NOT per phrase or per arm!
                case = e02.build_e02_cases(("e01_anchor",), ("cs",))[0]
                espeak_hash_calls = [0]
                orig_hash_espeak = e02.hash_espeak_data

                def counting_hash(d):
                    espeak_hash_calls[0] += 1
                    return orig_hash_espeak(d)

                with patch.object(e02, "hash_espeak_data", side_effect=counting_hash):
                    pair_res = e02.run_case_trial(
                        trial_id="once_hash", mode="pair", case=case, piper_bin=piper_bin,
                        espeak_dir=espeak_dir, voices=voices, out_dir=root / "out_once", cache_dir=cache_dir,
                    )
                self.assertEqual(pair_res["status"], "ok")
                self.assertEqual(espeak_hash_calls[0], 1)

            # 5. Silent WAV is never cached and returns exit code 1.
            out_silent = root / "out_silent"
            with patch.dict(os.environ, {"FAKE_PIPER_SILENT": "1", "FAKE_PIPER_SLOW_DELAY": "0.01"}), \
                 contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc_s = e02.main([
                    "run-case", "--mode", "fragments_short_lived", "--lang", "cs", "--case", "e01_anchor",
                    "--piper", piper_bin, "--espeak", espeak_dir,
                    "--voice-cs", voices["cs"], "--voice-en", voices["en"],
                    "--out-dir", str(out_silent), "--no-thermal-guard", "--allow-live-piper",
                ])
            self.assertEqual(rc_s, 1)
            self.assertEqual(e02.FragmentCache(out_silent / "fragment_cache").storage_footprint()["wav_files"], 0)
            self.assertEqual(e02.summarize_results(out_silent)["benchmark_trial_count"], 0)

    # -- E02-06: Restored r1 regressions (cross-voice, PCM tamper, partial cache, model/config change, missing voice) --
    def test_e02_06_restored_invalidation_voice_model_config_and_missing_voice(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            piper_bin, espeak_dir, voices = _setup_fake_piper_env(root)
            cache_dir = root / "cache"

            with patch.dict(os.environ, {"FAKE_PIPER_SLOW_DELAY": "0.01", "FAKE_PIPER_LOAD_DELAY": "0.01"}):
                r1 = e02.run_phrase_step(
                    lang="cs", text="Odjezdy.", piper_bin=piper_bin, espeak_dir=espeak_dir,
                    voices=voices, cache_dir=cache_dir,
                )
                self.assertFalse(r1["cache_hit"])
                key1 = r1["cache_key"]
                wav_p = Path(r1["wav"]["path"])
                meta_p = cache_dir / f"{key1}.meta.json"

                # Cross-voice isolation: identical text in EN produces distinct key & miss.
                r_en = e02.run_phrase_step(
                    lang="en", text="Odjezdy.", piper_bin=piper_bin, espeak_dir=espeak_dir,
                    voices=voices, cache_dir=cache_dir,
                )
                self.assertNotEqual(r_en["cache_key"], key1)
                self.assertFalse(r_en["cache_hit"])

                # Corrupt WAV bytes -> invalidated & cleanly re-synthesized.
                wav_p.write_bytes(b"not-a-wav")
                r2 = e02.run_phrase_step(
                    lang="cs", text="Odjezdy.", piper_bin=piper_bin, espeak_dir=espeak_dir,
                    voices=voices, cache_dir=cache_dir,
                )
                self.assertFalse(r2["cache_hit"])
                self.assertEqual(r2["invalidation_reason"], "corrupt_wav")

                # Valid WAV header with altered PCM bytes (hash mismatch) -> invalidated.
                with wave.open(str(wav_p), "wb") as wf:
                    wf.setnchannels(1)
                    wf.setsampwidth(2)
                    wf.setframerate(22050)
                    wf.writeframes(b"\x01\x02" * 500)
                r3 = e02.run_phrase_step(
                    lang="cs", text="Odjezdy.", piper_bin=piper_bin, espeak_dir=espeak_dir,
                    voices=voices, cache_dir=cache_dir,
                )
                self.assertFalse(r3["cache_hit"])
                self.assertEqual(r3["invalidation_reason"], "hash_or_format_mismatch")

                # Corrupt meta JSON -> invalidated.
                meta_p.write_text("{broken-json", encoding="utf-8")
                r4 = e02.run_phrase_step(
                    lang="cs", text="Odjezdy.", piper_bin=piper_bin, espeak_dir=espeak_dir,
                    voices=voices, cache_dir=cache_dir,
                )
                self.assertFalse(r4["cache_hit"])
                self.assertEqual(r4["invalidation_reason"], "corrupt_meta")

                # Partial cache (missing meta JSON) -> invalidated.
                meta_p.unlink()
                r5 = e02.run_phrase_step(
                    lang="cs", text="Odjezdy.", piper_bin=piper_bin, espeak_dir=espeak_dir,
                    voices=voices, cache_dir=cache_dir,
                )
                self.assertFalse(r5["cache_hit"])
                self.assertEqual(r5["invalidation_reason"], "incomplete_entry")

                # Tampered metadata text -> invalidated.
                bad_meta = json.loads(meta_p.read_text(encoding="utf-8"))
                bad_meta["text"] = "Tampered."
                meta_p.write_text(json.dumps(bad_meta), encoding="utf-8")
                r6 = e02.run_phrase_step(
                    lang="cs", text="Odjezdy.", piper_bin=piper_bin, espeak_dir=espeak_dir,
                    voices=voices, cache_dir=cache_dir,
                )
                self.assertFalse(r6["cache_hit"])
                self.assertEqual(r6["invalidation_reason"], "metadata_mismatch")

                # Changing voice weights OR voice config invalidates model identity -> miss.
                Path(voices["cs"]).write_bytes(b"fake-cs-onnx-model-v2")
                r7 = e02.run_phrase_step(
                    lang="cs", text="Odjezdy.", piper_bin=piper_bin, espeak_dir=espeak_dir,
                    voices=voices, cache_dir=cache_dir,
                )
                self.assertNotEqual(r7["cache_key"], key1)
                self.assertFalse(r7["cache_hit"])

                Path(voices["cs"] + ".json").write_text('{"audio":{"sample_rate":22050,"v":2}}', encoding="utf-8")
                r8 = e02.run_phrase_step(
                    lang="cs", text="Odjezdy.", piper_bin=piper_bin, espeak_dir=espeak_dir,
                    voices=voices, cache_dir=cache_dir,
                )
                self.assertNotEqual(r8["cache_key"], r7["cache_key"])
                self.assertFalse(r8["cache_hit"])

            # Missing voice file fails cleanly on both whole_short_lived and fragments_short_lived.
            for mode in ("whole_short_lived", "fragments_short_lived"):
                out_missing = root / f"out_missing_{mode}"
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    rc_m = e02.main([
                        "run-case", "--mode", mode, "--lang", "cs", "--case", "e01_anchor",
                        "--piper", piper_bin, "--espeak", espeak_dir,
                        "--voice-cs", str(root / "missing.onnx"), "--voice-en", voices["en"],
                        "--out-dir", str(out_missing), "--no-thermal-guard", "--allow-live-piper",
                    ])
                self.assertEqual(rc_m, 1, msg=mode)
                self.assertEqual(e02.summarize_results(out_missing)["benchmark_trial_count"], 0, msg=mode)

    def test_format_guard_and_silent_readiness_timing_excludes_offline_inspect(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            piper_bin, espeak_dir, voices = _setup_fake_piper_env(root)

            def _make_wav(path: Path, ch: int, sw: int, rate: int) -> None:
                with wave.open(str(path), "wb") as wf:
                    wf.setnchannels(ch)
                    wf.setsampwidth(sw)
                    wf.setframerate(rate)
                    wf.writeframes((b"\x90" if sw == 1 else b"\x10\x20") * 100 * ch)

            base = root / "base.wav"
            _make_wav(base, 1, 2, 22050)
            for label, params in (("rate", (1, 2, 16000)), ("ch", (2, 2, 22050)), ("sw", (1, 1, 22050))):
                other = root / f"{label}.wav"
                _make_wav(other, *params)
                bad_out = root / f"joined_{label}.wav"
                with self.assertRaises(e01.TrialValidationError):
                    e02.concat_wavs(
                        [{"wav_path": base, "pause_after_ms": 40}, {"wav_path": other, "pause_after_ms": 0}],
                        bad_out, base_dir=root,
                    )
                self.assertFalse(bad_out.exists())

            inspect_sleep = 0.25
            orig_inspect = e01.inspect_wav
            spans: list[tuple[float, float]] = []

            def slow_inspect(path):
                t_in = time.monotonic()
                time.sleep(inspect_sleep)
                res = orig_inspect(path)
                spans.append((t_in, time.monotonic()))
                return res

            case = e02.build_e02_cases(("e01_anchor",), ("cs",))[0]
            out_dir = root / "out_timing"
            with patch.dict(os.environ, {"FAKE_PIPER_SLOW_DELAY": "0.01", "FAKE_PIPER_LOAD_DELAY": "0.01"}), \
                 patch.object(e01, "inspect_wav", side_effect=slow_inspect):
                for mode in ("whole_short_lived", "fragments_short_lived"):
                    spans.clear()
                    t_outer0 = time.monotonic()
                    res = e02.run_case_trial(
                        trial_id=f"timing_{mode}", mode=mode, case=case,
                        piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices,
                        out_dir=out_dir, cache_policy="fresh",
                    )
                    outer_wall = time.monotonic() - t_outer0
                    self.assertEqual(res["status"], "ok")
                    b = res["measurements"][mode]["boundaries"]
                    self.assertIsNone(b["player_start_s"])
                    self.assertIsNone(b["audible_onset_s"])
                    self.assertEqual(b["unavailable_timestamps"], ["player_start_s", "audible_onset_s"])
                    self.assertGreaterEqual(len(spans), 1)
                    total_inspect_s = sum(t_out - t_in for t_in, t_out in spans)
                    self.assertLessEqual(b["completion_s"], spans[0][0] - t_outer0 + 0.05)
                    self.assertGreaterEqual(outer_wall - b["completion_s"], total_inspect_s * 0.85)

    def test_path_safety_symlinks_and_e01_coexistence_guard_contamination(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            piper_bin, espeak_dir, voices = _setup_fake_piper_env(root)
            outside = root / "outside"
            outside.mkdir()
            sentinel = outside / "keep.txt"
            sentinel.write_text("leave", encoding="utf-8")

            for bad in (Path(reader_mod.CACHE), Path(reader_mod.ROOT) / "state"):
                with self.assertRaises(ValueError):
                    e02.FragmentCache(bad)

            cache_dir = root / "sym_cache"
            cache_dir.mkdir()
            mid = e02.build_model_identity(piper_bin, espeak_dir, "cs", voices["cs"])
            key = e02.compute_fragment_key(mid, "cs", "Odjezdy.")
            os.symlink(str(sentinel), str(cache_dir / f"{key}.wav"))
            with self.assertRaises(ValueError):
                e02.run_phrase_step(
                    lang="cs", text="Odjezdy.", piper_bin=piper_bin, espeak_dir=espeak_dir,
                    voices=voices, cache_dir=cache_dir,
                )
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "leave")

            case = e02.build_e02_cases(("e01_anchor",), ("cs",))[0]

            # Restored r1 regression: resume rejects incompatible mode and re-runs cleanly after deleted WAV.
            out_resume = root / "out_resume"
            with patch.dict(os.environ, {"FAKE_PIPER_SLOW_DELAY": "0.01", "FAKE_PIPER_LOAD_DELAY": "0.01"}):
                r1 = e02.run_case_trial(
                    trial_id="t_res", mode="pair", case=case,
                    piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices,
                    out_dir=out_resume, cache_policy="reuse",
                )
                self.assertEqual(r1["status"], "ok")
                with self.assertRaises(ValueError):
                    e02.run_case_trial(
                        trial_id="t_res", mode="whole_short_lived", case=case,
                        piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices,
                        out_dir=out_resume, resume=True,
                    )
                asm_path = Path(r1["measurements"]["fragments_short_lived"]["wav"]["path"])
                asm_path.unlink()
                self.assertEqual(e02.summarize_results(out_resume)["benchmark_trial_count"], 0)
                r2 = e02.run_case_trial(
                    trial_id="t_res", mode="pair", case=case,
                    piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices,
                    out_dir=out_resume, cache_policy="reuse", resume=True,
                )
                self.assertEqual(r2["status"], "ok")
                self.assertNotEqual(r2["measurements"]["fragments_short_lived"]["wav"]["path"], str(asm_path))
                self.assertEqual(e02.summarize_results(out_resume)["benchmark_trial_count"], 1)

            out_contam = root / "out_contam"

            def live_mid_run(**kw):
                return [{"pid": 77777, "comm": "piper"}] if kw.get("exclude_pids") else []

            guard = e01.CoexistenceGuard(
                max_temp_c=None, check_live_piper=True, wait_live_piper_s=0.0, monitor_interval_s=0.02,
                telemetry_fn=lambda: {"temp_c": 55.0, "throttled_active": False, "cpu_mhz": 1200.0},
                live_piper_fn=live_mid_run, sleep_fn=lambda s: None,
            )
            with patch.dict(os.environ, {"FAKE_PIPER_SLOW_LEN": "5", "FAKE_PIPER_SLOW_DELAY": "0.6"}):
                with self.assertRaises(e01.GuardError) as ctx:
                    e02.run_case_trial(
                        trial_id="contam_trial", mode="fragments_short_lived", case=case,
                        piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices,
                        out_dir=out_contam, guard=guard,
                    )
            self.assertEqual(ctx.exception.exit_code, 3)
            self.assertEqual(ctx.exception.kind, "live_piper_mid_run")
            c_rec = json.loads((out_contam / "trials" / "contam_trial.json").read_text(encoding="utf-8"))
            self.assertTrue(c_rec["contaminated"])
            self.assertEqual(c_rec["status"], "contaminated")
            s_contam = e02.summarize_results(out_contam)
            self.assertEqual(s_contam["benchmark_trial_count"], 0)
            self.assertEqual(len(s_contam["contaminated_trials"]), 1)


if __name__ == "__main__":
    unittest.main()
