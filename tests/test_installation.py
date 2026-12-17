"""Black-box checks against temporary targets. No apt, systemd or downloads."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class InstallationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.target = Path(tmp.name) / "device"

    def run_script(self, script, *extra, success=True):
        env = dict(os.environ, PATH=str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
        proc = subprocess.run(
            ["bash", str(ROOT / script), "--target", str(self.target), "--offline-test",
             "--non-interactive", *extra],
            cwd=self.target.parent, env=env, capture_output=True, text=True, timeout=160,
        )
        self.assertEqual(proc.returncode == 0, success, proc.stderr + proc.stdout)

    def test_release_switch_preserves_private_data(self):
        self.run_script("install.sh", "--dry-run")
        self.assertFalse(self.target.exists())
        self.run_script("install.sh")
        current = self.target / "current"
        first = current.resolve(strict=True)
        self.assertEqual((current / "config.json").stat().st_mode & 0o777, 0o600)
        samples = {"config.json": (current / "config.json").read_bytes() + b"\n",
                   "state/settings.json": b'{"sound":false}', "vendor/test": b"model"}
        for path, content in samples.items():
            (current / path).write_bytes(content)
        self.run_script("install.sh", success=False)
        self.run_script("update.sh", "--rollback", success=False)
        self.run_script("update.sh")
        self.assertNotEqual(first, current.resolve(strict=True))
        for path, content in samples.items():
            self.assertEqual((current / path).read_bytes(), content)
        self.run_script("update.sh", "--rollback")
        self.assertEqual(first, current.resolve(strict=True))
        for path, content in samples.items():
            self.assertEqual((current / path).read_bytes(), content)

    def test_refuse_legacy_target_and_unsafe_options(self):
        self.run_script("install.sh", "--service", success=False)
        self.run_script("install.sh", "--with-tts", success=False)
        self.target.mkdir()
        (self.target / "config.json").write_bytes(b"untouched")
        self.run_script("install.sh", success=False)
        self.run_script("update.sh", success=False)
        self.assertEqual((self.target / "config.json").read_bytes(), b"untouched")
        self.assertEqual(len(list(self.target.iterdir())), 1)

    def test_service_identity_and_failure_recovery(self):
        from unittest.mock import patch
        from deploy import manager
        target = self.target
        for directory, match in [(target / "current", True), (target / "legacy", False)]:
            info = f"User={os.getuid()}\nWorkingDirectory={directory}\n"
            with patch.object(manager.shutil, "which", return_value="systemctl"), patch.object(
                manager, "_run", return_value=subprocess.CompletedProcess([], 0, info)
            ):
                self.assertEqual(manager.managed_service_is_active(target), match)
        old, new = "releases/rel-before", "releases/rel-after"
        (target / old).mkdir(parents=True)
        (target / new).mkdir()
        (target / "current").symlink_to(old)
        with patch.object(manager, "restart_and_verify_service", side_effect=[False, True]) as restart:
            with self.assertRaises(manager.ManagerError):
                manager._switch_and_commit(
                    target, new_rel=new, new_dir=target / new, prev_rel=old,
                    mode=manager.MODE_REAL, service_was_active=True,
                    cleanup_new_on_failure=True, action_label="Update",
                )
            self.assertEqual(restart.call_count, 2)
        self.assertEqual((target / "current").resolve(), target / old)
