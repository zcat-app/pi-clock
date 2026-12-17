"""E02 — Isolated reusable speech fragments benchmark harness.

Compares whole-utterance short-lived Piper synthesis against reusable natural
departure phrases backed by a durable, model-identity-validated fragment cache.
Reuses E01 primitives; never imported by production code; E01 remains untouched.
"""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import hashlib
import json
import math
import os
import subprocess
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ.setdefault("SDL_AUDIODRIVER", "dummy")

from experiments import e01_persistent_piper as e01
from tts import texts as texts_mod

CACHE_SCHEMA_VERSION = "e02-frag-v1"
STRATEGIES = ("phrase", "trip")
CACHE_POLICIES = ("reuse", "fresh", "readonly")
MODES = ("pair", "whole_short_lived", "fragments_short_lived")
CHECKS = ("cancel_before", "cancel_during", "invalidation", "format_guard")
DEFAULT_PAUSES_MS = {"after_intro_ms": 120, "within_trip_ms": 40, "between_trips_ms": 180}
DEFAULT_CASES = (
    "e01_anchor", "partial_time_change", "fully_cached_repeat", "new_destination_opposite",
    "unseen_line", "cancellation", "delayed_trip", "minutes_inflections_a", "minutes_inflections_b",
)

_TMP_SEQ = 0
_TMP_SEQ_LOCK = threading.Lock()


def _next_seq() -> int:
    global _TMP_SEQ
    with _TMP_SEQ_LOCK:
        _TMP_SEQ += 1
        return _TMP_SEQ


def _is_nonneg_num(val) -> bool:
    return not isinstance(val, bool) and isinstance(val, (int, float)) and math.isfinite(val) and val >= 0


def _is_nonneg_int(val) -> bool:
    return not isinstance(val, bool) and isinstance(val, int) and val >= 0


def _is_pos_int(val) -> bool:
    return not isinstance(val, bool) and isinstance(val, int) and val > 0


def _is_finite_num(val) -> bool:
    return not isinstance(val, bool) and isinstance(val, (int, float)) and math.isfinite(val)


def normalize_pauses_ms(pauses_ms: dict | None = None) -> dict[str, int]:
    """Validate and normalize inter-phrase silence pauses (0..2000 ms)."""
    merged = dict(DEFAULT_PAUSES_MS)
    if pauses_ms is not None:
        if not isinstance(pauses_ms, dict):
            raise ValueError(f"pauses_ms must be a dict, got {type(pauses_ms).__name__}")
        merged.update(pauses_ms)
    out: dict[str, int] = {}
    for key in ("after_intro_ms", "within_trip_ms", "between_trips_ms"):
        val = merged.get(key)
        if not _is_nonneg_num(val) or val > 2000:
            raise ValueError(f"Invalid pause {key}={val!r}; expected 0..2000 ms")
        out[key] = int(round(val))
    return out


# ---------------------------------------------------------------------------
# Departure text, natural phrase planning, and reproducible bilingual fixtures
# ---------------------------------------------------------------------------

def _cs_delay_phrase(minutes: int) -> str:
    n = abs(int(minutes))
    if n == 1:
        return "zpoždění 1 minuta"
    return f"zpoždění {n} minuty" if 2 <= n <= 4 else f"zpoždění {n} minut"


def _en_delay_phrase(minutes: int) -> str:
    n = abs(int(minutes))
    return "1 minute delayed" if n == 1 else f"{n} minutes delayed"


def _timing_clause(dep: dict, lang: str) -> str:
    if dep.get("time"):
        return ("at " if lang == "en" else "v ") + str(dep["time"])
    m = dep.get("minutes")
    if m is None:
        return ""
    return ("in " if lang == "en" else "za ") + (
        texts_mod._en_minutes(m) if lang == "en" else texts_mod._cs_minutes(m)
    )


def format_whole_departures(deps: list[dict], lang: str = "cs", *, speak_delay: bool = False) -> str:
    """Whole-utterance control text matching R01 (plus optional matched delay clause)."""
    if not speak_delay:
        return texts_mod.departures_text(deps, lang, raw_cs=True)
    parts = []
    for dep in deps[:2]:
        prefix = ("line " if lang == "en" else "linka ") + str(dep["line"])
        if dep.get("canceled"):
            parts.append(prefix + (" is cancelled" if lang == "en" else " je zrušena"))
            continue
        timing = _timing_clause(dep, lang)
        if not timing:
            continue
        if dep.get("headsign"):
            prefix += (" to " if lang == "en" else " směr ") + str(dep["headsign"])
        clause = f"{prefix} {timing}"
        delay = dep.get("delay_min")
        if delay is not None and int(delay) > 0:
            clause += ", " + (_en_delay_phrase(delay) if lang == "en" else _cs_delay_phrase(delay))
        parts.append(clause)
    if not parts:
        return ""
    return ("Departures: " if lang == "en" else "Odjezdy: ") + ", ".join(parts) + "."


def plan_phrases(
    deps: list[dict],
    lang: str = "cs",
    *,
    strategy: str = "phrase",
    speak_delay: bool = False,
    pauses_ms: dict | None = None,
) -> list[dict]:
    """Decompose a departure list into ordered reusable natural phrases."""
    if strategy not in STRATEGIES:
        raise ValueError(f"Unknown strategy {strategy!r}; expected one of {STRATEGIES}")
    pauses = normalize_pauses_ms(pauses_ms)
    valid_trips = [d for d in deps[:2] if d.get("canceled") or _timing_clause(d, lang)]
    if not valid_trips:
        return []

    phrases: list[dict] = [{
        "index": 0, "trip_index": None, "role": "intro",
        "text": "Departures." if lang == "en" else "Odjezdy.",
        "pause_after_ms": pauses["after_intro_ms"],
    }]
    for trip_idx, dep in enumerate(valid_trips):
        end_pause = 0 if trip_idx == len(valid_trips) - 1 else pauses["between_trips_ms"]
        line, headsign = str(dep["line"]), str(dep.get("headsign") or "")
        if dep.get("canceled"):
            txt = f"Line {line} is cancelled." if lang == "en" else f"Linka {line} je zrušena."
            phrases.append({"index": len(phrases), "trip_index": trip_idx, "role": "canceled",
                            "text": txt, "pause_after_ms": end_pause})
            continue
        timing = _timing_clause(dep, lang)
        delay = dep.get("delay_min")
        has_delay = bool(speak_delay and delay is not None and int(delay) > 0)
        if strategy == "trip":
            head = ((" to " if lang == "en" else " směr ") + headsign) if headsign else ""
            clause = (("Line " if lang == "en" else "Linka ") + line + head + " " + timing)
            if has_delay:
                clause += ", " + (_en_delay_phrase(delay) if lang == "en" else _cs_delay_phrase(delay))
            phrases.append({"index": len(phrases), "trip_index": trip_idx, "role": "trip",
                            "text": clause + ".", "pause_after_ms": end_pause})
            continue
        route_txt = (
            (f"Line {line} to {headsign}," if headsign else f"Line {line},") if lang == "en"
            else (f"Linka {line} směr {headsign}," if headsign else f"Linka {line},")
        )
        phrases.append({"index": len(phrases), "trip_index": trip_idx, "role": "route_headsign",
                        "text": route_txt, "pause_after_ms": pauses["within_trip_ms"]})
        phrases.append({"index": len(phrases), "trip_index": trip_idx, "role": "timing",
                        "text": timing + ".", "pause_after_ms": pauses["within_trip_ms"] if has_delay else end_pause})
        if has_delay:
            dtxt = (_en_delay_phrase(delay) if lang == "en" else _cs_delay_phrase(delay).capitalize()) + "."
            phrases.append({"index": len(phrases), "trip_index": trip_idx, "role": "delay",
                            "text": dtxt, "pause_after_ms": end_pause})
    phrases[-1]["pause_after_ms"] = 0
    return phrases


def _fixture_specs() -> dict[str, dict]:
    anchor = e01._synthetic_departures(False)
    cancel_anchor = e01._synthetic_departures(True)
    return {
        "e01_anchor": {
            "scenario": "cold_anchor", "timing_mode": "clock_time", "speak_delay": False,
            "e01_anchor_case": "departures", "departures": anchor,
            "description": "Exact E01 departures fixture anchor (clock-time mode, Metro A + Tram 22)",
        },
        "partial_time_change": {
            "scenario": "partial_one_trip_change", "timing_mode": "clock_time", "speak_delay": False,
            "e01_anchor_case": None, "departures": [dict(anchor[0]), {**anchor[1], "minutes": 12, "time": "14:40", "delay_min": 5}],
            "description": "Partial reuse: Trip 1 unchanged, Trip 2 time changes 14:35 -> 14:40",
        },
        "fully_cached_repeat": {
            "scenario": "fully_cached", "timing_mode": "clock_time", "speak_delay": False,
            "e01_anchor_case": "departures", "departures": [dict(x) for x in anchor],
            "description": "Fully cached repeat of E01 anchor departures (0 misses expected after anchor)",
        },
        "new_destination_opposite": {
            "scenario": "new_destination_opposite", "timing_mode": "clock_time", "speak_delay": False,
            "e01_anchor_case": None, "departures": [dict(anchor[0]), {**anchor[1], "headsign": "Bílá Hora"}],
            "description": "New/opposite destination on repeated Tram 22 (Bílá Hora instead of Karlovo náměstí)",
        },
        "unseen_line": {
            "scenario": "unseen_line", "timing_mode": "clock_time", "speak_delay": False,
            "e01_anchor_case": None,
            "departures": [
                dict(anchor[1]),
                {"type": 3, "line": "135", "headsign": "Florenc", "minutes": 14, "time": "14:42",
                 "delay_min": None, "night": False, "substitute": False, "platform": "B", "canceled": False},
            ],
            "description": "Trip 2 shifts to slot 1 (reused) and unseen bus line 135 to Florenc enters slot 2",
        },
        "cancellation": {
            "scenario": "cancellation", "timing_mode": "clock_time", "speak_delay": False,
            "e01_anchor_case": "departures_cancel", "departures": cancel_anchor,
            "description": "Exact E01 departures_cancel fixture: cancelled bus 101 plus active Tram 22 to Bílá Hora",
        },
        "delayed_trip": {
            "scenario": "delay", "timing_mode": "clock_time", "speak_delay": True,
            "e01_anchor_case": None, "departures": [dict(anchor[0]), {**anchor[1], "minutes": 12, "time": "14:40", "delay_min": 5}],
            "description": "Explicit spoken 5-minute delay on Trip 2 (identical delay text across control and fragments)",
        },
        "minutes_inflections_a": {
            "scenario": "minutes_inflections", "timing_mode": "minutes", "speak_delay": False,
            "e01_anchor_case": None, "departures": [{**anchor[0], "time": None, "minutes": 1}, {**anchor[1], "time": None, "minutes": 2}],
            "description": "Countdown timing mode covering Czech 1 minutu / 2 minuty and English 1 minute / 2 minutes",
        },
        "minutes_inflections_b": {
            "scenario": "minutes_inflections_opposite", "timing_mode": "minutes", "speak_delay": False,
            "e01_anchor_case": None,
            "departures": [{**anchor[0], "headsign": "Nemocnice Motol", "time": None, "minutes": 4}, {**anchor[1], "time": None, "minutes": 5}],
            "description": "Countdown timing mode covering Czech 4 minuty / 5 minut plus opposite Metro A destination",
        },
    }


def build_e02_cases(
    case_ids: tuple[str, ...] = DEFAULT_CASES,
    langs: tuple[str, ...] = ("cs", "en"),
    *,
    strategy: str = "phrase",
    pauses_ms: dict | None = None,
) -> list[dict]:
    """Build reproducible bilingual departure cases with identical control text."""
    specs = _fixture_specs()
    pauses = normalize_pauses_ms(pauses_ms)
    out = []
    for cid in case_ids:
        if cid not in specs:
            raise ValueError(f"Unknown E02 case_id: {cid!r}")
        spec = specs[cid]
        for lang in langs:
            if lang not in ("cs", "en"):
                raise ValueError(f"Unsupported lang: {lang!r}")
            deps = [dict(d) for d in spec["departures"]]
            whole_text = format_whole_departures(deps, lang, speak_delay=spec["speak_delay"])
            phrases = plan_phrases(deps, lang, strategy=strategy, speak_delay=spec["speak_delay"], pauses_ms=pauses)
            out.append({
                "case_id": cid, "pane_id": "departures", "lang": lang, "fixture": True,
                "scenario": spec["scenario"], "description": spec["description"],
                "timing_mode": spec["timing_mode"], "speak_delay": spec["speak_delay"],
                "r01_texts_compatible": not spec["speak_delay"], "e01_anchor_case": spec["e01_anchor_case"],
                "strategy": strategy, "pauses_ms": dict(pauses), "departures": deps,
                "whole_text": whole_text, "whole_char_len": len(whole_text),
                "phrases": phrases, "phrase_count": len(phrases),
            })
    return out


# ---------------------------------------------------------------------------
# Provenance, pronunciation/model identity, and durable validated cache
# ---------------------------------------------------------------------------

def hash_espeak_data(espeak_dir: str | Path) -> str | None:
    """Compute a deterministic content SHA-256 over espeak-ng-data pronunciation files."""
    root = Path(os.path.realpath(str(espeak_dir)))
    if not root.is_dir():
        return None
    h = hashlib.sha256()
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        filenames.sort()
        cur = Path(dirpath)
        for name in filenames:
            p = cur / name
            rel = p.relative_to(root).as_posix()
            if p.is_symlink():
                h.update(f"L|{rel}|{os.readlink(p)}\n".encode("utf-8", errors="replace"))
            elif p.is_file():
                fhash = e01.sha256_file(p)
                if fhash is None:
                    return None
                h.update(f"F|{rel}|{p.stat().st_size}|{fhash}\n".encode("utf-8"))
    return h.hexdigest()


