"""E03 — Compact hybrid departure TTS session (isolated experiment).

Reuses E01 ResidentPiperWorker and E02 trip planner, FragmentCache, short-lived
fallback, and WAV concat. No CLI, summary framework, live cache access, or playback.
"""

from __future__ import annotations

import math
import os
import stat
import tempfile
import threading
import time
from pathlib import Path

from experiments import e01_persistent_piper as e01
from experiments import e02_fragments as e02

CACHE_SCHEMA_VERSION = "e03-hybrid-v1"
DEFAULT_PAUSES_MS = {"after_intro_ms": 80, "within_trip_ms": 40, "between_trips_ms": 120}


def build_cases(
    case_ids: tuple[str, ...] = e02.DEFAULT_CASES,
    langs: tuple[str, ...] = ("cs", "en"),
    *,
    pauses_ms: dict | None = None,
) -> list[dict]:
    """Return E02 bilingual departure fixtures planned as reusable intro + complete trips."""
    pauses = e02.normalize_pauses_ms(DEFAULT_PAUSES_MS if pauses_ms is None else pauses_ms)
    return e02.build_e02_cases(case_ids, langs, strategy="trip", pauses_ms=pauses)


def compute_whole_key(model_identity: dict, lang: str, whole_text: str, pauses_ms: dict[str, int]) -> str:
    return e01.sha256_json({
        "cache_schema": CACHE_SCHEMA_VERSION, "kind": "whole",
        "model_identity_sha256": model_identity["model_identity_sha256"],
        "lang": lang, "text": whole_text, "pauses_ms": pauses_ms,
    })


def _pos_timeout(val: float, name: str) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val) or val <= 0:
        raise ValueError(f"{name} must be finite > 0, got {val!r}")
    return float(val)


def _path_sig(path: Path) -> tuple | None:
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"Refusing symlink path: {path}")
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns) if stat.S_ISREG(st.st_mode) else None


def _unlink_quiet(path: Path | None) -> None:
    if path is not None and not path.is_symlink():
        try:
            path.unlink()
        except OSError:
            pass


def _check_cancel(req_cancel: threading.Event, ext_cancel: threading.Event | None, msg: str) -> None:
    if req_cancel.is_set() or (ext_cancel is not None and ext_cancel.is_set()):
        req_cancel.set()
        raise e01.RequestCancelledError(msg)


