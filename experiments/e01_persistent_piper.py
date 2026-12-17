"""E01 — Isolated persistent Piper benchmark and lifecycle harness.

Compares the deployed R01 short-lived Piper pipeline against a single resident
``piper --json-input`` worker using per-request WAV paths and verified stdout
completion boundaries.

Guarantees:
- Opt-in and isolated: never imported by production code; production files stay
  unchanged relative to deployed R01 (8e74301).
- Stdlib-only runtime harness (using R01 pane/text/reader modules for synthetic
  fixture texts and isolated deployed Reader control).
- No audible playback and no writes to production cache or state paths.
- Safe path ownership (strict trial IDs, symlink/cache-root rejection, fresh
  per-invocation TemporaryDirectory scratch trees).
- Comparable player-ready timing boundaries excluding offline WAV inspection.
- Active thermal & live-Piper coexistence guards before every load and during
  synthesis, flagging contaminated trials instead of summarizing them.
"""

from __future__ import annotations

import argparse
import array
import collections
import datetime as dt
import hashlib
import json
import math
import os
import platform
import queue
import re
import resource
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path
from zoneinfo import ZoneInfo

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ.setdefault("SDL_AUDIODRIVER", "dummy")

from app.panes import HealthPane, PidPane, WeatherPane
from tts import reader as reader_mod
from tts import texts as texts_mod

REPO_ROOT = Path(__file__).resolve().parent.parent
PRAGUE = ZoneInfo("Europe/Prague")
DEFAULT_CASES = ("weather_ok", "weather_stale", "departures", "alerts", "health_down")
EXTENDED_CASES = DEFAULT_CASES + ("departures_cancel", "alerts_partial", "health_ok")
LIFECYCLE_CHECKS = ("repeated", "different", "cancel", "crash", "switch", "idle")
_TRIAL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")


class GuardError(RuntimeError):
    """Raised when a thermal or live-Piper safety guard blocks or interrupts work."""

    def __init__(self, kind: str, message: str, exit_code: int, details: dict | None = None):
        super().__init__(message)
        self.kind = kind
        self.exit_code = exit_code
        self.details = details or {}


class CliContractError(RuntimeError):
    """Raised when the installed Piper CLI violates expected --json-input framing."""


class WorkerCrashedError(RuntimeError):
    """Raised when a Piper child process exits unexpectedly."""

    def __init__(self, message: str, returncode: int | None = None, stderr_tail: list[str] | None = None):
        super().__init__(message)
        self.returncode = returncode
        self.stderr_tail = stderr_tail or []


class RequestCancelledError(RuntimeError):
    """Raised when an in-flight synthesis request is cancelled."""


class TrialValidationError(RuntimeError):
    """Raised when a completed measurement fails output/contract validation."""


# ---------------------------------------------------------------------------
# Path safety, hashing, and atomic I/O (E01-01)
# ---------------------------------------------------------------------------

def validate_trial_id(trial_id: str) -> str:
    """Allow only safe single-component trial identifiers (no separators or '..')."""
    if not isinstance(trial_id, str) or not _TRIAL_ID_RE.match(trial_id) or ".." in trial_id:
        raise ValueError(f"Unsafe trial_id {trial_id!r}; expected [A-Za-z0-9][A-Za-z0-9._-]{{0,79}} without '..'")
    return trial_id


def _is_same_or_descendant(path_a: str, path_b: str) -> bool:
    try:
        return os.path.commonpath([path_a, path_b]) == path_b
    except ValueError:
        return False


def _ensure_no_symlink_escape(root_real: str, target: Path) -> Path:
    """Verify no component under root is a symlink escaping root_real."""
    cur = Path(root_real)
    rel = target.relative_to(cur)
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"Symlink path component rejected under output root: {cur}")
    resolved = os.path.realpath(str(target))
    if not _is_same_or_descendant(resolved, root_real):
        raise ValueError(f"Path escapes output root: {target} -> {resolved}")
    return target


def guard_out_dir(out_dir: str | Path) -> Path:
    """Validate --out-dir cannot overlap production state/cache roots or symlink escapes."""
    raw = Path(out_dir)
    # Reject symlinks along existing path components pointing into forbidden roots.
    resolved = os.path.realpath(str(raw))
    prod_cache = os.path.realpath(reader_mod.CACHE)
    prod_state = os.path.realpath(os.path.join(reader_mod.ROOT, "state"))
    for forbidden in (prod_cache, prod_state):
        if _is_same_or_descendant(resolved, forbidden) or _is_same_or_descendant(forbidden, resolved):
            raise ValueError(f"Refusing output directory overlapping production state/cache: {raw} ({resolved})")
    return Path(resolved)


def safe_child_path(out_root: Path, *parts: str) -> Path:
    """Build a strictly contained child path under out_root with no symlink escape."""
    root_real = os.path.realpath(str(out_root))
    target = Path(root_real)
    for part in parts:
        if not part or part in (".", "..") or "/" in part or "\\" in part or os.path.isabs(part):
            raise ValueError(f"Unsafe path component: {part!r}")
        target = target / part
    return _ensure_no_symlink_escape(root_real, target)


def reject_symlink_path(path: str | Path, base_dir: Path | None = None) -> Path:
    """Reject symlink leaf or intermediate path components without following them."""
    p = Path(os.path.abspath(str(path)))
    if p.is_symlink():
        raise ValueError(f"Refusing symlink target path: {p}")
    if base_dir is not None:
        base_real = os.path.realpath(str(base_dir))
        try:
            rel = p.relative_to(Path(base_real))
        except ValueError as exc:
            raise ValueError(f"Path {p} is outside {base_real}") from exc
        cur = Path(base_real)
        for part in rel.parts:
            cur = cur / part
            if cur.is_symlink():
                raise ValueError(f"Refusing symlink component: {cur}")
        resolved = os.path.realpath(str(p))
        if not _is_same_or_descendant(resolved, base_real):
            raise ValueError(f"Resolved path escapes {base_real}: {resolved}")
    else:
        for parent in p.parents:
            if parent.is_symlink():
                raise ValueError(f"Refusing symlink ancestor: {parent}")
    return p


def safe_copy_new_file(src: str | Path, dst: str | Path, base_dir: Path | None = None) -> Path:
    """Copy src to a brand-new dst without ever following a preexisting symlink."""
    dst_p = reject_symlink_path(dst, base_dir=base_dir)
    dst_p.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(dst_p), flags, 0o644)
    try:
        with os.fdopen(fd, "wb") as out_fh, open(src, "rb") as in_fh:
            shutil.copyfileobj(in_fh, out_fh)
    except Exception:
        try:
            os.unlink(str(dst_p))
        except OSError:
            pass
        raise
    return dst_p


def make_attempt_samples_dir(out_root: Path, prefix: str) -> Path:
    """Create a fresh unique sample directory for one attempt under out_root/samples."""
    samples_root = safe_child_path(out_root, "samples")
    samples_root.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=f"{prefix}_", dir=str(samples_root)))