def collect_e02_provenance(piper_bin: str, espeak_dir: str, voices: dict[str, str]) -> dict:
    """Extend E01 provenance with E02 harness hash and espeak pronunciation-data hash."""
    prov = e01.collect_provenance(piper_bin, espeak_dir, voices)
    prov.pop("provenance_sha256", None)
    prov["espeak_data_sha256"] = hash_espeak_data(espeak_dir)
    prov["code_sha256"]["e02_harness"] = e01.sha256_file(Path(__file__).resolve())
    prov["cache_schema"] = CACHE_SCHEMA_VERSION
    prov["provenance_sha256"] = e01.sha256_json(prov)
    return prov


def build_model_identity(
    piper_bin: str,
    espeak_dir: str,
    lang: str,
    voice_path: str,
    *,
    provenance: dict | None = None,
) -> dict:
    """Strict model + pronunciation identity (reusing provenance hashes to avoid re-hashing)."""
    v_meta = (provenance.get("voices") or {}).get(lang) if isinstance(provenance, dict) else None
    same_paths = (
        isinstance(provenance, dict)
        and provenance.get("piper_bin") == os.path.realpath(piper_bin)
        and provenance.get("espeak_dir") == os.path.realpath(espeak_dir)
        and isinstance(v_meta, dict)
        and v_meta.get("path") == os.path.realpath(voice_path)
    )
    piper_sha = provenance.get("piper_sha256") if same_paths else e01.sha256_file(piper_bin)
    voice_sha = v_meta.get("sha256") if same_paths else e01.sha256_file(voice_path)
    cfg_sha = v_meta.get("config_sha256") if same_paths else e01.sha256_file(voice_path + ".json")
    espeak_sha = provenance.get("espeak_data_sha256") if same_paths else hash_espeak_data(espeak_dir)
    if not piper_sha:
        raise e01.TrialValidationError(f"Piper binary missing or unreadable: {piper_bin}")
    if not voice_sha:
        raise e01.TrialValidationError(f"Voice model missing or unreadable ({lang}): {voice_path}")
    if not espeak_sha:
        raise e01.TrialValidationError(f"espeak-ng-data directory missing or unreadable: {espeak_dir}")
    ident = {
        "cache_schema": CACHE_SCHEMA_VERSION,
        "lang": lang,
        "piper_sha256": piper_sha,
        "voice_basename": os.path.basename(voice_path),
        "voice_sha256": voice_sha,
        "voice_config_sha256": cfg_sha,
        "espeak_dir_basename": os.path.basename(os.path.realpath(espeak_dir)),
        "espeak_data_sha256": espeak_sha,
    }
    ident["model_identity_sha256"] = e01.sha256_json(ident)
    return ident


def compute_fragment_key(model_identity: dict, lang: str, text: str) -> str:
    return e01.sha256_json({
        "cache_schema": CACHE_SCHEMA_VERSION,
        "model_identity_sha256": model_identity["model_identity_sha256"],
        "lang": lang,
        "text": text,
    })


class FragmentCache:
    """Durable, model-identity-validated on-disk fragment WAV cache."""

    def __init__(self, cache_dir: str | Path):
        self.cache_dir = e01.reject_symlink_path(e01.guard_out_dir(cache_dir))

    def _entry_paths(self, key: str) -> tuple[Path, Path]:
        wav_p = e01.reject_symlink_path(e01.safe_child_path(self.cache_dir, f"{key}.wav"), base_dir=self.cache_dir)
        meta_p = e01.reject_symlink_path(e01.safe_child_path(self.cache_dir, f"{key}.meta.json"), base_dir=self.cache_dir)
        return wav_p, meta_p

    def make_temp_wav_path(self, key: str) -> Path:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        name = f".{key}.{os.getpid()}.{threading.get_ident()}.{_next_seq()}.tmp.wav"
        return e01.reject_symlink_path(e01.safe_child_path(self.cache_dir, name), base_dir=self.cache_dir)

    def _remove_regular(self, path: Path) -> None:
        if path.is_file() and not path.is_symlink():
            try:
                path.unlink()
            except OSError:
                pass

    def get_validated(
        self,
        key: str,
        model_identity: dict,
        lang: str,
        text: str,
        *,
        cleanup_invalid: bool = True,
        cancel_event: threading.Event | None = None,
    ) -> tuple[dict | None, str | None]:
        """Return (validated_entry, None) on hit, or (None, invalidation_reason) on miss."""
        if cancel_event is not None and cancel_event.is_set():
            raise e01.RequestCancelledError("Cancelled before cache validation")
        wav_path, meta_path = self._entry_paths(key)
        wav_exists, meta_exists = wav_path.exists(), meta_path.exists()
        if not wav_exists and not meta_exists:
            return None, None

        def _invalidate(reason: str) -> tuple[None, str]:
            if cleanup_invalid:
                self._remove_regular(wav_path)
                self._remove_regular(meta_path)
            return None, reason

        if not (wav_path.is_file() and meta_path.is_file()):
            return _invalidate("incomplete_entry")
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return _invalidate("corrupt_meta")
        if not isinstance(meta, dict):
            return _invalidate("corrupt_meta")
        raw_mid = meta.get("model_identity")
        if not isinstance(raw_mid, dict):
            return _invalidate("corrupt_meta")
        if (
            meta.get("cache_schema") != CACHE_SCHEMA_VERSION
            or meta.get("key") != key
            or meta.get("lang") != lang
            or meta.get("text") != text
            or raw_mid.get("model_identity_sha256") != model_identity["model_identity_sha256"]
        ):
            return _invalidate("metadata_mismatch")
        if cancel_event is not None and cancel_event.is_set():
            raise e01.RequestCancelledError("Cancelled before cached WAV inspection")
        try:
            wav_info = e01.inspect_wav(wav_path)
        except (e01.CliContractError, OSError, EOFError, ValueError, wave.Error):
            return _invalidate("corrupt_wav")
        if cancel_event is not None and cancel_event.is_set():
            raise e01.RequestCancelledError("Cancelled during cached WAV inspection")
        if not wav_info.get("non_silent"):
            return _invalidate("silent_wav")
        for field, mfield in (
            ("sha256", "wav_sha256"), ("size_bytes", "size_bytes"), ("channels", "channels"),
            ("sampwidth", "sampwidth"), ("framerate", "framerate"), ("nframes", "nframes"),
        ):
            if wav_info.get(field) != meta.get(mfield):
                return _invalidate("hash_or_format_mismatch")
        return {"wav_path": wav_path, "wav": wav_info, "meta": meta}, None

    def publish_atomic(
        self,
        key: str,
        tmp_wav: Path,
        model_identity: dict,
        lang: str,
        text: str,
        *,
        cancel_event: threading.Event | None = None,
    ) -> dict:
        """Validate temp WAV offline, then atomically publish <key>.wav and <key>.meta.json."""
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        wav_path, meta_path = self._entry_paths(key)
        tmp_wav = e01.reject_symlink_path(tmp_wav, base_dir=self.cache_dir)
        wav_info = e01.inspect_wav(tmp_wav)
        if not wav_info.get("non_silent"):
            self._remove_regular(tmp_wav)
            raise e01.TrialValidationError(f"Refusing to cache silent WAV for phrase {text!r}")
        if cancel_event is not None and cancel_event.is_set():
            self._remove_regular(tmp_wav)
            raise e01.RequestCancelledError("Cancelled before publishing fragment to cache")
        meta = {
            "cache_schema": CACHE_SCHEMA_VERSION, "key": key, "lang": lang, "text": text,
            "model_identity": model_identity, "wav_sha256": wav_info["sha256"],
            "size_bytes": wav_info["size_bytes"], "channels": wav_info["channels"],
            "sampwidth": wav_info["sampwidth"], "framerate": wav_info["framerate"],
            "nframes": wav_info["nframes"], "duration_s": wav_info["duration_s"],
            "non_silent": True, "created_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        }
        os.replace(tmp_wav, wav_path)
        e01.atomic_write_json(meta_path, meta)
        wav_info["path"] = str(wav_path)
        meta_bytes = meta_path.stat().st_size
        return {
            "wav_path": wav_path, "wav": wav_info, "meta": meta,
            "bytes_written": int(wav_info["size_bytes"] + meta_bytes),
            "wav_bytes_written": int(wav_info["size_bytes"]),
            "meta_bytes_written": int(meta_bytes),
        }

    def storage_footprint(self) -> dict:
        wav_files = meta_files = wav_bytes = meta_bytes = 0
        if self.cache_dir.is_dir():
            for p in self.cache_dir.iterdir():
                if p.is_symlink() or not p.is_file() or p.name.startswith("."):
                    continue
                sz = p.stat().st_size
                if p.name.endswith(".wav"):
                    wav_files += 1
                    wav_bytes += sz
                elif p.name.endswith(".meta.json"):
                    meta_files += 1
                    meta_bytes += sz
        return {
            "cache_dir": str(self.cache_dir), "wav_files": wav_files, "meta_files": meta_files,
            "wav_bytes": wav_bytes, "meta_bytes": meta_bytes, "total_bytes": wav_bytes + meta_bytes,
        }


# ---------------------------------------------------------------------------
# Cancellable short-lived Piper runner (guard waits excluded & recorded)
# ---------------------------------------------------------------------------

def synthesize_short_lived_cancellable(
    piper_bin: str,
    espeak_dir: str,
    voice_path: str,
    text: str,
    out_wav: Path,
    *,
    timeout_s: float = 120.0,
    guard: e01.CoexistenceGuard | None = None,
    base_dir: Path | None = None,
    cancel_event: threading.Event | None = None,
    started_event: threading.Event | None = None,
    inspect_now: bool = True,
) -> dict:
    """Run short-lived Piper with E01 guard, clean cancellation, and guard-free timing."""
    out_wav = e01.reject_symlink_path(out_wav, base_dir=base_dir)
    if cancel_event is not None and cancel_event.is_set():
        raise e01.RequestCancelledError("Cancelled before starting short-lived Piper")
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    if out_wav.exists():
        out_wav.unlink()

    guard_wait_s = 0.0
    if guard is not None:
        g_t0 = time.monotonic()
        guard.check_before_load()
        guard_wait_s = max(0.0, time.monotonic() - g_t0)
    if cancel_event is not None and cancel_event.is_set():
        raise e01.RequestCancelledError("Cancelled before spawning short-lived Piper")

    cmd = [piper_bin, "--espeak_data", espeak_dir, "-m", voice_path, "-f", str(out_wav)]
    t0 = time.monotonic()
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    sampler = e01._ProcSampler(proc.pid)
    sampler.start()
    stderr_lines: list[str] = []
    stdout_lines: list[str] = []

    def _drain(stream, bucket):
        try:
            for raw in iter(stream.readline, b""):
                bucket.append(raw.decode("utf-8", errors="replace").rstrip("\r\n"))
        finally:
            try:
                stream.close()
            except OSError:
                pass

    t_out = threading.Thread(target=_drain, args=(proc.stdout, stdout_lines), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, stderr_lines), daemon=True)
    t_out.start()
    t_err.start()

    def _abort_owned():
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass

    def _cleanup_out():
        if out_wav.exists() and not out_wav.is_symlink():
            try:
                out_wav.unlink()
            except OSError:
                pass

    monitor = guard.start_monitor(lambda: {proc.pid}, _abort_owned) if guard is not None else None
    cancelled = timed_out = False
    rc = -1
    rusage: dict = {}
    try:
        assert proc.stdin is not None
        try:
            proc.stdin.write(text.encode("utf-8"))
            proc.stdin.close()
        except (BrokenPipeError, OSError):
            pass
        if started_event is not None:
            started_event.set()
        deadline = t0 + timeout_s
        while True:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                _abort_owned()
                rc, rusage = e01.wait_with_rusage(proc, timeout=5.0)
                break
            try:
                wpid, status, ru = os.wait4(proc.pid, os.WNOHANG)
            except ChildProcessError:
                rc = proc.poll() if proc.poll() is not None else -1
                break
            if wpid == proc.pid:
                rc = os.waitstatus_to_exitcode(status)
                proc.returncode = rc
                rusage = {
                    "ru_utime_s": round(ru.ru_utime, 6), "ru_stime_s": round(ru.ru_stime, 6),
                    "ru_cpu_s": round(ru.ru_utime + ru.ru_stime, 6), "ru_maxrss_kib": int(ru.ru_maxrss),
                }
                break
            if time.monotonic() >= deadline:
                timed_out = True
                _abort_owned()
                rc, rusage = e01.wait_with_rusage(proc, timeout=5.0)
                break
            time.sleep(0.005)
    finally:
        if proc.poll() is None:
            _abort_owned()
            try:
                e01.wait_with_rusage(proc, timeout=5.0)
            except Exception:
                pass
        t_ready = time.monotonic()
        tripped = monitor.stop() if monitor is not None else None
        sample = sampler.stop()
        t_out.join(timeout=1.0)
        t_err.join(timeout=1.0)

    if tripped is not None:
        _cleanup_out()
        raise tripped
    if cancelled:
        _cleanup_out()
        raise e01.RequestCancelledError("Short-lived Piper synthesis cancelled during execution")
    if timed_out:
        _cleanup_out()
        raise TimeoutError(f"Short-lived Piper timed out after {timeout_s}s (rc={rc})")
    if rc != 0:
        _cleanup_out()
        raise e01.WorkerCrashedError(f"Short-lived Piper exited with rc={rc}", returncode=rc, stderr_tail=stderr_lines[-10:])

    wall_s = max(0.0, t_ready - t0)
    wav_info = None
    if inspect_now:
        wav_info = e01.inspect_wav(out_wav)
        if cancel_event is not None and cancel_event.is_set():
            _cleanup_out()
            raise e01.RequestCancelledError("Short-lived Piper cancelled during WAV inspection")

    return {
        "pid": proc.pid, "returncode": rc, "wall_s": round(wall_s, 6), "ready_t": t_ready,
        "guard_wait_s": round(guard_wait_s, 6), "child_rusage": rusage,
        "child_cpu_s": rusage.get("ru_cpu_s", 0.0),
        "peak_rss_kib": max(sample["peak_rss_kib"], rusage.get("ru_maxrss_kib", 0)),
        "sampler": sample, "wav": wav_info, "stderr_tail": stderr_lines[-5:],
    }


