"""Deterministic isolated tests for the E01 persistent Piper benchmark harness."""

import contextlib
import io
import json
import os
import stat
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from experiments import e01_persistent_piper as e01
from tts import reader as reader_mod
from tts import texts as texts_mod


FAKE_PIPER_SCRIPT = textwrap.dedent(
    """\
    #!{python}
    import array
    import hashlib
    import json
    import math
    import os
    import sys
    import time
    import wave


    def write_tone_wav(path, voice_tag, text, rate, silent=False):
        digest = hashlib.sha256(f"{{voice_tag}}|{{text}}".encode("utf-8")).digest()
        freq = 220.0 + (digest[0] % 200) * 2.0
        nframes = max(int(rate * 0.08), min(int(rate * 0.45), int(rate * (0.06 + len(text) * 0.002))))
        samples = array.array("h")
        for i in range(nframes):
            val = 0 if silent else int(12000 * math.sin(2.0 * math.pi * freq * i / rate))
            samples.append(val)
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with wave.open(path, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(rate)
            wf.writeframes(samples.tobytes())


    def main(argv):
        if "--help" in argv or "-h" in argv:
            if os.environ.get("FAKE_PIPER_NO_JSON") == "1":
                print("usage: piper -m MODEL -f FILE")
                return 0
            print("usage: piper -m MODEL [-f FILE] [--output_file FILE] [--json-input] [--espeak_data DIR]")
            return 0

        voice = ""
        out_file = None
        json_input = False
        i = 0
        while i < len(argv):
            a = argv[i]
            if a in ("-m", "--model") and i + 1 < len(argv):
                voice = argv[i + 1]
                i += 2
            elif a in ("-f", "--output_file") and i + 1 < len(argv):
                out_file = argv[i + 1]
                i += 2
            elif a == "--espeak_data" and i + 1 < len(argv):
                i += 2
            elif a == "--json-input":
                json_input = True
                i += 1
            else:
                i += 1

        load_delay = float(os.environ.get("FAKE_PIPER_LOAD_DELAY", "0.01"))
        time.sleep(load_delay)
        sys.stderr.write(f"[piper] [info] Loaded voice in {{load_delay:.3f}} second(s)\\n")
        sys.stderr.flush()

        voice_tag = os.path.basename(voice)
        rate = 16000 if "amy" in voice_tag else 22050
        slow_len = int(os.environ.get("FAKE_PIPER_SLOW_LEN", "75"))
        slow_delay = float(os.environ.get("FAKE_PIPER_SLOW_DELAY", "0.35"))
        mismatch = os.environ.get("FAKE_PIPER_MISMATCH_STDOUT") == "1"
        silent = os.environ.get("FAKE_PIPER_SILENT") == "1"

        if json_input:
            for raw in sys.stdin:
                line = raw.strip()
                if not line:
                    continue
                obj = json.loads(line)
                text = obj.get("text", "")
                target = obj.get("output_file") or out_file
                if len(text) >= slow_len:
                    time.sleep(slow_delay)
                write_tone_wav(target, voice_tag, text, rate, silent=silent)
                sys.stderr.write("[piper] [info] Real-time factor: 0.50\\n")
                sys.stderr.flush()
                reported = target + ".wrong.wav" if mismatch else target
                sys.stdout.write(reported + "\\n")
                sys.stdout.flush()
            return 0

        text = sys.stdin.read()
        if len(text) >= slow_len:
            time.sleep(slow_delay)
        write_tone_wav(out_file, voice_tag, text, rate, silent=silent)
        return 0


    if __name__ == "__main__":
        raise SystemExit(main(sys.argv[1:]))
    """
)