def sha256_file(path: str | Path) -> str | None:
    p = Path(path)
    if not p.is_file():
        return None
    h = hashlib.sha256()
    with p.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_json(obj) -> str:
    encoded = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    text = json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    with tmp.open("w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# WAV validation, /proc telemetry, and child accounting (pure stdlib)
# ---------------------------------------------------------------------------

def inspect_wav(path: str | Path) -> dict:
    """Validate WAV integrity offline and compute duration, hash, and PCM stats."""
    p = Path(path)
    if not p.is_file():
        raise CliContractError(f"WAV file missing: {p}")
    size_bytes = p.stat().st_size
    if size_bytes < 44:
        raise CliContractError(f"WAV file truncated ({size_bytes} bytes): {p}")
    try:
        with wave.open(str(p), "rb") as wf:
            channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            framerate = wf.getframerate()
            nframes = wf.getnframes()
            raw = wf.readframes(nframes)
    except wave.Error as exc:
        raise CliContractError(f"Invalid WAV file {p}: {exc}") from exc
    if framerate <= 0 or nframes <= 0 or channels <= 0:
        raise CliContractError(f"Empty WAV stream in {p} (frames={nframes}, rate={framerate})")
    expected_pcm_bytes = nframes * channels * sampwidth
    if len(raw) < expected_pcm_bytes:
        raise CliContractError(f"Truncated PCM in {p}: expected {expected_pcm_bytes}, got {len(raw)}")
    peak = 0
    rms = 0.0
    if sampwidth == 2 and raw:
        samples = array.array("h")
        samples.frombytes(raw[: expected_pcm_bytes - (expected_pcm_bytes % 2)])
        if sys.byteorder != "little":
            samples.byteswap()
        if samples:
            peak = max(abs(min(samples)), abs(max(samples)))
            rms = math.sqrt(sum(s * s for s in samples) / len(samples))
    elif sampwidth == 1 and raw:
        peak = max(abs(b - 128) for b in raw)
        rms = math.sqrt(sum((b - 128) ** 2 for b in raw) / len(raw))
    return {
        "path": str(p),
        "sha256": sha256_file(p),
        "size_bytes": size_bytes,
        "channels": channels,
        "sampwidth": sampwidth,
        "framerate": framerate,
        "nframes": nframes,
        "duration_s": round(nframes / float(framerate), 4),
        "peak_pcm": int(peak),
        "rms_pcm": round(rms, 2),
        "non_silent": bool(peak > 0),
    }


def read_proc_stat(pid: int) -> dict | None:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return None
    end = raw.rfind(")")
    if end == -1:
        return None
    fields = raw[end + 2 :].split()
    if len(fields) < 13:
        return None
    hz = os.sysconf("SC_CLK_TCK")
    utime = int(fields[11]) / float(hz)
    stime = int(fields[12]) / float(hz)
    return {"utime_s": utime, "stime_s": stime, "cpu_s": utime + stime}


def read_proc_memory_kib(pid: int) -> dict | None:
    try:
        raw = Path(f"/proc/{pid}/status").read_text(encoding="utf-8")
    except OSError:
        return None
    out = {}
    for line in raw.splitlines():
        if line.startswith(("VmRSS:", "VmHWM:", "VmSize:")):
            parts = line.split()
            if len(parts) >= 2:
                try:
                    out[parts[0].rstrip(":")] = int(parts[1])
                except ValueError:
                    pass
    return out or None


def read_system_telemetry() -> dict:
    temp_c = None
    for candidate in (
        Path("/sys/class/thermal/thermal_zone0/temp"),
        Path("/sys/devices/virtual/thermal/thermal_zone0/temp"),
    ):
        try:
            temp_c = round(int(candidate.read_text(encoding="utf-8").strip()) / 1000.0, 2)
            break
        except (OSError, ValueError):
            pass

    cpu_mhz = None
    try:
        khz = int(
            Path("/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq")
            .read_text(encoding="utf-8")
            .strip()
        )
        cpu_mhz = round(khz / 1000.0, 1)
    except (OSError, ValueError):
        pass

    throttled_hex = None
    throttled_active = False
    vcgencmd = shutil.which("vcgencmd")
    if vcgencmd:
        try:
            res = subprocess.run([vcgencmd, "get_throttled"], capture_output=True, text=True, timeout=3, check=False)
            if res.returncode == 0 and "=" in res.stdout:
                throttled_hex = res.stdout.strip().split("=", 1)[1].strip()
                throttled_active = bool(int(throttled_hex, 16) & 0xF)
        except (OSError, ValueError, subprocess.SubprocessError):
            pass

    mem_avail_kib = None
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemAvailable:"):
                mem_avail_kib = int(line.split()[1])
                break
    except (OSError, ValueError):
        pass

    loadavg = None
    try:
        loadavg = [round(x, 2) for x in os.getloadavg()]
    except OSError:
        pass

    return {
        "timestamp_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "temp_c": temp_c,
        "cpu_mhz": cpu_mhz,
        "throttled_hex": throttled_hex,
        "throttled_active": throttled_active,
        "mem_available_kib": mem_avail_kib,
        "loadavg": loadavg,
    }


def _external_process(proc_root: Path, pid: int, roots: set[int]) -> bool:
    """Follow a matched process to its owner without a stale second PID list."""
    seen = set()
    while pid > 0 and pid not in seen:
        if pid in roots:
            return False
        seen.add(pid)
        try:
            # The command name in parentheses can contain spaces and ')'.
            raw = (proc_root / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
            pid = int(raw.rsplit(")", 1)[1].split()[1])
        except (FileNotFoundError, ProcessLookupError):
            # A reaped candidate is no longer competing. A missing ancestor
            # alone cannot establish ownership of a still-running candidate.
            return len(seen) > 1
        except (OSError, ValueError, IndexError):
            return True
    return True


def find_external_piper_pids(exclude_pids: set[int] | None = None, piper_name: str = "piper") -> list[dict]:
    """Detect any running external piper processes via /proc (excluding our own tree)."""
    roots = set(exclude_pids or ()) | {os.getpid()}
    found = []
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return found
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid in roots:
            continue
        try:
            comm = (entry / "comm").read_text(encoding="utf-8", errors="replace").strip()
            cmdline_raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        argv = [part.decode("utf-8", errors="replace") for part in cmdline_raw.split(b"\x00") if part]
        exe_base = os.path.basename(argv[0]) if argv else ""
        if (comm == piper_name or exe_base == piper_name) and _external_process(proc_root, pid, roots):
            found.append({"pid": pid, "comm": comm, "exe": argv[0] if argv else comm})
    return found


def wait_with_rusage(proc: subprocess.Popen, timeout: float | None = None) -> tuple[int, dict]:
    """Reap a child process via os.wait4 and return (returncode, rusage_dict)."""
    if proc.returncode is not None:
        return proc.returncode, {}
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        try:
            wpid, status, rusage = os.wait4(proc.pid, os.WNOHANG)
        except ChildProcessError:
            rc = proc.poll()
            return (rc if rc is not None else -1), {}
        if wpid == proc.pid:
            rc = os.waitstatus_to_exitcode(status)
            proc.returncode = rc
            return rc, {
                "ru_utime_s": round(rusage.ru_utime, 6),
                "ru_stime_s": round(rusage.ru_stime, 6),
                "ru_cpu_s": round(rusage.ru_utime + rusage.ru_stime, 6),
                "ru_maxrss_kib": int(rusage.ru_maxrss),
            }
        if deadline is not None and time.monotonic() >= deadline:
            raise subprocess.TimeoutExpired(proc.args, timeout)
        time.sleep(0.005)


class _ProcSampler:
    """Polls /proc/<pid>/status & /proc/<pid>/stat while a child runs."""

    def __init__(self, pid: int, interval_s: float = 0.025):
        self.pid = pid
        self.interval_s = interval_s
        self._stop = threading.Event()
        self.peak_rss_kib = 0
        self.peak_hwm_kib = 0
        self.last_rss_kib = 0
        self.last_stat: dict | None = None
        self.samples = 0
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._sample_once()
        self._thread.start()

    def _sample_once(self) -> None:
        mem = read_proc_memory_kib(self.pid)
        if mem:
            rss = mem.get("VmRSS", 0)
            hwm = mem.get("VmHWM", 0)
            self.last_rss_kib = rss
            if rss > self.peak_rss_kib:
                self.peak_rss_kib = rss
            if hwm > self.peak_hwm_kib:
                self.peak_hwm_kib = hwm
            self.samples += 1
        st = read_proc_stat(self.pid)
        if st:
            self.last_stat = st

    def _run(self) -> None:
        while not self._stop.wait(self.interval_s):
            self._sample_once()

    def stop(self) -> dict:
        self._sample_once()
        self._stop.set()
        self._thread.join(timeout=1.0)
        return {
            "samples": self.samples,
            "last_rss_kib": self.last_rss_kib,
            "peak_rss_kib": max(self.peak_rss_kib, self.peak_hwm_kib),
            "peak_vmhwm_kib": self.peak_hwm_kib,
            "last_stat": self.last_stat,
        }


# ---------------------------------------------------------------------------
# Continuous thermal & live-Piper coexistence guard (E01-05)
# ---------------------------------------------------------------------------

class CoexistenceGuard:
    """Checks thermal and live-Piper coexistence before EVERY load and during synthesis."""

    def __init__(
        self,
        *,
        max_temp_c: float | None = 75.0,
        max_cooldown_wait_s: float = 180.0,
        check_live_piper: bool = True,
        wait_live_piper_s: float = 30.0,
        piper_name: str = "piper",
        monitor_interval_s: float = 0.2,
        telemetry_fn=read_system_telemetry,
        live_piper_fn=find_external_piper_pids,
        sleep_fn=time.sleep,
    ):
        self.max_temp_c = max_temp_c
        self.max_cooldown_wait_s = max_cooldown_wait_s
        self.check_live_piper = check_live_piper
        self.wait_live_piper_s = wait_live_piper_s
        self.piper_name = piper_name
        self.monitor_interval_s = monitor_interval_s
        self.telemetry_fn = telemetry_fn
        self.live_piper_fn = live_piper_fn
        self.sleep_fn = sleep_fn

    def check_before_load(self, exclude_pids: set[int] | None = None) -> dict:
        """Loop until BOTH thermal and live-Piper conditions are simultaneously clear."""
        thermal_t0: float | None = None
        piper_t0: float | None = None
        waited_thermal_s = 0.0
        waited_piper_s = 0.0
        while True:
            telem = self.telemetry_fn()
            too_hot = self.max_temp_c is not None and telem.get("temp_c") is not None and telem["temp_c"] > self.max_temp_c
            throttled = self.max_temp_c is not None and bool(telem.get("throttled_active"))
            if too_hot or throttled:
                if thermal_t0 is None:
                    thermal_t0 = time.monotonic()
                waited_thermal_s = time.monotonic() - thermal_t0
                if waited_thermal_s >= self.max_cooldown_wait_s:
                    raise GuardError(
                        "thermal",
                        f"Thermal guard tripped: temp={telem.get('temp_c')}C (limit {self.max_temp_c}C), "
                        f"throttled={telem.get('throttled_hex')}",
                        exit_code=2,
                        details={"telemetry": telem, "waited_s": round(waited_thermal_s, 2)},
                    )
                self.sleep_fn(min(5.0, max(0.05, self.max_cooldown_wait_s - waited_thermal_s)))
                continue

            if self.check_live_piper:
                ext = self.live_piper_fn(exclude_pids=exclude_pids, piper_name=self.piper_name)
                if ext:
                    if piper_t0 is None:
                        piper_t0 = time.monotonic()
                    waited_piper_s = time.monotonic() - piper_t0
                    if waited_piper_s >= self.wait_live_piper_s:
                        raise GuardError(
                            "live_piper",
                            f"External piper process active after {waited_piper_s:.1f}s: {ext}",
                            exit_code=3,
                            details={"external_piper": ext, "waited_s": round(waited_piper_s, 2)},
                        )
                    self.sleep_fn(min(1.0, max(0.05, self.wait_live_piper_s - waited_piper_s)))
                    continue

            return {
                "waited_thermal_s": round(waited_thermal_s, 3),
                "waited_live_piper_s": round(waited_piper_s, 3),
                "telemetry": telem,
            }

    def start_monitor(self, owned_pids_fn, on_trip) -> "_GuardMonitor":
        """Start monitoring for mid-run external piper or thermal cap activation."""
        mon = _GuardMonitor(self, owned_pids_fn, on_trip)
        mon.start()
        return mon

    def session(self, owned_pids_fn, on_trip) -> "_GuardSession":
        """Context manager running one lightweight monitor across an entire residency."""
        return _GuardSession(self, owned_pids_fn, on_trip)


class _GuardSession:
    def __init__(self, guard: CoexistenceGuard | None, owned_pids_fn, on_trip):
        self._guard = guard
        self._owned_pids_fn = owned_pids_fn
        self._on_trip = on_trip
        self.monitor: _GuardMonitor | None = None

    def __enter__(self) -> "_GuardSession":
        if self._guard is not None:
            self.monitor = self._guard.start_monitor(self._owned_pids_fn, self._on_trip)
        return self

    def raise_if_tripped(self) -> None:
        if self.monitor is not None and self.monitor.tripped_error is not None:
            raise self.monitor.tripped_error

    def __exit__(self, exc_type, exc, tb) -> bool:
        if self.monitor is not None:
            tripped = self.monitor.stop()
            if tripped is not None and exc is None:
                raise tripped
        return False


class _GuardMonitor:
    def __init__(self, guard: CoexistenceGuard, owned_pids_fn, on_trip):
        self._guard = guard
        self._owned_pids_fn = owned_pids_fn
        self._on_trip = on_trip
        self._stop = threading.Event()
        self.tripped_error: GuardError | None = None
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def _run(self) -> None:
        initial = self._guard.telemetry_fn()
        initial_throttled = bool(initial.get("throttled_active"))
        initial_mhz = initial.get("cpu_mhz")
        tick = 0
        # Check external piper every tick; throttle thermal/vcgencmd polls to avoid contention.
        therm_every = max(1, int(round(0.8 / max(0.05, self._guard.monitor_interval_s))))
        if self._guard.telemetry_fn is not read_system_telemetry:
            therm_every = 1
        while not self._stop.wait(self._guard.monitor_interval_s):
            tick += 1
            if self._guard.check_live_piper:
                ext = self._guard.live_piper_fn(
                    exclude_pids=self._owned_pids_fn(),
                    piper_name=self._guard.piper_name,
                )
                if ext:
                    self.tripped_error = GuardError(
                        "live_piper_mid_run",
                        f"External piper started during benchmark: {ext}",
                        exit_code=3,
                        details={"external_piper": ext, "telemetry": self._guard.telemetry_fn()},
                    )
                    self._on_trip()
                    return
            if self._guard.max_temp_c is not None and (tick % therm_every == 0):
                telem = self._guard.telemetry_fn()
                cap_engaged = bool(telem.get("throttled_active")) and not initial_throttled
                freq_dropped = (
                    initial_mhz is not None
                    and telem.get("cpu_mhz") is not None
                    and initial_mhz > 0
                    and telem["cpu_mhz"] < initial_mhz * 0.85
                    and (telem.get("temp_c") or 0.0) >= self._guard.max_temp_c
                )
                if cap_engaged or freq_dropped:
                    self.tripped_error = GuardError(
                        "thermal_cap_mid_run",
                        f"Thermal frequency cap engaged mid-run: temp={telem.get('temp_c')}C, "
                        f"mhz={telem.get('cpu_mhz')} (initial {initial_mhz}), throttled={telem.get('throttled_hex')}",
                        exit_code=2,
                        details={"initial_mhz": initial_mhz, "telemetry": telem},
                    )
                    self._on_trip()
                    return

    def stop(self) -> GuardError | None:
        self._stop.set()
        self._thread.join(timeout=1.0)
        return self.tripped_error


def enforce_guards(**kwargs) -> dict:
    """Convenience wrapper around CoexistenceGuard.check_before_load."""
    exclude = kwargs.pop("exclude_pids", None)
    return CoexistenceGuard(**kwargs).check_before_load(exclude_pids=exclude)


# ---------------------------------------------------------------------------
# Authentic R01 synthetic nonprivate bilingual fixture cases
# ---------------------------------------------------------------------------

def _synthetic_weather(stale: bool = False) -> dict:
    now = dt.datetime(2026, 7, 15, 14, 0, tzinfo=PRAGUE)
    if stale:
        fetched = dt.datetime(2026, 7, 15, 13, 15, tzinfo=PRAGUE)
        cur = {"temp": 14.0, "feels": 12.0, "precip": 1.2, "code": 61, "wind": 16.0}
    else:
        fetched = now
        cur = {"temp": 18.0, "feels": 17.0, "precip": 0.0, "code": 2, "wind": 11.0}
    return {
        "status": "ok", "place": "Praha", "fail": 0, "stale": stale,
        "fetched_at": fetched, "current": cur, "forecast": [], "today": None, "nowcast": [],
    }


def _synthetic_departures(with_cancel: bool = False) -> list[dict]:
    """Synthetic fixture trips (never live transit data)."""
    if with_cancel:
        return [
            {"type": 3, "line": "101", "headsign": "U Lípy", "minutes": 5, "time": "14:35",
             "delay_min": None, "night": False, "substitute": False, "platform": "A", "canceled": True},
            {"type": 0, "line": "22", "headsign": "Bílá Hora", "minutes": 10, "time": "14:40",
             "delay_min": 2, "night": False, "substitute": False, "platform": "1", "canceled": False},
        ]
    return [
        {"type": 1, "line": "A", "headsign": "Náměstí Míru", "minutes": 4, "time": "14:32",
         "delay_min": None, "night": False, "substitute": False, "platform": "A", "canceled": False},
        {"type": 0, "line": "22", "headsign": "Karlovo náměstí", "minutes": 7, "time": "14:35",
         "delay_min": 2, "night": False, "substitute": False, "platform": "1", "canceled": False},
    ]


def _synthetic_alerts(partial: bool = False) -> tuple[list[dict], bool]:
    items = [
        {"id": "mimoradnosti/e01-1", "kind": "mimoradnosti",
         "text": "Přerušení provozu tramvají v úseku Karlovo náměstí.", "lines": "9, 22"},
        {"id": "vyluky/e01-2", "kind": "vyluky",
         "text": "Náhradní autobusová doprava je zavedena v obou směrech.", "lines": "14, 18"},
    ]
    return (items[:1], False) if partial else (items, True)


def _synthetic_health(with_down: bool = False) -> list[dict]:
    checked = dt.datetime(2026, 7, 15, 14, 0, 0)
    return [
        {"name": "Gateway", "url": "http://gateway.local/health", "local": True, "ok": True, "checked_at": checked},
        {"name": "DNS Cache", "url": "http://dns.local/health", "local": True, "ok": True, "checked_at": checked},
        {"name": "Backup Node", "url": "https://backup.example.invalid/health", "local": False,
         "ok": not with_down, "checked_at": None if with_down else checked},
    ]


def build_r01_cases(case_ids: tuple[str, ...] = DEFAULT_CASES, langs: tuple[str, ...] = ("cs", "en")) -> list[dict]:
    """Generate authentic synthetic nonprivate bilingual cases via R01 pane spoken_text methods."""
    class _W:
        def __init__(self, s): self._s = s
        def snapshot(self): return self._s

    class _P:
        def __init__(self, deps, alerts, complete):
            self.enabled, self.mock = True, False
            self.stops = [{"name": "Náměstí Míru", "label": "Náměstí Míru", "types": None, "default": True}]
            self._deps, self._alerts, self._complete = deps, alerts, complete
        def snapshot(self, idx=0):
            return ({"fetched_at": dt.datetime(2026, 7, 15, 14, 0), "departures": list(self._deps)}, 0)
        def alerts_snapshot(self): return (list(self._alerts), self._complete)

    class _H:
        def __init__(self, rows): self._rows = rows
        def snapshot(self): return list(self._rows)

    class _R:
        def __init__(self, lang): self.lang = lang

    wp, pp, hp = WeatherPane("w"), PidPane("p"), HealthPane("h")
    specs = {
        "weather_ok": ("weather", "Synthetic fresh weather fixture (single clause)",
                       lambda l: wp.spoken_text({"weather": _W(_synthetic_weather(False)), "reader": _R(l)}, lang=l)),
        "weather_stale": ("weather", "Synthetic stale weather fixture (multi-sentence)",
                          lambda l: wp.spoken_text({"weather": _W(_synthetic_weather(True)), "reader": _R(l)}, lang=l)),
        "departures": ("departures", "Synthetic fixture trips with real headsigns",
                       lambda l: texts_mod.departures_text(_synthetic_departures(False), l, raw_cs=True)),
        "departures_cancel": ("departures", "Synthetic fixture cancelled plus active trip",
                              lambda l: texts_mod.departures_text(_synthetic_departures(True), l, raw_cs=True)),
        "alerts": ("pid", "Synthetic two-notice PID fixture (multi-sentence)",
                   lambda l: pp.spoken_text({"pid": _P([], *_synthetic_alerts(False)), "reader": _R(l)}, lang=l)),
        "alerts_partial": ("pid", "Synthetic partial-feed PID fixture (multi-sentence)",
                           lambda l: pp.spoken_text({"pid": _P([], *_synthetic_alerts(True)), "reader": _R(l)}, lang=l)),
        "health_ok": ("health", "Synthetic all-services-up fixture (short)",
                      lambda l: hp.spoken_text({"health": _H(_synthetic_health(False)), "reader": _R(l)}, lang=l)),
        "health_down": ("health", "Synthetic service-down fixture (two clauses)",
                        lambda l: hp.spoken_text({"health": _H(_synthetic_health(True)), "reader": _R(l)}, lang=l)),
    }
    out = []
    for cid in case_ids:
        if cid not in specs:
            raise ValueError(f"Unknown case_id: {cid}")
        pane_id, desc, builder = specs[cid]
        for lang in langs:
            text = builder(lang)
            clauses = reader_mod._split_sentences(text)
            out.append({
                "case_id": cid, "pane_id": pane_id, "lang": lang,
                "fixture": True, "description": desc, "text": text,
                "char_len": len(text), "clauses": clauses, "clause_count": len(clauses),
            })
    return out


# ---------------------------------------------------------------------------
# Provenance & request fingerprinting (E01-02)
# ---------------------------------------------------------------------------

def collect_provenance(piper_bin: str, espeak_dir: str, voices: dict[str, str]) -> dict:
    voice_meta = {}
    for lang, vpath in sorted(voices.items()):
        cfg_path = vpath + ".json"
        voice_meta[lang] = {
            "path": os.path.realpath(vpath),
            "sha256": sha256_file(vpath),
            "config_path": os.path.realpath(cfg_path),
            "config_sha256": sha256_file(cfg_path),
        }
    code_files = {
        "harness": str(Path(__file__).resolve()),
        "reader": str(Path(reader_mod.__file__).resolve()),
        "texts": str((REPO_ROOT / "tts" / "texts.py").resolve()),
        "panes": str((REPO_ROOT / "app" / "panes.py").resolve()),
    }
    prov = {
        "uname": list(platform.uname()),
        "python_version": sys.version,
        "cpu_count": os.cpu_count(),
        "piper_bin": os.path.realpath(piper_bin),
        "piper_sha256": sha256_file(piper_bin),
        "espeak_dir": os.path.realpath(espeak_dir),
        "voices": voice_meta,
        "code_sha256": {k: sha256_file(p) for k, p in code_files.items()},
    }
    prov["provenance_sha256"] = sha256_json(prov)
    return prov


def compute_request_fingerprint(
    *,
    kind: str,
    provenance_sha256: str,
    mode: str | None = None,
    order: str | None = None,
    case: dict | None = None,
    warmup_text: str | None = None,
    lifecycle_check: str | None = None,
    lifecycle_options: dict | None = None,
) -> str:
    return sha256_json({
        "kind": kind,
        "provenance_sha256": provenance_sha256,
        "mode": mode,
        "order": order,
        "case": case,
        "warmup_text": warmup_text,
        "lifecycle_check": lifecycle_check,
        "lifecycle_options": lifecycle_options or {},
    })


# ---------------------------------------------------------------------------
# Short-lived Piper CLI runner (player-ready timing excluding inspect_wav)
# ---------------------------------------------------------------------------

def run_short_lived_piper(
    piper_bin: str,
    espeak_dir: str,
    voice_path: str,
    text: str,
    out_wav: Path,
    timeout_s: float = 120.0,
    guard: CoexistenceGuard | None = None,
    base_dir: Path | None = None,
) -> dict:
    """Invoke deployed short-lived piper CLI once; timing stops at child exit before inspect_wav."""
    out_wav = reject_symlink_path(out_wav, base_dir=base_dir)
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    if out_wav.exists():
        out_wav.unlink()
    if guard is not None:
        guard.check_before_load()

    cmd = [piper_bin, "--espeak_data", espeak_dir, "-m", voice_path, "-f", str(out_wav)]
    t0 = time.monotonic()
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    sampler = _ProcSampler(proc.pid)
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

    monitor = guard.start_monitor(lambda: {proc.pid}, _abort_owned) if guard is not None else None
    try:
        assert proc.stdin is not None
        try:
            proc.stdin.write(text.encode("utf-8"))
            proc.stdin.close()
        except (BrokenPipeError, OSError):
            pass
        rc, rusage = wait_with_rusage(proc, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        _abort_owned()
        rc, rusage = wait_with_rusage(proc, timeout=5.0)
        if monitor is not None:
            monitor.stop()
        sampler.stop()
        t_out.join(timeout=1.0)
        t_err.join(timeout=1.0)
        raise TimeoutError(f"Short-lived piper timed out after {timeout_s}s (rc={rc})")
    t_ready = time.monotonic()  # Player-ready boundary BEFORE offline inspect_wav!
    tripped = monitor.stop() if monitor is not None else None
    sample = sampler.stop()
    t_out.join(timeout=1.0)
    t_err.join(timeout=1.0)

    if tripped is not None:
        if out_wav.exists():
            try:
                out_wav.unlink()
            except OSError:
                pass
        raise tripped
    if rc != 0:
        raise WorkerCrashedError(f"Short-lived piper exited with rc={rc}", returncode=rc, stderr_tail=stderr_lines[-10:])

    wall_s = t_ready - t0
    wav_info = inspect_wav(out_wav)
    rtf = round(wall_s / wav_info["duration_s"], 4) if wav_info["duration_s"] > 0 else None
    peak_rss_kib = max(sample["peak_rss_kib"], rusage.get("ru_maxrss_kib", 0))
    return {
        "mode": "short_lived",
        "pid": proc.pid,
        "returncode": rc,
        "wall_s": round(wall_s, 6),
        "first_usable_s": round(wall_s, 6),
        "completion_s": round(wall_s, 6),
        "rtf": rtf,
        "child_rusage": rusage,
        "child_cpu_s": rusage.get("ru_cpu_s"),
        "peak_rss_kib": peak_rss_kib,
        "sampler": sample,
        "wav": wav_info,
        "stderr_tail": stderr_lines[-5:],
    }


# ---------------------------------------------------------------------------
# Single resident Piper --json-input worker (atomic cancel vs delivery, E01-04)
# ---------------------------------------------------------------------------

class ResidentPiperWorker:
    """Manages at most ONE persistent ``piper --json-input`` child process.

    - Serializes requests with ``_req_lock`` so concurrent callers cannot clobber
      cancellation tokens or spawn overlapping workers.
    - Makes cancellation vs delivery atomic under ``_lock`` via per-request tokens.
    - Stops timing at the stdout completion line BEFORE offline ``inspect_wav``.
    """

    def __init__(self, piper_bin: str, espeak_dir: str, voice_path: str, cwd: str | Path | None = None):
        self.piper_bin = piper_bin
        self.espeak_dir = espeak_dir
        self.voice_path = voice_path
        self.cwd = str(cwd) if cwd is not None else None
        self._req_lock = threading.Lock()
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._spawn_t0: float | None = None
        self._stdout_q: queue.Queue | None = None
        self._stderr_buf: collections.deque = collections.deque(maxlen=200)
        self._stdout_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._req_seq = 0
        self._active_req: dict | None = None
        self.spawn_count = 0
        self.max_concurrent_observed = 0
        self._live_pids: set[int] = set()
        self.last_shutdown_rusage: dict = {}

    @property
    def pid(self) -> int | None:
        with self._lock:
            return self._proc.pid if self._proc is not None and self._proc.poll() is None else None

    def owned_pids(self) -> set[int]:
        with self._lock:
            return set(self._live_pids)

    def _voice_loaded_s_locked(self) -> float | None:
        if self._spawn_t0 is None:
            return None
        for ts, line in self._stderr_buf:
            if "loaded voice" in line.lower():
                return round(max(0.0, ts - self._spawn_t0), 6)
        return None

    def _spawn_locked(self) -> dict:
        if self._proc is not None:
            if self._proc.poll() is None:
                return {"spawned": False, "pid": self._proc.pid, "spawn_s": 0.0}
            self._reap_locked(graceful=False, timeout_s=5.0)
        cmd = [self.piper_bin, "--espeak_data", self.espeak_dir, "-m", self.voice_path, "--json-input"]
        t0 = time.monotonic()
        proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=self.cwd, bufsize=0
        )
        t1 = time.monotonic()
        self._proc = proc
        self._spawn_t0 = t0
        self.spawn_count += 1
        self._live_pids.add(proc.pid)
        if len(self._live_pids) > self.max_concurrent_observed:
            self.max_concurrent_observed = len(self._live_pids)
        out_q: queue.Queue = queue.Queue()
        self._stdout_q = out_q
        self._stderr_buf.clear()

        def _read_stdout(stream, q_target):
            try:
                for raw in iter(stream.readline, b""):
                    q_target.put((time.monotonic(), raw.decode("utf-8", errors="replace").rstrip("\r\n")))
            finally:
                q_target.put((time.monotonic(), None))
                try:
                    stream.close()
                except OSError:
                    pass

        def _read_stderr(stream, buf):
            try:
                for raw in iter(stream.readline, b""):
                    buf.append((time.monotonic(), raw.decode("utf-8", errors="replace").rstrip("\r\n")))
            finally:
                try:
                    stream.close()
                except OSError:
                    pass

        self._stdout_thread = threading.Thread(target=_read_stdout, args=(proc.stdout, out_q), daemon=True)
        self._stderr_thread = threading.Thread(target=_read_stderr, args=(proc.stderr, self._stderr_buf), daemon=True)
        self._stdout_thread.start()
        self._stderr_thread.start()
        mem = read_proc_memory_kib(proc.pid) or {}
        return {"spawned": True, "pid": proc.pid, "spawn_s": round(t1 - t0, 6), "initial_rss_kib": mem.get("VmRSS", 0)}

    def start(self) -> dict:
        with self._req_lock:
            with self._lock:
                return self._spawn_locked()

    def _reap_locked(self, graceful: bool = True, timeout_s: float = 10.0, target_proc: subprocess.Popen | None = None) -> dict:
        proc = self._proc
        if proc is None or (target_proc is not None and proc is not target_proc):
            return {"closed": False, "returncode": None, "rusage": {}}
        t0 = time.monotonic()
        if graceful and proc.stdin is not None:
            try:
                proc.stdin.close()
            except OSError:
                pass
        if not graceful and proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            rc, rusage = wait_with_rusage(proc, timeout=timeout_s)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
            rc, rusage = wait_with_rusage(proc, timeout=5.0)
        if proc.stdin is not None:
            try:
                proc.stdin.close()
            except OSError:
                pass
        t1 = time.monotonic()
        self._live_pids.discard(proc.pid)
        t_out, t_err = self._stdout_thread, self._stderr_thread
        self._proc = None
        self._stdout_q = None
        self._stdout_thread = None
        self._stderr_thread = None
        self.last_shutdown_rusage = rusage
        if t_out is not None:
            t_out.join(timeout=1.0)
        if t_err is not None:
            t_err.join(timeout=1.0)
        return {"closed": True, "pid": proc.pid, "returncode": rc, "shutdown_s": round(t1 - t0, 6), "rusage": rusage}

    def close(self, timeout_s: float = 10.0) -> dict:
        with self._req_lock:
            with self._lock:
                return self._reap_locked(graceful=True, timeout_s=timeout_s)

    def switch_voice(self, new_voice_path: str) -> dict:
        with self._req_lock:
            with self._lock:
                closed = self._reap_locked(graceful=True, timeout_s=10.0)
                self.voice_path = new_voice_path
                started = self._spawn_locked()
                return {"closed": closed, "started": started}

    def cancel(self) -> dict:
        """Atomically cancel the currently active request (if not yet delivered), reap its proc, and unlink its WAV."""
        with self._lock:
            req = self._active_req
            if req is not None and not req["delivered"]:
                req["cancelled"] = True
                target_proc = req["proc"]
                active_wav = req["out_wav"]
            else:
                target_proc = self._proc
                active_wav = None
            reaped = self._reap_locked(graceful=False, timeout_s=5.0, target_proc=target_proc)
            removed = False
            if active_wav is not None and active_wav.exists():
                try:
                    active_wav.unlink()
                    removed = True
                except OSError:
                    pass
            return {
                "cancelled": bool(req is not None and req["cancelled"]),
                "reaped": reaped,
                "unlinked_wav": removed,
                "wav_path": str(active_wav) if active_wav else None,
            }

    def synthesize(
        self,
        text: str,
        out_wav: Path,
        timeout_s: float = 120.0,
        started_event: threading.Event | None = None,
        guard: CoexistenceGuard | None = None,
        session: _GuardSession | None = None,
        base_dir: Path | None = None,
    ) -> dict:
        """Send one JSON request; player-ready timing stops at verified stdout boundary BEFORE inspect_wav."""
        out_wav = reject_symlink_path(out_wav, base_dir=base_dir)
        out_wav.parent.mkdir(parents=True, exist_ok=True)
        with self._req_lock:
            if out_wav.exists():
                out_wav.unlink()
            if session is not None:
                session.raise_if_tripped()
            elif guard is not None and self.pid is None:
                guard.check_before_load(exclude_pids=self.owned_pids())

            with self._lock:
                spawn_info = self._spawn_locked()
                proc = self._proc
                out_q = self._stdout_q
                assert proc is not None and out_q is not None and proc.stdin is not None
                self._req_seq += 1
                req = {
                    "id": self._req_seq,
                    "proc": proc,
                    "out_wav": out_wav,
                    "cancelled": False,
                    "delivered": False,
                }
                self._active_req = req
                pid = proc.pid

            stat_before = read_proc_stat(pid)
            mem_before = read_proc_memory_kib(pid) or {}
            sampler = _ProcSampler(pid)
            sampler.start()
            local_monitor = guard.start_monitor(self.owned_pids, self.cancel) if (guard is not None and session is None) else None

            payload = (json.dumps({"text": text, "output_file": str(out_wav)}, ensure_ascii=False) + "\n").encode("utf-8")
            t0 = time.monotonic()
            try:
                try:
                    proc.stdin.write(payload)
                    proc.stdin.flush()
                except (BrokenPipeError, OSError, ValueError) as exc:
                    if session is not None:
                        session.raise_if_tripped()
                    if req["cancelled"]:
                        raise RequestCancelledError("Request cancelled during write") from exc
                    with self._lock:
                        reaped = self._reap_locked(graceful=False, timeout_s=5.0, target_proc=proc)
                        stderr_tail = [ln for _, ln in list(self._stderr_buf)[-10:]]
                    raise WorkerCrashedError(
                        f"Resident piper write failed: {exc}",
                        returncode=reaped.get("returncode"),
                        stderr_tail=stderr_tail,
                    ) from exc
                if started_event is not None:
                    started_event.set()

                deadline = t0 + timeout_s
                matched_line = None
                completion_t = None
                while True:
                    if session is not None:
                        session.raise_if_tripped()
                    if req["cancelled"]:
                        raise RequestCancelledError("Request cancelled while awaiting synthesis")
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        with self._lock:
                            self._reap_locked(graceful=False, timeout_s=5.0, target_proc=proc)
                        raise TimeoutError(f"Resident piper timed out after {timeout_s}s")
                    try:
                        ev_t, line = out_q.get(timeout=min(0.05, remaining))
                    except queue.Empty:
                        continue
                    if session is not None:
                        session.raise_if_tripped()
                    if req["cancelled"]:
                        raise RequestCancelledError("Request cancelled before completion delivery")
                    if line is None:
                        with self._lock:
                            reaped = self._reap_locked(graceful=False, timeout_s=5.0, target_proc=proc)
                            stderr_tail = [ln for _, ln in list(self._stderr_buf)[-10:]]
                        raise WorkerCrashedError(
                            f"Resident piper exited before completing {out_wav}",
                            returncode=reaped.get("returncode"),
                            stderr_tail=stderr_tail,
                        )
                    stripped = line.strip()
                    if stripped:
                        matched_line = stripped
                        completion_t = ev_t
                        break

                if os.path.realpath(matched_line) != os.path.realpath(str(out_wav)):
                    raise CliContractError(
                        f"Completion boundary mismatch: expected {out_wav}, got stdout line {matched_line!r}"
                    )

                # Player-ready boundary ends HERE (before offline inspect_wav!).
                ready_s = max(0.0, completion_t - t0)
                stat_after = read_proc_stat(pid)
                mem_after = read_proc_memory_kib(pid) or {}
                sample = sampler.stop()
                tripped = local_monitor.stop() if local_monitor is not None else (
                    session.monitor.tripped_error if (session is not None and session.monitor is not None) else None
                )
                if tripped is not None:
                    if out_wav.exists() and not out_wav.is_symlink():
                        try:
                            out_wav.unlink()
                        except OSError:
                            pass
                    raise tripped

                # Offline validation runs outside timing window; delivery vs cancel is atomic below!
                wav_info = inspect_wav(out_wav)
                if session is not None:
                    session.raise_if_tripped()
                with self._lock:
                    if req["cancelled"]:
                        if out_wav.exists() and not out_wav.is_symlink():
                            try:
                                out_wav.unlink()
                            except OSError:
                                pass
                        raise RequestCancelledError("Request cancelled during offline WAV verification")
                    req["delivered"] = True
                    voice_loaded_s = self._voice_loaded_s_locked()
            except Exception:
                sampler.stop()
                tripped = local_monitor.stop() if local_monitor is not None else (
                    session.monitor.tripped_error if (session is not None and session.monitor is not None) else None
                )
                if req["cancelled"] or tripped is not None:
                    if out_wav.exists() and not out_wav.is_symlink():
                        try:
                            out_wav.unlink()
                        except OSError:
                            pass
                if tripped is not None:
                    raise tripped
                raise
            finally:
                with self._lock:
                    if self._active_req is req:
                        self._active_req = None

            cpu_delta = None
            if stat_before and stat_after:
                cpu_delta = {
                    "utime_s": round(max(0.0, stat_after["utime_s"] - stat_before["utime_s"]), 6),
                    "stime_s": round(max(0.0, stat_after["stime_s"] - stat_before["stime_s"]), 6),
                    "cpu_s": round(max(0.0, stat_after["cpu_s"] - stat_before["cpu_s"]), 6),
                }
            rtf = round(ready_s / wav_info["duration_s"], 4) if wav_info["duration_s"] > 0 else None
            return {
                "mode": "resident",
                "pid": pid,
                "spawn_info": spawn_info,
                "voice_loaded_s": voice_loaded_s,
                "stdout_boundary": matched_line,
                "wall_s": round(ready_s, 6),
                "first_usable_s": round(ready_s, 6),
                "completion_s": round(ready_s, 6),
                "rtf": rtf,
                "child_cpu_delta": cpu_delta,
                "child_cpu_s": cpu_delta["cpu_s"] if cpu_delta else None,
                "rss_before_kib": mem_before.get("VmRSS", 0),
                "rss_after_kib": mem_after.get("VmRSS", 0),
                "peak_rss_kib": max(sample["peak_rss_kib"], mem_after.get("VmHWM", 0)),
                "sampler": sample,
                "wav": wav_info,
            }


# ---------------------------------------------------------------------------
# Isolated subprocess runner for deployed tts.reader.Reader (E01-06)
# ---------------------------------------------------------------------------

class _SilentAplayProc:
    """Minimal silent-capture stand-in for aplay (zero disk copy / inspection inside timing)."""

    def __init__(self, wav_path: str):
        self.wav_path = wav_path
        self.returncode = 0
        self.stdin = None

    def poll(self): return 0
    def wait(self, timeout=None): return 0
    def kill(self): pass
    def communicate(self, input=None, timeout=None): return (b"", b"")


def _reader_worker_main(spec_path: str) -> int:
    """Subprocess entrypoint: runs unmodified deployed Reader in total isolation."""
    spec = json.loads(Path(spec_path).read_text(encoding="utf-8"))
    work_cache = Path(spec["work_cache_dir"])
    prod_cache = os.path.realpath(reader_mod.CACHE)
    iso_cache = os.path.realpath(str(work_cache))
    if _is_same_or_descendant(iso_cache, prod_cache) or _is_same_or_descendant(prod_cache, iso_cache):
        raise RuntimeError(f"Refusing production cache in reader worker: {iso_cache}")
    work_cache.mkdir(parents=True, exist_ok=True)

    orig_popen = reader_mod.subprocess.Popen
    aplay_events: list[dict] = []
    piper_records: list[dict] = []
    measure_t0 = [0.0]
    measure_active = [False]

    class _TrackedPiperProc:
        def __init__(self, real_proc: subprocess.Popen):
            self._real = real_proc
            self.pid = real_proc.pid
            self._t0 = time.monotonic()
            self._sampler = _ProcSampler(real_proc.pid)
            self._sampler.start()
            self._ru0 = resource.getrusage(resource.RUSAGE_CHILDREN)
            self._recorded = False

        @property
        def stdin(self): return self._real.stdin
        @property
        def returncode(self): return self._real.returncode
        def poll(self): return self._real.poll()
        def kill(self): return self._real.kill()

        def _finish(self):
            if self._recorded:
                return
            self._recorded = True
            t1 = time.monotonic()
            sample = self._sampler.stop()
            ru1 = resource.getrusage(resource.RUSAGE_CHILDREN)
            if measure_active[0]:
                piper_records.append({
                    "pid": self.pid,
                    "returncode": self._real.returncode,
                    "wall_s": round(t1 - self._t0, 6),
                    "child_utime_s": round(max(0.0, ru1.ru_utime - self._ru0.ru_utime), 6),
                    "child_stime_s": round(max(0.0, ru1.ru_stime - self._ru0.ru_stime), 6),
                    "child_cpu_s": round(max(0.0, (ru1.ru_utime + ru1.ru_stime) - (self._ru0.ru_utime + self._ru0.ru_stime)), 6),
                    "peak_rss_kib": sample["peak_rss_kib"],
                    "sampler_samples": sample["samples"],
                })

        def communicate(self, input=None, timeout=None):
            try:
                return self._real.communicate(input=input, timeout=timeout)
            finally:
                if self._real.poll() is not None:
                    self._finish()

        def wait(self, timeout=None):
            try:
                return self._real.wait(timeout=timeout)
            finally:
                if self._real.poll() is not None:
                    self._finish()

    def wrapped_popen(cmd, *args, **kwargs):
        if cmd and os.path.basename(str(cmd[0])) == "aplay":
            wav_src = str(cmd[-1])
            now = time.monotonic()
            if measure_active[0]:
                # Player-ready boundary ONLY: no file copy or WAV inspection inside timing window!
                aplay_events.append({
                    "clause_index": len(aplay_events),
                    "elapsed_s": round(now - measure_t0[0], 6),
                    "source_wav": wav_src,
                })
            return _SilentAplayProc(wav_src)
        return _TrackedPiperProc(orig_popen(cmd, *args, **kwargs))

    reader_mod.PIPER = spec["piper_bin"]
    reader_mod.ESPEAK = spec["espeak_dir"]
    reader_mod.VOICES = dict(spec["voices"])
    reader_mod.CACHE = str(work_cache)
    reader_mod.subprocess.Popen = wrapped_popen

    lang = spec["lang"]
    text = spec["text"]
    warm_cache = bool(spec["warm_cache"])
    timeout_s = float(spec["timeout_s"])

    reader = reader_mod.Reader()
    reader.set_lang(lang)
    reader.set_enabled(True)
    try:
        available = bool(reader.available())
        if warm_cache and available:
            reader.pregen(text, lang, slot=("e01_prime", lang))
            if not reader.wait_idle(timeout=timeout_s):
                raise TimeoutError("Timed out priming isolated disk cache")
            if not reader.has(text, lang):
                raise RuntimeError("Failed to prime isolated disk cache before warm_cache trial")

        stats_before = dict(reader.stats)
        cache_before = set(os.listdir(work_cache))
        measure_active[0] = True
        measure_t0[0] = time.monotonic()
        reader.play(text, pane_id="e01")
        ok = reader.wait_idle(timeout=timeout_s)
        t_done = time.monotonic()
        measure_active[0] = False
        if not ok:
            raise TimeoutError(f"Reader did not finish within {timeout_s}s")

        stats_after = dict(reader.stats)
        new_files = sorted(set(os.listdir(work_cache)) - cache_before)
        out = {
            "available": available,
            "mode": "reader_warm_cache" if warm_cache else "reader_cold",
            "clauses_expected": [text] if warm_cache else reader_mod._split_sentences(text),
            "clause_count": len(aplay_events),
            "first_usable_s": aplay_events[0]["elapsed_s"] if aplay_events else None,
            "completion_s": round(t_done - measure_t0[0], 6),
            "piper_spawns": piper_records,
            "aplay_events": aplay_events,
            "reader_stats_delta": {k: stats_after[k] - stats_before[k] for k in stats_after},
            "cache_writes": len(new_files),
            "cache_write_bytes": sum((work_cache / f).stat().st_size for f in new_files if (work_cache / f).is_file()),
            "playback_captured_silently": True,
            "audible_onset_s": None,
        }
    finally:
        reader.stop()
    atomic_write_json(Path(spec["result_path"]), out)
    return 0


def run_deployed_reader_trial(
    *,
    piper_bin: str,
    espeak_dir: str,
    voices: dict[str, str],
    lang: str,
    text: str,
    work_cache_dir: Path,
    samples_dir: Path,
    warm_cache: bool,
    timeout_s: float = 120.0,
    guard: CoexistenceGuard | None = None,
) -> dict:
    """Run unmodified deployed Reader inside a fresh isolated subprocess (no parent threads/globals)."""
    prod_cache = os.path.realpath(reader_mod.CACHE)
    iso_cache = os.path.realpath(str(work_cache_dir))
    if _is_same_or_descendant(iso_cache, prod_cache) or _is_same_or_descendant(prod_cache, iso_cache):
        raise RuntimeError(f"Refusing to run Reader against production cache: {prod_cache}")
    if guard is not None:
        guard.check_before_load()

    work_cache_dir.mkdir(parents=True, exist_ok=True)
    samples_dir.mkdir(parents=True, exist_ok=True)
    spec_path = work_cache_dir.parent / f"reader_spec_{'warm' if warm_cache else 'cold'}.json"
    result_path = work_cache_dir.parent / f"reader_res_{'warm' if warm_cache else 'cold'}.json"
    atomic_write_json(spec_path, {
        "piper_bin": piper_bin,
        "espeak_dir": espeak_dir,
        "voices": dict(voices),
        "lang": lang,
        "text": text,
        "work_cache_dir": str(work_cache_dir),
        "warm_cache": bool(warm_cache),
        "timeout_s": float(timeout_s),
        "result_path": str(result_path),
    })

    cmd = [sys.executable, "-B", "-m", "experiments.e01_persistent_piper", "_reader-worker", str(spec_path)]
    proc = subprocess.Popen(
        cmd,
        cwd=str(REPO_ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )

    def _abort_group():
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass

    monitor = guard.start_monitor(lambda: {proc.pid}, _abort_group) if guard is not None else None
    try:
        stdout_b, stderr_b = proc.communicate(timeout=timeout_s + 15.0)
    except subprocess.TimeoutExpired:
        _abort_group()
        proc.communicate()
        if monitor is not None:
            monitor.stop()
        raise TimeoutError(f"Isolated Reader worker timed out after {timeout_s}s")
    tripped = monitor.stop() if monitor is not None else None
    if tripped is not None:
        raise tripped
    if proc.returncode != 0 or not result_path.is_file():
        err_tail = (stderr_b or b"").decode("utf-8", errors="replace").splitlines()[-10:]
        raise WorkerCrashedError(
            f"Isolated Reader worker failed (rc={proc.returncode})",
            returncode=proc.returncode,
            stderr_tail=err_tail,
        )

    raw = json.loads(result_path.read_text(encoding="utf-8"))
    # Offline sample copy + WAV inspection runs strictly AFTER timing finished!
    samples_dir = reject_symlink_path(samples_dir)
    samples_dir.mkdir(parents=True, exist_ok=True)
    for ev in raw["aplay_events"]:
        saved = safe_copy_new_file(ev["source_wav"], samples_dir / f"clause_{ev['clause_index']:02d}.wav", base_dir=samples_dir)
        ev["wav"] = inspect_wav(saved)

    total_audio_s = round(sum(ev["wav"]["duration_s"] for ev in raw["aplay_events"]), 4)
    total_cpu_s = round(sum(rec["child_cpu_s"] for rec in raw["piper_spawns"]), 6)
    peak_rss_kib = max((rec["peak_rss_kib"] for rec in raw["piper_spawns"]), default=0)
    raw["audio_duration_s"] = total_audio_s
    raw["rtf"] = round(raw["completion_s"] / total_audio_s, 4) if total_audio_s > 0 else None
    raw["child_cpu_s"] = total_cpu_s
    raw["peak_rss_kib"] = peak_rss_kib
    return raw


# ---------------------------------------------------------------------------
# Strict measurement & artifact validation (E01-02, E01-03)
# ---------------------------------------------------------------------------

def _validate_wav_record(wav: dict | None, label: str, errors: list[str], check_disk: bool = False) -> None:
    if not isinstance(wav, dict):
        errors.append(f"{label}: missing wav record")
        return
    if not wav.get("non_silent"):
        errors.append(f"{label}: silent WAV output")
    if (wav.get("duration_s") or 0) <= 0 or (wav.get("nframes") or 0) <= 0:
        errors.append(f"{label}: zero-duration WAV")
    if check_disk:
        p = wav.get("path")
        if not p or not Path(p).is_file():
            errors.append(f"{label}: WAV artifact missing on disk ({p})")
        elif sha256_file(p) != wav.get("sha256"):
            errors.append(f"{label}: WAV artifact hash mismatch ({p})")


def validate_measurements(mode: str, case: dict, measurements: dict, check_disk: bool = False) -> list[str]:
    """Return list of validation errors; empty list means all E01-03 invariants hold."""
    errors: list[str] = []
    expected_modes = (
        ("short_lived", "reader_cold", "reader_warm_cache", "resident")
        if mode == "pair"
        else (mode,)
    )
    for m in expected_modes:
        if m not in measurements or not isinstance(measurements[m], dict):
            errors.append(f"missing measurement block: {m}")

    if "short_lived" in measurements:
        sl = measurements["short_lived"]
        if sl.get("returncode") != 0:
            errors.append(f"short_lived: non-zero returncode {sl.get('returncode')}")
        if sl.get("first_usable_s") is None or sl.get("completion_s") is None:
            errors.append("short_lived: missing timing")
        _validate_wav_record(sl.get("wav"), "short_lived", errors, check_disk=check_disk)

    if "reader_cold" in measurements:
        rc = measurements["reader_cold"]
        exp_n = len(case.get("clauses") or [])
        if not rc.get("available", True):
            errors.append("reader_cold: Reader.available() was False")
        if rc.get("clause_count") != exp_n or exp_n < 1:
            errors.append(f"reader_cold: clause_count={rc.get('clause_count')} expected {exp_n}")
        if rc.get("first_usable_s") is None or rc.get("completion_s") is None:
            errors.append("reader_cold: missing first_usable_s/completion_s")
        elif rc["first_usable_s"] > rc["completion_s"]:
            errors.append("reader_cold: first_usable_s > completion_s")
        events = rc.get("aplay_events")
        if not isinstance(events, list) or len(events) != exp_n:
            errors.append(f"reader_cold: aplay_events len={len(events) if isinstance(events, list) else None} expected {exp_n}")
        else:
            if [e.get("clause_index") for e in events] != list(range(exp_n)):
                errors.append("reader_cold: clause order mismatch")
            for idx, ev in enumerate(events):
                if ev.get("elapsed_s") is None:
                    errors.append(f"reader_cold.clause_{idx}: missing elapsed_s")
                _validate_wav_record(ev.get("wav"), f"reader_cold.clause_{idx}", errors, check_disk=check_disk)
        spawns = rc.get("piper_spawns")
        if not isinstance(spawns, list) or len(spawns) != exp_n:
            errors.append(f"reader_cold: piper_spawns={len(spawns) if isinstance(spawns, list) else None} expected {exp_n}")
        elif any(s.get("returncode") != 0 for s in spawns):
            errors.append("reader_cold: non-zero piper spawn returncode")
        sd = rc.get("reader_stats_delta") or {}
        if sd.get("starts") != exp_n or sd.get("cache_hits", 0) != 0:
            errors.append(f"reader_cold: unexpected stats {sd} (expected starts={exp_n}, cache_hits=0)")
        if sd.get("failed", 0) or sd.get("timeouts", 0) or sd.get("cancelled", 0):
            errors.append(f"reader_cold: failure/cancel stats {sd}")

    if "reader_warm_cache" in measurements:
        rw = measurements["reader_warm_cache"]
        if not rw.get("available", True):
            errors.append("reader_warm_cache: Reader.available() was False")
        if rw.get("clause_count") != 1:
            errors.append(f"reader_warm_cache: clause_count={rw.get('clause_count')} expected 1")
        if rw.get("first_usable_s") is None or rw.get("completion_s") is None:
            errors.append("reader_warm_cache: missing timing")
        if rw.get("piper_spawns"):
            errors.append(f"reader_warm_cache: unexpected piper spawns ({len(rw['piper_spawns'])})")
        sd = rw.get("reader_stats_delta") or {}
        if sd.get("starts", 0) != 0 or sd.get("cache_hits", 0) < 1 or sd.get("failed", 0):
            errors.append(f"reader_warm_cache: unexpected stats {sd}")
        events = rw.get("aplay_events")
        if not isinstance(events, list) or len(events) != 1:
            errors.append(f"reader_warm_cache: aplay_events len={len(events) if isinstance(events, list) else None} expected 1")
        else:
            if events[0].get("clause_index") != 0 or events[0].get("elapsed_s") is None:
                errors.append("reader_warm_cache: invalid clause event")
            _validate_wav_record(events[0].get("wav"), "reader_warm_cache", errors, check_disk=check_disk)

    if "resident" in measurements:
        rv = measurements["resident"]
        if rv.get("spawn_count") != 1 or rv.get("max_concurrent_observed") != 1:
            errors.append(f"resident: spawn_count={rv.get('spawn_count')}, max_concurrent={rv.get('max_concurrent_observed')}")
        sh = rv.get("shutdown") or {}
        if not sh.get("closed") or sh.get("returncode") != 0:
            errors.append(f"resident: unclean shutdown {sh}")
        for key in ("first_request_warmup", "warm_uncached", "warm_repeated"):
            blk = rv.get(key)
            if not isinstance(blk, dict) or blk.get("completion_s") is None:
                errors.append(f"resident.{key}: missing record")
            else:
                _validate_wav_record(blk.get("wav"), f"resident.{key}", errors, check_disk=check_disk)
        exp_n = len(case.get("clauses") or [])
        if exp_n > 1:
            ws = rv.get("warm_split")
            clauses = ws.get("clauses") if isinstance(ws, dict) else None
            if not isinstance(ws, dict) or ws.get("clause_count") != exp_n:
                errors.append(f"resident.warm_split: expected {exp_n} clauses")
            elif not isinstance(clauses, list) or len(clauses) != exp_n:
                errors.append(f"resident.warm_split.clauses: len={len(clauses) if isinstance(clauses, list) else None} expected {exp_n}")
            else:
                if ws.get("first_usable_s") is None or ws.get("completion_s") is None:
                    errors.append("resident.warm_split: missing timing")
                for idx, cr in enumerate(clauses):
                    if not isinstance(cr, dict) or cr.get("completion_s") is None:
                        errors.append(f"resident.warm_split.clause_{idx}: missing record")
                    else:
                        _validate_wav_record(cr.get("wav"), f"resident.warm_split.clause_{idx}", errors, check_disk=check_disk)
    return errors


def _lifecycle_inputs(check_name: str, idle_seconds: float) -> dict:
    """Short deterministic synthetic fixture inputs per lifecycle check."""
    if check_name == "repeated":
        return {"text": build_r01_cases(("health_ok",), ("cs",))[0]["text"], "count": 3}
    if check_name == "different":
        return {
            "items": [
                {"case_id": "weather_short", "text": "Praha: jasno, 18 stupňů."},
                {"case_id": "dep_short", "text": "Linka 22 směr Karlovo náměstí."},
                {"case_id": "health_ok", "text": build_r01_cases(("health_ok",), ("cs",))[0]["text"]},
            ]
        }
    if check_name == "cancel":
        cases = build_r01_cases(("alerts", "health_ok"), ("cs",))
        return {"warmup": "Test.", "cancel_text": cases[0]["text"], "follow_text": cases[1]["text"]}
    if check_name == "crash":
        cases = build_r01_cases(("alerts", "health_ok"), ("cs",))
        return {"before_text": "Test.", "crash_text": cases[0]["text"], "recover_text": cases[1]["text"]}
    if check_name == "switch":
        return {"cs_text": "Praha: jasno, 18 stupňů.", "en_text": "Prague: clear, 18 degrees."}
    if check_name == "idle":
        return {"text": "Test.", "idle_seconds": round(float(idle_seconds), 4)}
    raise ValueError(f"Unknown lifecycle check: {check_name}")


def validate_lifecycle_record(data: dict, check_disk: bool = True) -> list[str]:
    """Validate lifecycle trial completeness, pass state, and expected WAV artifacts."""
    errors: list[str] = []
    if data.get("status") != "ok" or not data.get("passed") or data.get("contaminated"):
        errors.append(f"lifecycle status={data.get('status')} passed={data.get('passed')} contaminated={data.get('contaminated')}")
        return errors
    check = data.get("check")
    details = data.get("details")
    if not isinstance(details, dict):
        errors.append("missing lifecycle details")
        return errors
    sh = details.get("shutdown") or {}
    if sh.get("returncode") != 0:
        errors.append(f"unclean shutdown: {sh}")

    if check == "repeated":
        reqs = details.get("requests")
        if not isinstance(reqs, list) or len(reqs) != 3:
            errors.append("repeated: expected 3 requests")
        else:
            for idx, r in enumerate(reqs):
                _validate_wav_record((r or {}).get("wav"), f"repeated.req_{idx}", errors, check_disk=check_disk)
    elif check == "different":
        items = details.get("items")
        if not isinstance(items, list) or len(items) != 3:
            errors.append("different: expected 3 items")
        else:
            hashes = set()
            for idx, it in enumerate(items):
                wav = ((it or {}).get("result") or {}).get("wav")
                _validate_wav_record(wav, f"different.item_{idx}", errors, check_disk=check_disk)
                if isinstance(wav, dict) and wav.get("sha256"):
                    hashes.add(wav["sha256"])
            if len(hashes) != 3:
                errors.append("different: expected 3 distinct WAV hashes")
    elif check == "cancel":
        if details.get("cancelled_wav_exists_after") is not False:
            errors.append("cancel: cancelled WAV leaked")
        if details.get("max_concurrent_observed") != 1:
            errors.append("cancel: concurrent workers exceeded 1")
        _validate_wav_record((details.get("warmup") or {}).get("wav"), "cancel.warmup", errors, check_disk=check_disk)
        _validate_wav_record((details.get("req_b") or {}).get("wav"), "cancel.req_b", errors, check_disk=check_disk)
    elif check == "crash":
        if "crash_exc" not in (details.get("crash_detected") or {}):
            errors.append("crash: missing crash_exc")
        if details.get("max_concurrent_observed") != 1:
            errors.append("crash: concurrent workers exceeded 1")
        _validate_wav_record((details.get("before_crash") or {}).get("wav"), "crash.before", errors, check_disk=check_disk)
        _validate_wav_record((details.get("recovered") or {}).get("wav"), "crash.recovered", errors, check_disk=check_disk)
    elif check == "switch":
        if details.get("max_concurrent_observed") != 1:
            errors.append("switch: concurrent workers exceeded 1")
        for key in ("cs_1", "en", "cs_2"):
            _validate_wav_record((details.get(key) or {}).get("wav"), f"switch.{key}", errors, check_disk=check_disk)
    elif check == "idle":
        if not details.get("still_alive_after_idle"):
            errors.append("idle: worker did not remain alive")
        _validate_wav_record((details.get("warmup") or {}).get("wav"), "idle.warmup", errors, check_disk=check_disk)
    else:
        errors.append(f"unknown lifecycle check: {check!r}")
    return errors


# ---------------------------------------------------------------------------
# CLI contract verification & lifecycle checks
# ---------------------------------------------------------------------------

def verify_piper_cli(
    *,
    piper_bin: str,
    espeak_dir: str,
    voices: dict[str, str],
    out_dir: Path,
    langs: tuple[str, ...] = ("cs", "en"),
    timeout_s: float = 120.0,
    guard: CoexistenceGuard | None = None,
) -> dict:
    """Verify installed Piper binary supports --json-input, output_file, and clean EOF exit."""
    out_root = guard_out_dir(out_dir)
    out_root.mkdir(parents=True, exist_ok=True)
    help_res = subprocess.run([piper_bin, "--help"], capture_output=True, text=True, timeout=10, check=False)
    help_text = (help_res.stdout or "") + "\n" + (help_res.stderr or "")
    if "--json-input" not in help_text:
        raise CliContractError(f"Installed piper CLI does not advertise --json-input (rc={help_res.returncode})")

    probe_dir = make_attempt_samples_dir(out_root, "verify_cli")
    probe_texts = {
        "cs": ("První testovací věta.", "Druhá testovací věta."),
        "en": ("First verification phrase.", "Second verification phrase."),
    }
    per_lang = {}
    for lang in langs:
        if guard is not None:
            guard.check_before_load()
        worker = ResidentPiperWorker(piper_bin, espeak_dir, voices[lang], cwd=probe_dir)
        try:
            with (guard.session(worker.owned_pids, worker.cancel) if guard is not None else _GuardSession(None, worker.owned_pids, worker.cancel)) as sess:
                startup = worker.start()
                r1 = worker.synthesize(
                    probe_texts[lang][0], probe_dir / f"{lang}_probe_1.wav",
                    timeout_s=timeout_s, session=sess, base_dir=probe_dir,
                )
                r2 = worker.synthesize(
                    probe_texts[lang][1], probe_dir / f"{lang}_probe_2.wav",
                    timeout_s=timeout_s, session=sess, base_dir=probe_dir,
                )
                if r1["wav"]["sha256"] == r2["wav"]["sha256"]:
                    raise CliContractError(f"Distinct probe texts produced identical WAV hash for {lang}")
                if not (r1["wav"]["non_silent"] and r2["wav"]["non_silent"]):
                    raise CliContractError(f"Probe WAV was silent for {lang}")
                shutdown = worker.close()
                sess.raise_if_tripped()
        finally:
            worker.close()
        if shutdown.get("returncode") != 0:
            raise CliContractError(f"Unclean EOF shutdown for {lang}: rc={shutdown.get('returncode')}")
        per_lang[lang] = {
            "voice_path": voices[lang],
            "voice_sha256": sha256_file(voices[lang]),
            "startup": startup,
            "req_1": r1,
            "req_2": r2,
            "shutdown": shutdown,
            "spawn_count": worker.spawn_count,
            "max_concurrent_observed": worker.max_concurrent_observed,
        }

    result = {
        "status": "ok",
        "provenance": collect_provenance(piper_bin, espeak_dir, voices),
        "help_returncode": help_res.returncode,
        "has_json_input": True,
        "languages": per_lang,
        "telemetry": read_system_telemetry(),
    }
    atomic_write_json(safe_child_path(out_root, "verify_cli.json"), result)
    return result


def run_lifecycle_check(
    check_name: str,
    *,
    piper_bin: str,
    espeak_dir: str,
    voices: dict[str, str],
    out_dir: Path,
    idle_seconds: float = 2.0,
    timeout_s: float = 120.0,
    resume: bool = False,
    guard: CoexistenceGuard | None = None,
) -> dict:
    """Execute one resumable E01 lifecycle/failure check with provenance fingerprinting."""
    if check_name not in LIFECYCLE_CHECKS:
        raise ValueError(f"Unknown lifecycle check: {check_name}")
    out_root = guard_out_dir(out_dir)
    out_root.mkdir(parents=True, exist_ok=True)
    trial_id = validate_trial_id(f"lifecycle_{check_name}")
    trial_path = safe_child_path(out_root, "trials", f"{trial_id}.json")
    prov = collect_provenance(piper_bin, espeak_dir, voices)
    l_inputs = _lifecycle_inputs(check_name, idle_seconds)
    fp = compute_request_fingerprint(
        kind="lifecycle",
        provenance_sha256=prov["provenance_sha256"],
        lifecycle_check=check_name,
        lifecycle_options=l_inputs,
    )
    if resume and trial_path.is_file():
        existing = json.loads(trial_path.read_text(encoding="utf-8"))
        if existing.get("status") == "ok" and not existing.get("contaminated"):
            if existing.get("request_fingerprint") != fp:
                raise ValueError(f"Incompatible cached lifecycle trial {trial_id}: fingerprint mismatch")
            if not validate_lifecycle_record(existing, check_disk=True):
                return existing

    if guard is not None:
        guard.check_before_load()
    samples_dir = make_attempt_samples_dir(out_root, trial_id)
    telem_before = read_system_telemetry()
    t0 = time.monotonic()

    try:
        abort_ev = threading.Event()
        worker = ResidentPiperWorker(piper_bin, espeak_dir, voices["cs"], cwd=samples_dir)

        def _abort_residency():
            abort_ev.set()
            worker.cancel()

        with (guard.session(worker.owned_pids, _abort_residency) if guard is not None else _GuardSession(None, worker.owned_pids, _abort_residency)) as sess:
            try:
                if check_name == "repeated":
                    text = l_inputs["text"]
                    r1 = worker.synthesize(text, samples_dir / "rep_1.wav", timeout_s=timeout_s, session=sess, base_dir=samples_dir)
                    r2 = worker.synthesize(text, samples_dir / "rep_2.wav", timeout_s=timeout_s, session=sess, base_dir=samples_dir)
                    r3 = worker.synthesize(text, samples_dir / "rep_3.wav", timeout_s=timeout_s, session=sess, base_dir=samples_dir)
                    shutdown = worker.close()
                    sess.raise_if_tripped()
                    ok = (
                        worker.spawn_count == 1
                        and worker.max_concurrent_observed == 1
                        and r1["pid"] == r2["pid"] == r3["pid"]
                        and all(r["wav"]["non_silent"] for r in (r1, r2, r3))
                        and shutdown["returncode"] == 0
                    )
                    details = {"requests": [r1, r2, r3], "spawn_count": worker.spawn_count, "shutdown": shutdown}

                elif check_name == "different":
                    results = []
                    for idx, item in enumerate(l_inputs["items"]):
                        r = worker.synthesize(
                            item["text"], samples_dir / f"diff_{idx}_{item['case_id']}.wav",
                            timeout_s=timeout_s, session=sess, base_dir=samples_dir,
                        )
                        results.append({"case_id": item["case_id"], "text": item["text"], "result": r})
                    shutdown = worker.close()
                    sess.raise_if_tripped()
                    hashes = [x["result"]["wav"]["sha256"] for x in results]
                    ok = (
                        worker.spawn_count == 1
                        and len(set(hashes)) == len(hashes)
                        and all(x["result"]["wav"]["non_silent"] for x in results)
                        and shutdown["returncode"] == 0
                    )
                    details = {"items": results, "distinct_hashes": len(set(hashes)), "shutdown": shutdown}

                elif check_name == "cancel":
                    long_text, short_text = l_inputs["cancel_text"], l_inputs["follow_text"]
                    cancelled_wav = samples_dir / "cancelled_req_a.wav"
                    follow_wav = samples_dir / "after_cancel_req_b.wav"
                    req_a_outcome: dict = {}
                    started_ev = threading.Event()
                    warmup = worker.synthesize(l_inputs["warmup"], samples_dir / "warmup.wav", timeout_s=timeout_s, session=sess, base_dir=samples_dir)
                    pid_before = warmup["pid"]

                    def _run_a():
                        try:
                            req_a_outcome["result"] = worker.synthesize(
                                long_text, cancelled_wav, timeout_s=timeout_s, started_event=started_ev, session=sess, base_dir=samples_dir
                            )
                        except RequestCancelledError as exc:
                            req_a_outcome["cancelled_exc"] = str(exc)
                        except GuardError as exc:
                            req_a_outcome["guard_exc"] = exc
                        except Exception as exc:
                            req_a_outcome["other_exc"] = f"{type(exc).__name__}: {exc}"

                    th = threading.Thread(target=_run_a, daemon=True)
                    th.start()
                    started_ev.wait(timeout=15.0)
                    time.sleep(0.02)
                    sess.raise_if_tripped()
                    c_t0 = time.monotonic()
                    cancel_info = worker.cancel()
                    th.join(timeout=15.0)
                    cancel_elapsed_s = round(time.monotonic() - c_t0, 6)
                    if "guard_exc" in req_a_outcome:
                        raise req_a_outcome["guard_exc"]
                    sess.raise_if_tripped()

                    req_b = worker.synthesize(short_text, follow_wav, timeout_s=timeout_s, session=sess, base_dir=samples_dir)
                    shutdown = worker.close()
                    sess.raise_if_tripped()

                    leaked = cancelled_wav.exists()
                    ok = (
                        "cancelled_exc" in req_a_outcome
                        and not leaked
                        and req_b["pid"] != pid_before
                        and req_b["wav"]["non_silent"]
                        and worker.max_concurrent_observed == 1
                        and shutdown["returncode"] == 0
                    )
                    details = {
                        "warmup": warmup, "cancel_elapsed_s": cancel_elapsed_s, "cancel_info": cancel_info,
                        "req_a_outcome": req_a_outcome, "cancelled_wav_exists_after": leaked,
                        "req_b": req_b, "max_concurrent_observed": worker.max_concurrent_observed, "shutdown": shutdown,
                    }

                elif check_name == "crash":
                    long_text, text = l_inputs["crash_text"], l_inputs["recover_text"]
                    crash_wav = samples_dir / "during_crash.wav"
                    recovered_wav = samples_dir / "after_crash.wav"
                    crash_outcome: dict = {}
                    started_ev = threading.Event()
                    first = worker.synthesize(l_inputs["before_text"], samples_dir / "before_crash.wav", timeout_s=timeout_s, session=sess, base_dir=samples_dir)
                    pid_crashed = first["pid"]

                    def _run_crash():
                        try:
                            crash_outcome["result"] = worker.synthesize(
                                long_text, crash_wav, timeout_s=timeout_s, started_event=started_ev, session=sess, base_dir=samples_dir
                            )
                        except WorkerCrashedError as exc:
                            crash_outcome["crash_exc"] = {"error": str(exc), "returncode": exc.returncode}
                        except GuardError as exc:
                            crash_outcome["guard_exc"] = exc
                        except Exception as exc:
                            crash_outcome["other_exc"] = f"{type(exc).__name__}: {exc}"

                    th = threading.Thread(target=_run_crash, daemon=True)
                    th.start()
                    started_ev.wait(timeout=15.0)
                    time.sleep(0.02)
                    sess.raise_if_tripped()
                    os.kill(pid_crashed, signal.SIGKILL)
                    th.join(timeout=15.0)
                    if "guard_exc" in crash_outcome:
                        raise crash_outcome["guard_exc"]
                    if crash_wav.exists() and not crash_wav.is_symlink():
                        try:
                            crash_wav.unlink()
                        except OSError:
                            pass
                    sess.raise_if_tripped()
                    recovered = worker.synthesize(text, recovered_wav, timeout_s=timeout_s, session=sess, base_dir=samples_dir)
                    shutdown = worker.close()
                    sess.raise_if_tripped()
                    ok = (
                        "crash_exc" in crash_outcome
                        and recovered["pid"] != pid_crashed
                        and recovered["wav"]["non_silent"]
                        and worker.max_concurrent_observed == 1
                        and shutdown["returncode"] == 0
                    )
                    details = {
                        "before_crash": first, "crash_detected": crash_outcome,
                        "recovered": recovered, "max_concurrent_observed": worker.max_concurrent_observed, "shutdown": shutdown,
                    }

                elif check_name == "switch":
                    cs_text, en_text = l_inputs["cs_text"], l_inputs["en_text"]
                    r_cs1 = worker.synthesize(cs_text, samples_dir / "switch_1_cs.wav", timeout_s=timeout_s, session=sess, base_dir=samples_dir)
                    sess.raise_if_tripped()
                    sw_en = worker.switch_voice(voices["en"])
                    r_en = worker.synthesize(en_text, samples_dir / "switch_2_en.wav", timeout_s=timeout_s, session=sess, base_dir=samples_dir)
                    sess.raise_if_tripped()
                    sw_cs = worker.switch_voice(voices["cs"])
                    r_cs2 = worker.synthesize(cs_text, samples_dir / "switch_3_cs.wav", timeout_s=timeout_s, session=sess, base_dir=samples_dir)
                    shutdown = worker.close()
                    sess.raise_if_tripped()
                    ok = (
                        worker.max_concurrent_observed == 1
                        and len({r_cs1["pid"], r_en["pid"], r_cs2["pid"]}) == 3
                        and all(r["wav"]["non_silent"] for r in (r_cs1, r_en, r_cs2))
                        and r_cs1["wav"]["sha256"] != r_en["wav"]["sha256"]
                        and sw_en["closed"]["returncode"] == 0
                        and sw_cs["closed"]["returncode"] == 0
                        and shutdown["returncode"] == 0
                    )
                    details = {
                        "cs_1": r_cs1, "switch_to_en": sw_en, "en": r_en, "switch_to_cs": sw_cs,
                        "cs_2": r_cs2, "max_concurrent_observed": worker.max_concurrent_observed, "shutdown": shutdown,
                    }

                else:  # idle
                    first = worker.synthesize(l_inputs["text"], samples_dir / "idle_warm.wav", timeout_s=timeout_s, session=sess, base_dir=samples_dir)
                    pid = first["pid"]
                    stat_start = read_proc_stat(pid)
                    mem_start = read_proc_memory_kib(pid) or {}
                    idle_t0 = time.monotonic()
                    abort_ev.wait(max(0.0, idle_seconds))
                    idle_elapsed = time.monotonic() - idle_t0
                    sess.raise_if_tripped()
                    stat_end = read_proc_stat(pid)
                    mem_end = read_proc_memory_kib(pid) or {}
                    still_alive = worker.pid == pid
                    shutdown = worker.close()
                    sess.raise_if_tripped()
                    idle_cpu_s = round(max(0.0, stat_end["cpu_s"] - stat_start["cpu_s"]), 6) if stat_start and stat_end else None
                    ok = still_alive and shutdown["returncode"] == 0 and (idle_cpu_s is None or idle_cpu_s < 0.25)
                    details = {
                        "warmup": first, "idle_seconds": round(idle_elapsed, 4),
                        "idle_rss_start_kib": mem_start.get("VmRSS", 0), "idle_rss_end_kib": mem_end.get("VmRSS", 0),
                        "idle_vmhwm_kib": mem_end.get("VmHWM", 0), "idle_cpu_s": idle_cpu_s,
                        "still_alive_after_idle": still_alive, "shutdown": shutdown,
                    }
            finally:
                worker.close()
    except GuardError as exc:
        contaminated = {
            "trial_id": trial_id, "kind": "lifecycle", "check": check_name,
            "status": "contaminated", "passed": False, "contaminated": True,
            "contamination": {"kind": exc.kind, "message": str(exc), "details": exc.details},
            "provenance": prov, "request_fingerprint": fp,
            "wall_s": round(time.monotonic() - t0, 6),
            "thermal_before": telem_before, "thermal_after": read_system_telemetry(),
        }
        atomic_write_json(trial_path, contaminated)
        raise

    result = {
        "trial_id": trial_id, "kind": "lifecycle", "check": check_name,
        "status": "ok" if ok else "failed", "passed": bool(ok), "contaminated": False,
        "provenance": prov, "request_fingerprint": fp,
        "wall_s": round(time.monotonic() - t0, 6),
        "thermal_before": telem_before, "thermal_after": read_system_telemetry(),
        "details": details,
    }
    errors = validate_lifecycle_record(result, check_disk=True)
    if errors:
        result.update(status="failed", passed=False, validation_errors=errors)
    atomic_write_json(trial_path, result)
    return result


# ---------------------------------------------------------------------------
# Individual paired & single-mode benchmark trials (resumable, safe, validated)
# ---------------------------------------------------------------------------

def run_benchmark_trial(
    *,
    trial_id: str,
    mode: str,
    case: dict,
    piper_bin: str,
    espeak_dir: str,
    voices: dict[str, str],
    out_dir: Path,
    order: str = "AB",
    warmup_text: str | None = None,
    resume: bool = False,
    max_temp_c: float | None = 75.0,
    max_cooldown_wait_s: float = 180.0,
    check_live_piper: bool = True,
    wait_live_piper_s: float = 30.0,
    timeout_s: float = 120.0,
    guard: CoexistenceGuard | None = None,
) -> dict:
    """Run one safe, resumable, fingerprint-bound benchmark trial."""
    trial_id = validate_trial_id(trial_id)
    out_root = guard_out_dir(out_dir)
    out_root.mkdir(parents=True, exist_ok=True)
    trial_path = safe_child_path(out_root, "trials", f"{trial_id}.json")

    lang = case["lang"]
    text = case["text"]
    warmup_phrase = warmup_text or ("Příprava hlasu." if lang == "cs" else "Voice ready.")
    if warmup_phrase == text:
        warmup_phrase = "Krátká zkouška." if lang == "cs" else "Short probe."

    prov = collect_provenance(piper_bin, espeak_dir, voices)
    fp = compute_request_fingerprint(
        kind="benchmark",
        provenance_sha256=prov["provenance_sha256"],
        mode=mode,
        order=order.upper(),
        case=case,
        warmup_text=warmup_phrase if mode in ("pair", "resident") else None,
    )

    if resume and trial_path.is_file():
        existing = json.loads(trial_path.read_text(encoding="utf-8"))
        if existing.get("status") == "ok" and not existing.get("contaminated"):
            if existing.get("request_fingerprint") != fp:
                raise ValueError(
                    f"Incompatible cached trial {trial_id}: requested mode/order/case/provenance differs from existing record"
                )
            errs = validate_measurements(mode, case, existing.get("measurements") or {}, check_disk=True)
            if not errs:
                return existing

    active_guard = guard or CoexistenceGuard(
        max_temp_c=max_temp_c,
        max_cooldown_wait_s=max_cooldown_wait_s,
        check_live_piper=check_live_piper,
        wait_live_piper_s=wait_live_piper_s,
        piper_name=os.path.basename(piper_bin),
    )
    guard_info = active_guard.check_before_load()
    telem_before = guard_info["telemetry"]
    voice_path = voices[lang]
    samples_dir = make_attempt_samples_dir(out_root, trial_id)
    work_parent = safe_child_path(out_root, "work")
    work_parent.mkdir(parents=True, exist_ok=True)

    t0 = time.monotonic()
    measurements: dict = {}
    with tempfile.TemporaryDirectory(prefix=f"e01_{trial_id}_", dir=str(work_parent)) as fresh_work:
        work_dir = Path(fresh_work)

        def _run_short():
            return run_short_lived_piper(
                piper_bin, espeak_dir, voice_path, text, samples_dir / "short_lived.wav",
                timeout_s=timeout_s, guard=active_guard, base_dir=samples_dir,
            )

        def _run_reader_cold():
            return run_deployed_reader_trial(
                piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices, lang=lang, text=text,
                work_cache_dir=work_dir / "cache_cold", samples_dir=samples_dir / "reader_cold",
                warm_cache=False, timeout_s=timeout_s, guard=active_guard,
            )

        def _run_reader_warm():
            return run_deployed_reader_trial(
                piper_bin=piper_bin, espeak_dir=espeak_dir, voices=voices, lang=lang, text=text,
                work_cache_dir=work_dir / "cache_warm", samples_dir=samples_dir / "reader_warm",
                warm_cache=True, timeout_s=timeout_s, guard=active_guard,
            )

        def _run_resident():
            active_guard.check_before_load()
            worker = ResidentPiperWorker(piper_bin, espeak_dir, voice_path, cwd=work_dir)
            try:
                with active_guard.session(worker.owned_pids, worker.cancel) as sess:
                    startup = worker.start()
                    warmup_req = worker.synthesize(
                        warmup_phrase, samples_dir / "resident_01_warmup_model_load.wav",
                        timeout_s=timeout_s, session=sess, base_dir=samples_dir,
                    )
                    warmup_req["case_role"] = "warmup_model_load"
                    warmup_req["text"] = warmup_phrase

                    warm_uncached = worker.synthesize(
                        text, samples_dir / "resident_02_warm_uncached.wav",
                        timeout_s=timeout_s, session=sess, base_dir=samples_dir,
                    )
                    warm_uncached["case_role"] = "measured_case"

                    warm_repeated = worker.synthesize(
                        text, samples_dir / "resident_03_warm_repeated.wav",
                        timeout_s=timeout_s, session=sess, base_dir=samples_dir,
                    )
                    warm_repeated["case_role"] = "measured_case_repeated"

                    split_clauses = case.get("clauses") or [text]
                    warm_split = None
                    if len(split_clauses) > 1:
                        clause_runs = []
                        for idx, clause in enumerate(split_clauses):
                            cr = worker.synthesize(
                                clause, samples_dir / f"resident_04_split_{idx:02d}.wav",
                                timeout_s=timeout_s, session=sess, base_dir=samples_dir,
                            )
                            clause_runs.append(cr)
                        split_total_s = sum(c["completion_s"] for c in clause_runs)
                        warm_split = {
                            "clause_count": len(clause_runs),
                            "first_usable_s": clause_runs[0]["completion_s"],
                            "completion_s": round(split_total_s, 6),
                            "audio_duration_s": round(sum(c["wav"]["duration_s"] for c in clause_runs), 4),
                            "child_cpu_s": round(sum(c["child_cpu_s"] or 0.0 for c in clause_runs), 6),
                            "peak_rss_kib": max(c["peak_rss_kib"] for c in clause_runs),
                            "clauses": clause_runs,
                        }
                    shutdown = worker.close()
                    sess.raise_if_tripped()
            finally:
                worker.close()
            return {
                "mode": "resident",
                "startup": startup,
                "first_request_warmup": warmup_req,
                "warm_uncached": warm_uncached,
                "warm_repeated": warm_repeated,
                "warm_split": warm_split,
                "spawn_count": worker.spawn_count,
                "max_concurrent_observed": worker.max_concurrent_observed,
                "shutdown": shutdown,
            }

        runners = {
            "short_lived": _run_short,
            "reader_cold": _run_reader_cold,
            "reader_warm_cache": _run_reader_warm,
            "resident": _run_resident,
        }
        if mode == "pair":
            seq = (
                ("resident", "short_lived", "reader_cold", "reader_warm_cache")
                if order.upper() == "BA"
                else ("short_lived", "reader_cold", "reader_warm_cache", "resident")
            )
        elif mode in runners:
            seq = (mode,)
        else:
            raise ValueError(f"Unknown mode: {mode}")

        try:
            for label in seq:
                measurements[label] = runners[label]()
        except GuardError as exc:
            contaminated = {
                "trial_id": trial_id, "kind": "benchmark", "mode": mode, "order": order.upper(),
                "status": "contaminated", "contaminated": True,
                "contamination": {"kind": exc.kind, "message": str(exc), "details": exc.details},
                "case": case, "provenance": prov, "request_fingerprint": fp,
                "guard": guard_info, "thermal_before": telem_before, "thermal_after": read_system_telemetry(),
                "wall_s": round(time.monotonic() - t0, 6), "measurements": measurements,
            }
            atomic_write_json(trial_path, contaminated)
            raise

    val_errors = validate_measurements(mode, case, measurements, check_disk=True)
    result = {
        "trial_id": trial_id, "kind": "benchmark", "mode": mode, "order": order.upper(),
        "status": "ok" if not val_errors else "failed",
        "contaminated": False,
        "validation_errors": val_errors,
        "case": case, "provenance": prov, "request_fingerprint": fp,
        "guard": guard_info, "thermal_before": telem_before, "thermal_after": read_system_telemetry(),
        "wall_s": round(time.monotonic() - t0, 6), "measurements": measurements,
    }
    atomic_write_json(trial_path, result)
    return result


# ---------------------------------------------------------------------------
# Summary aggregation with provenance & artifact verification (E01-02, E01-03, E01-05)
# ---------------------------------------------------------------------------

def _stat_block(values: list[float]) -> dict | None:
    clean = [float(v) for v in values if v is not None]
    if not clean:
        return None
    return {
        "n": len(clean),
        "median": round(statistics.median(clean), 6),
        "min": round(min(clean), 6),
        "max": round(max(clean), 6),
        "samples": [round(v, 6) for v in clean],
    }


def summarize_results(out_dir: Path, verify_artifacts: bool = True) -> dict:
    """Aggregate ONLY validated, uncontaminated, provenance-consistent trials."""
    out_root = guard_out_dir(out_dir)
    trials_dir = safe_child_path(out_root, "trials")
    bench_trials: list[dict] = []
    lifecycle_trials: list[dict] = []
    rejected_trials: list[dict] = []
    contaminated_trials: list[dict] = []
    expected_prov_sha: str | None = None

    if trials_dir.is_dir():
        for p in sorted(trials_dir.glob("*.json")):
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                rejected_trials.append({"file": p.name, "reason": f"corrupt json: {exc}"})
                continue
            tid = data.get("trial_id", p.stem)
            if data.get("contaminated") or data.get("status") == "contaminated":
                contaminated_trials.append({"trial_id": tid, "contamination": data.get("contamination")})
                continue
            prov_sha = (data.get("provenance") or {}).get("provenance_sha256")
            if not prov_sha:
                rejected_trials.append({"trial_id": tid, "reason": "missing provenance_sha256"})
                continue
            if expected_prov_sha is None:
                expected_prov_sha = prov_sha
            elif prov_sha != expected_prov_sha:
                rejected_trials.append({"trial_id": tid, "reason": f"provenance mismatch ({prov_sha} != {expected_prov_sha})"})
                continue

            if data.get("kind") == "lifecycle":
                l_errs = validate_lifecycle_record(data, check_disk=verify_artifacts)
                if not l_errs:
                    lifecycle_trials.append(data)
                else:
                    rejected_trials.append({"trial_id": tid, "reason": "lifecycle validation failed", "errors": l_errs})
            elif data.get("kind") == "benchmark":
                if data.get("status") != "ok":
                    rejected_trials.append({"trial_id": tid, "reason": f"status={data.get('status')}", "errors": data.get("validation_errors")})
                    continue
                errs = validate_measurements(
                    data.get("mode", ""),
                    data.get("case") or {},
                    data.get("measurements") or {},
                    check_disk=verify_artifacts,
                )
                if errs:
                    rejected_trials.append({"trial_id": tid, "reason": "validation failed", "errors": errs})
                    continue
                bench_trials.append(data)

    grouped: dict[tuple[str, str], list[dict]] = collections.defaultdict(list)
    for t in bench_trials:
        c = t["case"]
        grouped[(c["lang"], c["case_id"])].append(t)

    cases_summary = {}
    for (lang, cid), items in sorted(grouped.items()):
        key = f"{lang}:{cid}"
        sl_wall = [t["measurements"]["short_lived"]["completion_s"] for t in items if "short_lived" in t["measurements"]]
        sl_cpu = [t["measurements"]["short_lived"]["child_cpu_s"] for t in items if "short_lived" in t["measurements"]]
        sl_rss = [t["measurements"]["short_lived"]["peak_rss_kib"] for t in items if "short_lived" in t["measurements"]]
        rc_first = [t["measurements"]["reader_cold"]["first_usable_s"] for t in items if "reader_cold" in t["measurements"]]
        rc_comp = [t["measurements"]["reader_cold"]["completion_s"] for t in items if "reader_cold" in t["measurements"]]
        rc_cpu = [t["measurements"]["reader_cold"]["child_cpu_s"] for t in items if "reader_cold" in t["measurements"]]
        rc_rss = [t["measurements"]["reader_cold"]["peak_rss_kib"] for t in items if "reader_cold" in t["measurements"]]
        rw_first = [t["measurements"]["reader_warm_cache"]["first_usable_s"] for t in items if "reader_warm_cache" in t["measurements"]]
        rw_comp = [t["measurements"]["reader_warm_cache"]["completion_s"] for t in items if "reader_warm_cache" in t["measurements"]]
        res_warmup = [t["measurements"]["resident"]["first_request_warmup"]["completion_s"] for t in items if "resident" in t["measurements"]]
        res_load = [t["measurements"]["resident"]["first_request_warmup"].get("voice_loaded_s") for t in items if "resident" in t["measurements"]]
        res_warm = [t["measurements"]["resident"]["warm_uncached"]["completion_s"] for t in items if "resident" in t["measurements"]]
        res_rep = [t["measurements"]["resident"]["warm_repeated"]["completion_s"] for t in items if "resident" in t["measurements"]]
        res_cpu = [t["measurements"]["resident"]["warm_uncached"]["child_cpu_s"] for t in items if "resident" in t["measurements"]]
        res_rss = [t["measurements"]["resident"]["warm_uncached"]["peak_rss_kib"] for t in items if "resident" in t["measurements"]]
        res_split_first = [
            t["measurements"]["resident"]["warm_split"]["first_usable_s"]
            for t in items if "resident" in t["measurements"] and t["measurements"]["resident"].get("warm_split")
        ]
        res_split_comp = [
            t["measurements"]["resident"]["warm_split"]["completion_s"]
            for t in items if "resident" in t["measurements"] and t["measurements"]["resident"].get("warm_split")
        ]
        cases_summary[key] = {
            "lang": lang, "case_id": cid, "clause_count": items[0]["case"]["clause_count"],
            "short_lived_completion_s": _stat_block(sl_wall),
            "short_lived_cpu_s": _stat_block(sl_cpu),
            "short_lived_peak_rss_kib": _stat_block(sl_rss),
            "reader_cold_first_usable_s": _stat_block(rc_first),
            "reader_cold_completion_s": _stat_block(rc_comp),
            "reader_cold_cpu_s": _stat_block(rc_cpu),
            "reader_cold_peak_rss_kib": _stat_block(rc_rss),
            "reader_warm_cache_first_usable_s": _stat_block(rw_first),
            "reader_warm_cache_completion_s": _stat_block(rw_comp),
            "resident_voice_loaded_s": _stat_block(res_load),
            "resident_warmup_request_s": _stat_block(res_warmup),
            "resident_warm_uncached_s": _stat_block(res_warm),
            "resident_warm_repeated_s": _stat_block(res_rep),
            "resident_warm_split_first_s": _stat_block(res_split_first),
            "resident_warm_split_completion_s": _stat_block(res_split_comp),
            "resident_warm_cpu_s": _stat_block(res_cpu),
            "resident_peak_rss_kib": _stat_block(res_rss),
        }

    temps = [
        t["thermal_after"]["temp_c"]
        for t in bench_trials + lifecycle_trials
        if (t.get("thermal_after") or {}).get("temp_c") is not None
    ]
    summary = {
        "generated_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "provenance_sha256": expected_prov_sha,
        "benchmark_trial_count": len(bench_trials),
        "lifecycle_trial_count": len(lifecycle_trials),
        "contaminated_trials": contaminated_trials,
        "rejected_trials": rejected_trials,
        "cases": cases_summary,
        "lifecycle": {t["check"]: {"passed": t["passed"], "status": t["status"]} for t in lifecycle_trials},
        "temp_c_range": [min(temps), max(temps)] if temps else None,
    }
    atomic_write_json(safe_child_path(out_root, "summary.json"), summary)

    lines = [
        "# E01 Persistent Piper Summary",
        "",
        f"Provenance: `{expected_prov_sha}` | Valid trials: {len(bench_trials)} | "
        f"Lifecycle passed: {len(lifecycle_trials)} | Contaminated: {len(contaminated_trials)} | Rejected: {len(rejected_trials)}",
        "",
        "| Case | Short-lived (s) | Reader cold 1st / full (s) | Warm cache (s) | Resident warm uncached (s) | Resident peak RSS (KiB) |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for key, row in cases_summary.items():
        def _fmt(b):
            return "—" if not b else f"{b['median']:.3f} ({b['min']:.3f}–{b['max']:.3f})"
        lines.append(
            f"| {key} | {_fmt(row['short_lived_completion_s'])} | "
            f"{_fmt(row['reader_cold_first_usable_s'])} / {_fmt(row['reader_cold_completion_s'])} | "
            f"{_fmt(row['reader_warm_cache_first_usable_s'])} | "
            f"{_fmt(row['resident_warm_uncached_s'])} | {_fmt(row['resident_peak_rss_kib'])} |"
        )
    safe_child_path(out_root, "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return summary


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------

def _record_environment(out_root: Path, prov: dict, cases: list[dict]) -> None:
    env_path = safe_child_path(out_root, "environment.json")
    if env_path.is_file():
        try:
            prev = json.loads(env_path.read_text(encoding="utf-8"))
            if prev.get("provenance_sha256") == prov["provenance_sha256"]:
                return
            raise ValueError(
                f"Output directory {out_root} belongs to a different provenance "
                f"({prev.get('provenance_sha256')} != {prov['provenance_sha256']}); use a fresh --out-dir"
            )
        except (OSError, json.JSONDecodeError):
            pass
    atomic_write_json(env_path, {
        "timestamp_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "provenance_sha256": prov["provenance_sha256"],
        "provenance": prov,
        "fixture_count": len(cases),
        "fixture_manifest_sha256": sha256_json(cases),
        "telemetry": read_system_telemetry(),
    })


def _add_common_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--piper", default=reader_mod.PIPER, help="Path to piper binary")
    p.add_argument("--espeak", default=reader_mod.ESPEAK, help="Path to espeak-ng-data directory")
    p.add_argument("--voice-cs", default=reader_mod.VOICES["cs"], help="Czech voice ONNX path")
    p.add_argument("--voice-en", default=reader_mod.VOICES["en"], help="English voice ONNX path")
    p.add_argument("--out-dir", required=True, help="Isolated output directory (prefer device storage on Pi)")
    p.add_argument("--timeout", type=float, default=120.0, help="Per-request synthesis timeout (s)")
    p.add_argument("--max-temp-c", type=float, default=75.0, help="Thermal guard limit (C)")
    p.add_argument("--no-thermal-guard", action="store_true", help="Disable thermal guard")
    p.add_argument("--max-cooldown-wait", type=float, default=180.0, help="Max thermal cooldown wait (s)")
    p.add_argument("--allow-live-piper", action="store_true", help="Disable external live-Piper guard")
    p.add_argument("--wait-live-piper", type=float, default=30.0, help="Max wait for external piper (s)")
    p.add_argument("--resume", action="store_true", help="Reuse validated matching completed trials")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="E01 isolated persistent Piper benchmark")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list-cases", help="Print synthetic bilingual R01 fixture cases")
    p_list.add_argument("--all-cases", action="store_true")
    p_list.add_argument("--langs", default="cs,en")

    p_verify = sub.add_parser("verify-cli", help="Verify installed Piper --json-input contract")
    _add_common_args(p_verify)
    p_verify.add_argument("--langs", default="cs,en")

    p_trial = sub.add_parser("run-trial", help="Run one resumable individual benchmark trial")
    _add_common_args(p_trial)
    p_trial.add_argument("--mode", choices=("pair", "short_lived", "reader_cold", "reader_warm_cache", "resident"), default="pair")
    p_trial.add_argument("--lang", choices=("cs", "en"), required=True)
    p_trial.add_argument("--case", required=True, choices=EXTENDED_CASES)
    p_trial.add_argument("--trial-id", default=None)
    p_trial.add_argument("--order", choices=("AB", "BA"), default="AB")

    p_life = sub.add_parser("run-lifecycle", help="Run E01 lifecycle and failure checks")
    _add_common_args(p_life)
    p_life.add_argument("--checks", default=",".join(LIFECYCLE_CHECKS))
    p_life.add_argument("--idle-seconds", type=float, default=2.0)

    p_suite = sub.add_parser("run-suite", help="Run resumable alternating paired suite + optional lifecycle")
    _add_common_args(p_suite)
    p_suite.add_argument("--langs", default="cs,en")
    p_suite.add_argument("--cases", default=",".join(DEFAULT_CASES))
    p_suite.add_argument("--pairs", type=int, default=3)
    p_suite.add_argument("--include-lifecycle", action="store_true")
    p_suite.add_argument("--idle-seconds", type=float, default=2.0)

    p_sum = sub.add_parser("summarize", help="Aggregate validated trials in --out-dir")
    p_sum.add_argument("--out-dir", required=True)

    p_rw = sub.add_parser("_reader-worker", help=argparse.SUPPRESS)
    p_rw.add_argument("spec_path")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "_reader-worker":
        return _reader_worker_main(args.spec_path)
    if args.cmd == "list-cases":
        langs = tuple(x.strip() for x in args.langs.split(",") if x.strip())
        cases = build_r01_cases(EXTENDED_CASES if args.all_cases else DEFAULT_CASES, langs)
        print(json.dumps({"manifest_sha256": sha256_json(cases), "cases": cases}, indent=2, ensure_ascii=False))
        return 0

    out_root = guard_out_dir(args.out_dir)
    if args.cmd == "summarize":
        summary = summarize_results(out_root)
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0

    voices = {"cs": args.voice_cs, "en": args.voice_en}
    guard = CoexistenceGuard(
        max_temp_c=None if args.no_thermal_guard else args.max_temp_c,
        max_cooldown_wait_s=args.max_cooldown_wait,
        check_live_piper=not args.allow_live_piper,
        wait_live_piper_s=args.wait_live_piper,
        piper_name=os.path.basename(args.piper),
    )

    try:
        if args.cmd == "verify-cli":
            langs = tuple(x.strip() for x in args.langs.split(",") if x.strip())
            res = verify_piper_cli(
                piper_bin=args.piper, espeak_dir=args.espeak, voices=voices,
                out_dir=out_root, langs=langs, timeout_s=args.timeout, guard=guard,
            )
            print(json.dumps({"status": res["status"], "path": str(out_root / "verify_cli.json")}, indent=2))
            return 0

        if args.cmd == "run-trial":
            case = build_r01_cases((args.case,), (args.lang,))[0]
            prov = collect_provenance(args.piper, args.espeak, voices)
            out_root.mkdir(parents=True, exist_ok=True)
            _record_environment(out_root, prov, [case])
            tid = validate_trial_id(args.trial_id or f"{args.mode}_{args.lang}_{args.case}_{args.order}")
            res = run_benchmark_trial(
                trial_id=tid, mode=args.mode, case=case, piper_bin=args.piper, espeak_dir=args.espeak,
                voices=voices, out_dir=out_root, order=args.order, resume=args.resume,
                timeout_s=args.timeout, guard=guard,
            )
            print(json.dumps({"trial_id": tid, "status": res["status"], "errors": res.get("validation_errors")}, indent=2))
            return 0 if res["status"] == "ok" else 1

        if args.cmd == "run-lifecycle":
            checks = [x.strip() for x in args.checks.split(",") if x.strip()]
            prov = collect_provenance(args.piper, args.espeak, voices)
            out_root.mkdir(parents=True, exist_ok=True)
            _record_environment(out_root, prov, build_r01_cases())
            outcomes = {}
            for name in checks:
                res = run_lifecycle_check(
                    name, piper_bin=args.piper, espeak_dir=args.espeak, voices=voices,
                    out_dir=out_root, idle_seconds=args.idle_seconds, timeout_s=args.timeout,
                    resume=args.resume, guard=guard,
                )
                outcomes[name] = res["status"]
            summarize_results(out_root)
            print(json.dumps({"lifecycle": outcomes}, indent=2))
            return 0 if all(v == "ok" for v in outcomes.values()) else 1

        if args.cmd == "run-suite":
            langs = tuple(x.strip() for x in args.langs.split(",") if x.strip())
            cids = tuple(x.strip() for x in args.cases.split(",") if x.strip())
            cases = build_r01_cases(cids, langs)
            prov = collect_provenance(args.piper, args.espeak, voices)
            out_root.mkdir(parents=True, exist_ok=True)
            _record_environment(out_root, prov, cases)
            all_ok = True
            for pair_idx in range(1, args.pairs + 1):
                order = "AB" if pair_idx % 2 == 1 else "BA"
                for case in cases:
                    tid = f"pair{pair_idx}_{order}_{case['lang']}_{case['case_id']}"
                    res = run_benchmark_trial(
                        trial_id=tid, mode="pair", case=case, piper_bin=args.piper, espeak_dir=args.espeak,
                        voices=voices, out_dir=out_root, order=order, resume=args.resume,
                        timeout_s=args.timeout, guard=guard,
                    )
                    if res["status"] != "ok":
                        all_ok = False
            if args.include_lifecycle:
                for name in LIFECYCLE_CHECKS:
                    res = run_lifecycle_check(
                        name, piper_bin=args.piper, espeak_dir=args.espeak, voices=voices,
                        out_dir=out_root, idle_seconds=args.idle_seconds, timeout_s=args.timeout,
                        resume=args.resume, guard=guard,
                    )
                    if not res["passed"]:
                        all_ok = False
            summary = summarize_results(out_root)
            print(json.dumps(summary, indent=2, ensure_ascii=False))
            return 0 if all_ok else 1
    except GuardError as exc:
        print(json.dumps({"error": exc.kind, "message": str(exc), "details": exc.details}, indent=2), file=sys.stderr)
        return exc.exit_code
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
