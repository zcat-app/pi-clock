#!/usr/bin/env python3
"""Offline public-release hygiene check (paths, ignore, example config, home paths, LAN IPs)."""

from __future__ import annotations

import argparse
import fnmatch
import ipaddress
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse

REPO_ROOT = Path(__file__).resolve().parent.parent
FORBIDDEN_DIRS = frozenset({"vendor", "implementation", "state", "private"})
SKIP_WALK_DIRS = frozenset({".git", ".venv", "venv", "__pycache__", ".pytest_cache"})
FORBIDDEN_FILES = frozenset({"config.json", "id_rsa", "id_ed25519", ".netrc", ".envrc", "credentials.json", "secrets.json"})
FORBIDDEN_EXTS = (".pem", ".key", ".p12", ".pfx", ".kdbx", ".ovpn", ".wav", ".sqlite", ".sqlite3", ".db", ".onnx", ".onnx.json")
ALLOWED_PNG_RE = re.compile(
    r"^docs/screenshots/(?:original|large|clear|daylight)-(?:cs|en)-(?:weather|pid|departures|health|settings)\.png$"
)
SENSITIVE_KEYS = ("api_key", "apikey", "token", "secret", "password", "auth", "credential")
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
HOME_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])/(?:home|Users)/[A-Za-z0-9._-]+/|[A-Za-z]:\\Users\\[A-Za-z0-9._-]+\\")
_OCTET = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
PRIVATE_IPV4_RE = re.compile(
    rf"(?<!\d)(?<!\d\.)(?:10\.{_OCTET}|172\.(?:1[6-9]|2\d|3[01])|192\.168|169\.254|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7]))\.{_OCTET}\.{_OCTET}(?!\d)(?!\.\d)"
)
PRIVATE_IPV6_RE = re.compile(
    r"(?<![0-9a-f:])(?:f[cd][0-9a-f]{2}|fe[89ab][0-9a-f]):(?::|[0-9a-f]{1,4}:)[0-9a-f:]*(?![0-9a-f:])",
    re.IGNORECASE,
)


def collect_files(root: Path, use_git: bool | None = None) -> tuple[list[str], str]:
    root = Path(root).resolve()
    if use_git is not False and (root / ".git").exists():
        try:
            proc = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], capture_output=True, check=False)
            if proc.returncode == 0:
                return sorted(p for p in proc.stdout.decode("utf-8", errors="surrogateescape").split("\0") if p), "git"
        except FileNotFoundError:
            pass
        if use_git is True:
            raise RuntimeError("git ls-files failed")
    paths: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        base, keep = Path(dirpath), []
        for d in sorted(dirnames):
            if d in SKIP_WALK_DIRS:
                continue
            p = base / d
            if p.is_symlink():
                paths.append(p.relative_to(root).as_posix())
            else:
                keep.append(d)
        dirnames[:] = keep
        for fname in sorted(filenames):
            if fname != ".DS_Store" and not fname.endswith((".pyc", ".pyo")):
                paths.append((base / fname).relative_to(root).as_posix())
    return sorted(paths), "filesystem"


def _gitignore_ignores(lines: list[str], rel_path: str) -> bool:
    ignored, parts = False, rel_path.split("/")
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        neg = line.startswith("!")
        pat = line[1:] if neg else line
        anchored, pat = pat.startswith("/"), pat.lstrip("/")
        if not pat:
            continue
        if pat.endswith("/"):
            dp = pat[:-1]
            hit = fnmatch.fnmatch(parts[0], dp) if anchored else any(fnmatch.fnmatch(p, dp) for p in parts[:-1])
        elif "/" in pat:
            hit = fnmatch.fnmatch(rel_path, pat)
        elif anchored:
            hit = fnmatch.fnmatch(rel_path, pat) or fnmatch.fnmatch(parts[0], pat)
        else:
            hit = any(fnmatch.fnmatch(p, pat) for p in parts)
        if hit:
            ignored = not neg
    return ignored


def check_gitignore(root: Path) -> list[str]:
    gi = root / ".gitignore"
    if not gi.is_file() or gi.is_symlink():
        return [".gitignore: missing or invalid"]
    lines = gi.read_text(encoding="utf-8", errors="replace").splitlines()
    out: list[str] = []
    if not _gitignore_ignores(lines, "config.json"):
        out.append(".gitignore: must ignore config.json")
    if not _gitignore_ignores(lines, "state/weather.json"):
        out.append(".gitignore: must ignore state/ runtime files")
    return out


def _is_forbidden_config(rel: str, lower: str) -> bool:
    return lower.startswith("config") and lower.endswith(".json") and rel != "config.example.json"


def _is_dotenv(lower: str) -> bool:
    return lower == ".env" or lower.startswith(".env.")