class HybridSession:
    """Single-worker hybrid departure TTS session with isolated caches and idle timeout.

    Asset immutability contract: Piper binary, voice models/configs, and espeak-ng-data
    are hashed directly from disk once per language and assumed immutable while cached in
    a session so hits do not rehash all assets. Call ``reload_engine()`` after updating
    any engine or pronunciation asset on disk to invalidate identities and close any
    resident worker.
    """

    def __init__(
        self, *, piper_bin: str, espeak_dir: str, voices: dict[str, str], cache_dir: str | Path,
        idle_timeout_s: float | None = 30.0, pauses_ms: dict | None = None,
        default_timeout_s: float = 120.0, enable_fallback: bool = True,
    ):
        if idle_timeout_s is not None:
            idle_timeout_s = _pos_timeout(idle_timeout_s, "idle_timeout_s")
        if Path(os.path.abspath(str(cache_dir))).is_symlink():
            raise ValueError(f"Refusing symlink cache_dir: {cache_dir}")
        self.cache_dir = e01.guard_out_dir(cache_dir)
        self.whole_cache = e02.FragmentCache(e01.safe_child_path(self.cache_dir, "whole"))
        self.trip_cache = e02.FragmentCache(e01.safe_child_path(self.cache_dir, "trips"))
        self.piper_bin, self.espeak_dir = str(piper_bin), str(espeak_dir)
        self.voices = {str(k): str(v) for k, v in voices.items()}
        self.idle_timeout_s = idle_timeout_s
        self.pauses_ms = e02.normalize_pauses_ms(DEFAULT_PAUSES_MS if pauses_ms is None else pauses_ms)
        self.default_timeout_s = _pos_timeout(default_timeout_s, "default_timeout_s")
        self.enable_fallback = bool(enable_fallback)

        self._op_lock, self._state_lock = threading.Lock(), threading.Lock()
        self._cancel_cv = threading.Condition(self._state_lock)
        self._closed = False
        self._worker: e01.ResidentPiperWorker | None = None
        self._worker_lang: str | None = None
        self._worker_voice: str | None = None
        self._worker_last_used_t: float | None = None
        self._worker_reaping_pid: int | None = None
        self._idle_timer: threading.Timer | None = None
        self._idle_gen = 0
        self._active_req: dict | None = None
        self._cancel_in_progress = 0
        self._model_ids: dict[str, dict] = {}
        self._verified_whole: dict[str, tuple[tuple, dict]] = {}
        self._verified_trips: dict[str, tuple[tuple, dict]] = {}
        self.spawn_count = self.max_concurrent_workers = self.idle_releases = self.fallback_count = 0
        self.last_idle_release: dict | None = None

    def __enter__(self) -> "HybridSession":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.close()
        return False

    @property
    def worker_pid(self) -> int | None:
        with self._state_lock:
            if self._worker_reaping_pid is not None:
                return self._worker_reaping_pid
            return self._worker.pid if self._worker is not None else None

    def owned_pids(self) -> set[int]:
        with self._state_lock:
            return self._worker.owned_pids() if self._worker is not None else set()

    def status(self) -> dict:
        with self._state_lock:
            pid = self._worker_reaping_pid if self._worker_reaping_pid is not None else (self._worker.pid if self._worker is not None else None)
            lang, closed = (self._worker_lang if pid is not None else None), self._closed
            spawns, max_c, idle_r, fb_c, last_ir = self.spawn_count, self.max_concurrent_workers, self.idle_releases, self.fallback_count, self.last_idle_release
        mem = e01.read_proc_memory_kib(pid) if pid is not None else None
        return {
            "closed": closed, "worker_pid": pid, "worker_lang": lang,
            "worker_rss_kib": mem.get("VmRSS") if mem else None,
            "spawn_count": spawns, "max_concurrent_workers": max_c,
            "idle_releases": idle_r, "fallback_count": fb_c,
            "last_idle_release": last_ir,
            "whole_cache": self.whole_cache.storage_footprint(), "trip_cache": self.trip_cache.storage_footprint(),
        }

    def _cancel_idle_locked(self) -> None:
        self._idle_gen += 1
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None

    def _arm_idle_locked(self) -> None:
        self._cancel_idle_locked()
        if self._closed or self.idle_timeout_s is None or self._worker is None or self._worker.pid is None:
            return
        last_t = self._worker_last_used_t if self._worker_last_used_t is not None else time.monotonic()
        delay = max(0.0, self.idle_timeout_s - max(0.0, time.monotonic() - last_t))
        t = threading.Timer(delay, self._on_idle_timeout, args=(self._idle_gen,))
        t.daemon = True
        self._idle_timer = t
        t.start()

    def _on_idle_timeout(self, gen: int) -> None:
        with self._op_lock:
            with self._state_lock:
                if self._closed or gen != self._idle_gen or self._worker is None:
                    return
                worker, lang = self._worker, self._worker_lang
                self._worker_reaping_pid = worker.pid
            closed: dict = {}
            try:
                closed = worker.close()
            finally:
                with self._state_lock:
                    if closed.get("closed"):
                        self.idle_releases += 1
                        self.last_idle_release = {
                            "lang": lang, "pid": closed.get("pid"), "returncode": closed.get("returncode"),
                            "rusage": closed.get("rusage", {}), "released_monotonic": time.monotonic(),
                        }
                    self._worker = self._worker_lang = self._worker_voice = self._worker_last_used_t = self._idle_timer = self._worker_reaping_pid = None

    def _drop_worker(self, *, graceful: bool = True, timeout_s: float = 10.0) -> dict:
        with self._state_lock:
            worker = self._worker
            self._worker = self._worker_lang = self._worker_voice = self._worker_last_used_t = None
        if worker is None:
            return {"closed": False, "returncode": None, "rusage": {}}
        return worker.close(timeout_s=timeout_s) if graceful else worker.cancel().get("reaped", {"closed": True})

    def reload_engine(self, timeout_s: float = 10.0) -> dict:
        """Invalidate cached model identities and close any resident worker after asset updates."""
        timeout = _pos_timeout(timeout_s, "timeout_s")
        with self._op_lock:
            with self._state_lock:
                if self._closed:
                    raise RuntimeError("HybridSession is closed")
                self._cancel_idle_locked()
            closed = self._drop_worker(graceful=True, timeout_s=timeout)
            self._model_ids.clear()
            self._verified_whole.clear()
            self._verified_trips.clear()
            return {"reloaded": True, "worker": closed}

    def _get_model_identity(self, lang: str) -> dict:
        if lang not in self.voices:
            raise ValueError(f"Unsupported lang: {lang!r}")
        cached = self._model_ids.get(lang)
        if cached is not None:
            return cached
        mid = e02.build_model_identity(self.piper_bin, self.espeak_dir, lang, self.voices[lang])
        self._model_ids[lang] = mid
        return mid

    def _remember(self, cache: e02.FragmentCache, verified: dict, key: str, entry: dict, model_id: dict, lang: str, text: str) -> dict:
        wav_p, meta_p = cache._entry_paths(key)
        rec = {"wav_path": entry["wav_path"], "wav": entry["wav"], "mid": model_id["model_identity_sha256"], "lang": lang, "text": text}
        verified[key] = ((_path_sig(wav_p), _path_sig(meta_p)), rec)
        return rec

    def _lookup_cached(
        self, cache: e02.FragmentCache, verified: dict, key: str, model_id: dict, lang: str, text: str,
        req_cancel: threading.Event, ext_cancel: threading.Event | None,
    ) -> tuple[dict | None, str | None]:
        _check_cancel(req_cancel, ext_cancel, "Cancelled before cache lookup")
        wav_p, meta_p = cache._entry_paths(key)
        if key in verified:
            saved_sig, rec = verified[key]
            cur_sig = (_path_sig(wav_p), _path_sig(meta_p))
            if cur_sig[0] and cur_sig[1] and cur_sig == saved_sig and rec["mid"] == model_id["model_identity_sha256"] and rec["lang"] == lang and rec["text"] == text:
                return rec, None
            verified.pop(key, None)
        entry, inv = cache.get_validated(key, model_id, lang, text, cleanup_invalid=True, cancel_event=req_cancel)
        return (self._remember(cache, verified, key, entry, model_id, lang, text), None) if entry is not None else (None, inv)

    def _ensure_worker(
        self, lang: str, guard: e01.CoexistenceGuard | None, req_cancel: threading.Event, ext_cancel: threading.Event | None,
    ) -> tuple[e01.ResidentPiperWorker, bool, float, float]:
        vpath = self.voices[lang]
        if self._worker is not None and self._worker.pid is not None:
            if self._worker_lang == lang and self._worker_voice == vpath:
                return self._worker, False, 0.0, 0.0
            self._drop_worker(graceful=True)
        elif self._worker is not None:
            self._drop_worker(graceful=False)
        _check_cancel(req_cancel, ext_cancel, "Cancelled before spawning resident worker")
        gwait = 0.0
        if guard is not None:
            gt0 = time.monotonic()
            guard.check_before_load(exclude_pids=self.owned_pids())
            gwait = max(0.0, time.monotonic() - gt0)
        _check_cancel(req_cancel, ext_cancel, "Cancelled after guard check before spawn")
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        worker = e01.ResidentPiperWorker(self.piper_bin, self.espeak_dir, vpath, cwd=self.cache_dir)
        info = worker.start()
        cancelled = False
        with self._state_lock:
            if req_cancel.is_set() or (ext_cancel is not None and ext_cancel.is_set()):
                req_cancel.set()
                cancelled = True
            else:
                self._worker, self._worker_lang, self._worker_voice = worker, lang, vpath
                self._worker_last_used_t = time.monotonic()
                self.spawn_count += 1
                self.max_concurrent_workers = max(self.max_concurrent_workers, len(worker.owned_pids()))
        if cancelled:
            worker.cancel()
            raise e01.RequestCancelledError("Cancelled immediately after spawn")
        return worker, True, float(info.get("spawn_s", 0.0)), gwait

    def _cancel_bridge(self, ext_cancel: threading.Event | None, req: dict):
        stop = threading.Event()
        if ext_cancel is None:
            return stop, None
        if ext_cancel.is_set():
            req["cancel"].set()
            return stop, None

        def _watch() -> None:
            while not stop.is_set():
                if ext_cancel.wait(0.005):
                    with self._state_lock:
                        if stop.is_set() or req["delivered"]:
                            return
                        req["cancel"].set()
                        w = self._worker
                        if w is None:
                            return
                        self._cancel_in_progress += 1
                    try:
                        w.cancel()
                    finally:
                        with self._cancel_cv:
                            self._cancel_in_progress -= 1
                            self._cancel_cv.notify_all()
                    return

        t = threading.Thread(target=_watch, daemon=True)
        t.start()
        return stop, t

    def _commit_delivery(self, req: dict, ext_cancel: threading.Event | None) -> None:
        with self._state_lock:
            if req["cancel"].is_set() or (ext_cancel is not None and ext_cancel.is_set()):
                req["cancel"].set()
                raise e01.RequestCancelledError("Cancelled before result handoff")
            req["delivered"] = True
            if self._active_req is req:
                self._active_req = None

    def _finish_op(self, req: dict, stop_w: threading.Event, watch_t: threading.Thread | None) -> None:
        with self._state_lock:
            stop_w.set()
            if self._active_req is req:
                self._active_req = None
        if watch_t is not None:
            watch_t.join(timeout=1.0)
        with self._cancel_cv:
            while self._cancel_in_progress > 0:
                self._cancel_cv.wait(timeout=0.1)
        if self._worker is not None and self._worker.pid is None:
            self._drop_worker(graceful=False)
        with self._state_lock:
            self._arm_idle_locked()

    def _synth_resident(
        self, worker: e01.ResidentPiperWorker, text: str, out_wav: Path, *, timeout_s: float,
        guard: e01.CoexistenceGuard | None, req_cancel: threading.Event, ext_cancel: threading.Event | None,
        started_ev: threading.Event | None, base_dir: Path,
    ) -> dict:
        _check_cancel(req_cancel, ext_cancel, "Cancelled before resident synthesis")
        res = worker.synthesize(text, out_wav, timeout_s=timeout_s, started_event=started_ev, guard=guard, base_dir=base_dir)
        with self._state_lock:
            self._worker_last_used_t = time.monotonic()
        if not res["wav"].get("non_silent"):
            raise e01.TrialValidationError(f"Silent WAV from resident worker for {text!r}")
        if req_cancel.is_set() or (ext_cancel is not None and ext_cancel.is_set()):
            req_cancel.set()
            _unlink_quiet(out_wav)
            raise e01.RequestCancelledError("Cancelled after resident synthesis")
        return res

    def _resolve_case(self, case: dict | str, lang: str | None) -> tuple[str, str, str, list[dict], dict[str, int]]:
        if isinstance(case, str):
            case = build_cases((case,), (lang or "cs",), pauses_ms=self.pauses_ms)[0]
        if not isinstance(case, dict):
            raise TypeError(f"case must be dict or case_id str, got {type(case).__name__}")
        c_lang = case.get("lang") or lang
        if c_lang not in ("cs", "en") or (lang is not None and lang != c_lang):
            raise ValueError(f"Case lang mismatch or unsupported: case={c_lang!r}, lang={lang!r}")
        if "strategy" in case and case["strategy"] is not None and case["strategy"] != "trip":
            raise ValueError(f"Unsupported case strategy {case['strategy']!r}; expected 'trip'")
        pauses = e02.normalize_pauses_ms(self.pauses_ms if case.get("pauses_ms") is None else case.get("pauses_ms"))
        departures = case.get("departures")
        if not isinstance(departures, (list, tuple)) or not departures or not all(isinstance(d, dict) for d in departures):
            raise ValueError("Case must provide a non-empty list of departure dicts")
        departures = list(departures)
        speak_delay = case.get("speak_delay", False)
        if not isinstance(speak_delay, bool):
            raise ValueError(f"Case speak_delay must be bool, got {speak_delay!r}")
        try:
            whole_text = e02.format_whole_departures(departures, c_lang, speak_delay=speak_delay)
            phrases = e02.plan_phrases(departures, c_lang, strategy="trip", speak_delay=speak_delay, pauses_ms=pauses)
        except KeyError as exc:
            raise ValueError(f"Departure entry missing required key {exc}") from exc
        if not isinstance(whole_text, str) or not whole_text.strip() or not phrases:
            raise ValueError("Departures yielded empty announcement or trip phrase plan")
        if "whole_text" in case and case["whole_text"] != whole_text:
            raise ValueError("Case whole_text does not match departures and speak_delay")
        if "phrases" in case and case["phrases"] != phrases:
            raise ValueError("Case phrases do not match departures, speak_delay, and pauses_ms")
        return str(case.get("case_id") or "custom"), c_lang, whole_text, phrases, pauses

    def _build_result(self, **kw) -> dict:
        wpid = self.worker_pid
        wmem = e01.read_proc_memory_kib(wpid) if wpid is not None else None
        base = {
            "whole_hit": False, "whole_invalidation_reason": None, "trip_hits": 0, "trip_misses": 0,
            "generation_count": 0, "fallback_used": False, "fallback_reason": None, "fallback_wall_s": None,
            "worker_spawned": False, "worker_reused": False, "worker_spawn_s": 0.0, "voice_loaded_s": None,
            "worker_pid": wpid, "concat_s": 0.0, "guard_wait_s": 0.0, "child_cpu_s": 0.0,
            "child_cpu_complete": True, "peak_rss_kib": 0,
            "worker_rss_kib": wmem.get("VmRSS") if wmem else None, "bytes_written": 0, "phrases": [], "join": None,
        }
        base.update(kw)
        return base

    def warmup(
        self, lang: str, *, text: str = "Test.", timeout_s: float | None = None,
        guard: e01.CoexistenceGuard | None = None, cancel_event: threading.Event | None = None,
        started_event: threading.Event | None = None,
    ) -> dict:
        """Preload one resident Piper voice outside ongoing request timing."""
        req_t0 = time.monotonic()
        timeout = self.default_timeout_s if timeout_s is None else _pos_timeout(timeout_s, "timeout_s")
        req_cancel = threading.Event()
        _check_cancel(req_cancel, cancel_event, "Cancelled before warmup start")
        req = {"cancel": req_cancel, "delivered": False}
        with self._op_lock:
            with self._state_lock:
                if self._closed:
                    raise RuntimeError("HybridSession is closed")
                self._cancel_idle_locked()
                self._active_req = req
            stop_w, watch_t = self._cancel_bridge(cancel_event, req)
            tmp_dir = None
            try:
                self._get_model_identity(lang)
                worker, spawned, sp_s, gw = self._ensure_worker(lang, guard, req_cancel, cancel_event)
                tmp_dir = Path(tempfile.mkdtemp(prefix="e03_warm_", dir=str(self.cache_dir)))
                res = self._synth_resident(
                    worker, text, tmp_dir / "warmup.wav", timeout_s=timeout, guard=guard,
                    req_cancel=req_cancel, ext_cancel=cancel_event, started_ev=started_event, base_dir=tmp_dir,
                )
                self._commit_delivery(req, cancel_event)
                return {
                    "lang": lang, "voice": self.voices[lang], "pid": res["pid"], "worker_spawned": spawned,
                    "worker_reused": not spawned, "spawn_s": round(sp_s, 6), "voice_loaded_s": res["voice_loaded_s"],
                    "warmup_wall_s": round(max(0.0, (time.monotonic() - req_t0) - gw), 6), "guard_wait_s": round(gw, 6),
                    "child_cpu_s": res["child_cpu_s"] or 0.0, "child_cpu_complete": res["child_cpu_s"] is not None,
                    "peak_rss_kib": int(res["peak_rss_kib"]), "rss_after_kib": int(res["rss_after_kib"]),
                }
            finally:
                if tmp_dir is not None:
                    for p in tmp_dir.iterdir():
                        _unlink_quiet(p)
                    try:
                        tmp_dir.rmdir()
                    except OSError:
                        pass
                self._finish_op(req, stop_w, watch_t)

    def request(
        self, case: dict | str, *, lang: str | None = None,
        timeout_s: float | None = None, guard: e01.CoexistenceGuard | None = None,
        cancel_event: threading.Event | None = None, started_event: threading.Event | None = None,
    ) -> dict:
        """Serve one departure announcement from whole cache, hybrid trips, or fallback."""
        req_t0 = time.monotonic()
        case_id, c_lang, whole_text, phrases, pauses = self._resolve_case(case, lang)
        timeout = self.default_timeout_s if timeout_s is None else _pos_timeout(timeout_s, "timeout_s")
        req_cancel = threading.Event()
        _check_cancel(req_cancel, cancel_event, "Cancelled before request start")
        req = {"cancel": req_cancel, "delivered": False}

        with self._op_lock:
            with self._state_lock:
                if self._closed:
                    raise RuntimeError("HybridSession is closed")
                self._cancel_idle_locked()
                self._active_req = req
            stop_w, watch_t = self._cancel_bridge(cancel_event, req)
            in_run_tmp: dict[str, Path] = {}
            whole_tmp: Path | None = None
            guard_wait_s = 0.0

            def _elapsed() -> float:
                return round(max(0.0, (time.monotonic() - req_t0) - guard_wait_s), 6)

            try:
                model_id = self._get_model_identity(c_lang)
                whole_key = compute_whole_key(model_id, c_lang, whole_text, pauses)
                deadline = req_t0 + timeout

                whole_entry, whole_inv = self._lookup_cached(
                    self.whole_cache, self._verified_whole, whole_key, model_id, c_lang, whole_text, req_cancel, cancel_event,
                )
                if whole_entry is not None:
                    self._commit_delivery(req, cancel_event)
                    ready_s = _elapsed()
                    return self._build_result(
                        case_id=case_id, lang=c_lang, path=str(whole_entry["wav_path"]), path_kind="whole_hit", whole_hit=True,
                        whole_key=whole_key, trip_total=len(phrases), model_state="bypassed",
                        first_ready_s=ready_s, full_ready_s=ready_s, audio_duration_s=whole_entry["wav"]["duration_s"], wav=whole_entry["wav"],
                    )

                worker_spawn_s = total_cpu_s = 0.0
                cpu_complete = True
                peak_rss_kib = 0
                worker_spawned = worker_reused = False
                voice_loaded_s: float | None = None
                first_ready_s: float | None = None
                phrase_events: list[dict] = []
                concat_items: list[dict] = []
                pending_trips: dict[str, tuple[Path, str]] = {}

                def _add_seg(p: dict, tkey: str, wav_p: Path, hit: bool, dt: float, inv: str | None = None, cpu: float | None = 0.0, rss: int = 0) -> None:
                    nonlocal first_ready_s
                    el = _elapsed()
                    if first_ready_s is None:
                        first_ready_s = el
                    phrase_events.append({
                        "index": p["index"], "role": p["role"], "text": p["text"], "cache_key": tkey, "cache_hit": hit,
                        "invalidation_reason": inv, "ready_s": round(dt, 6), "elapsed_s": el,
                        "child_cpu_s": round(cpu, 6) if cpu is not None else None, "peak_rss_kib": rss,
                    })
                    concat_items.append({"wav_path": wav_p, "role": p["role"], "text": p["text"], "cache_key": tkey, "cache_hit": hit, "pause_after_ms": p["pause_after_ms"]})

                try:
                    for p in phrases:
                        _check_cancel(req_cancel, cancel_event, f"Cancelled before segment {p['index']}")
                        text = p["text"]
                        tkey = e02.compute_fragment_key(model_id, c_lang, text)
                        pt0, gw0 = time.monotonic(), guard_wait_s
                        if tkey in in_run_tmp:
                            _add_seg(p, tkey, in_run_tmp[tkey], True, max(0.0, time.monotonic() - pt0))
                            continue
                        trip_entry, t_inv = self._lookup_cached(
                            self.trip_cache, self._verified_trips, tkey, model_id, c_lang, text, req_cancel, cancel_event,
                        )
                        if trip_entry is not None:
                            _add_seg(p, tkey, trip_entry["wav_path"], True, max(0.0, time.monotonic() - pt0))
                            continue
                        if deadline - time.monotonic() <= 0:
                            raise TimeoutError(f"Hybrid request timed out after {timeout}s")
                        worker, spawned, sp_s, gw = self._ensure_worker(c_lang, guard, req_cancel, cancel_event)
                        guard_wait_s += gw
                        deadline += gw
                        worker_spawned |= spawned
                        worker_reused = (not worker_spawned) and (worker_reused or not spawned)
                        worker_spawn_s += sp_s
                        tmp_trip = self.trip_cache.make_temp_wav_path(tkey)
                        in_run_tmp[tkey] = tmp_trip
                        synth = self._synth_resident(
                            worker, text, tmp_trip, timeout_s=max(0.01, deadline - time.monotonic()),
                            guard=guard, req_cancel=req_cancel, ext_cancel=cancel_event, started_ev=started_event, base_dir=self.trip_cache.cache_dir,
                        )
                        if voice_loaded_s is None and synth.get("voice_loaded_s") is not None:
                            voice_loaded_s = synth["voice_loaded_s"]
                        raw_cpu = synth.get("child_cpu_s")
                        if raw_cpu is None:
                            cpu_complete = False
                        else:
                            total_cpu_s += float(raw_cpu)
                        rss = int(synth.get("peak_rss_kib") or 0)
                        peak_rss_kib = max(peak_rss_kib, rss)
                        pending_trips[tkey] = (tmp_trip, text)
                        seg_dt = max(0.0, (time.monotonic() - pt0) - (guard_wait_s - gw0))
                        _add_seg(p, tkey, tmp_trip, False, seg_dt, t_inv, float(raw_cpu) if raw_cpu is not None else None, rss)

                    whole_tmp = self.whole_cache.make_temp_wav_path(whole_key)
                    tc0 = time.monotonic()
                    join_info = e02.concat_wavs(concat_items, whole_tmp, base_dir=self.whole_cache.cache_dir)
                    concat_s = max(0.0, time.monotonic() - tc0)
                    _check_cancel(req_cancel, cancel_event, "Cancelled after WAV assembly")

                    bytes_written = 0
                    for tkey, (tpath, ttext) in pending_trips.items():
                        _check_cancel(req_cancel, cancel_event, "Cancelled before publishing trip")
                        pub_t = self.trip_cache.publish_atomic(tkey, tpath, model_id, c_lang, ttext, cancel_event=req_cancel)
                        self._remember(self.trip_cache, self._verified_trips, tkey, pub_t, model_id, c_lang, ttext)
                        bytes_written += pub_t["bytes_written"]
                        in_run_tmp.pop(tkey, None)
                    _check_cancel(req_cancel, cancel_event, "Cancelled before publishing whole announcement")
                    pub_w = self.whole_cache.publish_atomic(whole_key, whole_tmp, model_id, c_lang, whole_text, cancel_event=req_cancel)
                    whole_tmp = None
                    self._remember(self.whole_cache, self._verified_whole, whole_key, pub_w, model_id, c_lang, whole_text)
                    bytes_written += pub_w["bytes_written"]

                    self._commit_delivery(req, cancel_event)
                    full_ready_s = _elapsed()
                    gen_count = sum(1 for ev in phrase_events if not ev["cache_hit"])
                    model_state = "cold_start" if worker_spawned else ("warm" if worker_reused else "bypassed")
                    return self._build_result(
                        case_id=case_id, lang=c_lang, path=str(pub_w["wav_path"]), path_kind="hybrid_trips", whole_key=whole_key,
                        whole_invalidation_reason=whole_inv, trip_hits=len(phrase_events) - gen_count, trip_misses=gen_count,
                        trip_total=len(phrase_events), generation_count=gen_count, model_state=model_state,
                        worker_spawned=worker_spawned, worker_reused=worker_reused, worker_spawn_s=round(worker_spawn_s, 6),
                        voice_loaded_s=voice_loaded_s, first_ready_s=(min(first_ready_s, full_ready_s) if first_ready_s is not None else full_ready_s),
                        full_ready_s=full_ready_s, concat_s=round(concat_s, 6), guard_wait_s=round(guard_wait_s, 6),
                        audio_duration_s=pub_w["wav"]["duration_s"], child_cpu_s=round(total_cpu_s, 6),
                        child_cpu_complete=cpu_complete, peak_rss_kib=peak_rss_kib, bytes_written=bytes_written,
                        wav=pub_w["wav"], phrases=phrase_events, join=join_info,
                    )

                except (e01.WorkerCrashedError, e01.CliContractError, e01.TrialValidationError) as exc:
                    self._drop_worker(graceful=False)
                    for p in list(in_run_tmp.values()):
                        _unlink_quiet(p)
                    in_run_tmp.clear()
                    _unlink_quiet(whole_tmp)
                    whole_tmp = None
                    _check_cancel(req_cancel, cancel_event, "Cancelled after resident failure")
                    if not self.enable_fallback:
                        raise
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(f"Hybrid request timed out before fallback ({exc})") from exc
                    whole_tmp = self.whole_cache.make_temp_wav_path(whole_key)
                    fb = e02.synthesize_short_lived_cancellable(
                        self.piper_bin, self.espeak_dir, self.voices[c_lang], whole_text, whole_tmp,
                        timeout_s=remaining, guard=guard, base_dir=self.whole_cache.cache_dir,
                        cancel_event=req_cancel, started_event=started_event, inspect_now=False,
                    )
                    guard_wait_s += fb["guard_wait_s"]
                    deadline += fb["guard_wait_s"]
                    _check_cancel(req_cancel, cancel_event, "Cancelled after fallback synthesis")
                    pub_w = self.whole_cache.publish_atomic(whole_key, whole_tmp, model_id, c_lang, whole_text, cancel_event=req_cancel)
                    whole_tmp = None
                    self._remember(self.whole_cache, self._verified_whole, whole_key, pub_w, model_id, c_lang, whole_text)
                    self._commit_delivery(req, cancel_event)
                    full_ready_s = _elapsed()
                    with self._state_lock:
                        self.fallback_count += 1
                    completed_gens = sum(1 for ev in phrase_events if not ev["cache_hit"])
                    completed_hits = len(phrase_events) - completed_gens
                    return self._build_result(
                        case_id=case_id, lang=c_lang, path=str(pub_w["wav_path"]), path_kind="fallback_whole", whole_key=whole_key,
                        whole_invalidation_reason=whole_inv, trip_hits=completed_hits, trip_misses=completed_gens,
                        trip_total=len(phrases), generation_count=completed_gens + 1,
                        fallback_used=True, fallback_reason=f"{type(exc).__name__}: {exc}", fallback_wall_s=fb["wall_s"],
                        model_state="fallback", worker_spawned=worker_spawned, worker_reused=worker_reused,
                        worker_spawn_s=round(worker_spawn_s, 6), voice_loaded_s=voice_loaded_s, worker_pid=None,
                        first_ready_s=full_ready_s, full_ready_s=full_ready_s, guard_wait_s=round(guard_wait_s, 6),
                        audio_duration_s=pub_w["wav"]["duration_s"], child_cpu_s=round(total_cpu_s + float(fb.get("child_cpu_s") or 0.0), 6),
                        child_cpu_complete=False, peak_rss_kib=max(peak_rss_kib, int(fb.get("peak_rss_kib") or 0)),
                        worker_rss_kib=None, bytes_written=pub_w["bytes_written"], wav=pub_w["wav"], phrases=phrase_events,
                    )
            except Exception:
                for p in in_run_tmp.values():
                    _unlink_quiet(p)
                _unlink_quiet(whole_tmp)
                raise
            finally:
                self._finish_op(req, stop_w, watch_t)

    def cancel(self) -> dict:
        """Cancel any active undelivered operation and reap its resident worker if running."""
        with self._state_lock:
            req = self._active_req
            if req is None or req["delivered"]:
                return {"signalled": False, "worker": {"cancelled": False}}
            req["cancel"].set()
            worker = self._worker
            self._cancel_in_progress += 1
        try:
            reaped = worker.cancel() if worker is not None else {"cancelled": False}
        finally:
            with self._cancel_cv:
                self._cancel_in_progress -= 1
                self._cancel_cv.notify_all()
        return {"signalled": True, "worker": reaped}

    def close(self, timeout_s: float = 10.0) -> dict:
        """Cancel active work if needed, stop the idle timer, and reap any resident worker."""
        timeout = _pos_timeout(timeout_s, "timeout_s")
        with self._state_lock:
            self._closed = True
            self._cancel_idle_locked()
            req, w = self._active_req, self._worker
            if req is not None and not req["delivered"]:
                req["cancel"].set()
            else:
                req = None
        if req is not None and w is not None:
            w.cancel()
        with self._op_lock:
            with self._state_lock:
                self._cancel_idle_locked()
            return self._drop_worker(graceful=True, timeout_s=timeout)
