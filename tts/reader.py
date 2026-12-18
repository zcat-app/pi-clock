"""Tap-to-read engine: piper (Czech kasandra + English amy) behind a
single-worker scheduler with a content-addressed disk WAV cache.

Rules:
- one piper process at a time (peak ~215 MB on the Pi)
- pregen(text, lang, slot=...): cache-only background job coalesced by slot
- play(text): foreground playback; promotes matching in-flight background
  synthesis without restart, otherwise preempts unrelated background work
- stop_playback(): cancels foreground speech only, leaving background warming intact
- stop() / set_enabled(False): cancels all foreground and background work
"""
import hashlib
import itertools
import logging
import os
import re
import subprocess
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VENDOR = os.path.join(ROOT, "vendor")
PIPER_DIR = os.path.join(VENDOR, "piper-current")
if not os.path.isdir(PIPER_DIR):  # existing installations
    PIPER_DIR = os.path.join(VENDOR, "piper")
PIPER = os.path.join(PIPER_DIR, "piper")
ESPEAK = os.path.join(PIPER_DIR, "espeak-ng-data")
VOICES = {
    "cs": os.path.join(VENDOR, "voices", "kasandra.onnx"),
    "en": os.path.join(VENDOR, "voices", "en_US-amy-medium.onnx"),
}
CACHE = os.path.join(ROOT, "state", "tts")
CACHE_CAP = 200 * 1024 * 1024  # prune LRU beyond this
BG_RETRY_BASE = 30.0           # initial monotonic cooldown after bg failure/timeout
BG_RETRY_MAX = 600.0           # upper bound on exponential bg retry cooldown
BG_COOLDOWN_MAX_KEYS = 256     # bound retained per-key cooldown state
HIT_TIME_MAX_KEYS = 512        # bound in-memory cache-hit recency map


def _split_sentences(text, max_parts=3, min_len=15):
    """Split into sentence-ish clauses for pipelined playback. Very short
    fragments are merged into their neighbour (not worth a pipeline)."""
    parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+", text) if p.strip()]
    out = []
    for p in parts:
        if out and (len(p) < min_len or len(out[-1]) < min_len):
            out[-1] = out[-1] + " " + p
        else:
            out.append(p)
    if len(out) > max_parts:
        out[max_parts - 1:] = [" ".join(out[max_parts - 1:])]
    return out


class _QueueWaiter:
    """Backwards-compatible join() adapter for callers awaiting reader idle."""

    def __init__(self, reader):
        self._reader = reader

    def join(self):
        self._reader.wait_idle()