def check_paths(root: Path, files: list[str], mode: str) -> list[str]:
    out: list[str] = []
    seen_dirs: set[str] = set()
    for rel in files:
        if (root / rel).is_symlink():
            out.append(f"{rel}: symlinks are not allowed")
            continue
        parts = rel.split("/")
        lower = parts[-1].lower()
        forbidden_dir_idx = next((i for i, p in enumerate(parts[:-1]) if p.lower() in FORBIDDEN_DIRS), None)
        if forbidden_dir_idx is not None:
            dir_path = "/".join(parts[: forbidden_dir_idx + 1])
            seen_dirs.add(dir_path.lower())
            out.append(f"{rel}: forbidden directory '{dir_path}/'")
        elif lower in FORBIDDEN_FILES or _is_forbidden_config(rel, lower) or _is_dotenv(lower):
            out.append(f"{rel}: private file must not be present")
        elif lower.endswith(FORBIDDEN_EXTS):
            out.append(f"{rel}: forbidden private/runtime file extension")
        elif lower.endswith(".png") and not ALLOWED_PNG_RE.fullmatch(rel):
            out.append(f"{rel}: PNG must match docs/screenshots/<skin>-<lang>-<pane>.png")
    if mode == "filesystem":
        for dirpath, dirnames, _ in os.walk(root, topdown=True, followlinks=False):
            base, keep = Path(dirpath), []
            for d in sorted(dirnames):
                if d in SKIP_WALK_DIRS:
                    continue
                p = base / d
                if p.is_symlink():
                    continue
                rel_dir = p.relative_to(root).as_posix()
                if d.lower() in FORBIDDEN_DIRS:
                    if rel_dir.lower() not in seen_dirs and rel_dir.lower() != "state":
                        out.append(f"{rel_dir}/: forbidden directory must not exist")
                    continue
                keep.append(d)
            dirnames[:] = keep
    return out


def _check_sensitive_keys(obj: object, path: str, out: list[str]) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            child = f"{path}.{k}"
            if any(s in str(k).lower() for s in SENSITIVE_KEYS) and v not in ("", None, False, [], {}):
                out.append(f"config.example.json: sensitive key {child} must be empty")
            _check_sensitive_keys(v, child, out)
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            _check_sensitive_keys(item, f"{path}[{i}]", out)


def check_example_config(root: Path) -> list[str]:
    cfg_path = root / "config.example.json"
    if not cfg_path.is_file() or cfg_path.is_symlink():
        return ["config.example.json: missing or invalid"]
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return [f"config.example.json: invalid JSON ({type(exc).__name__})"]
    if not isinstance(data, dict):
        return ["config.example.json: root must be a JSON object"]
    out: list[str] = []
    pid = data.get("pid")
    if not isinstance(pid, dict) or pid.get("enabled") is not False or pid.get("api_key") != "":
        out.append("config.example.json: pid must have enabled=false and blank api_key")
    services = data.get("health", {}).get("services") if isinstance(data.get("health"), dict) else None
    if not isinstance(services, list):
        out.append("config.example.json: health.services must be a list")
    else:
        for i, svc in enumerate(services):
            url = svc.get("url") if isinstance(svc, dict) else None
            parsed = urlparse(url) if isinstance(url, str) else None
            host = (parsed.hostname or "").lower().rstrip(".") if parsed else ""
            allowed = LOOPBACK_HOSTS if isinstance(svc, dict) and svc.get("local") is True else frozenset({"example.com"})
            if not parsed or parsed.scheme not in ("http", "https") or parsed.username or parsed.password or parsed.query or host not in allowed:
                out.append(f"config.example.json: health.services[{i}].url must use generic example.com or local loopback only")
    _check_sensitive_keys(data, "$", out)
    return out


def _iter_text_lines(root: Path, files: list[str]):
    for rel in files:
        p = root / rel
        if p.is_symlink() or not p.is_file():
            continue
        try:
            raw = p.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw:
            continue
        for lineno, line in enumerate(raw.decode("utf-8", errors="replace").splitlines(), start=1):
            yield rel, lineno, line


def check_home_paths(root: Path, files: list[str]) -> list[str]:
    return [
        f"{rel}:{lineno}: machine-specific home path"
        for rel, lineno, line in _iter_text_lines(root, files)
        if HOME_PATH_RE.search(line)
    ]


def _has_private_lan_ip(line: str) -> bool:
    if PRIVATE_IPV4_RE.search(line):
        return True
    for match in PRIVATE_IPV6_RE.finditer(line):
        cand = match.group(0)
        if cand.endswith(":") and not cand.endswith("::"):
            cand = cand[:-1]
        try:
            addr = ipaddress.IPv6Address(cand)
        except ValueError:
            continue
        if addr.is_private or addr.is_link_local:
            return True
    return False


def check_private_ips(root: Path, files: list[str]) -> list[str]:
    return [
        f"{rel}:{lineno}: private LAN IP address"
        for rel, lineno, line in _iter_text_lines(root, files)
        if _has_private_lan_ip(line)
    ]


def run_checks(root: Path = REPO_ROOT, use_git: bool | None = None) -> tuple[list[str], dict[str, object]]:
    root = Path(root).resolve()
    files, mode = collect_files(root, use_git=use_git)
    findings = (
        check_paths(root, files, mode)
        + check_gitignore(root)
        + check_example_config(root)
        + check_home_paths(root, files)
        + check_private_ips(root, files)
    )
    return findings, {"mode": mode, "files_checked": len(files)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Offline public-release hygiene check.")
    ap.add_argument("--root", type=Path, default=REPO_ROOT)
    ap.add_argument("--no-git", action="store_true")
    args = ap.parse_args(argv)
    findings, stats = run_checks(args.root, use_git=False if args.no_git else None)
    if findings:
        print(f"FAIL: {len(findings)} issue(s) (mode={stats['mode']}, files={stats['files_checked']}):", file=sys.stderr)
        for item in findings:
            print(f"  - {item}", file=sys.stderr)
        return 1
    print(f"OK: public-release hygiene clean (mode={stats['mode']}, files={stats['files_checked']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