# ---------------------------------------------------------------------------
# Deterministic WAV concatenation with format & boundary verification
# ---------------------------------------------------------------------------

def concat_wavs(items: list[dict], out_wav: Path, *, base_dir: Path | None = None) -> dict:
    """Concatenate ordered fragment WAVs with explicit silence pauses and format guard."""
    if not items:
        raise e01.TrialValidationError("Cannot concatenate empty fragment list")
    out_wav = e01.reject_symlink_path(out_wav, base_dir=base_dir)
    out_wav.parent.mkdir(parents=True, exist_ok=True)

    fmt: tuple[int, int, int] | None = None
    chunks: list[bytes] = []
    boundaries: list[dict] = []
    cursor_frames = total_pause_frames = 0

    for idx, item in enumerate(items):
        src = e01.reject_symlink_path(item["wav_path"])
        if not src.is_file():
            raise e01.TrialValidationError(f"Fragment {idx} WAV missing: {src}")
        try:
            with wave.open(str(src), "rb") as wf:
                channels, sampwidth, framerate, nframes = wf.getnchannels(), wf.getsampwidth(), wf.getframerate(), wf.getnframes()
                raw = wf.readframes(nframes)
        except (wave.Error, OSError, EOFError) as exc:
            raise e01.TrialValidationError(f"Fragment {idx} invalid WAV {src}: {exc}") from exc

        if channels <= 0 or sampwidth not in (1, 2) or framerate <= 0 or nframes <= 0:
            raise e01.TrialValidationError(f"Fragment {idx} invalid PCM parameters")
        expected_bytes = nframes * channels * sampwidth
        if len(raw) != expected_bytes:
            raise e01.TrialValidationError(f"Fragment {idx} truncated PCM: expected {expected_bytes}, got {len(raw)}")
        cur_fmt = (channels, sampwidth, framerate)
        if fmt is None:
            fmt = cur_fmt
        elif cur_fmt != fmt:
            raise e01.TrialValidationError(f"Sample format mismatch at fragment {idx}: got {cur_fmt}, expected {fmt}")

        pause_ms = 0 if idx == len(items) - 1 else int(item.get("pause_after_ms") or 0)
        pause_frames = int(round(framerate * pause_ms / 1000.0)) if pause_ms > 0 else 0
        start_frame, end_frame = cursor_frames, cursor_frames + nframes
        chunks.append(raw)
        if pause_frames > 0:
            chunks.append((b"\x80" if sampwidth == 1 else b"\x00") * (pause_frames * channels * sampwidth))
        cursor_frames = end_frame + pause_frames
        total_pause_frames += pause_frames
        boundaries.append({
            "index": idx, "role": item.get("role"), "text": item.get("text"),
            "cache_key": item.get("cache_key"), "cache_hit": item.get("cache_hit"),
            "start_frame": start_frame, "end_frame": end_frame, "nframes": nframes,
            "start_s": round(start_frame / float(framerate), 6),
            "end_s": round(end_frame / float(framerate), 6),
            "duration_s": round(nframes / float(framerate), 6),
            "pause_after_ms": pause_ms, "pause_after_frames": pause_frames,
        })

    assert fmt is not None
    channels, sampwidth, framerate = fmt
    tmp_out = e01.reject_symlink_path(
        out_wav.with_name(f".{out_wav.name}.{os.getpid()}.{threading.get_ident()}.{_next_seq()}.tmp.wav"),
        base_dir=base_dir,
    )
    try:
        with wave.open(str(tmp_out), "wb") as wf:
            wf.setnchannels(channels)
            wf.setsampwidth(sampwidth)
            wf.setframerate(framerate)
            for chunk in chunks:
                wf.writeframesraw(chunk)
        with tmp_out.open("rb") as fh:
            os.fsync(fh.fileno())
        os.replace(tmp_out, out_wav)
    except Exception:
        if tmp_out.exists() and not tmp_out.is_symlink():
            try:
                tmp_out.unlink()
            except OSError:
                pass
        raise

    return {
        "out_wav": str(out_wav),
        "format": {"channels": channels, "sampwidth": sampwidth, "framerate": framerate},
        "total_frames": cursor_frames, "total_duration_s": round(cursor_frames / float(framerate), 4),
        "pause_total_frames": total_pause_frames, "pause_total_s": round(total_pause_frames / float(framerate), 4),
        "join_boundaries": boundaries,
    }


# ---------------------------------------------------------------------------
# Individual phrase step & case execution (durable cache across invocations)
# ---------------------------------------------------------------------------

def run_phrase_step(
    *,
    lang: str,
    text: str,
    piper_bin: str,
    espeak_dir: str,
    voices: dict[str, str],
    cache_dir: Path,
    out_dir: Path | None = None,
    step_id: str | None = None,
    cache_policy: str = "reuse",
    timeout_s: float = 120.0,
    guard: e01.CoexistenceGuard | None = None,
    cancel_event: threading.Event | None = None,
    started_event: threading.Event | None = None,
    provenance: dict | None = None,
) -> dict:
    """Synthesize or validate one phrase into durable cache (guard waits excluded from readiness)."""
    if cache_policy not in CACHE_POLICIES:
        raise ValueError(f"Unknown cache_policy {cache_policy!r}")
    if lang not in voices:
        raise ValueError(f"Unsupported lang {lang!r}")
    if not text or not text.strip():
        raise ValueError("Phrase text must be non-empty")

    prov = provenance if provenance is not None else collect_e02_provenance(piper_bin, espeak_dir, voices)
    model_id = build_model_identity(piper_bin, espeak_dir, lang, voices[lang], provenance=prov)
    key = compute_fragment_key(model_id, lang, text)
    telem_before = e01.read_system_telemetry()

    out_root = e01.guard_out_dir(out_dir) if out_dir is not None else None
    sid = e01.validate_trial_id(step_id or f"step_{lang}_{key[:12]}")
    step_path = None
    if out_root is not None:
        out_root.mkdir(parents=True, exist_ok=True)
        step_path = e01.safe_child_path(out_root, "steps", f"{sid}.json")

    cache = FragmentCache(cache_dir)
    t_lookup0 = time.monotonic()
    try:
        if cancel_event is not None and cancel_event.is_set():
            raise e01.RequestCancelledError("Cancelled before cache lookup")

        cached = invalidation_reason = None
        if cache_policy != "fresh":
            cached, invalidation_reason = cache.get_validated(
                key, model_id, lang, text,
                cleanup_invalid=(cache_policy == "reuse"),
                cancel_event=cancel_event,
            )
        lookup_s = max(0.0, time.monotonic() - t_lookup0)
        if cancel_event is not None and cancel_event.is_set():
            raise e01.RequestCancelledError("Cancelled after cache lookup")

        if cached is not None:
            ready_s = round(lookup_s, 6)
            record = {
                "step_id": sid, "kind": "phrase_step", "status": "ok", "contaminated": False,
                "lang": lang, "text": text, "cache_key": key, "cache_policy": cache_policy,
                "cache_hit": True, "invalidation_reason": None, "generation_count": 0,
                "bytes_written": 0, "child_cpu_s": 0.0, "peak_rss_kib": 0, "guard_wait_s": 0.0,
                "boundaries": {
                    "measurement_mode": "silent_wav_readiness",
                    "first_usable_s": ready_s, "completion_s": ready_s, "guard_wait_s": 0.0,
                    "player_start_s": None, "audible_onset_s": None,
                    "playback_captured_silently": True, "unavailable_timestamps": ["player_start_s", "audible_onset_s"],
                },
                "wav": cached["wav"], "model_identity": model_id,
                "storage_footprint": cache.storage_footprint(), "provenance": prov,
                "thermal_before": telem_before, "thermal_after": e01.read_system_telemetry(),
            }
        else:
            if cache_policy == "readonly":
                raise e01.TrialValidationError(f"Cache miss under readonly policy for lang={lang} text={text!r}")
            tmp_wav = cache.make_temp_wav_path(key)
            try:
                synth = synthesize_short_lived_cancellable(
                    piper_bin, espeak_dir, voices[lang], text, tmp_wav,
                    timeout_s=timeout_s, guard=guard, base_dir=cache.cache_dir,
                    cancel_event=cancel_event, started_event=started_event, inspect_now=False,
                )
                ready_s = round(lookup_s + synth["wall_s"], 6)
                pub = cache.publish_atomic(key, tmp_wav, model_id, lang, text, cancel_event=cancel_event)
            finally:
                if tmp_wav.exists() and not tmp_wav.is_symlink():
                    try:
                        tmp_wav.unlink()
                    except OSError:
                        pass
            rtf = round(ready_s / pub["wav"]["duration_s"], 4) if pub["wav"]["duration_s"] > 0 else None
            record = {
                "step_id": sid, "kind": "phrase_step", "status": "ok", "contaminated": False,
                "lang": lang, "text": text, "cache_key": key, "cache_policy": cache_policy,
                "cache_hit": False, "invalidation_reason": invalidation_reason, "generation_count": 1,
                "bytes_written": pub["bytes_written"], "wav_bytes_written": pub["wav_bytes_written"],
                "meta_bytes_written": pub["meta_bytes_written"], "child_cpu_s": synth["child_cpu_s"],
                "peak_rss_kib": synth["peak_rss_kib"], "guard_wait_s": synth["guard_wait_s"], "rtf": rtf,
                "boundaries": {
                    "measurement_mode": "silent_wav_readiness",
                    "first_usable_s": ready_s, "completion_s": ready_s, "guard_wait_s": synth["guard_wait_s"],
                    "player_start_s": None, "audible_onset_s": None,
                    "playback_captured_silently": True, "unavailable_timestamps": ["player_start_s", "audible_onset_s"],
                },
                "wav": pub["wav"], "model_identity": model_id,
                "storage_footprint": cache.storage_footprint(), "provenance": prov,
                "thermal_before": telem_before, "thermal_after": e01.read_system_telemetry(),
            }
    except e01.GuardError as exc:
        contaminated = {
            "step_id": sid, "kind": "phrase_step", "status": "contaminated", "contaminated": True,
            "contamination": {"kind": exc.kind, "message": str(exc), "details": exc.details},
            "lang": lang, "text": text, "cache_key": key, "provenance": prov,
            "thermal_before": telem_before, "thermal_after": e01.read_system_telemetry(),
        }
        if step_path is not None:
            e01.atomic_write_json(step_path, contaminated)
        raise

    if cancel_event is not None and cancel_event.is_set():
        raise e01.RequestCancelledError("Cancelled before committing step record")
    errs = validate_step_record(record, check_disk=True)
    if errs:
        record.update(status="failed", validation_errors=errs)
    if step_path is not None:
        e01.atomic_write_json(step_path, record)
    return record


def _run_whole_arm(
    *, case: dict, piper_bin: str, espeak_dir: str, voice_path: str, model_id: dict,
    samples_dir: Path, timeout_s: float, guard: e01.CoexistenceGuard | None,
    cancel_event: threading.Event | None = None,
) -> dict:
    out_wav = samples_dir / f"whole_{case['lang']}_{case['case_id']}.wav"
    synth = synthesize_short_lived_cancellable(
        piper_bin, espeak_dir, voice_path, case["whole_text"], out_wav,
        timeout_s=timeout_s, guard=guard, base_dir=samples_dir,
        cancel_event=cancel_event, inspect_now=True,
    )
    wav_info = synth["wav"]
    ready_s = synth["wall_s"]
    gwait_s = synth["guard_wait_s"]
    rtf = round(ready_s / wav_info["duration_s"], 4) if wav_info["duration_s"] > 0 else None
    return {
        "mode": "whole_short_lived", "model_identity": model_id, "returncode": synth["returncode"],
        "text": case["whole_text"], "generation_count": 1, "cache_hits": 0,
        "bytes_written": wav_info["size_bytes"], "cache_bytes_written": 0,
        "output_wav_bytes": wav_info["size_bytes"], "child_cpu_s": synth["child_cpu_s"],
        "peak_rss_kib": synth["peak_rss_kib"], "guard_wait_s": gwait_s,
        "audio_duration_s": wav_info["duration_s"], "rtf": rtf,
        "boundaries": {
            "measurement_mode": "silent_wav_readiness",
            "first_usable_s": ready_s, "first_phrase_ready_s": ready_s,
            "all_phrases_ready_s": ready_s, "assembled_ready_s": ready_s,
            "completion_s": ready_s, "concat_s": 0.0, "guard_wait_s": gwait_s,
            "player_start_s": None, "audible_onset_s": None,
            "playback_captured_silently": True, "unavailable_timestamps": ["player_start_s", "audible_onset_s"],
        },
        "wav": wav_info,
    }


