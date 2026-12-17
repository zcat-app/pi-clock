#!/usr/bin/env python3
"""Shared stdlib installer and updater for pi-clock managed user installations."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import pwd
import secrets
import shutil
import subprocess
import sys
import tempfile
import time

MARKER_NAME = ".pi-clock-managed.json"
MARKER_SCHEMA = 1
MODE_REAL = "real"
MODE_OFFLINE_TEST = "offline-test"
VALID_MODES = (MODE_REAL, MODE_OFFLINE_TEST)
SERVICE_NAME = "pi-clock.service"
SYSTEMD_UNIT = Path("/etc/systemd/system") / SERVICE_NAME
SYSTEMD_SEARCH_PATHS = (
    Path("/etc/systemd/system"),
    Path("/lib/systemd/system"),
    Path("/usr/lib/systemd/system"),
)
SYSTEM_PYTHON = "/usr/bin/python3"
RUNTIME_DIRS = ("app", "sources", "tts", "assets")
RUNTIME_FILES = ("config.example.json", "requirements.txt")
REQUIRED_SOURCE_PATHS = (
    "app/main.py",
    "app/demo.py",
    "sources/weather.py",
    "sources/pid.py",
    "sources/health.py",
    "sources/namedays.py",
    "tts/reader.py",
    "tts/texts.py",
    "assets/namedays.json",
    "config.example.json",
    "requirements.txt",
)
APT_PACKAGES = (
    "python3",
    "python3-pygame",
    "python3-requests",
    "python3-pil",
    "fonts-dejavu-core",
    "alsa-utils",
    "ca-certificates",
)
KEEP_RELEASES = 5
SERVICE_SETTLE_SECONDS = 2.0
COMPILE_CHECK = (
    "import pathlib, sys\n"
    "count = 0\n"
    "for arg in sys.argv[1:]:\n"
    "    for p in sorted(pathlib.Path(arg).rglob('*.py')):\n"
    "        compile(p.read_bytes(), str(p), 'exec')\n"
    "        count += 1\n"
    "if count == 0:\n"
    "    raise SystemExit('No Python files found to validate')\n"
)


class ManagerError(RuntimeError):
    """Expected operational or validation error reported cleanly to the user."""


def default_source() -> Path:
    return Path(__file__).resolve().parent.parent


def default_target() -> Path:
    return Path.home() / ".local" / "share" / "pi-clock"


def _is_tty() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _prompt_yes_no(question: str) -> bool:
    try:
        answer = input(f"{question} [y/N]: ").strip().lower()
    except EOFError:
        return False
    return answer in ("y", "yes")


def _refuse_symlink(path: Path) -> None:
    if path.is_symlink():
        raise ManagerError(f"Refusing symlink path: {path}")


def _ensure_real_dir(path: Path, mode: int | None = None) -> None:
    _refuse_symlink(path)
    if path.exists():
        if not path.is_dir():
            raise ManagerError(f"Refusing non-directory path: {path}")
        return
    path.mkdir(parents=True, exist_ok=False)
    if mode is not None:
        os.chmod(path, mode)


def _write_private_file(dest: Path, data: bytes, mode: int = 0o600) -> None:
    _refuse_symlink(dest)
    tmp_path = dest.parent / f".{dest.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, dest)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _run(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    capture: bool = False,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd is not None else None,
        env=env,
        text=True,
        capture_output=capture,
        timeout=timeout,
        check=False,
    )


def _resolve_python(offline_test: bool, *, allow_missing: bool = False) -> str:
    if offline_test:
        found = shutil.which("python3")
        if not found:
            raise ManagerError("python3 not found in PATH for --offline-test")
        return found
    if os.path.isfile(SYSTEM_PYTHON) and os.access(SYSTEM_PYTHON, os.X_OK):
        return SYSTEM_PYTHON
    if allow_missing:
        return SYSTEM_PYTHON
    raise ManagerError(f"System Python not found or not executable: {SYSTEM_PYTHON}")


def validate_source(source: Path, *, need_tts: bool = False, need_service: bool = False) -> Path:
    src = Path(source).expanduser()
    _refuse_symlink(src)
    if not src.is_dir():
        raise ManagerError(f"Local source checkout not found: {src}")
    source_real = src.resolve(strict=True)
    for dirname in RUNTIME_DIRS:
        p = source_real / dirname
        if p.is_symlink() or not p.is_dir():
            raise ManagerError(f"Source missing required directory '{dirname}': {source_real}")
        for dirpath, dirnames, filenames in os.walk(p, followlinks=False):
            dirnames[:] = [d for d in dirnames if d != "__pycache__"]
            for name in (*dirnames, *filenames):
                entry = Path(dirpath) / name
                if entry.is_symlink():
                    raise ManagerError(f"Refusing symlink inside source runtime: {entry}")
    for rel in (*RUNTIME_FILES, *REQUIRED_SOURCE_PATHS):
        p = source_real / rel
        if p.is_symlink() or not p.is_file():
            raise ManagerError(f"Source missing required file '{rel}': {source_real}")
    try:
        cfg = json.loads((source_real / "config.example.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ManagerError(f"Invalid source config.example.json: {exc}") from exc
    if not isinstance(cfg, dict):
        raise ManagerError("Source config.example.json must contain a JSON object")
    if need_tts:
        script = source_real / "deploy" / "setup-tts.sh"
        if script.is_symlink() or not script.is_file():
            raise ManagerError(f"Source missing deploy/setup-tts.sh: {script}")
    if need_service:
        tmpl = source_real / "deploy" / SERVICE_NAME
        if tmpl.is_symlink() or not tmpl.is_file():
            raise ManagerError(f"Source missing deploy/{SERVICE_NAME}: {tmpl}")
    return source_real


def read_marker(target: Path) -> dict[str, object]:
    marker = target / MARKER_NAME
    if marker.is_symlink() or not marker.is_file():
        raise ManagerError(
            f"Refusing to modify unmanaged or legacy directory without {MARKER_NAME}: {target}"
        )
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ManagerError(f"Invalid management marker {marker}: {exc}") from exc
    if (
        not isinstance(data, dict)
        or data.get("managed_by") != "pi-clock"
        or data.get("schema") != MARKER_SCHEMA
    ):
        raise ManagerError(f"Unrecognized management marker {marker}")
    return data


def _mode_name(offline_test: bool) -> str:
    return MODE_OFFLINE_TEST if offline_test else MODE_REAL


def _resolve_target_arg(args: argparse.Namespace) -> Path:
    raw = args.target
    if raw is None:
        if args.offline_test:
            raise ManagerError("--offline-test requires an explicit --target directory")
        return default_target()
    if isinstance(raw, str):
        raw = raw.strip()
    if not raw:
        raise ManagerError("Target directory cannot be empty")
    return Path(raw).expanduser()


def _check_marker_mode(marker: dict[str, object], offline_test: bool) -> str:
    expected = _mode_name(offline_test)
    actual = marker.get("mode")
    if actual not in VALID_MODES:
        raise ManagerError(f"Management marker missing or invalid mode: {actual!r}")
    if actual != expected:
        raise ManagerError(
            f"Refusing to run {expected} operation against {actual} installation"
        )
    return actual


def _validate_release_ref(target_real: Path, rel_ref: object, label: str) -> tuple[str, Path]:
    if not isinstance(rel_ref, str) or not rel_ref:
        raise ManagerError(f"Missing or invalid {label}: {rel_ref!r}")
    parts = rel_ref.split("/")
    if (
        len(parts) != 2
        or parts[0] != "releases"
        or not parts[1].startswith("rel-")
        or len(parts[1]) <= len("rel-")
        or parts[1] in (".", "..")
        or "\\" in parts[1]
        or "\x00" in parts[1]
    ):
        raise ManagerError(f"Invalid {label} (must be direct releases/rel-* path): {rel_ref!r}")
    releases_dir = target_real / "releases"
    if releases_dir.is_symlink() or not releases_dir.is_dir():
        raise ManagerError(f"Managed directory is missing or invalid: {releases_dir}")
    release_dir = releases_dir / parts[1]
    if release_dir.is_symlink() or not release_dir.is_dir():
        raise ManagerError(f"Invalid {label} directory (missing or symlink): {release_dir}")
    releases_real = releases_dir.resolve(strict=True)
    release_real = release_dir.resolve(strict=True)
    if release_real.parent != releases_real or release_real.name != parts[1]:
        raise ManagerError(f"{label} resolves outside managed releases: {rel_ref!r}")
    return rel_ref, release_real


def _is_live_release(target_real: Path, release_rel: str, release_dir: Path) -> bool:
    cur = target_real / "current"
    try:
        if cur.is_symlink():
            if os.readlink(cur) == release_rel:
                return True
            if cur.resolve(strict=False) == release_dir.resolve(strict=False):
                return True
    except OSError:
        return True
    return False


def write_marker(
    target: Path,
    current_rel: str | None,
    previous_rel: str | None = None,
    *,
    mode: str = MODE_REAL,
) -> None:
    if mode not in VALID_MODES:
        raise ManagerError(f"Invalid installation mode: {mode!r}")
    now = datetime.now(timezone.utc).isoformat()
    created_at = now
    marker = target / MARKER_NAME
    if marker.is_file() and not marker.is_symlink():
        try:
            existing = json.loads(marker.read_text(encoding="utf-8"))
            if isinstance(existing, dict) and isinstance(existing.get("created_at"), str):
                created_at = existing["created_at"]
        except (OSError, ValueError):
            pass
    payload = {
        "schema": MARKER_SCHEMA,
        "managed_by": "pi-clock",
        "mode": mode,
        "created_at": created_at,
        "updated_at": now,
        "current_release": current_rel,
        "previous_release": previous_rel,
    }
    _write_private_file(marker, (json.dumps(payload, indent=2) + "\n").encode("utf-8"), 0o644)


def validate_target_path(target: Path, source_real: Path | None = None) -> Path:
    _refuse_symlink(target)
    if target.exists() and not target.is_dir():
        raise ManagerError(f"Refusing non-directory target path: {target}")
    target_real = target.resolve(strict=False)
    if target_real == Path("/") or target_real == Path.home().resolve():
        raise ManagerError(f"Refusing unsafe target directory: {target_real}")
    if source_real is not None and (
        target_real == source_real
        or target_real in source_real.parents
        or source_real in target_real.parents
    ):
        raise ManagerError(f"Target ({target_real}) must be separate from source ({source_real})")
    return target_real


def check_install_target(target: Path, source_real: Path, *, offline_test: bool = False) -> Path:
    target_real = validate_target_path(target, source_real)
    if target.exists() and any(target.iterdir()):
        marker = read_marker(target_real)
        _check_marker_mode(marker, offline_test)
        cur = target_real / "current"
        if cur.is_symlink() or cur.exists():
            raise ManagerError(
                f"Target is already initialized ({cur} exists); use update.sh instead of install.sh."
            )
    return target_real


def check_update_target(
    target: Path,
    source_real: Path | None = None,
    *,
    offline_test: bool = False,
) -> tuple[Path, str]:
    target_real = validate_target_path(target, source_real)
    if not target.exists():
        raise ManagerError(f"Managed installation not found: {target}")
    marker = read_marker(target_real)
    _check_marker_mode(marker, offline_test)
    for sub in ("shared", "shared/state", "shared/vendor", "releases"):
        p = target_real / sub
        if p.is_symlink() or not p.is_dir():
            raise ManagerError(f"Managed directory is missing or invalid: {p}")
    cfg = target_real / "shared" / "config.json"
    if cfg.is_symlink():
        raise ManagerError(f"Refusing non-regular config file: {cfg}")
    if not cfg.is_file():
        raise ManagerError(f"Managed shared config is missing or invalid: {cfg}")
    cur = target_real / "current"
    if not cur.is_symlink():
        raise ManagerError(f"Managed current release symlink missing or invalid: {cur}")
    prev_rel, _ = _validate_release_ref(target_real, os.readlink(cur), "current release")
    return target_real, prev_rel


def init_managed_layout(target_real: Path, source_real: Path, *, mode: str = MODE_REAL) -> bool:
    _ensure_real_dir(target_real)
    _ensure_real_dir(target_real / "shared")
    _ensure_real_dir(target_real / "shared" / "state", 0o700)
    _ensure_real_dir(target_real / "shared" / "vendor", 0o755)
    _ensure_real_dir(target_real / "shared" / "vendor" / "voices", 0o755)
    _ensure_real_dir(target_real / "releases")
    cfg = target_real / "shared" / "config.json"
    _refuse_symlink(cfg)
    created_config = False
    if cfg.exists():
        if not cfg.is_file():
            raise ManagerError(f"Refusing non-regular config file: {cfg}")
    else:
        _write_private_file(cfg, (source_real / "config.example.json").read_bytes(), 0o600)
        created_config = True
    if not (target_real / MARKER_NAME).exists():
        write_marker(target_real, None, mode=mode)
    return created_config


def compile_python_tree(roots: list[Path], python_bin: str) -> None:
    res = _run([python_bin, "-c", COMPILE_CHECK, *(str(r) for r in roots)], capture=True)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "syntax error").strip()
        raise ManagerError(f"Python syntax check failed:\n{detail}")


def stage_release(source_real: Path, target_real: Path) -> tuple[str, Path]:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    release_id = f"rel-{stamp}-{secrets.token_hex(4)}"
    release_dir = target_real / "releases" / release_id
    release_dir.mkdir(mode=0o755)
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo")
    try:
        for dirname in RUNTIME_DIRS:
            shutil.copytree(source_real / dirname, release_dir / dirname, symlinks=False, ignore=ignore)
        for filename in RUNTIME_FILES:
            shutil.copy2(source_real / filename, release_dir / filename)
        os.symlink("../../shared/config.json", release_dir / "config.json")
        os.symlink("../../shared/state", release_dir / "state")
        os.symlink("../../shared/vendor", release_dir / "vendor")
    except Exception:
        shutil.rmtree(release_dir, ignore_errors=True)
        raise
    return release_id, release_dir


def _validate_release_tree(release_dir: Path) -> list[Path]:
    if release_dir.is_symlink() or not release_dir.is_dir():
        raise ManagerError(f"Invalid release directory: {release_dir}")
    for dirname in RUNTIME_DIRS:
        root = release_dir / dirname
        if root.is_symlink() or not root.is_dir():
            raise ManagerError(f"Release missing required directory '{dirname}': {release_dir}")
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            for name in (*dirnames, *filenames):
                entry = Path(dirpath) / name
                if entry.is_symlink():
                    raise ManagerError(f"Refusing symlink inside release: {entry}")
    for link_name, expected_target in (
        ("config.json", "../../shared/config.json"),
        ("state", "../../shared/state"),
        ("vendor", "../../shared/vendor"),
    ):
        link_path = release_dir / link_name
        if not link_path.is_symlink() or os.readlink(link_path) != expected_target:
            raise ManagerError(f"Release shared link '{link_name}' is missing or invalid: {link_path}")
    return [release_dir / d for d in ("app", "sources", "tts")]


def validate_release(release_dir: Path, python_bin: str) -> None:
    code_roots = _validate_release_tree(release_dir)
    compile_python_tree(code_roots, python_bin)
    with tempfile.TemporaryDirectory(prefix="pi-clock-smoke-") as smoke_dir:
        env = os.environ.copy()
        env["SDL_VIDEODRIVER"] = "dummy"
        env["SDL_AUDIODRIVER"] = "dummy"
        env["PYGAME_HIDE_SUPPORT_PROMPT"] = "1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        prev_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{release_dir}{os.pathsep}{prev_pp}" if prev_pp else str(release_dir)
        res = _run(
            [python_bin, "-m", "app.main", "--demo", "--screenshot", smoke_dir],
            cwd=release_dir,
            env=env,
            capture=True,
            timeout=120,
        )
        if res.returncode != 0:
            detail = (res.stderr or res.stdout or "").strip()
            raise ManagerError(f"Headless demo smoke test failed:\n{detail}")
        if not any(Path(smoke_dir).glob("*.png")):
            raise ManagerError("Headless demo smoke test produced no screenshots")


def run_tts_setup(source_real: Path, target_real: Path) -> None:
    script = source_real / "deploy" / "setup-tts.sh"
    vendor_dir = target_real / "shared" / "vendor"
    if vendor_dir.is_symlink() or not vendor_dir.is_dir():
        raise ManagerError(f"Refusing non-directory vendor path: {vendor_dir}")
    vendor_real = os.path.realpath(vendor_dir)
    env = os.environ.copy()
    env["PI_CLOCK_VENDOR_DIR"] = vendor_real
    print(f"Setting up Piper speech into {vendor_real}...")
    res = _run(["bash", str(script)], cwd=source_real, env=env)
    if res.returncode != 0:
        raise ManagerError(f"Speech setup failed with exit code {res.returncode}")


def switch_current(target_real: Path, release_rel: str) -> None:
    cur = target_real / "current"
    if not cur.is_symlink() and cur.exists():
        raise ManagerError(f"Refusing to overwrite non-symlink current path: {cur}")
    tmp_link = target_real / f".current.tmp.{os.getpid()}.{secrets.token_hex(4)}"
    try:
        os.symlink(release_rel, tmp_link)
        os.replace(tmp_link, cur)
    except Exception:
        tmp_link.unlink(missing_ok=True)
        raise


def create_backup(target_real: Path, release_id: str, prev_rel: str, source_real: Path) -> Path:
    backups_root = target_real / "backups"
    _ensure_real_dir(backups_root, 0o700)
    backup_dir = backups_root / release_id
    _ensure_real_dir(backup_dir, 0o700)
    for src, name in (
        (target_real / "shared" / "config.json", "config.json"),
        (target_real / "shared" / "state" / "settings.json", "settings.json"),
    ):
        if src.is_file() and not src.is_symlink():
            _write_private_file(backup_dir / name, src.read_bytes(), 0o600)
    meta = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "previous_release": prev_rel,
        "target_release": f"releases/{release_id}",
        "source": str(source_real),
    }
    _write_private_file(
        backup_dir / "metadata.json",
        (json.dumps(meta, indent=2) + "\n").encode("utf-8"),
        0o600,
    )
    return backup_dir


def prune_old_releases(target_real: Path, keep_names: set[str]) -> None:
    releases_dir = target_real / "releases"
    if releases_dir.is_symlink() or not releases_dir.is_dir():
        return
    protected = set(keep_names)
    cur = target_real / "current"
    try:
        if cur.is_symlink():
            protected.add(Path(os.readlink(cur)).name)
            cur_resolved = cur.resolve(strict=False)
            if cur_resolved.parent == releases_dir.resolve(strict=False):
                protected.add(cur_resolved.name)
    except OSError:
        return
    marker_path = target_real / MARKER_NAME
    if marker_path.is_file() and not marker_path.is_symlink():
        try:
            marker_data = json.loads(marker_path.read_text(encoding="utf-8"))
            if isinstance(marker_data, dict):
                for key in ("current_release", "previous_release"):
                    val = marker_data.get(key)
                    if isinstance(val, str) and val:
                        protected.add(Path(val).name)
        except (OSError, ValueError):
            pass
    managed = sorted(
        (p for p in releases_dir.iterdir() if p.is_dir() and not p.is_symlink() and p.name.startswith("rel-")),
        key=lambda p: p.name,
        reverse=True,
    )
    for old in managed[KEEP_RELEASES:]:
        if old.name not in protected:
            shutil.rmtree(old, ignore_errors=True)


def missing_apt_packages(with_tts: bool) -> list[str]:
    pkgs = list(APT_PACKAGES) + (["curl"] if with_tts else [])
    if not shutil.which("dpkg"):
        return pkgs
    return [
        pkg for pkg in pkgs
        if subprocess.run(["dpkg", "-s", pkg], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False).returncode != 0
    ]


def ensure_apt_deps(with_tts: bool) -> None:
    missing = missing_apt_packages(with_tts)
    if not missing:
        return
    print(f"Installing Raspberry Pi OS apt dependencies: {' '.join(missing)}")
    for cmd in (["sudo", "apt-get", "update"], ["sudo", "apt-get", "install", "-y", *missing]):
        if _run(cmd).returncode != 0:
            raise ManagerError(f"APT command failed: {' '.join(cmd)}")


def find_existing_service() -> Path | None:
    candidates = [SYSTEMD_UNIT]
    for base in SYSTEMD_SEARCH_PATHS:
        p = base / SERVICE_NAME
        if p not in candidates:
            candidates.append(p)
    for path in candidates:
        if path.is_symlink() or path.exists():
            return path
    return None


def render_service_unit(source_real: Path, target_real: Path, user: str, python_bin: str) -> str:
    current_dir = str(target_real / "current")
    if "%" in current_dir or "\\" in current_dir:
        raise ManagerError("Choose a service path without percent signs or backslashes.")
    for label, val in (("user", user), ("dir", current_dir), ("python", python_bin)):
        if not val or any(ch in val for ch in ("\n", "\r", "\x00")):
            raise ManagerError(f"Invalid systemd unit value for {label}: {val!r}")
    text = (source_real / "deploy" / SERVICE_NAME).read_text(encoding="utf-8")
    for token in ("__USER__", "__DIR__", "__PYTHON__"):
        if token not in text:
            raise ManagerError(f"Service template missing required placeholder: {token}")
    return text.replace("__USER__", user).replace("__DIR__", current_dir).replace("__PYTHON__", python_bin)


def service_is_active() -> bool:
    if not shutil.which("systemctl"):
        return False
    try:
        return _run(["systemctl", "is-active", "--quiet", SERVICE_NAME]).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _user_matches_uid(svc_user: str, uid: int) -> bool:
    if not svc_user:
        return False
    try:
        current_user: str | None = pwd.getpwuid(uid).pw_name
    except KeyError:
        current_user = None
    if current_user is not None and svc_user == current_user:
        return True
    if svc_user.isdigit():
        return int(svc_user) == uid
    try:
        return pwd.getpwnam(svc_user).pw_uid == uid
    except KeyError:
        return False


def service_matches_target(target_real: Path) -> bool:
    if not shutil.which("systemctl"):
        return False
    try:
        res = _run(
            ["systemctl", "show", "-p", "WorkingDirectory", "-p", "User", SERVICE_NAME],
            capture=True,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if res.returncode != 0:
        return False
    props: dict[str, str] = {}
    for line in (res.stdout or "").splitlines():
        if "=" in line:
            key, val = line.split("=", 1)
            props[key.strip()] = val.strip()
    wd = props.get("WorkingDirectory", "")
    svc_user = props.get("User", "")
    if not wd or not wd.startswith("/") or ".." in Path(wd).parts or not svc_user:
        return False
    expected_wd = os.path.normpath(str(target_real / "current"))
    if os.path.normpath(wd) != expected_wd:
        return False
    return _user_matches_uid(svc_user, os.getuid())


def managed_service_is_active(target_real: Path) -> bool:
    return service_is_active() and service_matches_target(target_real)


def _dry_run_service_note(offline_test: bool, service_was_active: bool) -> str:
    if offline_test:
        return "disabled (--offline-test)"
    if service_was_active:
        return f"restart active {SERVICE_NAME} (unit untouched)"
    if service_is_active():
        return f"active {SERVICE_NAME} does not match target/user (untouched)"
    return "not active (untouched)"


def restart_and_verify_service() -> bool:
    try:
        if _run(["sudo", "systemctl", "restart", SERVICE_NAME]).returncode != 0:
            return False
    except (OSError, subprocess.SubprocessError):
        return False
    if SERVICE_SETTLE_SECONDS > 0:
        time.sleep(SERVICE_SETTLE_SECONDS)
    return service_is_active()


def install_service(source_real: Path, target_real: Path, python_bin: str) -> None:
    existing = find_existing_service()
    if existing is not None:
        raise ManagerError(f"Refusing to overwrite existing systemd service unit: {existing}")
    user = pwd.getpwuid(os.getuid()).pw_name
    unit_text = render_service_unit(source_real, target_real, user, python_bin)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as handle:
        tmp_unit = Path(handle.name)
        handle.write(unit_text)
    try:
        for cmd in (
            ["sudo", "install", "-m", "0644", str(tmp_unit), str(SYSTEMD_UNIT)],
            ["sudo", "systemctl", "daemon-reload"],
            ["sudo", "systemctl", "enable", "--now", SERVICE_NAME],
        ):
            if _run(cmd).returncode != 0:
                raise ManagerError(f"Systemd command failed: {' '.join(cmd)}")
    finally:
        tmp_unit.unlink(missing_ok=True)
    if SERVICE_SETTLE_SECONDS > 0:
        time.sleep(SERVICE_SETTLE_SECONDS)
    if not service_is_active():
        raise ManagerError(
            f"{SERVICE_NAME} failed to stay active. Inspect logs with: journalctl -u {SERVICE_NAME} -n 30"
        )


def maybe_edit_config(config_path: Path) -> None:
    editor = shutil.which(os.environ.get("EDITOR") or "nano") or shutil.which("vi")
    if not editor:
        print(f"No editor found; edit configuration manually at: {config_path}")
        return
    if _run([editor, str(config_path)]).returncode:
        raise ManagerError("Configuration editor failed. Retry installation.")
    try:
        parsed = json.loads(config_path.read_text(encoding="utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("top-level JSON must be an object")
    except (OSError, ValueError) as exc:
        raise ManagerError(f"Fix invalid JSON in {config_path} before starting pi-clock.") from exc


def _switch_and_commit(
    target_real: Path,
    *,
    new_rel: str,
    new_dir: Path,
    prev_rel: str,
    mode: str,
    service_was_active: bool,
    cleanup_new_on_failure: bool,
    action_label: str,
    backup_dir: Path | None = None,
) -> None:
    try:
        switch_current(target_real, new_rel)
    except Exception:
        if cleanup_new_on_failure and not _is_live_release(target_real, new_rel, new_dir):
            shutil.rmtree(new_dir, ignore_errors=True)
        raise

    service_running_new = False
    failure_reason: str | None = None
    failure_exc: Exception | None = None
    try:
        if service_was_active:
            try:
                restarted = bool(restart_and_verify_service())
            except Exception as exc:
                service_running_new = True
                failure_reason = f"{SERVICE_NAME} restart raised error: {exc}"
                failure_exc = exc
            else:
                if restarted:
                    service_running_new = True
                else:
                    failure_reason = f"{SERVICE_NAME} failed to stay active after switch"
        if failure_reason is None:
            try:
                write_marker(target_real, new_rel, previous_rel=prev_rel, mode=mode)
            except Exception as exc:
                failure_reason = f"marker write failed: {exc}"
                failure_exc = exc
    except Exception as exc:
        failure_reason = str(exc)
        failure_exc = exc

    if failure_reason is None:
        return

    print(f"{action_label} failed ({failure_reason}); restoring {prev_rel}...", file=sys.stderr)
    restored_link = False
    restore_notes: list[str] = []
    try:
        switch_current(target_real, prev_rel)
        restored_link = True
        restore_notes.append("previous link restored")
    except Exception as exc:
        restore_notes.append(f"failed to restore previous link: {exc}")

    restored_service = not service_was_active
    if service_was_active:
        if restored_link:
            try:
                restored_service = bool(restart_and_verify_service())
                restore_notes.append(
                    "previous release service active" if restored_service else "rollback restart also failed"
                )
            except Exception as exc:
                restored_service = False
                restore_notes.append(f"rollback restart raised error: {exc}")
        else:
            restore_notes.append("skipped service restart because previous link was not restored")

    if (
        cleanup_new_on_failure
        and restored_link
        and (not service_running_new or restored_service)
        and not _is_live_release(target_real, new_rel, new_dir)
    ):
        shutil.rmtree(new_dir, ignore_errors=True)

    if backup_dir is not None:
        restore_notes.append(f"backup: {backup_dir}")
    msg = f"{action_label} reverted after {failure_reason} ({'; '.join(restore_notes)})."
    if failure_exc is not None:
        raise ManagerError(msg) from failure_exc
    raise ManagerError(msg)


def cmd_install(args: argparse.Namespace) -> int:
    if args.offline_test and (args.service or args.with_tts):
        raise ManagerError("--offline-test cannot be combined with --service or --with-tts (no systemd/network)")
    if not args.offline_test and os.geteuid() == 0:
        raise ManagerError("Run install.sh as your normal user, not root (sudo is used only for apt/systemd).")
    target_path = _resolve_target_arg(args)
    interactive = not args.non_interactive and not args.offline_test and not args.dry_run and _is_tty()
    if interactive:
        if not args.with_tts:
            args.with_tts = _prompt_yes_no("Install optional Piper speech (English voice Amy) via deploy/setup-tts.sh?")
        if not args.service:
            args.service = _prompt_yes_no("Install and start the pi-clock systemd kiosk service?")
    source_real = validate_source(Path(args.source), need_tts=args.with_tts, need_service=args.service)
    target_real = check_install_target(target_path, source_real, offline_test=args.offline_test)
    python_bin = _resolve_python(args.offline_test, allow_missing=args.dry_run)
    if args.service:
        existing = find_existing_service()
        if existing is not None:
            raise ManagerError(f"Refusing to overwrite existing systemd service unit: {existing}")
        render_service_unit(source_real, target_real, pwd.getpwuid(os.getuid()).pw_name, python_bin)
    if args.dry_run:
        check_py = python_bin if os.path.isfile(python_bin) else sys.executable
        compile_python_tree([source_real / d for d in ("app", "sources", "tts")], check_py)
        cfg_exists = (target_real / "shared" / "config.json").exists()
        print(f"[dry-run] install source={source_real} -> target={target_real}")
        print(f"[dry-run] python={python_bin} offline_test={args.offline_test}")
        if not args.offline_test:
            print(f"[dry-run] apt missing={missing_apt_packages(args.with_tts)}")
        print(f"[dry-run] config={'preserve existing' if cfg_exists else 'create from config.example.json (0600)'}")
        print(f"[dry-run] tts={'run deploy/setup-tts.sh before switch' if args.with_tts else 'disabled'}")
        print(f"[dry-run] service={'install & start ' + str(SYSTEMD_UNIT) if args.service else 'disabled'}")
        return 0
    if not args.offline_test:
        ensure_apt_deps(args.with_tts)
        python_bin = _resolve_python(False)
    mode = _mode_name(args.offline_test)
    created_config = init_managed_layout(target_real, source_real, mode=mode)
    cfg_path = target_real / "shared" / "config.json"
    if interactive and _prompt_yes_no(f"Open {cfg_path} in an editor for timezone, location, or PID?"):
        maybe_edit_config(cfg_path)
    try:
        if not isinstance(json.loads(cfg_path.read_text(encoding="utf-8")), dict):
            raise ValueError()
    except ValueError as exc:
        raise ManagerError(f"Invalid JSON object in {cfg_path}. Fix it and retry.") from exc
    release_id, release_dir = stage_release(source_real, target_real)
    release_rel = f"releases/{release_id}"
    try:
        validate_release(release_dir, python_bin)
        if args.with_tts:
            run_tts_setup(source_real, target_real)
        cur = target_real / "current"
        if cur.is_symlink() or cur.exists():
            raise ManagerError(
                f"Target is already initialized ({cur} exists); use update.sh instead of install.sh."
            )
        switch_current(target_real, release_rel)
        try:
            write_marker(target_real, release_rel, previous_rel=None, mode=mode)
        except Exception as exc:
            try:
                if cur.is_symlink() and os.readlink(cur) == release_rel:
                    cur.unlink()
            except OSError:
                pass
            raise ManagerError(f"Install reverted after marker write failure: {exc}") from exc
    except Exception:
        if not _is_live_release(target_real, release_rel, release_dir):
            shutil.rmtree(release_dir, ignore_errors=True)
        raise
    prune_old_releases(target_real, {release_id})
    if args.service:
        install_service(source_real, target_real, python_bin)
    cfg_note = "created from config.example.json" if created_config else "preserved existing"
    print(f"Installed pi-clock ({release_id}) -> {target_real / 'current'}")
    print(f"Config ({cfg_note}): {cfg_path}")
    return 0


def cmd_rollback(args: argparse.Namespace) -> int:
    if args.with_tts:
        raise ManagerError("--rollback cannot be combined with --with-tts")
    if not args.offline_test and os.geteuid() == 0:
        raise ManagerError("Run update.sh as your normal user, not root (sudo is used only for systemctl).")
    target_path = _resolve_target_arg(args)
    target_real, cur_rel = check_update_target(target_path, source_real=None, offline_test=args.offline_test)
    marker = read_marker(target_real)
    prev_rel, rollback_dir = _validate_release_ref(target_real, marker.get("previous_release"), "previous_release")
    if prev_rel == cur_rel:
        raise ManagerError(f"Refusing no-op rollback: previous_release matches current ({cur_rel})")
    python_bin = _resolve_python(args.offline_test, allow_missing=args.dry_run)
    service_was_active = (not args.offline_test) and managed_service_is_active(target_real)
    if args.dry_run:
        code_roots = _validate_release_tree(rollback_dir)
        check_py = python_bin if os.path.isfile(python_bin) else sys.executable
        compile_python_tree(code_roots, check_py)
        svc_note = _dry_run_service_note(args.offline_test, service_was_active)
        print(f"[dry-run] rollback target={target_real}")
        print(f"[dry-run] current={cur_rel} -> rollback={prev_rel} python={python_bin} offline_test={args.offline_test}")
        print(f"[dry-run] service={svc_note}")
        return 0
    validate_release(rollback_dir, python_bin)
    _switch_and_commit(
        target_real,
        new_rel=prev_rel,
        new_dir=rollback_dir,
        prev_rel=cur_rel,
        mode=_mode_name(args.offline_test),
        service_was_active=service_was_active,
        cleanup_new_on_failure=False,
        action_label="Rollback",
    )
    print(f"Rolled back pi-clock: {cur_rel} -> {prev_rel}")
    return 0


def cmd_update(args: argparse.Namespace) -> int:
    if getattr(args, "rollback", False):
        return cmd_rollback(args)
    if args.offline_test and args.with_tts:
        raise ManagerError("--offline-test cannot be combined with --with-tts (no network)")
    if not args.offline_test and os.geteuid() == 0:
        raise ManagerError("Run update.sh as your normal user, not root (sudo is used only for systemctl).")
    target_path = _resolve_target_arg(args)
    source_real = validate_source(Path(args.source), need_tts=args.with_tts)
    target_real, prev_rel = check_update_target(target_path, source_real, offline_test=args.offline_test)
    python_bin = _resolve_python(args.offline_test, allow_missing=args.dry_run)
    service_was_active = (not args.offline_test) and managed_service_is_active(target_real)
    if args.dry_run:
        check_py = python_bin if os.path.isfile(python_bin) else sys.executable
        compile_python_tree([source_real / d for d in ("app", "sources", "tts")], check_py)
        svc_note = _dry_run_service_note(args.offline_test, service_was_active)
        print(f"[dry-run] update source={source_real} -> target={target_real}")
        print(f"[dry-run] current={prev_rel} python={python_bin} offline_test={args.offline_test}")
        print(f"[dry-run] tts={'run deploy/setup-tts.sh before switch' if args.with_tts else 'unchanged'}")
        print(f"[dry-run] service={svc_note}")
        return 0
    if not args.offline_test:
        ensure_apt_deps(args.with_tts)
        python_bin = _resolve_python(False)
    release_id, release_dir = stage_release(source_real, target_real)
    release_rel = f"releases/{release_id}"
    try:
        validate_release(release_dir, python_bin)
        if args.with_tts:
            run_tts_setup(source_real, target_real)
        backup_dir = create_backup(target_real, release_id, prev_rel, source_real)
    except Exception:
        if not _is_live_release(target_real, release_rel, release_dir):
            shutil.rmtree(release_dir, ignore_errors=True)
        raise
    _switch_and_commit(
        target_real,
        new_rel=release_rel,
        new_dir=release_dir,
        prev_rel=prev_rel,
        mode=_mode_name(args.offline_test),
        service_was_active=service_was_active,
        cleanup_new_on_failure=True,
        action_label="Update",
        backup_dir=backup_dir,
    )
    prune_old_releases(target_real, {release_id, Path(prev_rel).name})
    print(f"Updated pi-clock: {prev_rel} -> {release_rel}")
    print(f"Backup saved: {backup_dir}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pi-clock-manager", description="Managed installer and updater for pi-clock.")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("install", "Install pi-clock from a local checkout into a managed user directory."),
        ("update", "Update an existing managed pi-clock installation from a local checkout."),
    ):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--source", default=str(default_source()), help="Local pi-clock checkout directory.")
        p.add_argument(
            "--target",
            default=None,
            help="Managed user install directory (default: ~/.local/share/pi-clock; required for --offline-test).",
        )
        p.add_argument("--with-tts", action="store_true", help="Run deploy/setup-tts.sh before switching release.")
        p.add_argument("--dry-run", action="store_true", help="Validate and print actions without modifying files.")
        p.add_argument("--offline-test", action="store_true", help="Isolated smoke-test mode using PATH python3 (no sudo/systemd/network).")
        p.add_argument("--non-interactive", action="store_true", help="Disable interactive prompts.")
        if name == "install":
            p.add_argument("--service", action="store_true", help="Install and start pi-clock.service (refuses if unit exists).")
        if name == "update":
            p.add_argument(
                "--rollback",
                action="store_true",
                help="Roll back to validated previous_release recorded in the management marker.",
            )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return cmd_install(args) if args.command == "install" else cmd_update(args)
    except ManagerError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Aborted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
