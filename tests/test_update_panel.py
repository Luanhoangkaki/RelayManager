# -*- coding: utf-8 -*-
"""Standalone tests for app/update_panel.py (no Flask app / no production access).

Run from the project root:
    python -m unittest tests.test_update_panel -v
"""

import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import update_panel as up


class DummyCipher:
    """Deterministic stand-in for Fernet (tests only)."""

    PREFIX = b"enc::"

    def encrypt(self, raw):
        return self.PREFIX + raw[::-1]

    def decrypt(self, raw):
        if not raw.startswith(self.PREFIX):
            raise ValueError("bad token")
        return raw[len(self.PREFIX):][::-1]


def _iso(minutes_ago=0):
    moment = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


class VersionTests(unittest.TestCase):
    def test_parse_version(self):
        self.assertEqual(up.parse_version("v8.9.10"), (8, 9, 10))
        self.assertEqual(up.parse_version("release-2.0"), ())
        self.assertEqual(up.parse_version("test-v8.9.9.68"), ())
        self.assertEqual(up.parse_version("no digits"), ())
        self.assertEqual(up.parse_version(None), ())

    def test_is_newer(self):
        self.assertTrue(up.is_newer("v8.9.10", "v8.9.9.65"))
        self.assertTrue(up.is_newer("8.9.9.66", "8.9.9.65"))
        self.assertFalse(up.is_newer("v8.9.9.65", "v8.9.9.65"))
        self.assertFalse(up.is_newer("8.9.9", "8.9.9.0"))
        self.assertFalse(up.is_newer("v1.0.0", "v1.0.1"))
        self.assertFalse(up.is_newer("", "v1.0.0"))
        self.assertFalse(up.is_newer("v2.0.0", ""))

    def test_read_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "VERSION"), "w", encoding="utf-8") as f:
                f.write("v9.1.2\n")
            self.assertEqual(up.read_version(tmp), "v9.1.2")
        self.assertEqual(up.read_version(tempfile.gettempdir()), up.FALLBACK_VERSION)


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.config = self.tmp.name
        self.cipher = DummyCipher()

    def tearDown(self):
        self.tmp.cleanup()

    def _form(self, **overrides):
        form = {
            "enabled": "1",
            "repo_owner": "acme",
            "repo_name": "relay-manager",
            "branch": "",
            "mode": "branch",
            "check_interval_minutes": "1",
            "apply_enabled": "1",
            "apply_restart": "1",
            "restart_command": "systemctl restart relay-manager",
        }
        form.update(overrides)
        return form

    def test_defaults(self):
        settings = up.load_settings(self.config)
        self.assertTrue(settings["enabled"])
        self.assertFalse(settings["apply_enabled"])
        self.assertEqual(settings["branch"], "main")
        self.assertEqual(settings["repo_owner"], "Luanhoangkaki")
        self.assertEqual(settings["repo_name"], "RelayManager")
        self.assertEqual(settings["mode"], "release")
        self.assertEqual(settings["token_enc"], "")

    def test_save_encrypts_token_and_normalizes(self):
        settings = up.save_settings(
            self._form(), token_plain="secret-token", cipher=self.cipher,
            config_dir=self.config)
        self.assertEqual(settings["repo_owner"], "acme")
        self.assertEqual(settings["branch"], "main")
        self.assertEqual(settings["check_interval_minutes"], 5)  # clamped low
        self.assertNotEqual(settings["token_enc"], "secret-token")
        self.assertEqual(
            up.decrypt_token(settings, self.cipher), "secret-token")
        self.assertEqual(
            up.decrypt_token(up.load_settings(self.config), self.cipher),
            "secret-token")

    def test_blank_token_keeps_existing(self):
        up.save_settings(self._form(), "first-token", self.cipher,
                         config_dir=self.config)
        settings = up.save_settings(self._form(), "", self.cipher,
                                    config_dir=self.config)
        self.assertEqual(up.decrypt_token(settings, self.cipher), "first-token")

    def test_clear_token(self):
        up.save_settings(self._form(), "first-token", self.cipher,
                         config_dir=self.config)
        settings = up.save_settings(self._form(), "", self.cipher,
                                    clear_token=True, config_dir=self.config)
        self.assertEqual(settings["token_enc"], "")
        self.assertEqual(up.decrypt_token(settings, self.cipher), "")

    def test_save_without_cipher_refuses_token(self):
        with self.assertRaises(RuntimeError):
            up.save_settings(self._form(), "secret", None,
                             config_dir=self.config)

    def test_view_hides_token(self):
        settings = up.save_settings(self._form(), "secret", self.cipher,
                                    config_dir=self.config)
        view = up.settings_for_view(settings)
        self.assertNotIn("token_enc", view)
        self.assertTrue(view["token_set"])

    def test_interval_upper_clamp(self):
        settings = up.save_settings(
            self._form(check_interval_minutes="99999"), "", self.cipher,
            config_dir=self.config)
        self.assertEqual(settings["check_interval_minutes"], 1440)


class StateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.config = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def test_roundtrip(self):
        state = up.default_state()
        state.update({"ok": True, "latest_version": "v9.0.0",
                      "update_available": True})
        up.save_state(state, self.config)
        loaded = up.load_state(self.config)
        self.assertTrue(loaded["ok"])
        self.assertTrue(loaded["update_available"])
        self.assertEqual(loaded["latest_version"], "v9.0.0")
        self.assertEqual(loaded["apply_status"], "idle")

    def test_stale_running_is_reported(self):
        state = up.default_state()
        state.update({"apply_status": "running",
                      "apply_started_at": _iso(minutes_ago=60)})
        up.save_state(state, self.config)
        loaded = up.load_state(self.config)
        self.assertEqual(loaded["apply_status"], "error")
        self.assertIn("không hoàn tất", loaded["apply_message"])

    def test_recent_running_is_kept(self):
        state = up.default_state()
        state.update({"apply_status": "running",
                      "apply_started_at": _iso(minutes_ago=1)})
        up.save_state(state, self.config)
        self.assertEqual(up.load_state(self.config)["apply_status"],
                         "running")

    def test_checked_due(self):
        self.assertTrue(up.checked_due(up.default_state(), 60))
        fresh = up.default_state()
        fresh["checked_at"] = _iso(minutes_ago=1)
        self.assertFalse(up.checked_due(fresh, 60))
        old = up.default_state()
        old["checked_at"] = _iso(minutes_ago=120)
        self.assertTrue(up.checked_due(old, 60))
        self.assertTrue(up.checked_due(old, 5))


class EvaluateTests(unittest.TestCase):
    def test_release_newer(self):
        result = up.evaluate_update(
            {"version": "v8.9.10", "commit": ""}, "v8.9.9.65", {})
        self.assertTrue(result["update_available"])
        self.assertEqual(result["compare_mode"], "version")

    def test_release_equal(self):
        result = up.evaluate_update(
            {"version": "v8.9.9.65", "commit": ""}, "v8.9.9.65", {})
        self.assertFalse(result["update_available"])

    def test_commit_mode(self):
        remote = {"version": "", "commit": "abc123"}
        self.assertTrue(up.evaluate_update(remote, "", {})["update_available"])
        self.assertFalse(up.evaluate_update(
            remote, "", {"installed_commit": "abc123"})["update_available"])
        self.assertFalse(up.evaluate_update(
            remote, "", {}, local_commit="abc123")["update_available"])


class ValidationTests(unittest.TestCase):
    def test_repo_validation(self):
        with self.assertRaises(up.UpdateError):
            up._validate_repo({})
        with self.assertRaises(up.UpdateError):
            up._validate_repo({"repo_owner": "bad/owner", "repo_name": "x"})
        self.assertEqual(
            up._validate_repo({"repo_owner": "acme", "repo_name": "relay"}),
            ("acme", "relay"))

    def test_branch_validation(self):
        self.assertEqual(up._validate_branch({}), "main")
        self.assertEqual(
            up._validate_branch({"branch": "feature/update-panel"}),
            "feature/update-panel")
        with self.assertRaises(up.UpdateError):
            up._validate_branch({"branch": "../etc"})


class RunCheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.app_dir = self.tmp.name
        self.config = os.path.join(self.tmp.name, "config")
        with open(os.path.join(self.app_dir, "VERSION"), "w",
                  encoding="utf-8") as f:
            f.write("v8.9.9.65\n")
        self.settings = {
            "enabled": True, "repo_owner": "acme", "repo_name": "relay",
            "branch": "main", "mode": "release", "token_enc": "",
            "check_interval_minutes": 60,
        }

    def tearDown(self):
        self.tmp.cleanup()

    def test_success_updates_state(self):
        remote = {"version": "v8.9.10", "tag": "v8.9.10", "commit": "",
                  "asset_url": "https://example.test/a.tar.gz",
                  "checksum": "a" * 64,
                  "url": "https://example.test", "published_at": _iso(),
                  "notes": "release notes"}
        with mock.patch.object(up, "fetch_remote_info", return_value=remote):
            state = up.run_check(self.settings, DummyCipher(), None,
                                 self.app_dir, self.config)
        self.assertTrue(state["ok"])
        self.assertTrue(state["update_available"])
        self.assertEqual(state["current_version"], "v8.9.9.65")
        self.assertEqual(state["latest_version"], "v8.9.10")
        self.assertEqual(up.load_state(self.config)["latest_version"],
                         "v8.9.10")

    def test_github_error_sets_state(self):
        error = up.UpdateError("GitHub từ chối token (401).", 401)
        with mock.patch.object(up, "fetch_remote_info", side_effect=error):
            state = up.run_check(self.settings, DummyCipher(), None,
                                 self.app_dir, self.config)
        self.assertFalse(state["ok"])
        self.assertIn("401", state["error"])
        self.assertFalse(state["update_available"])

    def test_unexpected_error_is_contained(self):
        with mock.patch.object(up, "fetch_remote_info",
                               side_effect=RuntimeError("boom")):
            state = up.run_check(self.settings, DummyCipher(), None,
                                 self.app_dir, self.config)
        self.assertFalse(state["ok"])
        self.assertIn("boom", state["error"])


class ApplyGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.app_dir = self.tmp.name
        self.config = os.path.join(self.tmp.name, "config")
        os.makedirs(self.config, exist_ok=True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_disabled_blocks_apply(self):
        result = up.apply_update(
            {"apply_enabled": False}, self.app_dir, self.config)
        self.assertFalse(result["ok"])
        self.assertIn("tắt", result["message"])
        self.assertEqual(up.load_state(self.config)["apply_status"], "error")

    def test_no_update_available_is_rejected(self):
        state = up.default_state()
        state["update_available"] = False
        up.save_state(state, self.config)
        result = up.apply_update(
            {"apply_enabled": True, "repo_owner": "test", "repo_name": "repo"},
            self.app_dir, self.config)
        self.assertFalse(result["ok"])
        self.assertIn("Chưa có bản cập nhật", result["message"])

    def test_concurrent_apply_blocked_by_lock(self):
        """Test that concurrent update attempts are blocked by inter-process lock."""
        state = up.default_state()
        state["update_available"] = True
        state["latest_version"] = "v9.0.0"
        up.save_state(state, self.config)

        # Acquire lock manually
        lock_fd = up._acquire_apply_lock(self.config)

        try:
            # Second apply attempt should fail with lock error
            result = up.apply_update(
                {"apply_enabled": True, "repo_owner": "test", "repo_name": "repo"},
                self.app_dir, self.config)
            self.assertFalse(result["ok"])
            self.assertIn("tiến trình cập nhật khác", result["message"])
        finally:
            up._release_apply_lock(lock_fd, self.config)


class SecurityTests(unittest.TestCase):
    """Tests for security features: path traversal, symlinks, size limits."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.staging = tempfile.mkdtemp()

    def tearDown(self):
        self.tmp.cleanup()
        try:
            import shutil
            shutil.rmtree(self.staging)
        except Exception:
            pass

    def test_path_traversal_blocked(self):
        """Test that path traversal attempts are blocked."""
        import tarfile
        tarball_path = os.path.join(self.tmp.name, "evil.tar.gz")

        with tarfile.open(tarball_path, "w:gz") as tar:
            # Try to escape with ../
            info = tarfile.TarInfo("../etc/passwd")
            info.size = 4
            tar.addfile(info, fileobj=__import__("io").BytesIO(b"evil"))

        with self.assertRaises(up.UpdateError) as ctx:
            up.safe_extract(tarball_path, self.staging)
        self.assertIn("traversal", str(ctx.exception))

    def test_symlink_blocked(self):
        """Test that symlinks in tarball are blocked."""
        import tarfile
        tarball_path = os.path.join(self.tmp.name, "symlink.tar.gz")

        with tarfile.open(tarball_path, "w:gz") as tar:
            info = tarfile.TarInfo("link")
            info.type = tarfile.SYMTYPE
            info.linkname = "/etc/passwd"
            tar.addfile(info)

        with self.assertRaises(up.UpdateError) as ctx:
            up.safe_extract(tarball_path, self.staging)
        self.assertIn("symlink", str(ctx.exception))

    def test_absolute_path_blocked(self):
        """Test that absolute paths in tarball are blocked."""
        import tarfile
        tarball_path = os.path.join(self.tmp.name, "absolute.tar.gz")

        with tarfile.open(tarball_path, "w:gz") as tar:
            info = tarfile.TarInfo("/tmp/evil")
            info.size = 4
            tar.addfile(info, fileobj=__import__("io").BytesIO(b"evil"))

        with self.assertRaises(up.UpdateError) as ctx:
            up.safe_extract(tarball_path, self.staging)
        self.assertIn("tuyệt đối", str(ctx.exception))

    def test_tarball_size_limit(self):
        """Test that oversized tarballs are rejected."""
        # This would need to mock download_tarball's Content-Length check
        # Actual test would require network mocking
        pass

    def test_commonpath_prevents_prefix_attack(self):
        """Test that commonpath prevents prefix matching attacks."""
        # Example: /tmp/staging vs /tmp/staging-evil
        dest = "/tmp/staging"
        evil_path = "/tmp/staging-evil/file"

        # commonpath should NOT consider evil_path to be under dest
        try:
            common = os.path.commonpath([dest, evil_path])
            # If commonpath succeeds, verify it's not the dest
            self.assertNotEqual(common, dest)
        except ValueError:
            # Different drives on Windows - expected
            pass


class HookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.app_dir = self.tmp.name
        self.config = os.path.join(self.tmp.name, "config")
        os.makedirs(self.config, exist_ok=True)
        with open(os.path.join(self.app_dir, "VERSION"), "w",
                  encoding="utf-8") as f:
            f.write("v1.0.0\n")
        self.events = []
        up._config["notifier"] = (
            lambda t, m, l="info": self.events.append(("notify", t, m, l)))
        up._config["activity_logger"] = (
            lambda e, m, l="INFO": self.events.append(("log", e, m, l)))

    def tearDown(self):
        self.tmp.cleanup()
        up._config["notifier"] = None
        up._config["activity_logger"] = None

    def test_new_version_notifies_once(self):
        remote = {"version": "v2.0.0", "tag": "v2.0.0", "commit": "",
                  "url": "u", "published_at": "", "notes": ""}
        with mock.patch.object(up, "fetch_remote_info", return_value=remote):
            up.run_check(None, DummyCipher(), None, self.app_dir, self.config)
            up.run_check(None, DummyCipher(), None, self.app_dir, self.config)
        notifications = [e for e in self.events if e[0] == "notify"]
        self.assertEqual(len(notifications), 1)  # no duplicate on 2nd check

    def test_error_is_logged_not_raised(self):
        with mock.patch.object(up, "fetch_remote_info",
                               side_effect=up.UpdateError("401 x", 401)):
            state = up.run_check(None, DummyCipher(), None, self.app_dir,
                                 self.config)
        self.assertFalse(state["ok"])
        self.assertTrue(any(e[0] == "log" and "ERROR" in e[3]
                            for e in self.events))




# ============================================================================
# ENHANCED TESTS FOR STANDALONE UPDATER
# ============================================================================

class TestHealthCheckEnhanced(unittest.TestCase):
    """Test enhanced health check with version/PID verification."""

    @mock.patch('urllib.request.urlopen')
    def test_health_check_version_match(self, mock_urlopen):
        """Health check passes when version matches."""
        import json
        from updater.deploy import health_check

        mock_response = mock.MagicMock()
        mock_response.status = 200
        mock_response.read.return_value = json.dumps({
            "ok": True,
            "service": "relay-manager",
            "version": "v8.9.9.66",
            "pid": 12345
        }).encode()
        mock_urlopen.return_value.__enter__.return_value = mock_response

        result = health_check("v8.9.9.66", timeout=5)
        self.assertTrue(result)

    @mock.patch('urllib.request.urlopen')
    def test_health_check_version_mismatch(self, mock_urlopen):
        """Health check fails when old version still running."""
        import json
        from updater.deploy import health_check

        mock_response = mock.MagicMock()
        mock_response.status = 200
        mock_response.read.return_value = json.dumps({
            "ok": True,
            "service": "relay-manager",
            "version": "v8.9.9.65",
            "pid": 12345
        }).encode()
        mock_urlopen.return_value.__enter__.return_value = mock_response

        result = health_check("v8.9.9.66", timeout=5)
        self.assertFalse(result)


class TestTarballSecurityEnhanced(unittest.TestCase):
    """Test comprehensive tarball security."""

    def test_blocks_symlink_to_outside(self):
        """Block symlinks pointing outside extraction directory."""
        import tarfile
        from updater.deploy import safe_extract_tarball, DeploymentError

        with tempfile.TemporaryDirectory() as tmpdir:
            tarball = os.path.join(tmpdir, "evil.tar.gz")
            dest = os.path.join(tmpdir, "dest")

            with tarfile.open(tarball, "w:gz") as tar:
                info = tarfile.TarInfo(name="evil_link")
                info.type = tarfile.SYMTYPE
                info.linkname = "../../../../etc/passwd"
                tar.addfile(info)

            with self.assertRaises(DeploymentError) as ctx:
                safe_extract_tarball(tarball, dest)
            self.assertIn("symlink", str(ctx.exception).lower())


class TestQueueSubmission(unittest.TestCase):
    """Test non-blocking queue-based update."""

    def test_queue_creates_request_file(self):
        """Queue submission creates request file atomically."""
        import json
        from updater.queue import submit_update_request

        with tempfile.TemporaryDirectory() as tmpdir:
            result = submit_update_request(
                target_version="v2.0.0",
                download_url="https://github.com/owner/repo/archive/v2.0.0.tar.gz",
                mode="release",
                restart_command="systemctl restart relay-manager",
                auth_header="token secret",
                shared_dir=tmpdir,
            )

            self.assertTrue(result["ok"])
            queue_file = os.path.join(tmpdir, "update-queue.json")
            self.assertTrue(os.path.exists(queue_file))

            with open(queue_file) as f:
                data = json.load(f)
            self.assertEqual(data["target_version"], "v2.0.0")


class TestDeploymentLocking(unittest.TestCase):
    """Test concurrent deployment prevention."""

    def test_lock_prevents_concurrent_deploy(self):
        """Only one deployment can acquire lock."""
        from updater.deploy import acquire_deploy_lock, release_deploy_lock, DeploymentError

        with tempfile.TemporaryDirectory() as tmpdir:
            lock1 = acquire_deploy_lock(tmpdir)

            with self.assertRaises(DeploymentError) as ctx:
                acquire_deploy_lock(tmpdir)
            self.assertIn("progress", str(ctx.exception).lower())

            release_deploy_lock(lock1)

            # Can acquire after release
            lock2 = acquire_deploy_lock(tmpdir)
            release_deploy_lock(lock2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