def _run_fragments_arm(
    *, case: dict, piper_bin: str, espeak_dir: str, voice_path: str, model_id: dict,
    cache: FragmentCache, cache_policy: str, samples_dir: Path, timeout_s: float,
    guard: e01.CoexistenceGuard | None, cancel_event: threading.Event | None = None,
) -> dict:
    lang = case["lang"]
    out_wav = samples_dir / f"fragments_{lang}_{case['case_id']}.wav"
    phrase_events: list[dict] = []
    concat_items: list[dict] = []
    pending_publish: dict[str, dict] = {}
    in_run_tmp: dict[str, Path] = {}
    active_elapsed_s = 0.0
    total_guard_wait_s = 0.0
    first_phrase_ready_s: float | None = None

    try:
        for p in case["phrases"]:
            if cancel_event is not None and cancel_event.is_set():
                raise e01.RequestCancelledError(f"Cancelled before phrase {p['index']}")
            text = p["text"]
            key = compute_fragment_key(model_id, lang, text)
            p_t0 = time.monotonic()

            if key in in_run_tmp:
                dt_s = max(0.0, time.monotonic() - p_t0)
                active_elapsed_s += dt_s
                elapsed_s = round(active_elapsed_s, 6)
                if first_phrase_ready_s is None:
                    first_phrase_ready_s = elapsed_s
                phrase_events.append({
                    "phrase_index": p["index"], "trip_index": p["trip_index"], "role": p["role"],
                    "text": text, "cache_key": key, "cache_hit": True, "in_run_reuse": True,
                    "invalidation_reason": None, "pause_after_ms": p["pause_after_ms"],
                    "phrase_ready_s": round(dt_s, 6), "elapsed_s": elapsed_s, "guard_wait_s": 0.0,
                    "child_cpu_s": 0.0, "peak_rss_kib": 0, "wav": None,
                })
                concat_items.append({
                    "wav_path": in_run_tmp[key], "role": p["role"], "text": text,
                    "cache_key": key, "cache_hit": True, "pause_after_ms": p["pause_after_ms"],
                })
                continue

            cached = invalidation_reason = None
            if cache_policy != "fresh":
                cached, invalidation_reason = cache.get_validated(
                    key, model_id, lang, text,
                    cleanup_invalid=(cache_policy == "reuse"),
                    cancel_event=cancel_event,
                )
            lookup_s = max(0.0, time.monotonic() - p_t0)
            if cancel_event is not None and cancel_event.is_set():
                raise e01.RequestCancelledError(f"Cancelled after phrase {p['index']} cache lookup")

            if cached is not None:
                active_elapsed_s += lookup_s
                elapsed_s = round(active_elapsed_s, 6)
                if first_phrase_ready_s is None:
                    first_phrase_ready_s = elapsed_s
                phrase_events.append({
                    "phrase_index": p["index"], "trip_index": p["trip_index"], "role": p["role"],
                    "text": text, "cache_key": key, "cache_hit": True, "in_run_reuse": False,
                    "invalidation_reason": None, "pause_after_ms": p["pause_after_ms"],
                    "phrase_ready_s": round(lookup_s, 6), "elapsed_s": elapsed_s, "guard_wait_s": 0.0,
                    "child_cpu_s": 0.0, "peak_rss_kib": 0, "wav": cached["wav"],
                })
                concat_items.append({
                    "wav_path": cached["wav_path"], "role": p["role"], "text": text,
                    "cache_key": key, "cache_hit": True, "pause_after_ms": p["pause_after_ms"],
                })
                continue

            if cache_policy == "readonly":
                raise e01.TrialValidationError(f"Cache miss under readonly policy at phrase {p['index']} ({text!r})")

            tmp_wav = cache.make_temp_wav_path(key)
            synth = synthesize_short_lived_cancellable(
                piper_bin, espeak_dir, voice_path, text, tmp_wav,
                timeout_s=timeout_s, guard=guard, base_dir=cache.cache_dir,
                cancel_event=cancel_event, inspect_now=False,
            )
            dt_s = lookup_s + synth["wall_s"]
            active_elapsed_s += dt_s
            total_guard_wait_s += synth["guard_wait_s"]
            elapsed_s = round(active_elapsed_s, 6)
            if first_phrase_ready_s is None:
                first_phrase_ready_s = elapsed_s
            in_run_tmp[key] = tmp_wav
            pending_publish[key] = {"tmp_wav": tmp_wav, "text": text}
            phrase_events.append({
                "phrase_index": p["index"], "trip_index": p["trip_index"], "role": p["role"],
                "text": text, "cache_key": key, "cache_hit": False, "in_run_reuse": False,
                "invalidation_reason": invalidation_reason, "pause_after_ms": p["pause_after_ms"],
                "phrase_ready_s": round(dt_s, 6), "elapsed_s": elapsed_s,
                "guard_wait_s": synth["guard_wait_s"], "child_cpu_s": synth["child_cpu_s"],
                "peak_rss_kib": synth["peak_rss_kib"], "wav": None,
            })
            concat_items.append({
                "wav_path": tmp_wav, "role": p["role"], "text": text,
                "cache_key": key, "cache_hit": False, "pause_after_ms": p["pause_after_ms"],
            })

        all_phrases_ready_s = round(active_elapsed_s, 6)
        if first_phrase_ready_s is None:
            first_phrase_ready_s = all_phrases_ready_s

        t_concat0 = time.monotonic()
        join_info = concat_wavs(concat_items, out_wav, base_dir=samples_dir)
        concat_s = max(0.0, time.monotonic() - t_concat0)
        assembled_ready_s = round(active_elapsed_s + concat_s, 6)
        concat_s = round(concat_s, 6)
        if cancel_event is not None and cancel_event.is_set():
            raise e01.RequestCancelledError("Cancelled after WAV concatenation")

        # Offline WAV inspection and atomic cache publication run strictly AFTER timing!
        published_by_key: dict[str, dict] = {}
        cache_bytes_written = 0
        for key, pend in pending_publish.items():
            pub = cache.publish_atomic(key, pend["tmp_wav"], model_id, lang, pend["text"], cancel_event=cancel_event)
            published_by_key[key] = pub
            cache_bytes_written += pub["bytes_written"]

        for ev in phrase_events:
            if ev["wav"] is None:
                ev["wav"] = published_by_key[ev["cache_key"]]["wav"]

        assembled_wav_info = e01.inspect_wav(out_wav)
        if not assembled_wav_info.get("non_silent"):
            raise e01.TrialValidationError("Assembled fragment WAV is silent")
        if cancel_event is not None and cancel_event.is_set():
            raise e01.RequestCancelledError("Cancelled during offline assembled WAV verification")
    except Exception:
        for tmp_p in in_run_tmp.values():
            if tmp_p.exists() and not tmp_p.is_symlink():
                try:
                    tmp_p.unlink()
                except OSError:
                    pass
        if out_wav.exists() and not out_wav.is_symlink():
            try:
                out_wav.unlink()
            except OSError:
                pass
        raise

    gen_count = sum(1 for ev in phrase_events if not ev["cache_hit"])
    hit_count = sum(1 for ev in phrase_events if ev["cache_hit"])
    total_cpu_s = round(sum(ev["child_cpu_s"] for ev in phrase_events), 6)
    peak_rss_kib = max((ev["peak_rss_kib"] for ev in phrase_events), default=0)
    gwait_s = round(total_guard_wait_s, 6)
    audio_dur = assembled_wav_info["duration_s"]
    rtf = round(assembled_ready_s / audio_dur, 4) if audio_dur > 0 else None

    return {
        "mode": "fragments_short_lived", "cache_policy": cache_policy, "strategy": case["strategy"],
        "model_identity": model_id, "phrase_count": len(phrase_events),
        "generation_count": gen_count, "cache_hits": hit_count,
        "bytes_written": int(cache_bytes_written + assembled_wav_info["size_bytes"]),
        "cache_bytes_written": int(cache_bytes_written),
        "output_wav_bytes": int(assembled_wav_info["size_bytes"]),
        "storage_footprint": cache.storage_footprint(), "child_cpu_s": total_cpu_s,
        "peak_rss_kib": peak_rss_kib, "guard_wait_s": gwait_s, "audio_duration_s": audio_dur, "rtf": rtf,
        "boundaries": {
            "measurement_mode": "silent_wav_readiness",
            "first_usable_s": first_phrase_ready_s, "first_phrase_ready_s": first_phrase_ready_s,
            "all_phrases_ready_s": all_phrases_ready_s, "assembled_ready_s": assembled_ready_s,
            "completion_s": assembled_ready_s, "concat_s": concat_s, "guard_wait_s": gwait_s,
            "player_start_s": None, "audible_onset_s": None,
            "playback_captured_silently": True, "unavailable_timestamps": ["player_start_s", "audible_onset_s"],
        },
        "phrases": phrase_events, "join": join_info, "wav": assembled_wav_info,
    }


def compute_e02_fingerprint(
    *, kind: str, provenance_sha256: str, mode: str | None = None, order: str | None = None,
    cache_policy: str | None = None, case: dict | None = None, check_name: str | None = None,
) -> str:
    return e01.sha256_json({
        "kind": kind, "provenance_sha256": provenance_sha256, "mode": mode, "order": order,
        "cache_policy": cache_policy, "case": case, "check_name": check_name,
    })