class Reader:
    def __init__(self):
        self.enabled = True
        self.lang = "cs"
        self._clock = None
        self._seq = itertools.count()  # FIFO within a priority level
        self._pin_seq = itertools.count()  # recency order for active slot pins
        # priorities: 0 = playback, 1 = pregen for the ACTIVE language,
        # 2 = pregen for the secondary language (runs only when nothing
        # more important is queued — never blocks, never starves primary)
        self.PRI_PLAY, self.PRI_PRIMARY, self.PRI_SECONDARY = 0, 1, 2
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._fg_gen = 0
        self._fg_req = None           # pending foreground request
        self._bg_slots = {}           # slot -> {"seq", "text", "lang", "key", "slot"}
        self._slot_wanted = {}        # slot -> latest desired audio key (for valid preemption retries)
        self._slot_pins = {}          # slot -> {"lang", "key", "paths": frozenset, "seq"}
        self._bg_cooldowns = {}       # audio key -> {"failures", "until", "updated"}
        self._hit_times = {}          # wav path -> in-memory last-hit wall time
        self._pruning_newest = None   # newly published wav protected last during _prune_cache
        self._running_job = None      # active worker job dict
        self._current = None          # foreground text being generated/played
        self._state = None            # None | 'pending' | 'gen' | 'play'
        self._aplay = None
        self._piper = None
        self.pane_id = None           # pane that initiated current playback
        self._t0 = 0.0                # when the current foreground job started
        self.stats = {
            "starts": 0,
            "published": 0,
            "promoted": 0,
            "cache_hits": 0,
            "cancelled": 0,
            "failed": 0,
            "timeouts": 0,
            "cooldown_skips": 0,
        }
        self.q = _QueueWaiter(self)
        threading.Thread(target=self._worker, daemon=True).start()

    @staticmethod
    def _kill_proc(proc):
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass

    @classmethod
    def _terminate_and_reap(cls, proc):
        """Ensure a live subprocess is killed and reaped before cleanup."""
        if proc is None or proc.poll() is not None:
            return
        cls._kill_proc(proc)
        stdin = getattr(proc, "stdin", None)
        if stdin is not None:
            try:
                stdin.close()
            except Exception:
                pass
        try:
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.communicate()
            except Exception:
                pass

    def _stop_all_locked(self, reason):
        self._fg_gen += 1
        self._fg_req = None
        self._bg_slots.clear()
        self._slot_wanted.clear()
        self._slot_pins.clear()
        self._current = None
        self._state = None
        self._t0 = 0.0
        self.pane_id = None
        if self._running_job is not None:
            self._running_job["promotable"] = False
            self._running_job["killed"] = True
            self._running_job["cancel_reason"] = reason
        self._kill_proc(self._piper)
        self._kill_proc(self._aplay)
        self._cond.notify_all()

    # -- config -----------------------------------------------------------
    def set_enabled(self, on):
        with self._cond:
            self.enabled = bool(on)
            if not self.enabled:
                self._stop_all_locked("sound_off")

    def _drop_pending_other_langs_locked(self, keep):
        """Drop pending background jobs, wanted entries, and pins for languages other than keep."""
        changed = False
        for s in [k for k, v in self._bg_slots.items() if v["lang"] != keep]:
            self._bg_slots.pop(s, None)
            changed = True
        for s in [k for k, v in self._slot_wanted.items() if v[1] != keep]:
            self._slot_wanted.pop(s, None)
        for s in [k for k, v in self._slot_pins.items() if v["lang"] != keep]:
            self._slot_pins.pop(s, None)
        return changed

    def set_lang(self, lang):
        if lang in VOICES:
            with self._cond:
                if lang != self.lang:
                    self._cancel_foreground_locked("lang_change")
                    self.lang = lang
                    self._drop_pending_other_langs_locked(lang)
                    self._cond.notify_all()

    def drop_pending_other_langs(self, lang=None):
        """Drop pending background jobs and pins for languages other than lang."""
        with self._cond:
            keep = lang or self.lang
            if self._drop_pending_other_langs_locked(keep):
                self._cond.notify_all()

    def available(self, lang=None):
        return os.path.isfile(PIPER) and os.path.isfile(VOICES.get(lang or self.lang, ""))

    def _voice_available(self, lang):
        if lang == self.lang:
            return self.available()
        try:
            return self.available(lang)
        except TypeError:
            return self.available()

    # -- cache ------------------------------------------------------------
    def _audio_key(self, text, lang):
        voice = os.path.basename(VOICES.get(lang, "?"))  # voice in key: no mixing
        return (voice, lang, text)

    def _wav(self, text, lang):
        voice, lang, text = self._audio_key(text, lang)
        h = hashlib.sha1(f"{voice}|{lang}|{text}".encode()).hexdigest()
        return os.path.join(CACHE, f"{h}.wav")

    def _now(self):
        return self._clock() if self._clock is not None else time.monotonic()

    def _in_cooldown_locked(self, key, now=None):
        entry = self._bg_cooldowns.get(key)
        if entry is None:
            return False
        if now is None:
            now = self._now()
        return now < entry["until"]

    def _record_cooldown_locked(self, key):
        now = self._now()
        prev = self._bg_cooldowns.get(key)
        failures = (prev["failures"] + 1) if prev is not None else 1
        delay = min(BG_RETRY_MAX, BG_RETRY_BASE * (2 ** min(failures - 1, 20)))
        self._bg_cooldowns[key] = {
            "failures": failures,
            "until": now + delay,
            "updated": now,
        }
        if len(self._bg_cooldowns) > BG_COOLDOWN_MAX_KEYS:
            expired = [k for k, v in self._bg_cooldowns.items() if v["until"] <= now and k != key]
            expired.sort(key=lambda k: self._bg_cooldowns[k]["updated"])
            for k in expired:
                if len(self._bg_cooldowns) <= BG_COOLDOWN_MAX_KEYS:
                    break
                self._bg_cooldowns.pop(k, None)
            if len(self._bg_cooldowns) > BG_COOLDOWN_MAX_KEYS:
                oldest = sorted(
                    (k for k in self._bg_cooldowns if k != key),
                    key=lambda k: self._bg_cooldowns[k]["updated"],
                )
                for k in oldest:
                    if len(self._bg_cooldowns) <= BG_COOLDOWN_MAX_KEYS:
                        break
                    self._bg_cooldowns.pop(k, None)

    def _clear_cooldown_locked(self, key):
        self._bg_cooldowns.pop(key, None)

    def _record_hit_time_locked(self, wav):
        self._hit_times[wav] = time.time()
        if len(self._hit_times) > HIT_TIME_MAX_KEYS:
            oldest = min(self._hit_times, key=self._hit_times.get)
            self._hit_times.pop(oldest, None)

    def _pin_slot_locked(self, slot_key, lang, key, paths):
        self._slot_pins[slot_key] = {
            "lang": lang,
            "key": key,
            "paths": frozenset(paths),
            "seq": next(self._pin_seq),
        }

    def _clear_slot_locked(self, slot_key, release_pin=True):
        removed = self._bg_slots.pop(slot_key, None) is not None
        self._slot_wanted.pop(slot_key, None)
        if release_pin:
            self._slot_pins.pop(slot_key, None)
        if removed:
            self._cond.notify_all()

    def _release_failed_slot_pins_locked(self, job):
        for s in job["slots"]:
            pin = self._slot_pins.get(s)
            if pin is not None and pin["key"] == job["key"]:
                self._slot_pins.pop(s, None)

    def _record_bg_failure_locked(self, job, key):
        """Record a non-cancelled background synthesis/publication failure once."""
        if job["kind"] == "bg" and not self._is_job_cancelled_locked(job):
            self._record_cooldown_locked(key)
            self._release_failed_slot_pins_locked(job)

    def _has_whole(self, text, lang=None):
        return bool(text) and os.path.exists(self._wav(text, lang or self.lang))

    def _cached_part_paths(self, text, lang=None):
        """Return cached WAV path tuple covering text (whole file preferred,
        else all split sentence parts when every part exists), or None."""
        if not text:
            return None
        lang = lang or self.lang
        whole = self._wav(text, lang)
        if os.path.exists(whole):
            return (whole,)
        parts = _split_sentences(text)
        if len(parts) > 1:
            part_wavs = tuple(self._wav(p, lang) for p in parts)
            if all(os.path.exists(w) for w in part_wavs):
                return part_wavs
        return None

    def has(self, text, lang=None):
        return self._cached_part_paths(text, lang) is not None

    def is_scheduled(self, text, lang=None, slot=None):
        """Return True if slot is already cleanly reconciled with text (pending or running)."""
        with self._cond:
            lang = lang or self.lang
            key = self._audio_key(text, lang)
            if slot is not None:
                entry = self._bg_slots.get(slot)
                if entry is not None:
                    return entry["key"] == key
                return (
                    self._slot_wanted.get(slot) == key
                    and self._running_job is not None
                    and self._running_job["kind"] == "bg"
                    and self._running_job["key"] == key
                    and self._running_job["promotable"]
                    and not self._running_job["killed"]
                )
            if (
                self._running_job is not None
                and self._running_job["kind"] == "bg"
                and self._running_job["key"] == key
                and self._running_job["promotable"]
                and not self._running_job["killed"]
            ):
                return True
            return any(entry["key"] == key for entry in self._bg_slots.values())

    def wait_idle(self, timeout=None):
        """Block until all foreground and background work has completed."""
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cond:
            while self._fg_req is not None or self._bg_slots or self._running_job is not None:
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    self._cond.wait(remaining)
                else:
                    self._cond.wait()
            return True

    # -- api -----------------------------------------------------------------
    def pregen(self, text, lang=None, active_lang=None, slot=None):
        """Cache text (no playback, no UI state), coalesced by slot.
        Active-language jobs take priority over secondary-language jobs.
        Empty, unavailable, or cooldown-suppressed updates drop obsolete
        pending work and release slot pins; cache hits drop obsolete pending
        work while keeping the slot's active summary pinned."""
        with self._cond:
            lang = lang or self.lang
            slot_key = slot if slot is not None else ("_text", lang, text)
            if not text or not self.enabled or not self._voice_available(lang):
                if slot is not None:
                    self._clear_slot_locked(slot_key, release_pin=True)
                return
            key = self._audio_key(text, lang)
            cached = self._cached_part_paths(text, lang)
            if cached is not None:
                self._clear_cooldown_locked(key)
                if slot is not None:
                    self._clear_slot_locked(slot_key, release_pin=False)
                    self._pin_slot_locked(slot_key, lang, key, cached)
                return
            if self._in_cooldown_locked(key):
                self.stats["cooldown_skips"] += 1
                if slot is not None:
                    self._clear_slot_locked(slot_key, release_pin=True)
                return
            if slot is not None:
                self._pin_slot_locked(slot_key, lang, key, (self._wav(text, lang),))
            self._slot_wanted[slot_key] = key
            existing = self._bg_slots.get(slot_key)
            if existing is not None and existing["key"] == key:
                return
            running = self._running_job
            if (
                running is not None
                and running["kind"] == "bg"
                and running["key"] == key
                and running["promotable"]
                and not running["killed"]
            ):
                running["slots"].add(slot_key)
                running["slot_seqs"].setdefault(slot_key, next(self._seq))
                if slot_key in self._bg_slots:
                    self._bg_slots.pop(slot_key, None)
                    self._cond.notify_all()
                return
            self._bg_slots[slot_key] = {
                "seq": next(self._seq),
                "text": text,
                "lang": lang,
                "key": key,
                "slot": slot_key,
            }
            self._cond.notify_all()

    def play(self, text, pane_id=None):
        with self._cond:
            if not text or not self.enabled or not self.available():
                return
            lang = self.lang
            key = self._audio_key(text, lang)
            target_pane = self.pane_id if pane_id is None else pane_id

            running = self._running_job
            if (
                running is not None
                and running["kind"] == "bg"
                and running["promotable"]
                and running["fg_gen"] is None
                and running["key"] == key
                and not running["killed"]
                and not running["preempted"]
            ):
                # Promote matching in-flight background synthesis without restarting Piper.
                self._fg_gen += 1
                running["fg_gen"] = self._fg_gen
                self._fg_req = None
                self._current = text
                self._state = "gen"
                self._t0 = self._now()
                self.pane_id = target_pane
                self.stats["promoted"] += 1
                self._cond.notify_all()
                return

            self._fg_gen += 1
            fg_gen = self._fg_gen
            self._fg_req = {
                "gen": fg_gen,
                "text": text,
                "lang": lang,
                "key": key,
                "pane_id": target_pane,
            }
            self._current = text
            self._state = "pending"
            self._t0 = self._now()
            self.pane_id = target_pane

            if running is not None and not running["killed"]:
                if running["fg_gen"] is not None:
                    running["killed"] = True
                    running["cancel_reason"] = "superseded"
                    self._kill_proc(self._piper)
                    self._kill_proc(self._aplay)
                elif running["promotable"]:
                    running["promotable"] = False
                    running["preempted"] = True
                    running["killed"] = True
                    running["cancel_reason"] = "preempted"
                    if not self.has(running["text"], running["lang"]):
                        for s in running["slots"]:
                            if self._slot_wanted.get(s) == running["key"] and s not in self._bg_slots:
                                self._bg_slots[s] = {
                                    "seq": running["slot_seqs"][s],
                                    "text": running["text"],
                                    "lang": running["lang"],
                                    "key": running["key"],
                                    "slot": s,
                                }
                    self._kill_proc(self._piper)
                    self._kill_proc(self._aplay)
            self._cond.notify_all()

    def _cancel_foreground_locked(self, reason):
        had_fg = (
            self._fg_req is not None
            or self._state is not None
            or (self._running_job is not None and self._running_job["fg_gen"] is not None)
        )
        if not had_fg:
            return
        self._fg_gen += 1
        self._fg_req = None
        self._current = None
        self._state = None
        self._t0 = 0.0
        self.pane_id = None
        if self._running_job is not None and self._running_job["fg_gen"] is not None:
            self._running_job["killed"] = True
            self._running_job["cancel_reason"] = reason
            self._kill_proc(self._piper)
            self._kill_proc(self._aplay)
        self._cond.notify_all()

    def stop_playback(self, reason="user_stop"):
        """Cancel foreground generation/playback without draining background jobs."""
        with self._cond:
            self._cancel_foreground_locked(reason)

    def stop(self, reason="stop"):
        """Cancel all foreground and background work immediately."""
        with self._cond:
            self._stop_all_locked(reason)

    def status(self):
        with self._lock:
            return self._state, self._current

    def elapsed(self):
        with self._lock:
            return self._now() - self._t0 if self._t0 else 0.0

    # -- worker -----------------------------------------------------------
    def _is_job_cancelled_locked(self, job):
        if not self.enabled or job["killed"]:
            return True
        if job["fg_gen"] is not None and job["fg_gen"] != self._fg_gen:
            return True
        return False

    def _pick_next_locked(self):
        if not self.enabled:
            return None
        if self._fg_req is not None:
            req = self._fg_req
            self._fg_req = None
            return {
                "kind": "fg",
                "fg_gen": req["gen"],
                "text": req["text"],
                "lang": req["lang"],
                "key": req["key"],
                "slots": set(),
                "slot_seqs": {},
                "promotable": False,
                "preempted": False,
                "killed": False,
                "cancel_reason": None,
            }
        now = self._now()
        for s in list(self._bg_slots):
            entry = self._bg_slots.get(s)
            if entry is None:
                continue
            if not entry["text"] or not self._voice_available(entry["lang"]):
                self._bg_slots.pop(s, None)
                if self._slot_wanted.get(s) == entry["key"]:
                    self._slot_wanted.pop(s, None)
                if self._slot_pins.get(s, {}).get("key") == entry["key"]:
                    self._slot_pins.pop(s, None)
                continue
            cached = self._cached_part_paths(entry["text"], entry["lang"])
            if cached is not None:
                self._clear_cooldown_locked(entry["key"])
                self._bg_slots.pop(s, None)
                if self._slot_wanted.get(s) == entry["key"]:
                    self._slot_wanted.pop(s, None)
                if self._slot_pins.get(s, {}).get("key") == entry["key"]:
                    self._pin_slot_locked(s, entry["lang"], entry["key"], cached)
                continue
            if self._in_cooldown_locked(entry["key"], now):
                self.stats["cooldown_skips"] += 1
                self._bg_slots.pop(s, None)
                if self._slot_wanted.get(s) == entry["key"]:
                    self._slot_wanted.pop(s, None)
                if self._slot_pins.get(s, {}).get("key") == entry["key"]:
                    self._slot_pins.pop(s, None)
                continue
        if not self._bg_slots:
            return None
        primary = [e for e in self._bg_slots.values() if e["lang"] == self.lang]
        pool = primary if primary else list(self._bg_slots.values())
        chosen = min(pool, key=lambda e: e["seq"])
        self._bg_slots.pop(chosen["slot"], None)
        return {
            "kind": "bg",
            "fg_gen": None,
            "text": chosen["text"],
            "lang": chosen["lang"],
            "key": chosen["key"],
            "slots": {chosen["slot"]},
            "slot_seqs": {chosen["slot"]: chosen["seq"]},
            "promotable": True,
            "preempted": False,
            "killed": False,
            "cancel_reason": None,
        }

    def _ensure_wav(self, text, lang, job):
        key = self._audio_key(text, lang)
        wav = self._wav(text, lang)
        if os.path.exists(wav):
            with self._cond:
                self._record_hit_time_locked(wav)
                self._clear_cooldown_locked(key)
                self.stats["cache_hits"] += 1
            return wav
        voice = VOICES.get(lang)
        if not voice or not os.path.exists(voice):
            return None
        tmp = None
        proc = None
        published = None
        reason = None
        try:
            os.makedirs(CACHE, exist_ok=True)
            tmp = f"{wav}.{next(self._seq)}.tmp"
            with self._cond:
                if self._is_job_cancelled_locked(job):
                    self.stats["cancelled"] += 1
                    logging.info("Speech job skipped (%s, kind=%s)",
                                 job["cancel_reason"] or "cancelled", job["kind"])
                    return None
                if job["fg_gen"] is not None:
                    self._state = "gen"
                proc = subprocess.Popen(
                    [PIPER, "--espeak_data", ESPEAK, "-m", voice, "-f", tmp],
                    stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                self._piper = proc
                self.stats["starts"] += 1
            try:
                proc.communicate(text.encode(), timeout=120)
            except subprocess.TimeoutExpired:
                with self._cond:
                    self._record_bg_failure_locked(job, key)
                    job["promotable"] = False
                    job["killed"] = True
                    job["cancel_reason"] = "timeout"
                    self.stats["timeouts"] += 1
                self._terminate_and_reap(proc)
                logging.warning("Piper synthesis timed out (lang=%s, kind=%s)", lang, job["kind"])
                return None

            with self._cond:
                was_cancelled = self._is_job_cancelled_locked(job)
                reason = job["cancel_reason"]
                if was_cancelled:
                    job["promotable"] = False
                    self.stats["cancelled"] += 1
                    published = False
                elif proc.returncode == 0 and os.path.exists(tmp):
                    os.replace(tmp, wav)
                    self._clear_cooldown_locked(key)
                    self.stats["published"] += 1
                    for s in [k for k, v in self._bg_slots.items() if v["key"] == key]:
                        self._bg_slots.pop(s, None)
                    for s in [k for k, v in self._slot_wanted.items() if v == key]:
                        self._slot_wanted.pop(s, None)
                    published = True
                else:
                    job["promotable"] = False
                    self.stats["failed"] += 1
                    self._record_bg_failure_locked(job, key)
                    published = None
        except (OSError, ValueError):
            with self._cond:
                if self._is_job_cancelled_locked(job):
                    job["promotable"] = False
                    self.stats["cancelled"] += 1
                    reason = job["cancel_reason"]
                    cancelled = True
                else:
                    job["promotable"] = False
                    self._record_bg_failure_locked(job, key)
                    cancelled = False
            if cancelled:
                logging.info("Piper synthesis cancelled (%s, kind=%s)",
                             reason or "cancelled", job["kind"])
                return None
            raise
        finally:
            self._terminate_and_reap(proc)
            with self._cond:
                if proc is not None and self._piper is proc:
                    self._piper = None
            if tmp is not None and os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

        if published is False:
            logging.info("Piper synthesis cancelled (%s, rc=%s, kind=%s)",
                         reason or "cancelled", proc.returncode, job["kind"])
            return None
        if published is True:
            with self._lock:
                self._pruning_newest = wav
            try:
                self._prune_cache()
            finally:
                with self._lock:
                    if self._pruning_newest == wav:
                        self._pruning_newest = None
            return wav
        logging.warning("Piper synthesis failed (rc=%s, lang=%s, kind=%s)",
                        proc.returncode, lang, job["kind"])
        return None

    def _wait_aplay(self, proc):
        if proc is None:
            return
        try:
            proc.wait()
        finally:
            self._terminate_and_reap(proc)
            with self._cond:
                if self._aplay is proc:
                    self._aplay = None

    def _start_aplay(self, wav, job):
        with self._cond:
            if self._is_job_cancelled_locked(job):
                return None
            self._state = "play"
            proc = subprocess.Popen(
                ["aplay", "-q", wav],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self._aplay = proc
            return proc

    def _play(self, job):
        text, lang = job["text"], job["lang"]
        parts = [text] if self._has_whole(text, lang) else _split_sentences(text)
        prev_aplay = None
        last_idx = len(parts) - 1
        try:
            for idx, part in enumerate(parts):
                wav = self._ensure_wav(part, lang, job)
                if not wav:
                    return
                if idx == last_idx:
                    with self._cond:
                        self._clear_cooldown_locked(job["key"])
                if prev_aplay is not None:
                    self._wait_aplay(prev_aplay)
                    prev_aplay = None
                prev_aplay = self._start_aplay(wav, job)
                if prev_aplay is None:
                    return
            if prev_aplay is not None:
                self._wait_aplay(prev_aplay)
                prev_aplay = None
        finally:
            if prev_aplay is not None:
                self._wait_aplay(prev_aplay)

    def _run_bg(self, job):
        cached = self._cached_part_paths(job["text"], job["lang"])
        if cached is not None:
            with self._cond:
                self._clear_cooldown_locked(job["key"])
                self.stats["cache_hits"] += 1
            wavs = cached
        else:
            wav = self._ensure_wav(job["text"], job["lang"], job)
            wavs = (wav,) if wav is not None else None
        with self._cond:
            # Atomically close the promotion window with the playback decision (SP-01).
            job["promotable"] = False
            promoted_active = (
                wavs is not None
                and job["fg_gen"] is not None
                and job["fg_gen"] == self._fg_gen
                and self.enabled
                and not job["killed"]
            )
        if promoted_active:
            for wav in wavs:
                aplay = self._start_aplay(wav, job)
                if aplay is None:
                    break
                self._wait_aplay(aplay)

    def _worker(self):
        while True:
            with self._cond:
                job = self._pick_next_locked()
                while job is None:
                    self._cond.notify_all()
                    self._cond.wait()
                    job = self._pick_next_locked()
                self._running_job = job
            try:
                if job["kind"] == "fg":
                    self._play(job)
                else:
                    self._run_bg(job)
            except (OSError, ValueError) as exc:
                with self._cond:
                    job["promotable"] = False
                    self.stats["failed"] += 1
                logging.warning("Speech job failed: %s", exc)
            finally:
                with self._cond:
                    job["promotable"] = False
                    aplay = self._aplay
                if aplay is not None:
                    self._wait_aplay(aplay)
                with self._cond:
                    if not job["preempted"]:
                        for s in job["slots"]:
                            if self._slot_wanted.get(s) == job["key"]:
                                self._slot_wanted.pop(s, None)
                    if job["fg_gen"] is not None and job["fg_gen"] == self._fg_gen:
                        self._current = None
                        self._state = None
                        self._t0 = 0.0
                        self.pane_id = None
                    if self._running_job is job:
                        self._running_job = None
                    self._cond.notify_all()

    def _prune_cache(self):
        """Keep the WAV cache under CACHE_CAP.
        Prefer keeping current active slot summaries (even on cache hits),
        evicting oldest unpinned files first, then oldest pinned files while
        protecting the newest file last to maintain the hard cap."""
        try:
            with self._lock:
                pinned_paths = {}
                for pin in self._slot_pins.values():
                    seq = pin["seq"]
                    for p in pin["paths"]:
                        prev = pinned_paths.get(p)
                        if prev is None or seq > prev:
                            pinned_paths[p] = seq
                newest = self._pruning_newest
                hit_times = dict(self._hit_times)

            entries = []
            total = 0
            for name in os.listdir(CACHE):
                if not name.endswith(".wav"):
                    continue
                path = os.path.join(CACHE, name)
                try:
                    st = os.stat(path)
                except OSError:
                    continue
                total += st.st_size
                entries.append((path, st.st_size, st.st_mtime))
            if total <= CACHE_CAP:
                return

            def sort_key(item):
                path, _size, mtime = item
                pin_seq = pinned_paths.get(path)
                is_newest = (newest is not None and path == newest)
                eff_mtime = max(mtime, hit_times.get(path, 0.0))
                return (
                    1 if (pin_seq is not None or is_newest) else 0,
                    1 if is_newest else 0,
                    pin_seq if pin_seq is not None else 0,
                    eff_mtime,
                )

            entries.sort(key=sort_key)
            removed = []
            for path, size, _mtime in entries:
                if total <= CACHE_CAP:
                    break
                try:
                    os.remove(path)
                except FileNotFoundError:
                    total -= size
                    removed.append(path)
                    continue
                except OSError:
                    continue
                total -= size
                removed.append(path)
            if removed:
                with self._lock:
                    for path in removed:
                        self._hit_times.pop(path, None)
        except OSError:
            pass
