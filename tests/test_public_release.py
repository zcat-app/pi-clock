import contextlib
import importlib.util
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "check-public.py"
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yml"


def _load_check_public():
    spec = importlib.util.spec_from_file_location("check_public", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec is not None and spec.loader is not None
    spec.loader.exec_module(module)
    return module


check_public = _load_check_public()


def _make_clean_tree(root: Path, gitignore: str = "/config.json\nstate/*.json\n") -> None:
    (root / ".gitignore").write_text(gitignore, encoding="utf-8")
    (root / "config.example.json").write_text(
        json.dumps(
            {
                "location": {"name": "Praha", "timezone": "Europe/Prague"},
                "health": {
                    "services": [
                        {"name": "example.com", "url": "https://example.com/", "local": False},
                        {"name": "dead port (demo)", "url": "http://127.0.0.1:9/", "local": True},
                    ]
                },
                "pid": {"enabled": False, "api_key": ""},
            }
        ),
        encoding="utf-8",
    )
    (root / "README.md").write_text("# sample\n", encoding="utf-8")


class PublicReleaseChecksTests(unittest.TestCase):
    def test_repo_config_and_gitignore_clean(self):
        self.assertEqual(check_public.check_gitignore(REPO_ROOT), [])
        self.assertEqual(check_public.check_example_config(REPO_ROOT), [])
        self_files = ["scripts/check-public.py", "tests/test_public_release.py"]
        self.assertEqual(check_public.check_home_paths(REPO_ROOT, self_files), [])
        self.assertEqual(check_public.check_private_ips(REPO_ROOT, self_files), [])
        if (REPO_ROOT / ".git").exists():
            findings, stats = check_public.run_checks(REPO_ROOT)
            self.assertEqual(stats["mode"], "git")
            self.assertEqual(findings, [], f"Unexpected hygiene findings: {findings}")
            self.assertGreater(stats["files_checked"], 0)

    def test_synthetic_filesystem_tree_passes_without_git(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_clean_tree(root)
            findings, stats = check_public.run_checks(root, use_git=False)
            self.assertEqual(findings, [])
            self.assertEqual(stats["mode"], "filesystem")
            self.assertGreaterEqual(stats["files_checked"], 3)

            out = io.StringIO()
            err = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = check_public.main(["--root", str(root), "--no-git"])
            self.assertEqual(rc, 0, err.getvalue())
            self.assertIn("OK:", out.getvalue())

    def test_gitignore_accepts_glob_config_pattern_and_rejects_missing(self):
        for content in (
            "config*.json\n!config.example.json\nstate/\n",
            "config*.json\nstate/*.json\n",
            "/config.json\n/state/\n",
        ):
            with self.subTest(content=content), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                _make_clean_tree(root, gitignore=content)
                self.assertEqual(check_public.check_gitignore(root), [])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_clean_tree(root, gitignore="__pycache__/\n")
            self.assertEqual(len(check_public.check_gitignore(root)), 2)

    def test_forbidden_paths_and_symlinks_rejected(self):
        for rel_path in (
            "config.json",
            "config.private.json",
            "sub/config.example.json",
            "vendor/piper/piper",
            "docs/vendor/name.onnx",
            "models/name.onnx",
            "models/name.onnx.json",
            "implementation/notes.md",
            "state/weather.json",
            "sub/state/weather.json",
            "docs/private/note",
            ".env",
            ".env.example",
            ".env.sample",
            "certs/device.pem",
            "keys/id_rsa",
            "screenshot.png",
            "docs/screenshot.png",
            "docs/screenshots/raw.png",
            "docs/screenshots/original-de-weather.png",
            "docs/screenshots/unknown-en-weather.png",
            "docs/screenshots/original-en-rss.png",
            "docs/screenshots/sub/original-en-weather.png",
        ):
            with self.subTest(rel_path=rel_path), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                _make_clean_tree(root)
                target = root / rel_path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"\x89PNG\r\n\x1a\n\x00" if rel_path.endswith(".png") else b"placeholder\n")
                findings, _ = check_public.run_checks(root, use_git=False)
                self.assertTrue(any(rel_path in item for item in findings), findings)

        for empty_dir in ("sub/state", "docs/private", "docs/vendor"):
            with self.subTest(empty_dir=empty_dir), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                _make_clean_tree(root)
                (root / empty_dir).mkdir(parents=True, exist_ok=True)
                findings, _ = check_public.run_checks(root, use_git=False)
                self.assertTrue(any(f"{empty_dir}/" in item for item in findings), findings)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_clean_tree(root)
            os.symlink(root / "README.md", root / "README.link")
            (root / "subdir").mkdir()
            os.symlink(root / "subdir", root / "dir.link")
            findings, _ = check_public.run_checks(root, use_git=False)
            self.assertTrue(any("README.link" in item and "symlink" in item for item in findings), findings)
            self.assertTrue(any("dir.link" in item and "symlink" in item for item in findings), findings)

    def test_allowed_docs_screenshots_pngs_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_clean_tree(root)
            for rel_path in (
                "docs/screenshots/original-cs-weather.png",
                "docs/screenshots/large-en-departures.png",
                "docs/screenshots/clear-cs-pid.png",
                "docs/screenshots/daylight-en-health.png",
                "docs/screenshots/original-en-settings.png",
            ):
                target = root / rel_path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"\x89PNG\r\n\x1a\n\x00")
            findings, _ = check_public.run_checks(root, use_git=False)
            self.assertEqual(findings, [])

    def test_forcibly_tracked_negatives_rejected_in_git_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_clean_tree(root)
            (root / ".git").mkdir()
            lan_ip = "192.168." + "1.42"
            bad_files = {
                "config.private.json": b"{}\n",
                "docs/vendor/name.onnx": b"\x00onnx",
                ".env.example": b"KEY=value\n",
                "docs/private/note": b"secret\n",
                "sub/state/weather.json": b"{}\n",
                "screenshot.png": b"\x89PNG\r\n\x1a\n\x00",
                "docs/guide.md": f"ssh pi@{lan_ip}\n".encode("utf-8"),
            }
            for rel_path, content in bad_files.items():
                target = root / rel_path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
            tracked = [".gitignore", "config.example.json", "README.md", *bad_files.keys()]
            fake_proc = subprocess.CompletedProcess(
                args=["git"],
                returncode=0,
                stdout=("\0".join(tracked) + "\0").encode("utf-8"),
                stderr=b"",
            )
            with mock.patch.object(check_public.subprocess, "run", return_value=fake_proc):
                findings, stats = check_public.run_checks(root, use_git=True)
            self.assertEqual(stats["mode"], "git")
            for rel_path in bad_files:
                self.assertTrue(any(rel_path in item for item in findings), (rel_path, findings))
            self.assertNotIn(lan_ip, "\n".join(findings))

    def test_example_config_enforces_exact_generic_rules(self):
        bad_cases = [
            ("api_key", lambda c: c["pid"].__setitem__("api_key", "placeholder")),
            ("pid_enabled", lambda c: c["pid"].__setitem__("enabled", True)),
            (
                "non_example_domain",
                lambda c: c["health"]["services"].append(
                    {"name": "other", "url": "https://example.org/", "local": False}
                ),
            ),
            (
                "url_userinfo",
                lambda c: c["health"]["services"].append(
                    {"name": "auth", "url": "https://" + "alice:pass" + "@example.com/", "local": False}
                ),
            ),
            (
                "lan_ip",
                lambda c: c["health"]["services"].append(
                    {"name": "lan", "url": "http://" + "192.168." + "1.50/", "local": True}
                ),
            ),
            (
                "local_domain",
                lambda c: c["health"]["services"].append(
                    {"name": "mdns", "url": "http://pi.local/", "local": True}
                ),
            ),
            (
                "query_string",
                lambda c: c["health"]["services"].append(
                    {"name": "q", "url": "https://example.com/?k=v", "local": False}
                ),
            ),
        ]
        for label, mutate in bad_cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                _make_clean_tree(root)
                cfg_path = root / "config.example.json"
                cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                mutate(cfg)
                cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
                findings = check_public.check_example_config(root)
                self.assertTrue(findings, f"Case {label} was not flagged")
                self.assertNotIn("alice:pass", "\n".join(findings))

    def test_home_path_detection_never_echoes_values(self):
        samples = (
            "/" + "home/" + "privateuser/project",
            "/" + "Users/" + "privateuser/project",
            "C:\\" + "Users\\" + "privateuser\\project",
        )
        for sample in samples:
            with self.subTest(sample=sample), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                _make_clean_tree(root)
                (root / "leak.txt").write_text(f"path = {sample}\n", encoding="utf-8")
                out = io.StringIO()
                err = io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc = check_public.main(["--root", str(root), "--no-git"])
                combined = out.getvalue() + err.getvalue()
                self.assertEqual(rc, 1)
                self.assertIn("leak.txt:1:", combined)
                self.assertNotIn(sample, combined)

    def test_private_lan_ip_detection_never_echoes_values(self):
        bad_samples = (
            "192.168." + "1.50",
            "10.0." + "0.5",
            "172.16." + "0.10",
            "169.254." + "1.2",
            "100.64." + "0.8",
            "fd00" + "::1",
            "fe80" + "::1",
        )
        for sample in bad_samples:
            with self.subTest(sample=sample), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                _make_clean_tree(root)
                doc = root / "docs" / "guide.md"
                doc.parent.mkdir(parents=True, exist_ok=True)
                doc.write_text(f"Connect to {sample}.\n", encoding="utf-8")
                out = io.StringIO()
                err = io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc = check_public.main(["--root", str(root), "--no-git"])
                combined = out.getvalue() + err.getvalue()
                self.assertEqual(rc, 1)
                self.assertIn("docs/guide.md:1:", combined)
                self.assertNotIn(sample, combined)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_clean_tree(root)
            doc = root / "docs" / "guide.md"
            doc.parent.mkdir(parents=True, exist_ok=True)
            doc.write_text(
                "Loopback 127.0.0.1 and ::1, doc 192.0.2.1, public 172.15.0.1 and 172.32.0.1, ver 1.10.2.3 and 10.1.2.3.4.\n",
                encoding="utf-8",
            )
            findings, _ = check_public.run_checks(root, use_git=False)
            self.assertEqual(findings, [])

    def test_ci_workflow_contract(self):
        text = WORKFLOW_PATH.read_text(encoding="utf-8")
        self.assertIn("permissions:\n  contents: read", text)
        self.assertNotRegex(text, r":\s*write\b")
        self.assertIn("runs-on: ubuntu-latest", text)
        self.assertIn("uses: actions/checkout@d23441a48e516b6c34aea4fa41551a30e30af803", text)
        self.assertIn("uses: actions/setup-python@ece7cb06caefa5fff74198d8649806c4678c61a1", text)
        self.assertGreaterEqual(text.count("persist-credentials: false"), 2)
        self.assertIn("requirements.txt", text)
        self.assertIn("SDL_VIDEODRIVER: dummy", text)
        self.assertIn("SDL_AUDIODRIVER: dummy", text)
        self.assertIn("python -B scripts/check-public.py", text)
        self.assertIn("python -B -m unittest discover -s tests -q", text)
        self.assertNotIn("unittest discover -s tests -t .", text)
        self.assertIn("fetch-depth: 0", text)
        self.assertIn("RUNNER_TEMP", text)
        self.assertIn(
            "https://github.com/gitleaks/gitleaks/releases/download/v8.30.1/gitleaks_8.30.1_linux_x64.tar.gz",
            text,
        )
        self.assertIn(
            "551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb",
            text,
        )
        self.assertIn("sha256sum --check", text)
        self.assertIn("git --redact --log-opts=--all", text)
        self.assertNotIn("docker run", text)
        self.assertNotIn("secrets.", text)


if __name__ == "__main__":
    unittest.main()
