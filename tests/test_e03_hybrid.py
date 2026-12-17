"""Deterministic isolated tests for the E03 hybrid departure TTS session."""

import json
import os
import stat
import sys
import tempfile
import textwrap
import threading
import time
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

from experiments import e01_persistent_piper as e01
from experiments import e02_fragments as e02
from experiments import e03_hybrid as e03
from tests.test_e01_persistent_piper import _setup_fake_piper_env
from tts import reader as reader_mod


def _make_crash_json_piper(root: Path, base_piper: str) -> str:
    """Wrapper that crashes in --json-input mode when CRASH_JSON=1 or after CRASH_JSON_AFTER requests."""
    script = root / "crash_json_piper.py"
    script.write_text(
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json, os, subprocess, sys
            if "--json-input" in sys.argv[1:]:
                if os.environ.get("CRASH_JSON") == "1":
                    sys.stderr.write("simulated resident crash\\n")
                    sys.stderr.flush()
                    raise SystemExit(7)
                after = os.environ.get("CRASH_JSON_AFTER")
                if after is not None:
                    limit = int(after)
                    proc = subprocess.Popen(
                        [{base_piper!r}, *sys.argv[1:]],
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=sys.stderr, bufsize=0,
                    )
                    count = 0
                    for raw in iter(sys.stdin.buffer.readline, b""):
                        count += 1
                        if count > limit:
                            proc.kill()
                            proc.wait()
                            sys.stderr.write("simulated partial resident crash\\n")
                            sys.stderr.flush()
                            raise SystemExit(9)
                        proc.stdin.write(raw)
                        proc.stdin.flush()
                        out = proc.stdout.readline()
                        if not out:
                            break
                        sys.stdout.buffer.write(out)
                        sys.stdout.buffer.flush()
                    proc.stdin.close()
                    raise SystemExit(proc.wait())
            raise SystemExit(subprocess.call([{base_piper!r}, *sys.argv[1:]]))
            """
        ),
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(script)


class E03HybridTests(unittest.TestCase):
    def test_fixtures_trip_strategy_and_no_text_normalization(self):
        cases = e03.build_cases()
        self.assertEqual(len(cases), len(e02.DEFAULT_CASES) * 2)
        e02_trip = e02.build_e02_cases(e02.DEFAULT_CASES, ("cs", "en"), strategy="trip", pauses_ms=e03.DEFAULT_PAUSES_MS)
        self.assertEqual(cases, e02_trip)
        by_key = {(c["case_id"], c["lang"]): c for c in cases}
        anchor_cs = by_key[("e01_anchor", "cs")]
        self.assertEqual([p["role"] for p in anchor_cs["phrases"]], ["intro", "trip", "trip"])
        self.assertEqual(anchor_cs["phrases"][0]["pause_after_ms"], e03.DEFAULT_PAUSES_MS["after_intro_ms"])
        self.assertEqual(anchor_cs["phrases"][1]["pause_after_ms"], e03.DEFAULT_PAUSES_MS["between_trips_ms"])
        self.assertEqual(anchor_cs["phrases"][2]["pause_after_ms"], 0)

    def test_cold_warm_changed_time_destination_repeat_and_pcm_assembly(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            piper_bin, espeak_dir, voices = _setup_fake_piper_env(root)
            cache_dir = root / "hybrid_cache"
            env = {"FAKE_PIPER_SLOW_DELAY": "0.01", "FAKE_PIPER_LOAD_DELAY": "0.01"}

            with patch.dict(os.environ, env):
                with e03.HybridSession(
                    piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices,
                    cache_dir=cache_dir, idle_timeout_s=30.0,
                ) as sess:
                    # 1. Cold empty cache: 3 misses (intro + 2 trips), spawns 1 worker.
                    r_cold = sess.request("e01_anchor", lang="cs")
                    self.assertEqual(r_cold["path_kind"], "hybrid_trips")
                    self.assertFalse(r_cold["whole_hit"])
                    self.assertEqual((r_cold["trip_hits"], r_cold["trip_misses"], r_cold["generation_count"]), (0, 3, 3))
                    self.assertEqual(r_cold["model_state"], "cold_start")
                    self.assertTrue(r_cold["worker_spawned"])
                    self.assertFalse(r_cold["worker_reused"])
                    self.assertEqual(sess.spawn_count, 1)
                    self.assertEqual(sess.max_concurrent_workers, 1)
                    self.assertLessEqual(r_cold["first_ready_s"], r_cold["full_ready_s"])
                    self.assertTrue(Path(r_cold["path"]).is_file())
                    self.assertTrue(r_cold["wav"]["non_silent"])

                    # Verify exact PCM order and silence frames in assembled WAV.
                    with wave.open(r_cold["path"], "rb") as awf:
                        asm_pcm = awf.readframes(awf.getnframes())
                        fb = awf.getnchannels() * awf.getsampwidth()
                    for jb in r_cold["join"]["join_boundaries"]:
                        seg_wav = sess.trip_cache._entry_paths(jb["cache_key"])[0]
                        with wave.open(str(seg_wav), "rb") as pwf:
                            seg_pcm = pwf.readframes(pwf.getnframes())
                        self.assertEqual(asm_pcm[jb["start_frame"] * fb : jb["end_frame"] * fb], seg_pcm)
                        if jb["pause_after_frames"] > 0:
                            self.assertEqual(
                                asm_pcm[jb["end_frame"] * fb : (jb["end_frame"] + jb["pause_after_frames"]) * fb],
                                b"\x00" * (jb["pause_after_frames"] * fb),
                            )

                    # 2. Changed time: warm model reused, 2 trip hits + 1 miss.
                    r_time = sess.request("partial_time_change", lang="cs")
                    self.assertFalse(r_time["whole_hit"])
                    self.assertEqual((r_time["trip_hits"], r_time["trip_misses"], r_time["generation_count"]), (2, 1, 1))
                    self.assertEqual(r_time["model_state"], "warm")
                    self.assertFalse(r_time["worker_spawned"])
                    self.assertTrue(r_time["worker_reused"])
                    self.assertEqual(sess.spawn_count, 1)

                    # 3. Changed destination: warm model reused, 2 trip hits + 1 miss.
                    r_dest = sess.request("new_destination_opposite", lang="cs")
                    self.assertEqual((r_dest["trip_hits"], r_dest["trip_misses"], r_dest["generation_count"]), (2, 1, 1))
                    self.assertEqual(r_dest["model_state"], "warm")
                    self.assertEqual(sess.spawn_count, 1)

                    # 4. Identical repeat: whole cache hit bypasses generation completely.
                    r_rep = sess.request("fully_cached_repeat", lang="cs")
                    self.assertTrue(r_rep["whole_hit"])
                    self.assertEqual(r_rep["path_kind"], "whole_hit")
                    self.assertEqual(r_rep["path"], r_cold["path"])
                    self.assertEqual(r_rep["generation_count"], 0)
                    self.assertEqual(r_rep["bytes_written"], 0)
                    self.assertEqual(r_rep["model_state"], "bypassed")
                    self.assertEqual(r_rep["first_ready_s"], r_rep["full_ready_s"])
                    self.assertEqual(sess.spawn_count, 1)

                    # 5. Clear whole/ only, keep trips/: fresh session reassembles without spawning Piper!
                    for p in (cache_dir / "whole").iterdir():
                        p.unlink()
                with e03.HybridSession(
                    piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices,
                    cache_dir=cache_dir, idle_timeout_s=30.0,
                ) as sess2:
                    r_trips_only = sess2.request("e01_anchor", lang="cs")
                    self.assertFalse(r_trips_only["whole_hit"])
                    self.assertEqual((r_trips_only["trip_hits"], r_trips_only["trip_misses"], r_trips_only["generation_count"]), (3, 0, 0))
                    self.assertEqual(r_trips_only["model_state"], "bypassed")
                    self.assertEqual(sess2.spawn_count, 0)
                    self.assertIsNone(sess2.worker_pid)

    def test_warmup_voice_isolation_and_no_duplicate_loads(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            piper_bin, espeak_dir, voices = _setup_fake_piper_env(root)
            cache_dir = root / "cache"
            env = {"FAKE_PIPER_SLOW_DELAY": "0.01", "FAKE_PIPER_LOAD_DELAY": "0.01"}

            with patch.dict(os.environ, env):
                with e03.HybridSession(
                    piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices,
                    cache_dir=cache_dir, idle_timeout_s=30.0,
                ) as sess:
                    warm = sess.warmup("cs")
                    self.assertTrue(warm["worker_spawned"])
                    self.assertIsNotNone(warm["pid"])
                    self.assertEqual(sess.spawn_count, 1)

                    # Ongoing request reuses preloaded CS worker (startup separated).
                    r_cs = sess.request("e01_anchor", lang="cs")
                    self.assertEqual(r_cs["model_state"], "warm")
                    self.assertTrue(r_cs["worker_reused"])
                    self.assertFalse(r_cs["worker_spawned"])
                    self.assertEqual(r_cs["worker_pid"], warm["pid"])
                    self.assertEqual(r_cs["wav"]["framerate"], 22050)

                    # Switching to EN closes CS worker first (max_concurrent_workers stays 1).
                    r_en = sess.request("e01_anchor", lang="en")
                    self.assertEqual(r_en["model_state"], "cold_start")
                    self.assertNotEqual(r_en["worker_pid"], warm["pid"])
                    self.assertEqual(sess.spawn_count, 2)
                    self.assertEqual(sess.max_concurrent_workers, 1)
                    self.assertEqual(sess.status()["worker_lang"], "en")
                    self.assertEqual(r_en["wav"]["framerate"], 16000)
                    self.assertNotEqual(r_cs["whole_key"], r_en["whole_key"])

                    # Whole hit for CS while EN worker is active does not swap or spawn worker.
                    en_pid = r_en["worker_pid"]
                    r_cs_hit = sess.request("e01_anchor", lang="cs")
                    self.assertTrue(r_cs_hit["whole_hit"])
                    self.assertEqual(sess.worker_pid, en_pid)
                    self.assertEqual(sess.spawn_count, 2)

    def test_preexisting_cache_validation_and_invalidation(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            piper_bin, espeak_dir, voices = _setup_fake_piper_env(root)
            cache_dir = root / "cache"
            env = {"FAKE_PIPER_SLOW_DELAY": "0.01", "FAKE_PIPER_LOAD_DELAY": "0.01"}

            with patch.dict(os.environ, env):
                with e03.HybridSession(piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices, cache_dir=cache_dir) as s1:
                    r0 = s1.request("e01_anchor", lang="cs")
                    whole_wav = Path(r0["path"])
                    whole_meta = whole_wav.with_suffix(".meta.json")
                    orig_wav_bytes = whole_wav.read_bytes()
                    orig_meta_text = whole_meta.read_text(encoding="utf-8")

                # 1. Preexisting valid cache -> new session validates & hits without spawning Piper.
                with e03.HybridSession(piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices, cache_dir=cache_dir) as s2:
                    r_valid = s2.request("e01_anchor", lang="cs")
                    self.assertTrue(r_valid["whole_hit"])
                    self.assertEqual(s2.spawn_count, 0)

                # 2. Preexisting corrupt/tampered cache states MUST be rejected and regenerated.
                def _tamper_and_check(mutator, expected_reason: str):
                    whole_wav.write_bytes(orig_wav_bytes)
                    whole_meta.write_text(orig_meta_text, encoding="utf-8")
                    mutator()
                    with e03.HybridSession(piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices, cache_dir=cache_dir) as sx:
                        res = sx.request("e01_anchor", lang="cs")
                        self.assertFalse(res["whole_hit"], f"Expected miss for {expected_reason}")
                        self.assertEqual(res["whole_invalidation_reason"], expected_reason)
                        self.assertTrue(res["wav"]["non_silent"])

                _tamper_and_check(lambda: whole_wav.write_bytes(b"not-a-wav"), "corrupt_wav")
                # Same-size altered PCM bytes (valid WAV header, mismatched SHA-256).
                _tamper_and_check(
                    lambda: whole_wav.write_bytes(orig_wav_bytes[:44] + bytes((b ^ 0xFF) for b in orig_wav_bytes[44:])),
                    "hash_or_format_mismatch",
                )
                # Silent WAV with valid header.
                _tamper_and_check(
                    lambda: whole_wav.write_bytes(orig_wav_bytes[:44] + b"\x00" * (len(orig_wav_bytes) - 44)),
                    "silent_wav",
                )
                _tamper_and_check(lambda: whole_meta.write_text("{broken", encoding="utf-8"), "corrupt_meta")
                _tamper_and_check(lambda: whole_meta.unlink(), "incomplete_entry")

                def _bad_meta_text():
                    m = json.loads(orig_meta_text)
                    m["text"] = "Tampered text."
                    whole_meta.write_text(json.dumps(m), encoding="utf-8")

                _tamper_and_check(_bad_meta_text, "metadata_mismatch")

                # 3. Preexisting corrupt trip entry (with whole cleared) -> detected and regenerated.
                for p in (cache_dir / "whole").iterdir():
                    p.unlink()
                trip_wavs = sorted((cache_dir / "trips").glob("*.wav"))
                trip_wavs[0].write_bytes(b"corrupt-trip")
                with e03.HybridSession(piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices, cache_dir=cache_dir) as s_trip:
                    rt = s_trip.request("e01_anchor", lang="cs")
                    self.assertEqual((rt["trip_hits"], rt["trip_misses"]), (2, 1))
                    self.assertEqual([ev["invalidation_reason"] for ev in rt["phrases"] if not ev["cache_hit"]], ["corrupt_wav"])

                # 4. Voice weights, voice config, and espeak data changes produce new keys.
                with e03.HybridSession(piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices, cache_dir=cache_dir) as s_base:
                    k_base = s_base.request("e01_anchor", lang="cs")["whole_key"]
                Path(voices["cs"]).write_bytes(b"updated-cs-weights")
                with e03.HybridSession(piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices, cache_dir=cache_dir) as s_v:
                    r_v = s_v.request("e01_anchor", lang="cs")
                    self.assertFalse(r_v["whole_hit"])
                    self.assertNotEqual(r_v["whole_key"], k_base)
                    k_v = r_v["whole_key"]
                Path(voices["cs"] + ".json").write_text('{"audio":{"sample_rate":22050},"v":2}', encoding="utf-8")
                with e03.HybridSession(piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices, cache_dir=cache_dir) as s_cfg:
                    r_cfg = s_cfg.request("e01_anchor", lang="cs")
                    self.assertFalse(r_cfg["whole_hit"])
                    self.assertNotEqual(r_cfg["whole_key"], k_v)
                    k_cfg = r_cfg["whole_key"]
                (Path(espeak_dir) / "cs_dict").write_bytes(b"phonemes-v2")
                with e03.HybridSession(piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices, cache_dir=cache_dir) as s_esp:
                    r_esp = s_esp.request("e01_anchor", lang="cs")
                    self.assertFalse(r_esp["whole_hit"])
                    self.assertNotEqual(r_esp["whole_key"], k_cfg)

    def test_cancellation_before_and_during_recovery_and_explicit_close(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            piper_bin, espeak_dir, voices = _setup_fake_piper_env(root)
            cache_dir = root / "cache"

            with patch.dict(os.environ, {"FAKE_PIPER_SLOW_LEN": "1", "FAKE_PIPER_SLOW_DELAY": "1.2", "FAKE_PIPER_LOAD_DELAY": "0.01"}):
                sess = e03.HybridSession(piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices, cache_dir=cache_dir)
                try:
                    # 1. Cancel before generation: 0 spawns, 0 files.
                    pre = threading.Event()
                    pre.set()
                    with self.assertRaises(e01.RequestCancelledError):
                        sess.request("e01_anchor", lang="cs", cancel_event=pre)
                    self.assertEqual(sess.spawn_count, 0)
                    self.assertEqual(sess.whole_cache.storage_footprint()["total_bytes"], 0)
                    self.assertEqual(sess.trip_cache.storage_footprint()["total_bytes"], 0)

                    # 2. Cancel during generation via cancel_event: reaped, no leaked files.
                    started = threading.Event()
                    cancel_ev = threading.Event()
                    err: list[BaseException] = []

                    def _run():
                        try:
                            sess.request("e01_anchor", lang="cs", cancel_event=cancel_ev, started_event=started)
                        except BaseException as exc:
                            err.append(exc)

                    t = threading.Thread(target=_run)
                    t.start()
                    self.assertTrue(started.wait(timeout=3.0))
                    t_c0 = time.monotonic()
                    cancel_ev.set()
                    t.join(timeout=3.0)
                    self.assertFalse(t.is_alive())
                    self.assertLess(time.monotonic() - t_c0, 0.8)
                    self.assertEqual(len(err), 1)
                    self.assertIsInstance(err[0], e01.RequestCancelledError)
                    self.assertIsNone(sess.worker_pid)
                    self.assertEqual(sess.owned_pids(), set())
                    self.assertEqual(list((cache_dir / "trips").glob("*.tmp.wav")), [])
                    self.assertEqual(sess.whole_cache.storage_footprint()["total_bytes"], 0)

                    # 2b. Cancel during generation via session.cancel().
                    started2 = threading.Event()
                    err2: list[BaseException] = []

                    def _run2():
                        try:
                            sess.request("e01_anchor", lang="cs", started_event=started2)
                        except BaseException as exc:
                            err2.append(exc)

                    t2 = threading.Thread(target=_run2)
                    t2.start()
                    self.assertTrue(started2.wait(timeout=3.0))
                    cancel_res = sess.cancel()
                    self.assertTrue(cancel_res["signalled"])
                    t2.join(timeout=3.0)
                    self.assertFalse(t2.is_alive())
                    self.assertEqual(len(err2), 1)
                    self.assertIsInstance(err2[0], e01.RequestCancelledError)
                    self.assertIsNone(sess.worker_pid)
                    self.assertEqual(sess.owned_pids(), set())
                finally:
                    sess.close()

            # 3. Recovery after cancellation + explicit close idempotence & post-close rejection.
            with patch.dict(os.environ, {"FAKE_PIPER_SLOW_DELAY": "0.01", "FAKE_PIPER_LOAD_DELAY": "0.01"}):
                sess2 = e03.HybridSession(piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices, cache_dir=cache_dir)
                r_ok = sess2.request("e01_anchor", lang="cs")
                self.assertEqual(r_ok["path_kind"], "hybrid_trips")
                self.assertIsNotNone(sess2.worker_pid)
                c1 = sess2.close()
                self.assertTrue(c1["closed"])
                self.assertIsNone(sess2.worker_pid)
                self.assertEqual(sess2.owned_pids(), set())
                c2 = sess2.close()
                self.assertFalse(c2["closed"])
                with self.assertRaises(RuntimeError):
                    sess2.request("e01_anchor", lang="cs")

    def test_idle_timeout_releases_worker_and_request_timeout_recovers(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            piper_bin, espeak_dir, voices = _setup_fake_piper_env(root)
            cache_dir = root / "cache"

            # 1. Idle timeout releases worker automatically; whole hits do NOT hold worker alive.
            with patch.dict(os.environ, {"FAKE_PIPER_SLOW_DELAY": "0.01", "FAKE_PIPER_LOAD_DELAY": "0.01"}):
                with e03.HybridSession(
                    piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices,
                    cache_dir=cache_dir, idle_timeout_s=0.15,
                ) as sess:
                    r1 = sess.request("e01_anchor", lang="cs")
                    pid1 = r1["worker_pid"]
                    self.assertIsNotNone(pid1)
                    time.sleep(0.06)
                    self.assertTrue(sess.request("fully_cached_repeat", lang="cs")["whole_hit"])

                    deadline = time.monotonic() + 2.0
                    while sess.worker_pid is not None and time.monotonic() < deadline:
                        time.sleep(0.02)
                    st = sess.status()
                    self.assertIsNone(st["worker_pid"])
                    self.assertIsNone(st["worker_rss_kib"])
                    self.assertEqual(sess.owned_pids(), set())
                    self.assertEqual(st["idle_releases"], 1)
                    self.assertEqual(st["last_idle_release"]["pid"], pid1)

                    # Subsequent uncached request spawns fresh worker cleanly.
                    r2 = sess.request("partial_time_change", lang="cs")
                    self.assertEqual(r2["model_state"], "cold_start")
                    self.assertNotEqual(r2["worker_pid"], pid1)
                    self.assertEqual(sess.spawn_count, 2)

            # 2. Synthesis timeout reaps hung worker and next request recovers.
            with patch.dict(os.environ, {"FAKE_PIPER_SLOW_LEN": "1", "FAKE_PIPER_SLOW_DELAY": "1.2", "FAKE_PIPER_LOAD_DELAY": "0.01"}):
                with e03.HybridSession(
                    piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices,
                    cache_dir=root / "cache_to", idle_timeout_s=30.0,
                ) as sess_to:
                    with self.assertRaises(TimeoutError):
                        sess_to.request("e01_anchor", lang="cs", timeout_s=0.12)
                    self.assertIsNone(sess_to.worker_pid)
                    self.assertEqual(sess_to.owned_pids(), set())
                    with patch.dict(os.environ, {"FAKE_PIPER_SLOW_DELAY": "0.01"}):
                        r_rec = sess_to.request("e01_anchor", lang="cs", timeout_s=5.0)
                        self.assertEqual(r_rec["path_kind"], "hybrid_trips")

    def test_short_lived_whole_fallback_recovery_and_guard_wait_exclusion(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            base_piper, espeak_dir, voices = _setup_fake_piper_env(root)
            wrapper_piper = _make_crash_json_piper(root, base_piper)
            cache_dir = root / "cache"

            # 1. Resident crashes -> short-lived whole fallback succeeds and publishes valid WAV.
            with patch.dict(os.environ, {"CRASH_JSON": "1", "FAKE_PIPER_SLOW_DELAY": "0.01", "FAKE_PIPER_LOAD_DELAY": "0.01"}):
                with e03.HybridSession(
                    piper_bin=wrapper_piper, espeak_dir=espeak_dir, voices=voices,
                    cache_dir=cache_dir, idle_timeout_s=30.0,
                ) as sess:
                    r_fb = sess.request("e01_anchor", lang="cs")
                    self.assertTrue(r_fb["fallback_used"])
                    self.assertEqual(r_fb["path_kind"], "fallback_whole")
                    self.assertEqual(r_fb["model_state"], "fallback")
                    self.assertIn("WorkerCrashedError", r_fb["fallback_reason"])
                    self.assertIsNone(r_fb["worker_pid"])
                    self.assertEqual(sess.fallback_count, 1)
                    self.assertTrue(r_fb["wav"]["non_silent"])
                    self.assertEqual(list((cache_dir / "trips").glob("*.tmp.wav")), [])

                    # Next request recovers resident worker once resident mode is healthy.
                    with patch.dict(os.environ, {"CRASH_JSON": "0"}):
                        r_rec = sess.request("partial_time_change", lang="cs")
                        self.assertFalse(r_rec["fallback_used"])
                        self.assertEqual(r_rec["path_kind"], "hybrid_trips")
                        self.assertIsNotNone(r_rec["worker_pid"])

                # With enable_fallback=False, resident crash raises directly.
                with e03.HybridSession(
                    piper_bin=wrapper_piper, espeak_dir=espeak_dir, voices=voices,
                    cache_dir=root / "cache_nofb", enable_fallback=False,
                ) as sess_nofb:
                    with self.assertRaises(e01.WorkerCrashedError):
                        sess_nofb.request("e01_anchor", lang="cs")

            # 2. Guard waits excluded from readiness timings & recorded separately.
            guard_delay = 0.12

            class _SlowGuard(e01.CoexistenceGuard):
                def check_before_load(self, exclude_pids=None):
                    time.sleep(guard_delay)
                    return {"waited_thermal_s": 0.0, "waited_live_piper_s": 0.0, "telemetry": {}}

            with patch.dict(os.environ, {"FAKE_PIPER_SLOW_DELAY": "0.01", "FAKE_PIPER_LOAD_DELAY": "0.01"}):
                with e03.HybridSession(piper_bin=base_piper, espeak_dir=espeak_dir, voices=voices, cache_dir=root / "cache_g") as sg:
                    t0 = time.monotonic()
                    rg = sg.request("e01_anchor", lang="cs", guard=_SlowGuard(max_temp_c=None, check_live_piper=False))
                    outer = time.monotonic() - t0
                    self.assertGreaterEqual(rg["guard_wait_s"], guard_delay * 0.85)
                    self.assertGreaterEqual(outer - rg["full_ready_s"], guard_delay * 0.80)

    def test_private_cache_safety_symlinks_and_missing_voice(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            piper_bin, espeak_dir, voices = _setup_fake_piper_env(root)

            for bad_cache in (Path(reader_mod.CACHE), Path(reader_mod.CACHE) / "nested", Path(reader_mod.ROOT) / "state"):
                with self.assertRaises(ValueError):
                    e03.HybridSession(piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices, cache_dir=bad_cache)

            target_dir = root / "real_target"
            target_dir.mkdir()
            sym_cache = root / "sym_cache"
            os.symlink(str(target_dir), str(sym_cache))
            with self.assertRaises(ValueError):
                e03.HybridSession(piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices, cache_dir=sym_cache)

            for bad_timeout in (0, -1, float("nan"), float("inf"), True):
                with self.assertRaises(ValueError):
                    e03.HybridSession(piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices, cache_dir=root / "ok", idle_timeout_s=bad_timeout)

            missing_voices = dict(voices, cs=str(root / "missing.onnx"))
            with e03.HybridSession(piper_bin=piper_bin, espeak_dir=espeak_dir, voices=missing_voices, cache_dir=root / "cache_mv") as sm:
                with self.assertRaises(e01.TrialValidationError):
                    sm.request("e01_anchor", lang="cs")

    def test_resolve_case_derives_and_rejects_inconsistent_phrases_and_whole(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            piper_bin, espeak_dir, voices = _setup_fake_piper_env(root)
            cache_dir = root / "cache"
            with patch.dict(os.environ, {"FAKE_PIPER_SLOW_DELAY": "0.01", "FAKE_PIPER_LOAD_DELAY": "0.01"}):
                with e03.HybridSession(piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices, cache_dir=cache_dir) as sess:
                    base_case = e03.build_cases(("e01_anchor",), ("cs",))[0]

                    bad_phrase = {**base_case, "phrases": [dict(p) for p in base_case["phrases"]]}
                    bad_phrase["phrases"][1]["text"] = "Wrong bus number."
                    with self.assertRaises(ValueError):
                        sess.request(bad_phrase)

                    bad_pause = {**base_case, "phrases": [dict(p) for p in base_case["phrases"]]}
                    bad_pause["phrases"][0]["pause_after_ms"] = 999
                    with self.assertRaises(ValueError):
                        sess.request(bad_pause)

                    bad_whole = {**base_case, "whole_text": "Odjezdy: fake."}
                    with self.assertRaises(ValueError):
                        sess.request(bad_whole)

                    bad_delay = {**base_case, "speak_delay": True}
                    with self.assertRaises(ValueError):
                        sess.request(bad_delay)

                    bad_strat = e02.build_e02_cases(("e01_anchor",), ("cs",), strategy="phrase", pauses_ms=e03.DEFAULT_PAUSES_MS)[0]
                    with self.assertRaises(ValueError):
                        sess.request(bad_strat)

                    no_deps = {k: v for k, v in base_case.items() if k != "departures"}
                    with self.assertRaises(ValueError):
                        sess.request(no_deps)

                    # Rejected inputs must not spawn Piper or poison the whole cache.
                    self.assertEqual(sess.spawn_count, 0)
                    self.assertEqual(sess.whole_cache.storage_footprint()["total_bytes"], 0)

                    # Valid minimal dict (departures + lang only) derives whole & phrases and populates cache.
                    minimal = {"case_id": "min_anchor", "lang": "cs", "departures": base_case["departures"]}
                    r_min = sess.request(minimal)
                    self.assertFalse(r_min["whole_hit"])
                    self.assertEqual(r_min["path_kind"], "hybrid_trips")
                    r_canon = sess.request("e01_anchor", lang="cs")
                    self.assertTrue(r_canon["whole_hit"])
                    self.assertEqual(r_canon["whole_key"], r_min["whole_key"])

    def test_engine_reload_invalidates_pronunciation_and_avoids_per_hit_rehash(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            piper_bin, espeak_dir, voices = _setup_fake_piper_env(root)
            cache_dir = root / "cache"
            phontab = Path(espeak_dir) / "phontab"
            phontab.write_bytes(b"phontab-v1")

            # No caller provenance option and no out_wav external export option.
            with self.assertRaises(TypeError):
                e03.HybridSession(piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices, cache_dir=cache_dir, provenance={})

            sibling_dir = root / "export_dir"
            sibling_dir.mkdir()
            preexisting = sibling_dir / f".sample.wav.{os.getpid()}.{threading.get_ident()}.tmp.wav"
            preexisting.write_bytes(b"keep-me")

            with patch.dict(os.environ, {"FAKE_PIPER_SLOW_DELAY": "0.01", "FAKE_PIPER_LOAD_DELAY": "0.01"}):
                with patch.object(e02, "build_model_identity", wraps=e02.build_model_identity) as spy_mid:
                    with e03.HybridSession(piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices, cache_dir=cache_dir) as sess:
                        with self.assertRaises(TypeError):
                            sess.request("e01_anchor", lang="cs", out_wav=sibling_dir / "sample.wav")
                        self.assertEqual(preexisting.read_bytes(), b"keep-me")

                        r1 = sess.request("e01_anchor", lang="cs")
                        pid1 = r1["worker_pid"]
                        self.assertIsNotNone(pid1)
                        self.assertEqual(spy_mid.call_count, 1)

                        # Repeated hits do NOT rehash all assets per hit.
                        for _ in range(3):
                            rh = sess.request("fully_cached_repeat", lang="cs")
                            self.assertTrue(rh["whole_hit"])
                        self.assertEqual(spy_mid.call_count, 1)

                        # Rewrite pronunciation data in-session and call explicit reload_engine().
                        phontab.write_bytes(b"phontab-v2-updated")
                        rel = sess.reload_engine()
                        self.assertTrue(rel["reloaded"])
                        self.assertTrue(rel["worker"]["closed"])
                        self.assertIsNone(sess.worker_pid)
                        self.assertEqual(sess.owned_pids(), set())

                        r2 = sess.request("e01_anchor", lang="cs")
                        self.assertEqual(spy_mid.call_count, 2)
                        self.assertFalse(r2["whole_hit"])
                        self.assertNotEqual(r2["whole_key"], r1["whole_key"])
                        self.assertNotEqual(r2["worker_pid"], pid1)
                        self.assertEqual(sess.spawn_count, 2)

                    with self.assertRaises(RuntimeError):
                        sess.reload_engine()

    def test_cancel_at_handoff_all_paths_and_late_cancel_does_not_kill_next(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            base_piper, espeak_dir, voices = _setup_fake_piper_env(root)
            wrapper_piper = _make_crash_json_piper(root, base_piper)
            cache_dir = root / "cache"

            with patch.dict(os.environ, {"FAKE_PIPER_SLOW_DELAY": "0.01", "FAKE_PIPER_LOAD_DELAY": "0.01"}):
                with e03.HybridSession(piper_bin=wrapper_piper, espeak_dir=espeak_dir, voices=voices, cache_dir=cache_dir) as sess:
                    # Seed whole cache and warm resident worker.
                    r0 = sess.request("e01_anchor", lang="cs")
                    self.assertEqual(r0["path_kind"], "hybrid_trips")

                    # 1. session.cancel() right after _lookup_cached returns on whole_hit -> must cancel.
                    orig_lookup = sess._lookup_cached

                    def _cancel_after_lookup(*args, **kwargs):
                        res = orig_lookup(*args, **kwargs)
                        sess.cancel()
                        return res

                    with patch.object(sess, "_lookup_cached", side_effect=_cancel_after_lookup):
                        with self.assertRaises(e01.RequestCancelledError):
                            sess.request("e01_anchor", lang="cs")

                    # 2. External cancel_event.set() right after _lookup_cached returns on whole_hit -> must cancel.
                    ext_ev = threading.Event()

                    def _ext_cancel_after_lookup(*args, **kwargs):
                        res = orig_lookup(*args, **kwargs)
                        ext_ev.set()
                        return res

                    with patch.object(sess, "_lookup_cached", side_effect=_ext_cancel_after_lookup):
                        with self.assertRaises(e01.RequestCancelledError):
                            sess.request("e01_anchor", lang="cs", cancel_event=ext_ev)

                    # 3. session.cancel() right after publish_atomic returns on hybrid_trips -> must cancel.
                    orig_pub = sess.whole_cache.publish_atomic

                    def _cancel_after_pub(*args, **kwargs):
                        res = orig_pub(*args, **kwargs)
                        sess.cancel()
                        return res

                    with patch.object(sess.whole_cache, "publish_atomic", side_effect=_cancel_after_pub):
                        with self.assertRaises(e01.RequestCancelledError):
                            sess.request("partial_time_change", lang="cs")

                    # 4. session.cancel() right after publish_atomic returns on fallback_whole -> must cancel.
                    with patch.dict(os.environ, {"CRASH_JSON": "1"}):
                        with patch.object(sess.whole_cache, "publish_atomic", side_effect=_cancel_after_pub):
                            with self.assertRaises(e01.RequestCancelledError):
                                sess.request("new_destination_opposite", lang="cs")
                    self.assertEqual(sess.fallback_count, 0)

                    # 5. Late cancel after delivery does not signal or kill worker for next request.
                    r_ok = sess.request("unseen_line", lang="cs")
                    warm_pid = r_ok["worker_pid"]
                    self.assertIsNotNone(warm_pid)
                    late = sess.cancel()
                    self.assertFalse(late["signalled"])
                    self.assertEqual(sess.worker_pid, warm_pid)
                    r_next = sess.request("cancellation", lang="cs")
                    self.assertEqual(r_next["path_kind"], "hybrid_trips")
                    self.assertTrue(r_next["worker_reused"])
                    self.assertEqual(r_next["worker_pid"], warm_pid)

    def test_idle_timeout_after_slow_publication_and_repeated_hits(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            piper_bin, espeak_dir, voices = _setup_fake_piper_env(root)

            with patch.dict(os.environ, {"FAKE_PIPER_SLOW_DELAY": "0.01", "FAKE_PIPER_LOAD_DELAY": "0.01"}):
                # 1. idle_timeout_s shorter than publication duration: blocking op_lock wait reaps promptly.
                with e03.HybridSession(
                    piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices,
                    cache_dir=root / "cache_slow_pub", idle_timeout_s=0.0001,
                ) as sess:
                    orig_pub = sess.whole_cache.publish_atomic

                    def _slow_pub(*args, **kwargs):
                        time.sleep(0.04)
                        return orig_pub(*args, **kwargs)

                    with patch.object(sess.whole_cache, "publish_atomic", side_effect=_slow_pub):
                        r1 = sess.request("e01_anchor", lang="cs")
                        self.assertEqual(r1["path_kind"], "hybrid_trips")

                    deadline = time.monotonic() + 0.4
                    while sess.worker_pid is not None and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertIsNone(sess.worker_pid)
                    self.assertEqual(sess.owned_pids(), set())
                    self.assertEqual(sess.status()["idle_releases"], 1)

                # 2. Repeated whole_hit requests do not block or drop idle release.
                with e03.HybridSession(
                    piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices,
                    cache_dir=root / "cache_rep_hits", idle_timeout_s=0.08,
                ) as sess2:
                    r0 = sess2.request("e01_anchor", lang="cs")
                    self.assertIsNotNone(r0["worker_pid"])
                    for _ in range(6):
                        time.sleep(0.025)
                        rh = sess2.request("fully_cached_repeat", lang="cs")
                        self.assertTrue(rh["whole_hit"])
                    deadline = time.monotonic() + 0.4
                    while sess2.worker_pid is not None and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertIsNone(sess2.worker_pid)
                    self.assertEqual(sess2.owned_pids(), set())
                    self.assertEqual(sess2.status()["idle_releases"], 1)

    def test_end_to_end_timing_through_publication_and_partial_fallback_reporting(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            base_piper, espeak_dir, voices = _setup_fake_piper_env(root)
            wrapper_piper = _make_crash_json_piper(root, base_piper)
            cache_dir = root / "cache"

            with patch.dict(os.environ, {"FAKE_PIPER_SLOW_DELAY": "0.01", "FAKE_PIPER_LOAD_DELAY": "0.01"}):
                with e03.HybridSession(piper_bin=wrapper_piper, espeak_dir=espeak_dir, voices=voices, cache_dir=cache_dir) as sess:
                    # 1. hybrid_trips full_ready_s includes publication delay (matches external wall time).
                    orig_pub = sess.whole_cache.publish_atomic

                    def _pub_sleep_150(*args, **kwargs):
                        time.sleep(0.15)
                        return orig_pub(*args, **kwargs)

                    with patch.object(sess.whole_cache, "publish_atomic", side_effect=_pub_sleep_150):
                        t0 = time.monotonic()
                        r_cold = sess.request("e01_anchor", lang="cs")
                        outer = time.monotonic() - t0
                    self.assertGreaterEqual(r_cold["full_ready_s"], 0.14)
                    self.assertLess(abs(outer - r_cold["full_ready_s"]), 0.05)
                    self.assertLessEqual(r_cold["first_ready_s"], r_cold["full_ready_s"])
                    self.assertTrue(r_cold["child_cpu_complete"])

                    # 2. whole_hit measures from entry through handoff.
                    t0 = time.monotonic()
                    r_hit = sess.request("fully_cached_repeat", lang="cs")
                    outer_hit = time.monotonic() - t0
                    self.assertTrue(r_hit["whole_hit"])
                    self.assertEqual(r_hit["first_ready_s"], r_hit["full_ready_s"])
                    self.assertLess(abs(outer_hit - r_hit["full_ready_s"]), 0.02)
                    self.assertTrue(r_hit["child_cpu_complete"])

                # 3. Partial-success fallback: seg 0 (intro) cached hit, seg 1 generated, seg 2 crashes -> fallback whole.
                # Keep only intro in trip_cache; remove whole_cache and trip 1/2 entries.
                for p in (cache_dir / "whole").iterdir():
                    p.unlink()
                intro_key = r_cold["phrases"][0]["cache_key"]
                for p in (cache_dir / "trips").iterdir():
                    if not p.name.startswith(intro_key):
                        p.unlink()

                with patch.dict(os.environ, {"CRASH_JSON_AFTER": "1"}):
                    with e03.HybridSession(piper_bin=wrapper_piper, espeak_dir=espeak_dir, voices=voices, cache_dir=cache_dir) as sess2:
                        orig_pub2 = sess2.whole_cache.publish_atomic

                        def _pub_sleep_80(*args, **kwargs):
                            time.sleep(0.08)
                            return orig_pub2(*args, **kwargs)

                        with patch.object(sess2.whole_cache, "publish_atomic", side_effect=_pub_sleep_80):
                            t0 = time.monotonic()
                            r_fb = sess2.request("e01_anchor", lang="cs")
                            outer_fb = time.monotonic() - t0

                        self.assertTrue(r_fb["fallback_used"])
                        self.assertEqual(r_fb["path_kind"], "fallback_whole")
                        self.assertEqual((r_fb["trip_hits"], r_fb["trip_misses"], r_fb["trip_total"]), (1, 1, 3))
                        self.assertEqual(r_fb["generation_count"], 2)
                        self.assertEqual([ev["cache_hit"] for ev in r_fb["phrases"]], [True, False])
                        self.assertFalse(r_fb["child_cpu_complete"])
                        self.assertEqual(r_fb["first_ready_s"], r_fb["full_ready_s"])
                        self.assertGreaterEqual(r_fb["full_ready_s"], 0.075)
                        self.assertLess(abs(outer_fb - r_fb["full_ready_s"]), 0.05)
                        self.assertEqual(list((cache_dir / "trips").glob("*.tmp.wav")), [])
                        self.assertEqual(list((cache_dir / "whole").glob("*.tmp.wav")), [])


if __name__ == "__main__":
    unittest.main()