def run_case_trial(
    *, trial_id: str, mode: str, case: dict, piper_bin: str, espeak_dir: str,
    voices: dict[str, str], out_dir: Path, cache_dir: Path | None = None,
    cache_policy: str = "reuse", order: str = "AB", resume: bool = False,
    timeout_s: float = 120.0, guard: e01.CoexistenceGuard | None = None,
    cancel_event: threading.Event | None = None, provenance: dict | None = None,
) -> dict:
    """Run one safe, resumable, fingerprint-bound E02 benchmark trial."""
    trial_id = e01.validate_trial_id(trial_id)
    if mode not in MODES:
        raise ValueError(f"Unknown mode {mode!r}; expected one of {MODES}")
    if cache_policy not in CACHE_POLICIES:
        raise ValueError(f"Unknown cache_policy {cache_policy!r}; expected one of {CACHE_POLICIES}")
    order = order.upper()
    if order not in ("AB", "BA"):
        raise ValueError(f"Unknown order {order!r}")

    out_root = e01.guard_out_dir(out_dir)
    out_root.mkdir(parents=True, exist_ok=True)
    trial_path = e01.safe_child_path(out_root, "trials", f"{trial_id}.json")
    prov = provenance if provenance is not None else collect_e02_provenance(piper_bin, espeak_dir, voices)
    fp = compute_e02_fingerprint(
        kind="e02_benchmark", provenance_sha256=prov["provenance_sha256"],
        mode=mode, order=order, cache_policy=cache_policy, case=case,
    )

    if resume and trial_path.is_file():
        try:
            existing = json.loads(trial_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing = None
        if isinstance(existing, dict) and existing.get("status") == "ok" and not existing.get("contaminated"):
            if existing.get("request_fingerprint") != fp:
                raise ValueError(f"Incompatible cached E02 trial {trial_id}: fingerprint mismatch")
            if not validate_trial_record(existing, check_disk=True):
                return existing

    telem_before = e01.read_system_telemetry()
    samples_dir = e01.make_attempt_samples_dir(out_root, trial_id)
    work_parent = e01.safe_child_path(out_root, "work")
    work_parent.mkdir(parents=True, exist_ok=True)
    lang = case["lang"]
    voice_path = voices[lang]
    durable_cache_dir = cache_dir if cache_dir is not None else e01.safe_child_path(out_root, "fragment_cache")
    if cache_policy != "fresh":
        durable_cache_dir = e01.guard_out_dir(durable_cache_dir)

    t0 = time.monotonic()
    measurements: dict = {}
    try:
        model_id = build_model_identity(piper_bin, espeak_dir, lang, voice_path, provenance=prov)
        with tempfile.TemporaryDirectory(prefix=f"e02_{trial_id}_", dir=str(work_parent)) as fresh_work:
            active_cache_dir = Path(fresh_work) / "fresh_cache" if cache_policy == "fresh" else durable_cache_dir
            frag_cache = FragmentCache(active_cache_dir)
            seq = (
                (("fragments_short_lived", "whole_short_lived") if order == "BA" else ("whole_short_lived", "fragments_short_lived"))
                if mode == "pair" else (mode,)
            )
            for arm in seq:
                if arm == "whole_short_lived":
                    measurements[arm] = _run_whole_arm(
                        case=case, piper_bin=piper_bin, espeak_dir=espeak_dir, voice_path=voice_path,
                        model_id=model_id, samples_dir=samples_dir, timeout_s=timeout_s,
                        guard=guard, cancel_event=cancel_event,
                    )
                else:
                    measurements[arm] = _run_fragments_arm(
                        case=case, piper_bin=piper_bin, espeak_dir=espeak_dir, voice_path=voice_path,
                        model_id=model_id, cache=frag_cache, cache_policy=cache_policy,
                        samples_dir=samples_dir, timeout_s=timeout_s, guard=guard, cancel_event=cancel_event,
                    )
    except e01.GuardError as exc:
        contaminated = {
            "trial_id": trial_id, "kind": "e02_benchmark", "mode": mode, "order": order,
            "cache_policy": cache_policy, "status": "contaminated", "contaminated": True,
            "contamination": {"kind": exc.kind, "message": str(exc), "details": exc.details},
            "case": case, "provenance": prov, "request_fingerprint": fp,
            "thermal_before": telem_before, "thermal_after": e01.read_system_telemetry(),
            "wall_s": round(time.monotonic() - t0, 6), "measurements": measurements,
        }
        e01.atomic_write_json(trial_path, contaminated)
        raise
    except (e01.TrialValidationError, e01.CliContractError, e01.WorkerCrashedError) as exc:
        failed = {
            "trial_id": trial_id, "kind": "e02_benchmark", "mode": mode, "order": order,
            "cache_policy": cache_policy, "status": "failed", "contaminated": False,
            "validation_errors": [f"{type(exc).__name__}: {exc}"],
            "case": case, "provenance": prov, "request_fingerprint": fp,
            "thermal_before": telem_before, "thermal_after": e01.read_system_telemetry(),
            "wall_s": round(time.monotonic() - t0, 6), "measurements": measurements,
        }
        e01.atomic_write_json(trial_path, failed)
        return failed

    result = {
        "trial_id": trial_id, "kind": "e02_benchmark", "mode": mode, "order": order,
        "cache_policy": cache_policy, "status": "ok", "contaminated": False,
        "validation_errors": [], "case": case, "provenance": prov, "request_fingerprint": fp,
        "thermal_before": telem_before, "thermal_after": e01.read_system_telemetry(),
        "wall_s": round(time.monotonic() - t0, 6), "measurements": measurements,
    }
    errs = validate_trial_record(result, check_disk=True)
    if errs:
        result.update(status="failed", validation_errors=errs)
    e01.atomic_write_json(trial_path, result)
    return result


# ---------------------------------------------------------------------------
# Strict integrity validation for steps, trials, and checks (E02-03)
# ---------------------------------------------------------------------------

def _verify_provenance_dict(prov, errors: list[str], label: str) -> str | None:
    if not isinstance(prov, dict):
        errors.append(f"{label}: missing/invalid provenance")
        return None
    sha = prov.get("provenance_sha256")
    if not isinstance(sha, str) or not sha:
        errors.append(f"{label}: missing provenance_sha256")
        return None
    recomputed = e01.sha256_json({k: v for k, v in prov.items() if k != "provenance_sha256"})
    if recomputed != sha:
        errors.append(f"{label}: provenance_sha256 mismatch")
        return None
    return sha


def _verify_model_identity_dict(mid, expected_lang: str, label: str, errors: list[str]) -> bool:
    if not isinstance(mid, dict):
        errors.append(f"{label}: missing/invalid model_identity")
        return False
    sha = mid.get("model_identity_sha256")
    if (
        mid.get("cache_schema") != CACHE_SCHEMA_VERSION
        or mid.get("lang") != expected_lang
        or not isinstance(sha, str)
        or not mid.get("piper_sha256")
        or not mid.get("voice_sha256")
        or not mid.get("espeak_data_sha256")
    ):
        errors.append(f"{label}: incomplete/mismatched model_identity")
        return False
    if e01.sha256_json({k: v for k, v in mid.items() if k != "model_identity_sha256"}) != sha:
        errors.append(f"{label}: model_identity_sha256 mismatch")
        return False
    return True


def _verify_canonical_case(case, errors: list[str]) -> dict | None:
    if not isinstance(case, dict):
        errors.append("trial: missing/invalid case")
        return None
    cid, lang, strat, pauses = case.get("case_id"), case.get("lang"), case.get("strategy"), case.get("pauses_ms")
    if cid not in DEFAULT_CASES or lang not in ("cs", "en") or strat not in STRATEGIES or not isinstance(pauses, dict):
        errors.append(f"trial: invalid case metadata (id={cid!r}, lang={lang!r}, strategy={strat!r})")
        return None
    try:
        expected = build_e02_cases((cid,), (lang,), strategy=strat, pauses_ms=pauses)[0]
    except (ValueError, TypeError) as exc:
        errors.append(f"trial: invalid case pauses/config: {exc}")
        return None
    if case != expected:
        errors.append("trial: stored case does not match canonical fixture definition")
        return None
    return expected


def _validate_wav_fields(wav, label: str, errors: list[str], check_disk: bool = False) -> tuple[int, int, int] | None:
    """Validate WAV record types/bounds before delegating hash/disk check to E01."""
    if not isinstance(wav, dict):
        errors.append(f"{label}: missing/invalid wav record")
        return None
    bad = False
    if not isinstance(wav.get("path"), str) or not wav["path"]:
        errors.append(f"{label}: invalid wav path")
        bad = True
    if not isinstance(wav.get("sha256"), str) or len(wav["sha256"]) != 64:
        errors.append(f"{label}: invalid wav sha256")
        bad = True
    if wav.get("non_silent") is not True:
        errors.append(f"{label}: silent or non-bool non_silent")
        bad = True
    ch, sw, rate, nf, sz, dur = (
        wav.get("channels"), wav.get("sampwidth"), wav.get("framerate"),
        wav.get("nframes"), wav.get("size_bytes"), wav.get("duration_s"),
    )
    if not (_is_pos_int(ch) and not isinstance(sw, bool) and sw in (1, 2) and _is_pos_int(rate) and _is_pos_int(nf) and _is_pos_int(sz)):
        errors.append(f"{label}: invalid wav format/size/frame fields")
        bad = True
    if not (_is_nonneg_num(dur) and dur > 0):
        errors.append(f"{label}: invalid wav duration_s")
        bad = True
    if bad:
        return None
    if abs(dur - (nf / float(rate))) > 0.002:
        errors.append(f"{label}: wav duration_s={dur} inconsistent with nframes/framerate")
    e01._validate_wav_record(wav, label, errors, check_disk=check_disk)
    return (ch, sw, rate)


def _validate_thermal_field(record: dict, label: str, errors: list[str]) -> None:
    ta = record.get("thermal_after")
    if ta is None:
        return
    if not isinstance(ta, dict):
        errors.append(f"{label}: thermal_after is not a dict")
        return
    tc = ta.get("temp_c")
    if tc is not None and not _is_finite_num(tc):
        errors.append(f"{label}: invalid thermal_after.temp_c={tc!r}")


def validate_step_record(record: dict, check_disk: bool = True) -> list[str]:
    errors: list[str] = []
    if not isinstance(record, dict):
        return ["step: record is not a JSON object"]
    if record.get("status") != "ok" or record.get("contaminated"):
        return [f"step status={record.get('status')} contaminated={record.get('contaminated')}"]
    if not isinstance(record.get("step_id"), str) or not record["step_id"].strip():
        errors.append("step: invalid step_id")
    if record.get("cache_policy") not in CACHE_POLICIES:
        errors.append(f"step: invalid cache_policy {record.get('cache_policy')!r}")
    _verify_provenance_dict(record.get("provenance"), errors, "step")
    _validate_thermal_field(record, "step", errors)
    lang, text = record.get("lang"), record.get("text")
    if lang not in ("cs", "en") or not isinstance(text, str) or not text.strip():
        errors.append("step: invalid lang/text")
    mid = record.get("model_identity")
    if lang in ("cs", "en") and _verify_model_identity_dict(mid, lang, "step", errors):
        if isinstance(text, str) and record.get("cache_key") != compute_fragment_key(mid, lang, text):
            errors.append("step: cache_key mismatch")
    b = record.get("boundaries")
    if (
        not isinstance(b, dict)
        or not _is_nonneg_num(b.get("first_usable_s"))
        or not _is_nonneg_num(b.get("completion_s"))
        or not _is_nonneg_num(b.get("guard_wait_s"))
    ):
        errors.append("step: missing/invalid timing boundaries")
    else:
        if b["first_usable_s"] != b["completion_s"]:
            errors.append("step: first_usable_s != completion_s")
        if b.get("player_start_s") is not None or b.get("audible_onset_s") is not None:
            errors.append("step: silent readiness mode must leave player_start_s/audible_onset_s null")
    cpu, rss, bw, gw = (
        record.get("child_cpu_s"), record.get("peak_rss_kib"),
        record.get("bytes_written"), record.get("guard_wait_s"),
    )
    if not (_is_nonneg_num(cpu) and _is_nonneg_int(rss) and _is_nonneg_int(bw) and _is_nonneg_num(gw)):
        errors.append("step: missing/invalid resource or byte metrics")
    elif isinstance(b, dict) and _is_nonneg_num(b.get("guard_wait_s")) and b["guard_wait_s"] != gw:
        errors.append("step: guard_wait_s mismatch between top-level and boundaries")
    wav_fmt = _validate_wav_fields(record.get("wav"), "step", errors, check_disk=check_disk)
    hit = record.get("cache_hit")
    if not isinstance(hit, bool):
        errors.append("step: cache_hit must be bool")
    elif hit:
        if record.get("generation_count") != 0 or bw != 0 or cpu != 0.0 or rss != 0 or gw != 0.0:
            errors.append("step: cache hit must have generation_count=0, bytes_written=0, cpu=0, rss=0, guard_wait=0")
    else:
        if record.get("generation_count") != 1:
            errors.append("step: cache miss must have generation_count=1")
        wb, mb = record.get("wav_bytes_written"), record.get("meta_bytes_written")
        if not (_is_pos_int(wb) and _is_pos_int(mb)) or (_is_nonneg_int(bw) and bw != wb + mb):
            errors.append("step: cache miss bytes_written does not reconcile with wav+meta bytes")
        elif wav_fmt is not None and wb != record["wav"]["size_bytes"]:
            errors.append("step: wav_bytes_written != wav.size_bytes")
    return errors


def validate_check_record(record: dict) -> list[str]:
    errors: list[str] = []
    if not isinstance(record, dict):
        return ["check: record is not a JSON object"]
    if record.get("status") != "ok" or record.get("passed") is not True or record.get("contaminated"):
        return [f"check failed/contaminated: {record.get('check')}"]
    if not isinstance(record.get("trial_id"), str) or not record["trial_id"].strip():
        errors.append("check: invalid trial_id")
    if not _is_nonneg_num(record.get("wall_s")):
        errors.append("check: invalid wall_s")
    _validate_thermal_field(record, "check", errors)
    chk = record.get("check")
    if chk not in CHECKS or not isinstance(record.get("details"), dict):
        errors.append(f"check: unknown check or missing details ({chk!r})")
    prov_sha = _verify_provenance_dict(record.get("provenance"), errors, "check")
    if prov_sha is not None and chk in CHECKS:
        exp_fp = compute_e02_fingerprint(kind="e02_check", provenance_sha256=prov_sha, check_name=chk)
        if record.get("request_fingerprint") != exp_fp:
            errors.append("check: request_fingerprint mismatch")
    return errors


def validate_trial_record(record: dict, check_disk: bool = True) -> list[str]:
    errors: list[str] = []
    if not isinstance(record, dict):
        return ["trial: record is not a JSON object"]
    if record.get("status") != "ok" or record.get("contaminated"):
        return [f"trial status={record.get('status')} contaminated={record.get('contaminated')}"]
    if not isinstance(record.get("trial_id"), str) or not record["trial_id"].strip():
        errors.append("trial: invalid trial_id")
    if not _is_nonneg_num(record.get("wall_s")):
        errors.append("trial: invalid wall_s")
    _validate_thermal_field(record, "trial", errors)
    mode, order, policy = record.get("mode"), record.get("order"), record.get("cache_policy")
    if mode not in MODES or order not in ("AB", "BA") or policy not in CACHE_POLICIES:
        return [f"trial: invalid mode/order/cache_policy ({mode!r}, {order!r}, {policy!r})"]
    prov_sha = _verify_provenance_dict(record.get("provenance"), errors, "trial")
    expected_case = _verify_canonical_case(record.get("case"), errors)
    if prov_sha is not None and expected_case is not None:
        exp_fp = compute_e02_fingerprint(
            kind="e02_benchmark", provenance_sha256=prov_sha,
            mode=mode, order=order, cache_policy=policy, case=expected_case,
        )
        if record.get("request_fingerprint") != exp_fp:
            errors.append("trial: request_fingerprint mismatch")

    meas = record.get("measurements")
    if not isinstance(meas, dict):
        errors.append("trial: missing/invalid measurements")
        return errors
    expected_arms = ("whole_short_lived", "fragments_short_lived") if mode == "pair" else (mode,)
    if set(meas) != set(expected_arms):
        return [f"trial: measurement blocks do not match {mode}"]
    for arm in expected_arms:
        if arm not in meas or not isinstance(meas[arm], dict):
            errors.append(f"missing measurement block: {arm}")

    lang = expected_case["lang"] if expected_case else None
    whole_fmt = frag_fmt = None

    if "whole_short_lived" in meas and isinstance(meas["whole_short_lived"], dict):
        w = meas["whole_short_lived"]
        if w.get("returncode") != 0 or w.get("generation_count") != 1 or w.get("cache_hits") != 0:
            errors.append("whole_short_lived: invalid returncode/counts")
        if expected_case is not None and w.get("text") != expected_case["whole_text"]:
            errors.append("whole_short_lived: text does not match canonical whole_text")
        if lang is not None:
            _verify_model_identity_dict(w.get("model_identity"), lang, "whole_short_lived", errors)
        w_cpu, w_rss, w_gw = w.get("child_cpu_s"), w.get("peak_rss_kib"), w.get("guard_wait_s")
        w_bw, w_cbw, w_obw, w_dur = (
            w.get("bytes_written"), w.get("cache_bytes_written"),
            w.get("output_wav_bytes"), w.get("audio_duration_s"),
        )
        if not (_is_nonneg_num(w_cpu) and _is_nonneg_int(w_rss) and _is_nonneg_num(w_gw)):
            errors.append("whole_short_lived: missing/invalid cpu/rss/guard_wait metrics")
        if not (_is_nonneg_int(w_bw) and w_cbw == 0 and _is_pos_int(w_obw) and _is_nonneg_num(w_dur)):
            errors.append("whole_short_lived: missing/invalid byte or duration metrics")
        b = w.get("boundaries")
        if (
            not isinstance(b, dict)
            or not _is_nonneg_num(b.get("first_usable_s"))
            or not _is_nonneg_num(b.get("completion_s"))
            or not _is_nonneg_num(b.get("guard_wait_s"))
            or b.get("concat_s") != 0.0
        ):
            errors.append("whole_short_lived: missing/invalid timing boundaries")
        else:
            if not (b["first_usable_s"] == b.get("first_phrase_ready_s") == b.get("all_phrases_ready_s") == b.get("assembled_ready_s") == b["completion_s"]):
                errors.append("whole_short_lived: boundary timestamps inconsistent")
            if _is_nonneg_num(w_gw) and b["guard_wait_s"] != w_gw:
                errors.append("whole_short_lived: guard_wait_s mismatch")
            if b.get("player_start_s") is not None or b.get("audible_onset_s") is not None:
                errors.append("whole_short_lived: silent readiness mode must report null player/audible timestamps")
        wav = w.get("wav")
        whole_fmt = _validate_wav_fields(wav, "whole_short_lived", errors, check_disk=check_disk)
        if whole_fmt is not None:
            if w_obw != wav["size_bytes"] or w_bw != w_obw:
                errors.append("whole_short_lived: bytes_written/output_wav_bytes != wav.size_bytes")
            if w_dur != wav["duration_s"]:
                errors.append("whole_short_lived: audio_duration_s != wav.duration_s")

    if "fragments_short_lived" in meas and isinstance(meas["fragments_short_lived"], dict):
        f = meas["fragments_short_lived"]
        expected_phrases = expected_case["phrases"] if expected_case else []
        exp_n = len(expected_phrases)
        mid = f.get("model_identity")
        mid_ok = lang is not None and _verify_model_identity_dict(mid, lang, "fragments", errors)
        if expected_case is not None and f.get("strategy") != expected_case["strategy"]:
            errors.append("fragments: strategy mismatch")
        if f.get("cache_policy") != policy:
            errors.append("fragments: cache_policy mismatch")
        f_cpu, f_rss, f_gw = f.get("child_cpu_s"), f.get("peak_rss_kib"), f.get("guard_wait_s")
        f_bw, f_cbw, f_obw, f_dur = (
            f.get("bytes_written"), f.get("cache_bytes_written"),
            f.get("output_wav_bytes"), f.get("audio_duration_s"),
        )
        if not (_is_nonneg_num(f_cpu) and _is_nonneg_int(f_rss) and _is_nonneg_num(f_gw)):
            errors.append("fragments: missing/invalid cpu/rss/guard_wait metrics")
        if not (_is_nonneg_int(f_bw) and _is_nonneg_int(f_cbw) and _is_pos_int(f_obw) and _is_nonneg_num(f_dur)):
            errors.append("fragments: missing/invalid byte or duration metrics")

        phrases = f.get("phrases")
        phrases_valid = False
        sum_ready = sum_cpu = sum_gw = 0.0
        max_rss = 0
        gen_c = hit_c = disk_hits = 0
        unique_gen_wav_bytes: dict[str, int] = {}

        if exp_n < 1 or f.get("phrase_count") != exp_n or not isinstance(phrases, list) or len(phrases) != exp_n:
            errors.append(f"fragments: phrase count/list mismatch (expected {exp_n})")
        else:
            phrases_valid = True
            prev_elapsed = -1.0
            for idx, (ev, exp_p) in enumerate(zip(phrases, expected_phrases)):
                if not isinstance(ev, dict):
                    errors.append(f"fragments.phrase_{idx}: not a dict")
                    phrases_valid = False
                    continue
                if ev.get("phrase_index") != idx or ev.get("text") != exp_p["text"] or ev.get("role") != exp_p["role"]:
                    errors.append(f"fragments.phrase_{idx}: order/text/role mismatch")
                if ev.get("pause_after_ms") != exp_p["pause_after_ms"]:
                    errors.append(f"fragments.phrase_{idx}: pause_after_ms mismatch")
                if mid_ok and ev.get("cache_key") != compute_fragment_key(mid, lang, exp_p["text"]):
                    errors.append(f"fragments.phrase_{idx}: cache_key mismatch")
                hit = ev.get("cache_hit")
                if not isinstance(hit, bool):
                    errors.append(f"fragments.phrase_{idx}: cache_hit not bool")
                    phrases_valid = False
                pr, el, p_gw, p_cpu, p_rss = (
                    ev.get("phrase_ready_s"), ev.get("elapsed_s"),
                    ev.get("guard_wait_s"), ev.get("child_cpu_s"), ev.get("peak_rss_kib"),
                )
                if not (_is_nonneg_num(pr) and _is_nonneg_num(el) and _is_nonneg_num(p_gw) and _is_nonneg_num(p_cpu) and _is_nonneg_int(p_rss)):
                    errors.append(f"fragments.phrase_{idx}: missing/invalid timing or resource fields")
                    phrases_valid = False
                else:
                    if el < prev_elapsed:
                        errors.append(f"fragments.phrase_{idx}: non-monotonic elapsed_s={el}")
                    else:
                        prev_elapsed = el
                    sum_ready += pr
                    if abs(el - sum_ready) > 1e-4 * (idx + 2):
                        errors.append(f"fragments.phrase_{idx}: elapsed_s={el} inconsistent with cumulative phrase_ready_s={sum_ready:.6f}")
                    sum_cpu += p_cpu
                    sum_gw += p_gw
                    if p_rss > max_rss:
                        max_rss = p_rss
                    if hit is True and (p_cpu != 0.0 or p_rss != 0 or p_gw != 0.0):
                        errors.append(f"fragments.phrase_{idx}: cache hit must have zero cpu/rss/guard_wait")

                pw = ev.get("wav")
                # Ephemeral fresh caches delete per-phrase files after assembly; assembled WAV is disk-checked below.
                pfmt = _validate_wav_fields(pw, f"fragments.phrase_{idx}", errors, check_disk=False)
                if pfmt is not None:
                    if frag_fmt is None:
                        frag_fmt = pfmt
                    elif pfmt != frag_fmt:
                        errors.append(f"fragments.phrase_{idx}: sample format mismatch {pfmt} != {frag_fmt}")
                    if hit is False and isinstance(ev.get("cache_key"), str):
                        unique_gen_wav_bytes[ev["cache_key"]] = pw["size_bytes"]

                if hit is False:
                    gen_c += 1
                elif hit is True:
                    hit_c += 1
                    if not ev.get("in_run_reuse"):
                        disk_hits += 1

            if f.get("generation_count") != gen_c or f.get("cache_hits") != hit_c:
                errors.append("fragments: generation_count/cache_hits mismatch")
            if policy == "fresh" and disk_hits != 0:
                errors.append(f"fragments: fresh cache policy had {disk_hits} disk cache hits")
            if policy == "readonly" and gen_c != 0:
                errors.append(f"fragments: readonly cache policy had {gen_c} generations")
            if phrases_valid:
                if _is_nonneg_num(f_cpu) and abs(f_cpu - sum_cpu) > 1e-4:
                    errors.append(f"fragments: child_cpu_s={f_cpu} != sum of phrases {sum_cpu:.6f}")
                if _is_nonneg_int(f_rss) and f_rss != max_rss:
                    errors.append(f"fragments: peak_rss_kib={f_rss} != max of phrases {max_rss}")
                if _is_nonneg_num(f_gw) and abs(f_gw - sum_gw) > 1e-4:
                    errors.append(f"fragments: guard_wait_s={f_gw} != sum of phrases {sum_gw:.6f}")

        b = f.get("boundaries")
        if not isinstance(b, dict):
            errors.append("fragments: missing/invalid boundaries")
        else:
            t_first, t_all, t_asm = b.get("first_phrase_ready_s"), b.get("all_phrases_ready_s"), b.get("assembled_ready_s")
            t_cat, b_gw = b.get("concat_s"), b.get("guard_wait_s")
            if not (
                _is_nonneg_num(t_first) and _is_nonneg_num(t_all) and _is_nonneg_num(t_asm)
                and _is_nonneg_num(t_cat) and _is_nonneg_num(b_gw)
                and t_first <= t_all <= t_asm
            ):
                errors.append(f"fragments: invalid boundaries {b}")
            else:
                if b.get("first_usable_s") != t_first or b.get("completion_s") != t_asm:
                    errors.append("fragments: boundary alias mismatch")
                if _is_nonneg_num(f_gw) and b_gw != f_gw:
                    errors.append("fragments: boundary guard_wait_s mismatch")
                if abs(t_asm - (t_all + t_cat)) > 1e-4:
                    errors.append(f"fragments: assembled_ready_s={t_asm} != all_phrases_ready_s+concat_s ({t_all + t_cat:.6f})")
                if phrases_valid:
                    if abs(t_first - phrases[0]["elapsed_s"]) > 1e-4:
                        errors.append("fragments: first_phrase_ready_s != phrase[0].elapsed_s")
                    if abs(t_all - phrases[-1]["elapsed_s"]) > 1e-4:
                        errors.append("fragments: all_phrases_ready_s != last phrase elapsed_s")
            if b.get("player_start_s") is not None or b.get("audible_onset_s") is not None:
                errors.append("fragments: silent readiness mode must report null player/audible timestamps")

        awav = f.get("wav")
        afmt = _validate_wav_fields(awav, "fragments.assembled", errors, check_disk=check_disk)
        if afmt is not None:
            if f_obw != awav["size_bytes"] or (_is_nonneg_int(f_bw) and _is_nonneg_int(f_cbw) and f_bw != f_cbw + f_obw):
                errors.append("fragments: bytes_written/output_wav_bytes inconsistent with assembled wav size")
            if gen_c == 0 and f_cbw != 0:
                errors.append("fragments: cache_bytes_written must be 0 when generation_count=0")
            if gen_c > 0 and _is_nonneg_int(f_cbw) and f_cbw < sum(unique_gen_wav_bytes.values()):
                errors.append("fragments: cache_bytes_written smaller than generated phrase WAV bytes")
            if _is_nonneg_num(f_dur) and f_dur != awav["duration_s"]:
                errors.append("fragments: audio_duration_s != assembled wav.duration_s")
            if frag_fmt is not None and afmt != frag_fmt:
                errors.append(f"fragments: assembled format {afmt} != phrase format {frag_fmt}")

        join = f.get("join")
        jb = join.get("join_boundaries") if isinstance(join, dict) else None
        if not isinstance(join, dict) or not isinstance(jb, list) or len(jb) != exp_n:
            errors.append("fragments: join_boundaries missing/count mismatch")
        elif afmt is not None and isinstance(phrases, list) and len(phrases) == exp_n:
            framerate = awav["framerate"]
            cursor = total_exp_pf = 0
            for idx, (bi, ev, exp_p) in enumerate(zip(jb, phrases, expected_phrases)):
                if not isinstance(bi, dict) or not isinstance(ev, dict):
                    errors.append(f"fragments.join[{idx}]: malformed entry")
                    continue
                pw = ev.get("wav") if isinstance(ev.get("wav"), dict) else {}
                nf = pw.get("nframes")
                exp_pms = 0 if idx == exp_n - 1 else int(exp_p["pause_after_ms"])
                exp_pf = int(round(framerate * exp_pms / 1000.0)) if exp_pms > 0 else 0
                if (
                    bi.get("index") != idx
                    or bi.get("role") != exp_p["role"]
                    or bi.get("text") != exp_p["text"]
                    or bi.get("cache_key") != ev.get("cache_key")
                    or bi.get("cache_hit") is not ev.get("cache_hit")
                    or bi.get("nframes") != nf
                    or not _is_pos_int(nf)
                    or bi.get("start_frame") != cursor
                    or bi.get("end_frame") != cursor + nf
                    or bi.get("pause_after_ms") != exp_pms
                    or bi.get("pause_after_frames") != exp_pf
                ):
                    errors.append(f"fragments.join[{idx}]: order/offset/pause/key integrity mismatch")
                cursor += (nf if _is_pos_int(nf) else 0) + exp_pf
                total_exp_pf += exp_pf
            if awav["nframes"] != cursor or join.get("total_frames") != cursor or join.get("pause_total_frames") != total_exp_pf:
                errors.append(f"fragments: assembled nframes={awav['nframes']} != join total {cursor}")
            if not _is_nonneg_num(join.get("total_duration_s")) or abs(join["total_duration_s"] - awav["duration_s"]) > 0.002:
                errors.append("fragments: join.total_duration_s inconsistent with assembled wav.duration_s")

    if whole_fmt is not None and frag_fmt is not None and whole_fmt != frag_fmt:
        errors.append(f"pair: sample format mismatch whole={whole_fmt} vs fragments={frag_fmt}")
    return errors


# ---------------------------------------------------------------------------
# Deterministic safety checks: cancellation, invalidation, format guard
# ---------------------------------------------------------------------------

def run_safety_check(
    check_name: str,
    *,
    piper_bin: str,
    espeak_dir: str,
    voices: dict[str, str],
    out_dir: Path,
    timeout_s: float = 120.0,
    start_wait_s: float = 15.0,
    guard: e01.CoexistenceGuard | None = None,
    provenance: dict | None = None,
) -> dict:
    """Run one deterministic E02 safety/lifecycle check and validate before saving."""
    if check_name not in CHECKS:
        raise ValueError(f"Unknown E02 check {check_name!r}; expected one of {CHECKS}")
    out_root = e01.guard_out_dir(out_dir)
    out_root.mkdir(parents=True, exist_ok=True)
    trial_id = e01.validate_trial_id(f"check_{check_name}")
    trial_path = e01.safe_child_path(out_root, "trials", f"{trial_id}.json")
    prov = provenance if provenance is not None else collect_e02_provenance(piper_bin, espeak_dir, voices)
    fp = compute_e02_fingerprint(kind="e02_check", provenance_sha256=prov["provenance_sha256"], check_name=check_name)
    telem_before = e01.read_system_telemetry()
    work_parent = e01.safe_child_path(out_root, "work")
    work_parent.mkdir(parents=True, exist_ok=True)
    t0 = time.monotonic()

    try:
        with tempfile.TemporaryDirectory(prefix=f"e02_chk_{check_name}_", dir=str(work_parent)) as scratch:
            sroot = Path(scratch)
            cache = FragmentCache(sroot / "cache")

            if check_name == "cancel_before":
                cancel_ev = threading.Event()
                cancel_ev.set()
                raised = False
                try:
                    run_phrase_step(
                        lang="cs", text="Linka 22 směr Karlovo náměstí,",
                        piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices,
                        cache_dir=cache.cache_dir, timeout_s=timeout_s, guard=guard,
                        cancel_event=cancel_ev, provenance=prov,
                    )
                except e01.RequestCancelledError:
                    raised = True
                fp_after = cache.storage_footprint()
                passed = raised and fp_after["wav_files"] == 0 and fp_after["meta_files"] == 0
                details = {"cancelled_raised": raised, "footprint": fp_after}

            elif check_name == "cancel_during":
                cancel_ev = threading.Event()
                started_ev = threading.Event()
                outcome: dict = {}
                long_phrase = (
                    "Linka 22 směr Karlovo náměstí s dlouhým popisem trasy pro spolehlivé zrušení uprostřed syntézy."
                )

                def _worker():
                    try:
                        outcome["res"] = run_phrase_step(
                            lang="cs", text=long_phrase, piper_bin=piper_bin, espeak_dir=espeak_dir,
                            voices=voices, cache_dir=cache.cache_dir, timeout_s=timeout_s,
                            guard=guard, cancel_event=cancel_ev, started_event=started_ev, provenance=prov,
                        )
                    except e01.RequestCancelledError as exc:
                        outcome["cancelled"] = str(exc)
                    except e01.GuardError as exc:
                        outcome["guard_exc"] = exc
                    except Exception as exc:
                        outcome["other_exc"] = f"{type(exc).__name__}: {exc}"

                th = threading.Thread(target=_worker, daemon=True)
                th.start()
                started = started_ev.wait(timeout=start_wait_s)
                if not started:
                    cancel_ev.set()
                    th.join(timeout=15.0)
                    if "guard_exc" in outcome:
                        raise outcome["guard_exc"]
                    passed = False
                    details = {
                        "worker_started": False, "worker_finished": not th.is_alive(),
                        "outcome": outcome, "follow_up_ok": False,
                    }
                else:
                    time.sleep(0.02)
                    c_t0 = time.monotonic()
                    cancel_ev.set()
                    th.join(timeout=15.0)
                    cancel_s = round(time.monotonic() - c_t0, 6)
                    finished = not th.is_alive()
                    if "guard_exc" in outcome:
                        raise outcome["guard_exc"]
                    leaked = sorted(p.name for p in cache.cache_dir.iterdir()) if cache.cache_dir.is_dir() else []
                    cancelled_active = "cancelled" in outcome and "during execution" in outcome["cancelled"]
                    follow_ok = False
                    if finished and cancelled_active and not leaked:
                        follow = run_phrase_step(
                            lang="cs", text="Odjezdy.", piper_bin=piper_bin, espeak_dir=espeak_dir,
                            voices=voices, cache_dir=cache.cache_dir, timeout_s=timeout_s,
                            guard=guard, provenance=prov,
                        )
                        follow_ok = follow["status"] == "ok" and bool(follow["wav"]["non_silent"])
                    passed = finished and cancelled_active and not leaked and follow_ok
                    details = {
                        "worker_started": True, "worker_finished": finished, "outcome": outcome,
                        "cancel_elapsed_s": cancel_s, "leaked_files_after_cancel": leaked, "follow_up_ok": follow_ok,
                    }

            elif check_name == "invalidation":
                text = "Odjezdy."
                r1 = run_phrase_step(
                    lang="cs", text=text, piper_bin=piper_bin, espeak_dir=espeak_dir,
                    voices=voices, cache_dir=cache.cache_dir, timeout_s=timeout_s, guard=guard, provenance=prov,
                )
                key = r1["cache_key"]
                Path(r1["wav"]["path"]).write_bytes(b"corrupt-wav-payload")
                r2 = run_phrase_step(
                    lang="cs", text=text, piper_bin=piper_bin, espeak_dir=espeak_dir,
                    voices=voices, cache_dir=cache.cache_dir, timeout_s=timeout_s, guard=guard, provenance=prov,
                )
                r_en = run_phrase_step(
                    lang="en", text=text, piper_bin=piper_bin, espeak_dir=espeak_dir,
                    voices=voices, cache_dir=cache.cache_dir, timeout_s=timeout_s, guard=guard, provenance=prov,
                )
                passed = (
                    not r1["cache_hit"] and not r2["cache_hit"]
                    and r2["invalidation_reason"] in ("corrupt_wav", "hash_or_format_mismatch")
                    and bool(r2["wav"]["non_silent"]) and r_en["cache_key"] != key and not r_en["cache_hit"]
                )
                details = {
                    "initial_key": key, "en_key": r_en["cache_key"],
                    "invalidation_reason": r2["invalidation_reason"], "resynthesized_ok": r2["status"] == "ok",
                }

            else:  # format_guard
                w1, w2 = sroot / "f22050.wav", sroot / "f16000.wav"
                for path, rate in ((w1, 22050), (w2, 16000)):
                    with wave.open(str(path), "wb") as wf:
                        wf.setnchannels(1)
                        wf.setsampwidth(2)
                        wf.setframerate(rate)
                        wf.writeframes(b"\x10\x20" * 200)
                rejected = False
                try:
                    concat_wavs([{"wav_path": w1, "pause_after_ms": 40}, {"wav_path": w2, "pause_after_ms": 0}],
                                sroot / "bad_join.wav", base_dir=sroot)
                except e01.TrialValidationError:
                    rejected = True
                passed = rejected and not (sroot / "bad_join.wav").exists()
                details = {"format_mismatch_rejected": rejected}
    except e01.GuardError as exc:
        contaminated = {
            "trial_id": trial_id, "kind": "e02_check", "check": check_name,
            "status": "contaminated", "passed": False, "contaminated": True,
            "contamination": {"kind": exc.kind, "message": str(exc), "details": exc.details},
            "provenance": prov, "request_fingerprint": fp,
            "thermal_before": telem_before, "thermal_after": e01.read_system_telemetry(),
            "wall_s": round(time.monotonic() - t0, 6),
        }
        e01.atomic_write_json(trial_path, contaminated)
        raise

    result = {
        "trial_id": trial_id, "kind": "e02_check", "check": check_name,
        "status": "ok" if passed else "failed", "passed": bool(passed), "contaminated": False,
        "provenance": prov, "request_fingerprint": fp,
        "thermal_before": telem_before, "thermal_after": e01.read_system_telemetry(),
        "wall_s": round(time.monotonic() - t0, 6), "details": details,
    }
    e01.atomic_write_json(trial_path, result)
    return result


# ---------------------------------------------------------------------------
# Summary aggregation (separated by observed workload/cache pattern, E02-02)
# ---------------------------------------------------------------------------

def _workload_meta(trial: dict) -> dict:
    c = trial["case"]
    p = c["pauses_ms"]
    pauses_key = f"{p['after_intro_ms']}-{p['within_trip_ms']}-{p['between_trips_ms']}"
    meas = trial["measurements"]
    if "fragments_short_lived" in meas:
        f = meas["fragments_short_lived"]
        phrases = f["phrases"]
        pattern = "".join("H" if ev["cache_hit"] else "M" for ev in phrases)
        gen_c, hit_c, n = f["generation_count"], f["cache_hits"], f["phrase_count"]
        disk_hits = sum(1 for ev in phrases if ev["cache_hit"] and not ev.get("in_run_reuse"))
        if disk_hits == 0 and gen_c > 0:
            state = "cold"
        elif gen_c == 0 and hit_c == n:
            state = "fully_cached"
        else:
            state = "partial"
    else:
        state, pattern, gen_c, hit_c = "whole_only", "whole_only", None, None
    key = f"{c['lang']}:{c['case_id']}:{c['strategy']}:p{pauses_key}:{state}:{pattern}"
    return {
        "key": key, "lang": c["lang"], "case_id": c["case_id"], "strategy": c["strategy"],
        "pauses_ms": dict(p), "pauses_key": pauses_key, "observed_cache_state": state,
        "hit_pattern": pattern, "generation_count": gen_c, "cache_hits": hit_c,
    }


def _write_listening_rubric(out_root: Path, trials: list[dict]) -> Path:
    lines = [
        "# E02 Paired Listening Rubric (Czech & English)", "",
        "Record listener ratings separately from automated checks. Automated WAV checks",
        "verify format, boundaries, non-silence, and ordering only; they do not score",
        "perceived speech quality.", "",
        "## Scoring scale (1 = poor, 3 = acceptable, 5 = natural)", "",
        "- **Intelligibility**: Every line number, destination, time/minutes, delay, or cancellation is clear on first listen.",
        "- **Pronunciation**: Accurate Czech/English phonetics, stop names, numbers, and Czech minute inflections (`1 minutu`, `2–4 minuty`, `5+ minut`).",
        "- **Rhythm**: Natural cadence and pause lengths between intro, route/headsign, timing, and second trip.",
        "- **Joins**: Absence of clicks, clipping, truncation, or jarring intonation steps across phrase boundaries.", "",
        "## Paired Samples & Manual Listener Feedback (Pending)", "",
        "| Workload | Lang | Whole WAV (dur / SHA-256) | Fragments WAV (dur / SHA-256) | Intelligibility (W/F) | Pronunciation (W/F) | Rhythm (W/F) | Joins (F) | Listener notes |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    seen = set()
    for t in trials:
        wm = _workload_meta(t)
        if wm["key"] in seen:
            continue
        seen.add(wm["key"])
        m = t["measurements"]
        w = (m.get("whole_short_lived") or {}).get("wav")
        f = (m.get("fragments_short_lived") or {}).get("wav")
        w_cell = f"`{w['path']}` ({w['duration_s']:.2f}s, `{w['sha256'][:12]}`)" if isinstance(w, dict) else "—"
        f_cell = f"`{f['path']}` ({f['duration_s']:.2f}s, `{f['sha256'][:12]}`)" if isinstance(f, dict) else "—"
        lines.append(f"| {wm['key']} | {wm['lang']} | {w_cell} | {f_cell} | pending | pending | pending | pending | pending |")
    rubric_path = e01.safe_child_path(out_root, "listening_rubric.md")
    rubric_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return rubric_path


def summarize_results(out_dir: Path, verify_artifacts: bool = True) -> dict:
    """Aggregate ONLY validated, uncontaminated, provenance-consistent E02 records."""
    out_root = e01.guard_out_dir(out_dir)
    trials_dir = e01.safe_child_path(out_root, "trials")
    steps_dir = e01.safe_child_path(out_root, "steps")
    bench_trials: list[dict] = []
    check_trials: list[dict] = []
    step_records: list[dict] = []
    rejected: list[dict] = []
    contaminated: list[dict] = []
    expected_prov: str | None = None

    def _load_records(folder: Path, is_step: bool) -> None:
        nonlocal expected_prov
        if not folder.is_dir():
            return
        for p in sorted(folder.glob("*.json")):
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                rejected.append({"file": p.name, "reason": f"corrupt json: {exc}"})
                continue
            if not isinstance(data, dict):
                rejected.append({"file": p.name, "reason": f"non-object json ({type(data).__name__})"})
                continue
            rec_id = data.get("step_id" if is_step else "trial_id", p.stem)
            id_key = "step_id" if is_step else "trial_id"
            if data.get("contaminated") or data.get("status") == "contaminated":
                contaminated.append({id_key: rec_id, "contamination": data.get("contamination")})
                continue
            prov_errs: list[str] = []
            prov_sha = _verify_provenance_dict(data.get("provenance"), prov_errs, id_key)
            if not prov_sha:
                rejected.append({id_key: rec_id, "reason": "; ".join(prov_errs) or "missing provenance"})
                continue
            if expected_prov is not None and prov_sha != expected_prov:
                rejected.append({id_key: rec_id, "reason": f"provenance mismatch ({prov_sha} != {expected_prov})"})
                continue
            if is_step:
                errs = validate_step_record(data, check_disk=verify_artifacts)
                if errs:
                    rejected.append({"step_id": rec_id, "reason": "step validation failed", "errors": errs})
                else:
                    if expected_prov is None:
                        expected_prov = prov_sha
                    step_records.append(data)
                continue
            kind = data.get("kind")
            if kind == "e02_check":
                errs = validate_check_record(data)
                if errs:
                    rejected.append({"trial_id": rec_id, "reason": "check validation failed", "errors": errs})
                else:
                    if expected_prov is None:
                        expected_prov = prov_sha
                    check_trials.append(data)
            elif kind == "e02_benchmark":
                errs = validate_trial_record(data, check_disk=verify_artifacts)
                if errs:
                    rejected.append({"trial_id": rec_id, "reason": "validation failed", "errors": errs})
                else:
                    if expected_prov is None:
                        expected_prov = prov_sha
                    bench_trials.append(data)
            else:
                rejected.append({"trial_id": rec_id, "reason": f"unknown kind: {kind!r}"})

    _load_records(trials_dir, is_step=False)
    _load_records(steps_dir, is_step=True)

    grouped: dict[str, tuple[dict, list[dict]]] = {}
    for t in bench_trials:
        wm = _workload_meta(t)
        if wm["key"] not in grouped:
            grouped[wm["key"]] = (wm, [])
        grouped[wm["key"]][1].append(t)

    cases_summary = {}
    for key in sorted(grouped):
        wm, items = grouped[key]
        w_items = [t["measurements"]["whole_short_lived"] for t in items if "whole_short_lived" in t["measurements"]]
        f_items = [t["measurements"]["fragments_short_lived"] for t in items if "fragments_short_lived" in t["measurements"]]
        cases_summary[key] = {
            "workload_key": key, "lang": wm["lang"], "case_id": wm["case_id"],
            "declared_scenario": items[0]["case"]["scenario"],
            "observed_cache_state": wm["observed_cache_state"], "hit_pattern": wm["hit_pattern"],
            "strategy": wm["strategy"], "pauses_ms": wm["pauses_ms"],
            "timing_mode": items[0]["case"]["timing_mode"], "phrase_count": items[0]["case"]["phrase_count"],
            "trial_count": len(items),
            "generation_count": wm["generation_count"], "cache_hits": wm["cache_hits"],
            "whole_completion_s": e01._stat_block([w["boundaries"]["completion_s"] for w in w_items]),
            "whole_guard_wait_s": e01._stat_block([w["boundaries"].get("guard_wait_s", 0.0) for w in w_items]),
            "whole_cpu_s": e01._stat_block([w["child_cpu_s"] for w in w_items]),
            "whole_peak_rss_kib": e01._stat_block([w["peak_rss_kib"] for w in w_items]),
            "fragments_first_phrase_ready_s": e01._stat_block([f["boundaries"]["first_phrase_ready_s"] for f in f_items]),
            "fragments_all_phrases_ready_s": e01._stat_block([f["boundaries"]["all_phrases_ready_s"] for f in f_items]),
            "fragments_assembled_ready_s": e01._stat_block([f["boundaries"]["assembled_ready_s"] for f in f_items]),
            "fragments_guard_wait_s": e01._stat_block([f["boundaries"].get("guard_wait_s", 0.0) for f in f_items]),
            "fragments_generation_count": e01._stat_block([f["generation_count"] for f in f_items]),
            "fragments_cache_hits": e01._stat_block([f["cache_hits"] for f in f_items]),
            "fragments_bytes_written": e01._stat_block([f["bytes_written"] for f in f_items]),
            "fragments_cpu_s": e01._stat_block([f["child_cpu_s"] for f in f_items]),
            "fragments_peak_rss_kib": e01._stat_block([f["peak_rss_kib"] for f in f_items]),
        }

    temps = [
        t["thermal_after"]["temp_c"]
        for t in bench_trials + check_trials + step_records
        if isinstance(t.get("thermal_after"), dict) and t["thermal_after"].get("temp_c") is not None
    ]
    rubric_path = _write_listening_rubric(out_root, bench_trials)
    summary = {
        "generated_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "provenance_sha256": expected_prov,
        "benchmark_trial_count": len(bench_trials),
        "phrase_step_count": len(step_records),
        "check_trial_count": len(check_trials),
        "contaminated_trials": contaminated,
        "rejected_trials": rejected,
        "cases": cases_summary,
        "steps": [
            {
                "step_id": s["step_id"], "lang": s["lang"], "text": s["text"],
                "cache_hit": s["cache_hit"], "generation_count": s["generation_count"],
                "completion_s": s["boundaries"]["completion_s"],
                "guard_wait_s": s["boundaries"].get("guard_wait_s", 0.0),
                "child_cpu_s": s["child_cpu_s"], "peak_rss_kib": s["peak_rss_kib"],
                "bytes_written": s["bytes_written"],
            }
            for s in step_records
        ],
        "checks": {t["check"]: {"passed": t["passed"], "status": t["status"]} for t in check_trials},
        "temp_c_range": [min(temps), max(temps)] if temps else None,
        "listening_rubric_path": str(rubric_path),
        "listener_feedback_status": "pending",
    }
    e01.atomic_write_json(e01.safe_child_path(out_root, "summary.json"), summary)

    md_lines = [
        "# E02 Reusable Speech Fragments Summary", "",
        f"Provenance: `{expected_prov}` | Valid trials: {len(bench_trials)} | Steps: {len(step_records)} | "
        f"Checks passed: {len(check_trials)} | Contaminated: {len(contaminated)} | Rejected: {len(rejected)}", "",
        "| Workload | Cache state (pattern) | Strategy / Pauses | n | Whole (s) | Frag 1st / Assembled (s) | Gen / Hits | Guard wait W / F (s) | Bytes | Frag CPU (s) |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for key, row in cases_summary.items():
        def _fmt(b):
            return "—" if not b else f"{b['median']:.3f}"
        gen_hits = "—" if row["generation_count"] is None else f"{row['generation_count']} / {row['cache_hits']}"
        bw = "—" if not row["fragments_bytes_written"] else f"{round(row['fragments_bytes_written']['median'])}"
        p = row["pauses_ms"]
        sp = f"{row['strategy']} ({p['after_intro_ms']}/{p['within_trip_ms']}/{p['between_trips_ms']})"
        md_lines.append(
            f"| {row['lang']}:{row['case_id']} | {row['observed_cache_state']} (`{row['hit_pattern']}`) | {sp} | {row['trial_count']} | "
            f"{_fmt(row['whole_completion_s'])} | {_fmt(row['fragments_first_phrase_ready_s'])} / {_fmt(row['fragments_assembled_ready_s'])} | "
            f"{gen_hits} | {_fmt(row['whole_guard_wait_s'])} / {_fmt(row['fragments_guard_wait_s'])} | {bw} | {_fmt(row['fragments_cpu_s'])} |"
        )
    e01.safe_child_path(out_root, "summary.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    return summary


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------

def _record_environment(out_root: Path, prov: dict, cases: list[dict]) -> None:
    env_path = e01.safe_child_path(out_root, "environment.json")
    if env_path.is_file():
        try:
            prev = json.loads(env_path.read_text(encoding="utf-8"))
            if isinstance(prev, dict) and prev.get("provenance_sha256") == prov["provenance_sha256"]:
                return
            raise ValueError(f"Output directory {out_root} belongs to a different provenance; use a fresh --out-dir")
        except (OSError, json.JSONDecodeError):
            pass
    e01.atomic_write_json(env_path, {
        "timestamp_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "provenance_sha256": prov["provenance_sha256"], "provenance": prov,
        "fixture_count": len(cases), "fixture_manifest_sha256": e01.sha256_json(cases),
        "telemetry": e01.read_system_telemetry(),
    })


def _add_common_args(p: argparse.ArgumentParser) -> None:
    e01._add_common_args(p)
    p.add_argument("--cache-dir", default=None, help="Durable experimental fragment cache dir")
    p.add_argument("--strategy", choices=STRATEGIES, default="phrase")
    p.add_argument("--pause-intro-ms", type=int, default=DEFAULT_PAUSES_MS["after_intro_ms"])
    p.add_argument("--pause-within-ms", type=int, default=DEFAULT_PAUSES_MS["within_trip_ms"])
    p.add_argument("--pause-between-ms", type=int, default=DEFAULT_PAUSES_MS["between_trips_ms"])


def _pauses_from_args(args) -> dict[str, int]:
    return normalize_pauses_ms({
        "after_intro_ms": args.pause_intro_ms,
        "within_trip_ms": args.pause_within_ms,
        "between_trips_ms": args.pause_between_ms,
    })


def _guard_from_args(args) -> e01.CoexistenceGuard:
    return e01.CoexistenceGuard(
        max_temp_c=None if args.no_thermal_guard else args.max_temp_c,
        max_cooldown_wait_s=args.max_cooldown_wait,
        check_live_piper=not args.allow_live_piper,
        wait_live_piper_s=args.wait_live_piper,
        piper_name=os.path.basename(args.piper),
    )


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="E02 isolated reusable speech fragments benchmark")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list-cases", help="Print reproducible bilingual E02 cases with exact control texts")
    p_list.add_argument("--langs", default="cs,en")
    p_list.add_argument("--cases", default=",".join(DEFAULT_CASES))
    p_list.add_argument("--strategy", choices=STRATEGIES, default="phrase")

    p_step = sub.add_parser("synth-phrase", help="Run one individual phrase synthesis/cache step")
    _add_common_args(p_step)
    p_step.add_argument("--lang", choices=("cs", "en"), required=True)
    p_step.add_argument("--case", choices=DEFAULT_CASES, default=None)
    p_step.add_argument("--phrase-index", type=int, default=None)
    p_step.add_argument("--text", default=None)
    p_step.add_argument("--step-id", default=None)
    p_step.add_argument("--cache-policy", choices=CACHE_POLICIES, default="reuse")

    p_asm = sub.add_parser("assemble-case", help="Assemble a case strictly from durable validated cache (0 spawns)")
    _add_common_args(p_asm)
    p_asm.add_argument("--lang", choices=("cs", "en"), required=True)
    p_asm.add_argument("--case", choices=DEFAULT_CASES, required=True)
    p_asm.add_argument("--trial-id", default=None)

    p_case = sub.add_parser("run-case", help="Run one individual E02 benchmark case trial")
    _add_common_args(p_case)
    p_case.add_argument("--mode", choices=MODES, default="pair")
    p_case.add_argument("--lang", choices=("cs", "en"), required=True)
    p_case.add_argument("--case", choices=DEFAULT_CASES, required=True)
    p_case.add_argument("--trial-id", default=None)
    p_case.add_argument("--order", choices=("AB", "BA"), default="AB")
    p_case.add_argument("--cache-policy", choices=CACHE_POLICIES, default="reuse")

    p_seq = sub.add_parser("run-sequence", help="Run ordered scenario chain against durable fragment cache")
    _add_common_args(p_seq)
    p_seq.add_argument("--mode", choices=MODES, default="pair")
    p_seq.add_argument("--langs", default="cs,en")
    p_seq.add_argument("--cases", default=",".join(DEFAULT_CASES))
    p_seq.add_argument("--order", choices=("AB", "BA"), default="AB")
    p_seq.add_argument("--include-checks", action="store_true")

    p_chk = sub.add_parser("run-checks", help="Run deterministic E02 safety checks")
    _add_common_args(p_chk)
    p_chk.add_argument("--checks", default=",".join(CHECKS))

    p_sum = sub.add_parser("summarize", help="Aggregate validated E02 trials and generate listening rubric")
    p_sum.add_argument("--out-dir", required=True)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "list-cases":
        langs = tuple(x.strip() for x in args.langs.split(",") if x.strip())
        cids = tuple(x.strip() for x in args.cases.split(",") if x.strip())
        cases = build_e02_cases(cids, langs, strategy=args.strategy)
        print(json.dumps({"manifest_sha256": e01.sha256_json(cases), "cases": cases}, indent=2, ensure_ascii=False))
        return 0

    out_root = e01.guard_out_dir(args.out_dir)
    if args.cmd == "summarize":
        print(json.dumps(summarize_results(out_root), indent=2, ensure_ascii=False))
        return 0

    voices = {"cs": args.voice_cs, "en": args.voice_en}
    guard = _guard_from_args(args)
    pauses = _pauses_from_args(args)
    cache_dir = Path(args.cache_dir) if args.cache_dir else e01.safe_child_path(out_root, "fragment_cache")

    try:
        if args.cmd == "synth-phrase":
            if args.text is not None:
                phrase_text = args.text
            elif args.case is not None and args.phrase_index is not None:
                case = build_e02_cases((args.case,), (args.lang,), strategy=args.strategy, pauses_ms=pauses)[0]
                if not (0 <= args.phrase_index < len(case["phrases"])):
                    raise ValueError(f"phrase_index {args.phrase_index} out of range 0..{len(case['phrases']) - 1}")
                phrase_text = case["phrases"][args.phrase_index]["text"]
            else:
                raise ValueError("Provide either --text or both --case and --phrase-index")
            out_root.mkdir(parents=True, exist_ok=True)
            prov = collect_e02_provenance(args.piper, args.espeak, voices)
            _record_environment(out_root, prov, build_e02_cases(strategy=args.strategy, pauses_ms=pauses))
            res = run_phrase_step(
                lang=args.lang, text=phrase_text, piper_bin=args.piper, espeak_dir=args.espeak,
                voices=voices, cache_dir=cache_dir, out_dir=out_root, step_id=args.step_id,
                cache_policy=args.cache_policy, timeout_s=args.timeout, guard=guard, provenance=prov,
            )
            print(json.dumps({
                "step_id": res["step_id"], "status": res["status"], "cache_hit": res["cache_hit"],
                "cache_key": res["cache_key"], "completion_s": res["boundaries"]["completion_s"],
                "guard_wait_s": res["boundaries"]["guard_wait_s"],
            }, indent=2))
            return 0 if res["status"] == "ok" else 1

        if args.cmd == "assemble-case":
            case = build_e02_cases((args.case,), (args.lang,), strategy=args.strategy, pauses_ms=pauses)[0]
            out_root.mkdir(parents=True, exist_ok=True)
            prov = collect_e02_provenance(args.piper, args.espeak, voices)
            _record_environment(out_root, prov, [case])
            tid = e01.validate_trial_id(args.trial_id or f"assemble_{args.lang}_{args.case}")
            res = run_case_trial(
                trial_id=tid, mode="fragments_short_lived", case=case, piper_bin=args.piper,
                espeak_dir=args.espeak, voices=voices, out_dir=out_root, cache_dir=cache_dir,
                cache_policy="readonly", resume=args.resume, timeout_s=args.timeout, guard=guard, provenance=prov,
            )
            print(json.dumps({"trial_id": tid, "status": res["status"], "errors": res.get("validation_errors")}, indent=2))
            return 0 if res["status"] == "ok" else 1

        if args.cmd == "run-case":
            case = build_e02_cases((args.case,), (args.lang,), strategy=args.strategy, pauses_ms=pauses)[0]
            out_root.mkdir(parents=True, exist_ok=True)
            prov = collect_e02_provenance(args.piper, args.espeak, voices)
            _record_environment(out_root, prov, [case])
            tid = e01.validate_trial_id(args.trial_id or f"{args.mode}_{args.lang}_{args.case}_{args.order}")
            res = run_case_trial(
                trial_id=tid, mode=args.mode, case=case, piper_bin=args.piper, espeak_dir=args.espeak,
                voices=voices, out_dir=out_root, cache_dir=cache_dir, cache_policy=args.cache_policy,
                order=args.order, resume=args.resume, timeout_s=args.timeout, guard=guard, provenance=prov,
            )
            print(json.dumps({"trial_id": tid, "status": res["status"], "errors": res.get("validation_errors")}, indent=2))
            return 0 if res["status"] == "ok" else 1

        if args.cmd == "run-sequence":
            langs = tuple(x.strip() for x in args.langs.split(",") if x.strip())
            cids = tuple(x.strip() for x in args.cases.split(",") if x.strip())
            cases = build_e02_cases(cids, langs, strategy=args.strategy, pauses_ms=pauses)
            out_root.mkdir(parents=True, exist_ok=True)
            prov = collect_e02_provenance(args.piper, args.espeak, voices)
            _record_environment(out_root, prov, cases)
            all_ok = True
            for idx, case in enumerate(cases, start=1):
                tid = f"seq{idx:02d}_{args.order}_{case['lang']}_{case['case_id']}"
                res = run_case_trial(
                    trial_id=tid, mode=args.mode, case=case, piper_bin=args.piper, espeak_dir=args.espeak,
                    voices=voices, out_dir=out_root, cache_dir=cache_dir, cache_policy="reuse",
                    order=args.order, resume=args.resume, timeout_s=args.timeout, guard=guard, provenance=prov,
                )
                if res["status"] != "ok":
                    all_ok = False
            if args.include_checks:
                for name in CHECKS:
                    res = run_safety_check(
                        name, piper_bin=args.piper, espeak_dir=args.espeak, voices=voices,
                        out_dir=out_root, timeout_s=args.timeout, guard=guard, provenance=prov,
                    )
                    if not res["passed"]:
                        all_ok = False
            print(json.dumps(summarize_results(out_root), indent=2, ensure_ascii=False))
            return 0 if all_ok else 1

        if args.cmd == "run-checks":
            checks = [x.strip() for x in args.checks.split(",") if x.strip()]
            out_root.mkdir(parents=True, exist_ok=True)
            prov = collect_e02_provenance(args.piper, args.espeak, voices)
            _record_environment(out_root, prov, build_e02_cases(strategy=args.strategy, pauses_ms=pauses))
            outcomes = {}
            for name in checks:
                res = run_safety_check(
                    name, piper_bin=args.piper, espeak_dir=args.espeak, voices=voices,
                    out_dir=out_root, timeout_s=args.timeout, guard=guard, provenance=prov,
                )
                outcomes[name] = res["status"]
            summarize_results(out_root)
            print(json.dumps({"checks": outcomes}, indent=2))
            return 0 if all(v == "ok" for v in outcomes.values()) else 1
    except e01.GuardError as exc:
        print(json.dumps({"error": exc.kind, "message": str(exc), "details": exc.details}, indent=2), file=sys.stderr)
        return exc.exit_code
    except (ValueError, e01.TrialValidationError, e01.RequestCancelledError) as exc:
        print(json.dumps({"error": type(exc).__name__, "message": str(exc)}, indent=2), file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