def _setup_fake_piper_env(root: Path) -> tuple[str, str, dict[str, str]]:
    piper_bin = root / "fake_piper.py"
    piper_bin.write_text(FAKE_PIPER_SCRIPT.format(python=sys.executable), encoding="utf-8")
    piper_bin.chmod(piper_bin.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    espeak_dir = root / "espeak-ng-data"
    espeak_dir.mkdir(exist_ok=True)
    cs_voice = root / "kasandra.onnx"
    en_voice = root / "en_US-amy-medium.onnx"
    cs_voice.write_bytes(b"fake-cs-onnx-model")
    (root / "kasandra.onnx.json").write_text('{"audio":{"sample_rate":22050}}', encoding="utf-8")
    en_voice.write_bytes(b"fake-en-onnx-model")
    (root / "en_US-amy-medium.onnx.json").write_text('{"audio":{"sample_rate":16000}}', encoding="utf-8")
    return str(piper_bin), str(espeak_dir), {"cs": str(cs_voice), "en": str(en_voice)}


class E01PersistentPiperTests(unittest.TestCase):
    def test_r01_bilingual_fixture_cases_use_actual_pane_functions_and_are_labeled_fixtures(self):
        cases = e01.build_r01_cases(e01.EXTENDED_CASES, ("cs", "en"))
        self.assertEqual(len(cases), len(e01.EXTENDED_CASES) * 2)
        self.assertEqual({c["pane_id"] for c in cases}, {"weather", "departures", "pid", "health"})
        self.assertTrue(all(c["fixture"] is True for c in cases))

        by_key = {(c["case_id"], c["lang"]): c for c in cases}
        self.assertEqual(by_key[("weather_ok", "cs")]["text"], texts_mod.weather_text(e01._synthetic_weather(False), "cs"))
        self.assertEqual(by_key[("weather_stale", "en")]["text"], texts_mod.weather_text(e01._synthetic_weather(True), "en"))
        self.assertEqual(by_key[("departures", "cs")]["text"], texts_mod.departures_text(e01._synthetic_departures(False), "cs", raw_cs=True))
        self.assertEqual(by_key[("departures", "en")]["text"], texts_mod.departures_text(e01._synthetic_departures(False), "en"))
        self.assertEqual(
            by_key[("alerts", "en")]["text"],
            texts_mod.alerts_text(e01._synthetic_alerts(False)[0], "en", complete=True),
        )
        for cid in ("weather_stale", "alerts", "health_down"):
            for lang in ("cs", "en"):
                self.assertGreaterEqual(by_key[(cid, lang)]["clause_count"], 2)

    def test_verify_piper_cli_contract_and_rejection_of_broken_cli(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            piper_bin, espeak_dir, voices = _setup_fake_piper_env(root)
            out_dir = root / "out"

            with patch.dict(os.environ, {"FAKE_PIPER_SLOW_DELAY": "0.01", "FAKE_PIPER_LOAD_DELAY": "0.01"}):
                res = e01.verify_piper_cli(
                    piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices, out_dir=out_dir, langs=("cs", "en")
                )
            self.assertEqual(res["status"], "ok")
            for lang in ("cs", "en"):
                entry = res["languages"][lang]
                self.assertEqual(entry["spawn_count"], 1)
                self.assertEqual(entry["max_concurrent_observed"], 1)
                self.assertEqual(entry["shutdown"]["returncode"], 0)
                self.assertNotEqual(entry["req_1"]["wav"]["sha256"], entry["req_2"]["wav"]["sha256"])

            with patch.dict(os.environ, {"FAKE_PIPER_NO_JSON": "1"}):
                with self.assertRaises(e01.CliContractError):
                    e01.verify_piper_cli(
                        piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices, out_dir=root / "o1", langs=("cs",)
                    )
            with patch.dict(os.environ, {"FAKE_PIPER_MISMATCH_STDOUT": "1", "FAKE_PIPER_LOAD_DELAY": "0.01"}):
                with self.assertRaises(e01.CliContractError):
                    e01.verify_piper_cli(
                        piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices, out_dir=root / "o2", langs=("cs",)
                    )

    # -- E01-01: Path safety, sentinel preservation, cache/symlink rejection --
    def test_e01_01_path_ownership_sentinel_preservation_and_symlink_rejection(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            piper_bin, espeak_dir, voices = _setup_fake_piper_env(root)
            out_dir = root / "out"
            outside_marker = root / "outside_marker"
            outside_marker.mkdir()
            outside_sentinel = outside_marker / "keep.txt"
            outside_sentinel.write_text("do-not-delete", encoding="utf-8")

            # Reject unsafe trial IDs (absolute path, traversal, slashes, hidden).
            case = e01.build_r01_cases(("weather_ok",), ("cs",))[0]
            for bad_id in (str(outside_marker), "../escape", "a/b", ".hidden", "", "a..b"):
                with self.assertRaises(ValueError, msg=f"Should reject trial_id={bad_id!r}"):
                    e01.run_benchmark_trial(
                        trial_id=bad_id, mode="short_lived", case=case,
                        piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices,
                        out_dir=out_dir, max_temp_c=None, check_live_piper=False,
                    )
            self.assertTrue(outside_sentinel.is_file())

            # Reject production cache root, descendant, and parent (state/).
            for bad_out in (
                Path(reader_mod.CACHE),
                Path(reader_mod.CACHE) / "nested",
                Path(reader_mod.ROOT) / "state",
            ):
                with self.assertRaises(ValueError, msg=f"Should reject out_dir={bad_out}"):
                    e01.guard_out_dir(bad_out)

            # Reject symlink component escaping out_dir.
            sym_out = root / "sym_out"
            sym_out.mkdir()
            os.symlink(str(outside_marker), str(sym_out / "samples"))
            with self.assertRaises(ValueError):
                e01.safe_child_path(sym_out, "samples", "trial_1")

            # Existing work/<trial_id>/sentinel.txt AND nested symlinks inside samples/<trial_id>/
            # MUST NEVER be followed, overwritten, or deleted!
            existing_work = out_dir / "work" / "safe_trial"
            existing_work.mkdir(parents=True)
            work_sentinel = existing_work / "sentinel.txt"
            work_sentinel.write_text("unrelated-user-file", encoding="utf-8")

            nested_sentinel = outside_marker / "nested_leave.txt"
            nested_sentinel.write_text("leave", encoding="utf-8")
            pre_samples = out_dir / "samples" / "safe_trial"
            (pre_samples / "reader_cold").mkdir(parents=True)
            os.symlink(str(nested_sentinel), str(pre_samples / "resident_02_warm_uncached.wav"))
            os.symlink(str(nested_sentinel), str(pre_samples / "reader_cold" / "clause_00.wav"))

            # Direct symlink leaf calls to ResidentPiperWorker / run_short_lived_piper must be rejected!
            direct_sym = root / "direct_leaf_link.wav"
            os.symlink(str(nested_sentinel), str(direct_sym))
            with self.assertRaises(ValueError):
                e01.run_short_lived_piper(piper_bin, espeak_dir, voices["cs"], "Test.", direct_sym)
            worker = e01.ResidentPiperWorker(piper_bin, espeak_dir, voices["cs"], cwd=root)
            try:
                with self.assertRaises(ValueError):
                    worker.synthesize("Test.", direct_sym)
            finally:
                worker.close()
            self.assertEqual(nested_sentinel.read_text(encoding="utf-8"), "leave")

            with patch.dict(os.environ, {"FAKE_PIPER_SLOW_DELAY": "0.01", "FAKE_PIPER_LOAD_DELAY": "0.01"}):
                res = e01.run_benchmark_trial(
                    trial_id="safe_trial", mode="pair", case=case,
                    piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices,
                    out_dir=out_dir, max_temp_c=None, check_live_piper=False,
                )
            self.assertEqual(res["status"], "ok")
            self.assertTrue(work_sentinel.is_file())
            self.assertEqual(work_sentinel.read_text(encoding="utf-8"), "unrelated-user-file")
            self.assertEqual(nested_sentinel.read_text(encoding="utf-8"), "leave")

    # -- E01-02: Fresh disposable caches, fingerprint resume, provenance & artifact checks --
    def test_e01_02_fresh_caches_fingerprint_resume_provenance_and_artifact_integrity(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            piper_bin, espeak_dir, voices = _setup_fake_piper_env(root)
            out_dir = root / "out"
            case = e01.build_r01_cases(("weather_stale",), ("cs",))[0]

            # Preseed deterministic path out_dir/work/t_cold/cache_cold -> must NOT contaminate cold run!
            stale_cache = out_dir / "work" / "t_cold" / "cache_cold"
            stale_cache.mkdir(parents=True)
            for clause in case["clauses"] + [case["text"]]:
                dummy_reader = reader_mod.Reader()
                try:
                    wav_name = os.path.basename(dummy_reader._wav(clause, "cs"))
                finally:
                    dummy_reader.stop()
                (stale_cache / wav_name).write_bytes(b"preseeded-stale-wav")

            with patch.dict(os.environ, {"FAKE_PIPER_SLOW_DELAY": "0.01", "FAKE_PIPER_LOAD_DELAY": "0.01"}):
                res_cold = e01.run_benchmark_trial(
                    trial_id="t_cold", mode="reader_cold", case=case,
                    piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices,
                    out_dir=out_dir, max_temp_c=None, check_live_piper=False,
                )
                self.assertEqual(res_cold["status"], "ok")
                self.assertEqual(res_cold["measurements"]["reader_cold"]["reader_stats_delta"]["starts"], case["clause_count"])
                self.assertEqual(res_cold["measurements"]["reader_cold"]["reader_stats_delta"]["cache_hits"], 0)

                # Changing mode under the same --trial-id with --resume MUST fail (never return reader_cold for resident)!
                with self.assertRaises(ValueError):
                    e01.run_benchmark_trial(
                        trial_id="t_cold", mode="resident", case=case,
                        piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices,
                        out_dir=out_dir, resume=True, max_temp_c=None, check_live_piper=False,
                    )

                # Deleting a preserved sample WAV causes summarize_results to reject the trial and resume to re-run!
                wav_path = Path(res_cold["measurements"]["reader_cold"]["aplay_events"][0]["wav"]["path"])
                wav_path.unlink()
                bad_sum = e01.summarize_results(out_dir)
                self.assertEqual(bad_sum["benchmark_trial_count"], 0)
                self.assertEqual(len(bad_sum["rejected_trials"]), 1)

                rerun = e01.run_benchmark_trial(
                    trial_id="t_cold", mode="reader_cold", case=case,
                    piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices,
                    out_dir=out_dir, resume=True, max_temp_c=None, check_live_piper=False,
                )
                self.assertEqual(rerun["status"], "ok")
                new_wav_path = Path(rerun["measurements"]["reader_cold"]["aplay_events"][0]["wav"]["path"])
                self.assertTrue(new_wav_path.is_file())
                self.assertNotEqual(new_wav_path, wav_path)

                # Lifecycle artifact integrity (E01-02): removing OR altering idle_warm.wav invalidates
                # BOTH summarize_results AND --resume!
                prov_cur = e01.collect_provenance(piper_bin, espeak_dir, voices)
                self.assertIn("code_sha256", prov_cur)
                self.assertTrue(all(prov_cur["code_sha256"].values()))
                out_life = root / "out_life"
                life_res = e01.run_lifecycle_check(
                    "idle", piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices,
                    out_dir=out_life, idle_seconds=0.05,
                )
                self.assertTrue(life_res["passed"])
                idle_wav = Path(life_res["details"]["warmup"]["wav"]["path"])
                self.assertTrue(idle_wav.is_file())

                # 1. Alter WAV bytes -> summarize rejects & resume re-runs!
                idle_wav.write_bytes(b"corrupted-audio-bytes")
                self.assertEqual(e01.summarize_results(out_life)["lifecycle_trial_count"], 0)
                self.assertEqual(len(e01.summarize_results(out_life)["rejected_trials"]), 1)
                life_rerun1 = e01.run_lifecycle_check(
                    "idle", piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices,
                    out_dir=out_life, idle_seconds=0.05, resume=True,
                )
                self.assertNotEqual(life_rerun1["details"]["warmup"]["wav"]["path"], str(idle_wav))

                # 2. Delete WAV file -> summarize rejects & resume re-runs!
                idle_wav2 = Path(life_rerun1["details"]["warmup"]["wav"]["path"])
                idle_wav2.unlink()
                self.assertEqual(e01.summarize_results(out_life)["lifecycle_trial_count"], 0)
                life_rerun2 = e01.run_lifecycle_check(
                    "idle", piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices,
                    out_dir=out_life, idle_seconds=0.05, resume=True,
                )
                self.assertTrue(Path(life_rerun2["details"]["warmup"]["wav"]["path"]).is_file())
                self.assertEqual(e01.summarize_results(out_life)["lifecycle_trial_count"], 1)

                # Changing voice file changes provenance -> environment reuse rejected & mixed summary rejected!
                prov1 = e01.collect_provenance(piper_bin, espeak_dir, voices)
                e01._record_environment(out_dir, prov1, [case])
                Path(voices["cs"]).write_bytes(b"modified-voice-weights-v2")
                prov2 = e01.collect_provenance(piper_bin, espeak_dir, voices)
                self.assertNotEqual(prov1["provenance_sha256"], prov2["provenance_sha256"])
                with self.assertRaises(ValueError):
                    e01._record_environment(out_dir, prov2, [case])
                with self.assertRaises(ValueError):
                    e01.run_benchmark_trial(
                        trial_id="t_cold", mode="reader_cold", case=case,
                        piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices,
                        out_dir=out_dir, resume=True, max_temp_c=None, check_live_piper=False,
                    )

    # -- E01-03: Strict negative validation & failing exit status propagation --
    def test_e01_03_negative_validation_rejects_unavailable_silent_partial_and_failed_lifecycle(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            piper_bin, espeak_dir, voices = _setup_fake_piper_env(root)
            case = e01.build_r01_cases(("weather_stale",), ("cs",))[0]

            # 1. Reader.available() == False (missing voice file) MUST fail validation & return exit code 1.
            missing_voices = {"cs": str(root / "missing.onnx"), "en": voices["en"]}
            out_unavail = root / "out_unavail"
            with contextlib.redirect_stdout(io.StringIO()):
                rc = e01.main([
                    "run-trial", "--mode", "reader_cold", "--lang", "cs", "--case", "weather_stale",
                    "--piper", piper_bin, "--espeak", espeak_dir,
                    "--voice-cs", missing_voices["cs"], "--voice-en", missing_voices["en"],
                    "--out-dir", str(out_unavail), "--no-thermal-guard", "--allow-live-piper",
                ])
            self.assertEqual(rc, 1)
            trial_json = json.loads((out_unavail / "trials" / "reader_cold_cs_weather_stale_AB.json").read_text())
            self.assertEqual(trial_json["status"], "failed")
            self.assertTrue(trial_json["validation_errors"])
            summary_unavail = e01.summarize_results(out_unavail)
            self.assertEqual(summary_unavail["benchmark_trial_count"], 0)
            self.assertEqual(len(summary_unavail["rejected_trials"]), 1)

            # 2. Silent (all-zero) WAV MUST fail validation & return exit code 1.
            out_silent = root / "out_silent"
            with patch.dict(os.environ, {"FAKE_PIPER_SILENT": "1", "FAKE_PIPER_SLOW_DELAY": "0.01"}), \
                 contextlib.redirect_stdout(io.StringIO()):
                rc_s = e01.main([
                    "run-trial", "--mode", "short_lived", "--lang", "cs", "--case", "weather_ok",
                    "--piper", piper_bin, "--espeak", espeak_dir,
                    "--voice-cs", voices["cs"], "--voice-en", voices["en"],
                    "--out-dir", str(out_silent), "--no-thermal-guard", "--allow-live-piper",
                ])
            self.assertEqual(rc_s, 1)
            self.assertEqual(e01.summarize_results(out_silent)["benchmark_trial_count"], 0)

            # 3. Partial records (E01-03): empty aplay_events or truncated warm_split.clauses MUST fail!
            out_partial = root / "out_partial"
            with patch.dict(os.environ, {"FAKE_PIPER_SLOW_DELAY": "0.01", "FAKE_PIPER_LOAD_DELAY": "0.01"}):
                good_pair = e01.run_benchmark_trial(
                    trial_id="good_pair", mode="pair", case=case,
                    piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices,
                    out_dir=out_partial, max_temp_c=None, check_live_piper=False,
                )
            self.assertEqual(good_pair["status"], "ok")
            # Strip reader_cold.aplay_events while keeping clause_count intact -> MUST fail validation & summary!
            m_cold_empty = json.loads(json.dumps(good_pair["measurements"]))
            m_cold_empty["reader_cold"]["aplay_events"] = []
            self.assertTrue(e01.validate_measurements("pair", case, m_cold_empty, check_disk=True))
            # Strip reader_warm_cache.aplay_events while keeping clause_count=1 -> MUST fail!
            m_warm_empty = json.loads(json.dumps(good_pair["measurements"]))
            m_warm_empty["reader_warm_cache"]["aplay_events"] = []
            self.assertTrue(e01.validate_measurements("pair", case, m_warm_empty, check_disk=True))
            # Truncate resident.warm_split.clauses while keeping clause_count intact -> MUST fail!
            m_split_short = json.loads(json.dumps(good_pair["measurements"]))
            m_split_short["resident"]["warm_split"]["clauses"] = m_split_short["resident"]["warm_split"]["clauses"][:1]
            self.assertTrue(e01.validate_measurements("pair", case, m_split_short, check_disk=True))
            # Persisted partial record is rejected by summarize_results!
            bad_record = json.loads(json.dumps(good_pair))
            bad_record["measurements"] = m_cold_empty
            e01.atomic_write_json(out_partial / "trials" / "good_pair.json", bad_record)
            self.assertEqual(e01.summarize_results(out_partial)["benchmark_trial_count"], 0)
            self.assertEqual(len(e01.summarize_results(out_partial)["rejected_trials"]), 1)

            # 4. Failed lifecycle check inside run-suite MUST return non-zero exit code 1!
            out_suite_fail = root / "out_suite_fail"
            fake_fail = {"trial_id": "lifecycle_cancel", "kind": "lifecycle", "check": "cancel",
                         "status": "failed", "passed": False}
            with patch.dict(os.environ, {"FAKE_PIPER_SLOW_DELAY": "0.01"}), \
                 patch.object(e01, "run_lifecycle_check", return_value=fake_fail), \
                 contextlib.redirect_stdout(io.StringIO()):
                rc_suite = e01.main([
                    "run-suite", "--piper", piper_bin, "--espeak", espeak_dir,
                    "--voice-cs", voices["cs"], "--voice-en", voices["en"],
                    "--out-dir", str(out_suite_fail), "--langs", "cs", "--cases", "weather_ok",
                    "--pairs", "1", "--include-lifecycle", "--no-thermal-guard", "--allow-live-piper",
                ])
            self.assertEqual(rc_suite, 1)

    def test_silent_idle_warmup_fails_immediately_and_in_summary(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            piper, espeak, voices = _setup_fake_piper_env(root)
            out = root / "idle"
            with patch.dict(os.environ, {"FAKE_PIPER_SILENT": "1"}), contextlib.redirect_stdout(io.StringIO()):
                rc = e01.main([
                    "run-lifecycle", "--checks", "idle", "--idle-seconds", "0.05",
                    "--piper", piper, "--espeak", espeak,
                    "--voice-cs", voices["cs"], "--voice-en", voices["en"],
                    "--out-dir", str(out), "--no-thermal-guard", "--allow-live-piper",
                ])
            self.assertEqual(rc, 1)
            record = json.loads((out / "trials" / "lifecycle_idle.json").read_text())
            self.assertFalse(record["passed"])
            self.assertEqual(record["status"], "failed")
            self.assertIn("silent WAV", " ".join(record["validation_errors"]))
            self.assertEqual(len(e01.summarize_results(out)["rejected_trials"]), 1)

    # -- E01-04: Atomic cancellation vs delivery race during inspect_wav & serialized requests --
    def test_e01_04_atomic_cancel_vs_delivery_during_inspect_wav_and_serialized_requests(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            piper_bin, espeak_dir, voices = _setup_fake_piper_env(root)
            wav_a = root / "req_a.wav"
            wav_b = root / "req_b.wav"

            in_inspect = threading.Event()
            release_inspect = threading.Event()
            orig_inspect = e01.inspect_wav

            def blocking_inspect(path):
                info = orig_inspect(path)
                if Path(path).resolve() == wav_a.resolve():
                    in_inspect.set()
                    release_inspect.wait(timeout=15.0)
                return info

            worker = e01.ResidentPiperWorker(piper_bin, espeak_dir, voices["cs"], cwd=root)
            outcome_a: dict = {}
            outcome_b: dict = {}
            try:
                with patch.dict(os.environ, {"FAKE_PIPER_SLOW_DELAY": "0.01", "FAKE_PIPER_LOAD_DELAY": "0.01"}), \
                     patch.object(e01, "inspect_wav", side_effect=blocking_inspect):
                    def _run_a():
                        try:
                            outcome_a["res"] = worker.synthesize("První požadavek.", wav_a)
                        except e01.RequestCancelledError as exc:
                            outcome_a["cancelled"] = str(exc)

                    def _run_b():
                        outcome_b["res"] = worker.synthesize("Druhý požadavek.", wav_b)

                    t1 = threading.Thread(target=_run_a, daemon=True)
                    t1.start()
                    self.assertTrue(in_inspect.wait(timeout=15.0), "inspect_wav was not reached")

                    # Cancel right inside inspect_wav (after PCM read!), then enqueue B concurrently.
                    cancel_info = worker.cancel()
                    self.assertTrue(cancel_info["cancelled"])
                    self.assertFalse(wav_a.exists())

                    t2 = threading.Thread(target=_run_b, daemon=True)
                    t2.start()
                    time.sleep(0.03)
                    # Release inspect_wav -> A must raise RequestCancelledError and NOT interfere with B!
                    release_inspect.set()
                    t1.join(timeout=15.0)
                    t2.join(timeout=15.0)
                shutdown = worker.close()
            finally:
                worker.close()

            self.assertIn("cancelled", outcome_a)
            self.assertNotIn("res", outcome_a)
            self.assertFalse(wav_a.exists())
            self.assertIn("res", outcome_b)
            self.assertTrue(wav_b.is_file())
            self.assertTrue(outcome_b["res"]["wav"]["non_silent"])
            self.assertEqual(worker.max_concurrent_observed, 1)
            self.assertEqual(shutdown["returncode"], 0)

    def test_e01_08_guard_distinguishes_new_reader_child_from_live_piper(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for pid, ppid, name in [(41, 1, "piper"), (42, 1, "reader"), (43, 42, "piper")]:
                entry = root / str(pid)
                entry.mkdir()
                (entry / "stat").write_text(f"{pid} ({name}) S {ppid} 0")
                (entry / "comm").write_text(name)
                (entry / "cmdline").write_bytes(name.encode() + b"\0")

            # The Reader child appears between scans, then exits during
            # inspection. The unrelated kiosk Piper must remain visible.
            with patch.object(e01, "Path", return_value=root), patch.object(e01.os, "getpid", return_value=40):
                early = [root / "41", root / "42"]
                late = early + [root / "43"]
                with patch.object(Path, "iterdir", side_effect=[iter(early), iter(late)]):
                    found = e01.find_external_piper_pids(exclude_pids={42})
                    self.assertEqual([p["pid"] for p in found], [41])
                for exiting in (False, True):
                    if exiting:
                        (root / "43" / "stat").unlink()
                    found = e01.find_external_piper_pids(exclude_pids={42})
                    self.assertEqual([p["pid"] for p in found], [41])

    # -- E01-05: Coexistence guard rechecks after cooldown & aborts mid-run interference --
    def test_e01_05_coexistence_guard_cooldown_recheck_mid_run_live_piper_and_thermal_cap(self):
        # 1. Live piper arriving DURING thermal cooldown is detected after cooldown completes.
        temps = iter([
            {"temp_c": 79.0, "throttled_active": False, "throttled_hex": "0x0"},
            {"temp_c": 65.0, "throttled_active": False, "throttled_hex": "0x0"},
        ])
        live_checks = [0]

        def live_after_cool(**kw):
            live_checks[0] += 1
            return [{"pid": 99999, "comm": "piper"}]

        g1 = e01.CoexistenceGuard(
            max_temp_c=75.0, max_cooldown_wait_s=5.0,
            check_live_piper=True, wait_live_piper_s=0.0,
            telemetry_fn=lambda: next(temps, {"temp_c": 65.0, "throttled_active": False}),
            live_piper_fn=live_after_cool, sleep_fn=lambda s: None,
        )
        with self.assertRaises(e01.GuardError) as ctx_g1:
            g1.check_before_load()
        self.assertEqual(ctx_g1.exception.kind, "live_piper")
        self.assertGreaterEqual(live_checks[0], 1)

        # 2. Mid-run live piper appearing during synthesis aborts owned child & flags trial contaminated.
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            piper_bin, espeak_dir, voices = _setup_fake_piper_env(root)
            out_dir = root / "out_contam"
            case = e01.build_r01_cases(("alerts",), ("cs",))[0]

            seen_owned = []

            def live_appears_mid_run(**kw):
                exc = kw.get("exclude_pids")
                if exc:
                    seen_owned.append(set(exc))
                    return [{"pid": 88888, "comm": "piper"}]
                return []

            g_mid = e01.CoexistenceGuard(
                max_temp_c=None, check_live_piper=True, wait_live_piper_s=0.0,
                monitor_interval_s=0.03,
                telemetry_fn=lambda: {"temp_c": 55.0, "throttled_active": False, "cpu_mhz": 1200.0},
                live_piper_fn=live_appears_mid_run, sleep_fn=lambda s: None,
            )
            with patch.dict(os.environ, {"FAKE_PIPER_SLOW_LEN": "40", "FAKE_PIPER_SLOW_DELAY": "0.6"}):
                with self.assertRaises(e01.GuardError) as ctx_mid:
                    e01.run_benchmark_trial(
                        trial_id="mid_live", mode="short_lived", case=case,
                        piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices,
                        out_dir=out_dir, guard=g_mid,
                    )
            self.assertEqual(ctx_mid.exception.kind, "live_piper_mid_run")
            self.assertEqual(ctx_mid.exception.exit_code, 3)
            self.assertTrue(seen_owned, "monitor should exclude owned child PID while running")
            saved = json.loads((out_dir / "trials" / "mid_live.json").read_text())
            self.assertTrue(saved["contaminated"])
            self.assertEqual(saved["status"], "contaminated")
            summary = e01.summarize_results(out_dir)
            self.assertEqual(summary["benchmark_trial_count"], 0)
            self.assertEqual(len(summary["contaminated_trials"]), 1)

            # 3. Mid-run thermal cap activation aborts owned child & flags thermal_cap_mid_run.
            out_therm = root / "out_therm"
            t_calls = [0]

            def thermal_cap_mid_run():
                t_calls[0] += 1
                if t_calls[0] <= 3:
                    return {"temp_c": 68.0, "throttled_active": False, "throttled_hex": "0x0", "cpu_mhz": 1200.0}
                return {"temp_c": 81.5, "throttled_active": True, "throttled_hex": "0x20002", "cpu_mhz": 600.0}

            g_therm = e01.CoexistenceGuard(
                max_temp_c=75.0, max_cooldown_wait_s=0.0, check_live_piper=False,
                monitor_interval_s=0.03, telemetry_fn=thermal_cap_mid_run,
                live_piper_fn=lambda **kw: [], sleep_fn=lambda s: None,
            )
            with patch.dict(os.environ, {"FAKE_PIPER_SLOW_LEN": "40", "FAKE_PIPER_SLOW_DELAY": "1.0"}):
                with self.assertRaises(e01.GuardError) as ctx_th:
                    e01.run_benchmark_trial(
                        trial_id="mid_therm", mode="short_lived", case=case,
                        piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices,
                        out_dir=out_therm, guard=g_therm,
                    )
            self.assertEqual(ctx_th.exception.kind, "thermal_cap_mid_run")
            self.assertEqual(ctx_th.exception.exit_code, 2)
            self.assertEqual(len(e01.summarize_results(out_therm)["contaminated_trials"]), 1)

            # 4. External piper starting DURING lifecycle idle window MUST abort & mark contaminated!
            out_idle_c = root / "out_idle_contam"
            idle_triggered = [False]
            orig_inspect_idle = e01.inspect_wav

            def trigger_after_idle_warmup(path):
                info = orig_inspect_idle(path)
                if Path(path).name == "idle_warm.wav":
                    idle_triggered[0] = True
                return info

            g_idle = e01.CoexistenceGuard(
                max_temp_c=None, check_live_piper=True, wait_live_piper_s=0.0,
                monitor_interval_s=0.02,
                telemetry_fn=lambda: {"temp_c": 55.0, "throttled_active": False, "cpu_mhz": 1200.0},
                live_piper_fn=lambda **kw: ([{"pid": 77777, "comm": "piper"}] if idle_triggered[0] else []),
                sleep_fn=lambda s: None,
            )
            with patch.dict(os.environ, {"FAKE_PIPER_SLOW_DELAY": "0.01", "FAKE_PIPER_LOAD_DELAY": "0.01"}), \
                 patch.object(e01, "inspect_wav", side_effect=trigger_after_idle_warmup):
                with self.assertRaises(e01.GuardError) as ctx_idle:
                    e01.run_lifecycle_check(
                        "idle", piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices,
                        out_dir=out_idle_c, idle_seconds=1.0, guard=g_idle,
                    )
            self.assertEqual(ctx_idle.exception.kind, "live_piper_mid_run")
            idle_rec = json.loads((out_idle_c / "trials" / "lifecycle_idle.json").read_text())
            self.assertTrue(idle_rec["contaminated"])
            self.assertEqual(e01.summarize_results(out_idle_c)["lifecycle_trial_count"], 0)
            self.assertEqual(len(e01.summarize_results(out_idle_c)["contaminated_trials"]), 1)

            # 5. External piper starting BETWEEN resident requests MUST abort without waiting while resident!
            out_between = root / "out_between"
            between_triggered = [False]

            def trigger_after_warmup_req(path):
                info = orig_inspect_idle(path)
                if Path(path).name == "resident_01_warmup_model_load.wav":
                    between_triggered[0] = True
                    time.sleep(0.06)  # Allow single lightweight monitor to observe external piper
                return info

            g_between = e01.CoexistenceGuard(
                max_temp_c=None, check_live_piper=True, wait_live_piper_s=0.0,
                monitor_interval_s=0.02,
                telemetry_fn=lambda: {"temp_c": 55.0, "throttled_active": False, "cpu_mhz": 1200.0},
                live_piper_fn=lambda **kw: ([{"pid": 77778, "comm": "piper"}] if between_triggered[0] else []),
                sleep_fn=lambda s: None,
            )
            short_case = e01.build_r01_cases(("weather_ok",), ("cs",))[0]
            with patch.dict(os.environ, {"FAKE_PIPER_SLOW_DELAY": "0.01", "FAKE_PIPER_LOAD_DELAY": "0.01"}), \
                 patch.object(e01, "inspect_wav", side_effect=trigger_after_warmup_req):
                with self.assertRaises(e01.GuardError) as ctx_btw:
                    e01.run_benchmark_trial(
                        trial_id="btw_live", mode="resident", case=short_case,
                        piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices,
                        out_dir=out_between, guard=g_between,
                    )
            self.assertEqual(ctx_btw.exception.kind, "live_piper_mid_run")
            self.assertEqual(e01.summarize_results(out_between)["benchmark_trial_count"], 0)
            self.assertEqual(len(e01.summarize_results(out_between)["contaminated_trials"]), 1)

    # -- E01-06 & E01-07: Hardware-speed-independent relative boundary timing check + flat thread count --
    def test_e01_06_player_ready_timing_excludes_slow_inspect_wav_and_stable_thread_count(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            piper_bin, espeak_dir, voices = _setup_fake_piper_env(root)
            case = e01.build_r01_cases(("weather_stale",), ("cs",))[0]
            orig_inspect = e01.inspect_wav
            inspect_delay = 0.25
            spans: list[tuple[float, float]] = []

            def slow_inspect(path):
                t_in = time.monotonic()
                time.sleep(inspect_delay)
                info = orig_inspect(path)
                spans.append((t_in, time.monotonic()))
                return info

            threads_before = threading.active_count()
            prod_cache_before = reader_mod.CACHE
            prod_popen_before = reader_mod.subprocess.Popen

            with patch.dict(os.environ, {"FAKE_PIPER_SLOW_DELAY": "0.01", "FAKE_PIPER_LOAD_DELAY": "0.01"}), \
                 patch.object(e01, "inspect_wav", side_effect=slow_inspect):
                # Relative boundary checks work identically on fast desktop and slow armhf Pi 3!
                for mode in ("short_lived", "reader_cold", "reader_warm_cache"):
                    spans.clear()
                    t0 = time.monotonic()
                    res = e01.run_benchmark_trial(
                        trial_id=f"rel_{mode}", mode=mode, case=case,
                        piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices,
                        out_dir=root / f"out_{mode}", max_temp_c=None, check_live_piper=False,
                    )
                    t1 = time.monotonic()
                    self.assertEqual(res["status"], "ok")
                    self.assertTrue(spans)
                    total_inspect_s = sum(b - a for a, b in spans)
                    comp = res["measurements"][mode]["completion_s"]
                    # Reported completion must finish BEFORE first inspect_wav started, and outer wall
                    # must exceed completion by at least the injected offline inspect_wav time!
                    self.assertLessEqual(comp, (spans[0][0] - t0) + 0.03, f"{mode} included inspect_wav")
                    self.assertGreaterEqual((t1 - t0) - comp, total_inspect_s * 0.85, f"{mode} wall delta too small")

                # Resident mode: verify warmup separation AND exclusion of all 5 offline inspect_wav spans.
                spans.clear()
                t0 = time.monotonic()
                res_r = e01.run_benchmark_trial(
                    trial_id="rel_resident", mode="resident", case=case,
                    piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices,
                    out_dir=root / "out_resident", max_temp_c=None, check_live_piper=False,
                )
                t1 = time.monotonic()
                self.assertEqual(res_r["status"], "ok")
                rv = res_r["measurements"]["resident"]
                self.assertEqual(rv["first_request_warmup"]["case_role"], "warmup_model_load")
                self.assertEqual(rv["warm_uncached"]["case_role"], "measured_case")
                self.assertEqual(len(spans), 5)  # warmup + uncached + repeated + 2 split clauses
                total_inspect_s = sum(b - a for a, b in spans)
                reported_sum = (
                    rv["first_request_warmup"]["completion_s"]
                    + rv["warm_uncached"]["completion_s"]
                    + rv["warm_repeated"]["completion_s"]
                    + rv["warm_split"]["completion_s"]
                )
                self.assertGreaterEqual((t1 - t0) - reported_sum, total_inspect_s * 0.85)
                # Each individual warm request finished BEFORE its own inspect_wav began!
                self.assertLessEqual(rv["warm_uncached"]["completion_s"], (spans[1][0] - spans[0][1]) + 0.03)
                self.assertLessEqual(rv["warm_repeated"]["completion_s"], (spans[2][0] - spans[1][1]) + 0.03)

            # Isolated Reader subprocesses leave parent thread count and module globals untouched!
            with patch.dict(os.environ, {"FAKE_PIPER_SLOW_DELAY": "0.01", "FAKE_PIPER_LOAD_DELAY": "0.01"}):
                for idx in range(3):
                    e01.run_deployed_reader_trial(
                        piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices,
                        lang="cs", text=case["text"],
                        work_cache_dir=root / f"c_{idx}", samples_dir=root / f"s_{idx}",
                        warm_cache=False,
                    )
            self.assertEqual(threading.active_count(), threads_before)
            self.assertEqual(reader_mod.CACHE, prod_cache_before)
            self.assertIs(reader_mod.subprocess.Popen, prod_popen_before)

    # -- Full lifecycle checks & resumable CLI suite --
    def test_lifecycle_all_checks_and_cli_run_suite_resume(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            piper_bin, espeak_dir, voices = _setup_fake_piper_env(root)
            out_dir = root / "suite_out"
            env = {"FAKE_PIPER_LOAD_DELAY": "0.01", "FAKE_PIPER_SLOW_LEN": "60", "FAKE_PIPER_SLOW_DELAY": "0.25"}

            with patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()):
                ref_health = e01.run_short_lived_piper(
                    piper_bin, espeak_dir, voices["cs"],
                    e01.build_r01_cases(("health_ok",), ("cs",))[0]["text"],
                    root / "ref_health_ok.wav",
                )
                rc = e01.main([
                    "run-suite",
                    "--piper", piper_bin, "--espeak", espeak_dir,
                    "--voice-cs", voices["cs"], "--voice-en", voices["en"],
                    "--out-dir", str(out_dir), "--langs", "cs", "--cases", "weather_ok,health_down",
                    "--pairs", "2", "--include-lifecycle", "--idle-seconds", "0.1",
                    "--no-thermal-guard", "--allow-live-piper",
                ])
                self.assertEqual(rc, 0)

                # Verify cancel produced zero leaked audio (req_b matches standalone health_ok).
                cancel_rec = json.loads((out_dir / "trials" / "lifecycle_cancel.json").read_text())
                self.assertFalse(cancel_rec["details"]["cancelled_wav_exists_after"])
                self.assertEqual(cancel_rec["details"]["req_b"]["wav"]["sha256"], ref_health["wav"]["sha256"])

                # Resuming complete suite skips all work cleanly.
                with patch.object(e01, "run_short_lived_piper", side_effect=AssertionError("should skip on resume")), \
                     patch.object(e01, "ResidentPiperWorker", side_effect=AssertionError("should skip on resume")):
                    rc2 = e01.main([
                        "run-suite",
                        "--piper", piper_bin, "--espeak", espeak_dir,
                        "--voice-cs", voices["cs"], "--voice-en", voices["en"],
                        "--out-dir", str(out_dir), "--langs", "cs", "--cases", "weather_ok,health_down",
                        "--pairs", "2", "--include-lifecycle", "--idle-seconds", "0.1",
                        "--resume", "--no-thermal-guard", "--allow-live-piper",
                    ])
                    self.assertEqual(rc2, 0)

            summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["benchmark_trial_count"], 4)
            self.assertEqual(summary["lifecycle_trial_count"], len(e01.LIFECYCLE_CHECKS))
            self.assertEqual(summary["rejected_trials"], [])
            self.assertEqual(summary["contaminated_trials"], [])
            self.assertTrue(all(v["passed"] for v in summary["lifecycle"].values()))


if __name__ == "__main__":
    unittest.main()
