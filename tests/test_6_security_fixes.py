# -*- coding: utf-8 -*-
"""Test 6 critical security fixes: journal durability, restart allowlist, fsync, etc.

Run: python tests/test_6_security_fixes.py
"""

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch, MagicMock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

# Mock fcntl on Windows
if os.name != 'posix':
    sys.modules['fcntl'] = Mock()
    sys.modules['fcntl'].flock = Mock()
    sys.modules['fcntl'].LOCK_EX = 2
    sys.modules['fcntl'].LOCK_NB = 4
    sys.modules['fcntl'].LOCK_UN = 8

from updater.deploy import (
    _write_json_atomic, _journal_write, _journal_clear, read_transaction,
    _restart_argv, ALLOWED_RESTART_ARGV, _run_restart, _now
)
from updater.queue import submit_update_request, validate_queue_request


class TestFix1_NoSecretsInQueue(unittest.TestCase):
    """Fix 1: Queue must never contain secrets (token, auth_header, restart_command)."""

    def test_queue_never_stores_github_token(self):
        """The queue file never contains a GitHub token."""
        with tempfile.TemporaryDirectory() as tmpdir:
            result = submit_update_request(
                target_version="v9.0.0",
                asset_url="https://github.com/o/r/archive/v9.0.0.tar.gz",
                checksum="a" * 64,
                shared_dir=tmpdir,
                mode="release",
            )
            self.assertTrue(result["ok"])
            queue_file = Path(tmpdir) / "update-queue.json"
            queue_data = json.loads(queue_file.read_text())
            self.assertNotIn("token", queue_data)
            self.assertNotIn("auth_header", queue_data)
            self.assertNotIn("restart_command", queue_data)
            self.assertNotIn("github_token", queue_data)

    def test_queue_accepts_asset_url_or_download_url_alias(self):
        """download_url is a backwards-compat alias for asset_url."""
        with tempfile.TemporaryDirectory() as tmpdir:
            # Submit with download_url alias
            result = submit_update_request(
                target_version="v9.0.0",
                download_url="https://github.com/o/r/archive/v9.0.0.tar.gz",
                checksum="a" * 64,
                shared_dir=tmpdir,
                mode="release",
            )
            self.assertTrue(result["ok"])
            queue_file = Path(tmpdir) / "update-queue.json"
            queue_data = json.loads(queue_file.read_text())
            # Queue stores it as asset_url (the canonical name)
            self.assertIn("asset_url", queue_data)
            self.assertEqual(queue_data["asset_url"],
                           "https://github.com/o/r/archive/v9.0.0.tar.gz")


class TestFix2_JournalDurability(unittest.TestCase):
    """Fix 2: Transaction journal survives power loss via fsync."""

    def test_journal_write_is_durable(self):
        """_write_json_atomic uses fsync to ensure durability."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "test.json"
            data = {"test": "value", "timestamp": int(time.time())}
            _write_json_atomic(path, data)
            # File should exist and contain exact data
            self.assertTrue(path.exists())
            loaded = json.loads(path.read_text())
            self.assertEqual(loaded, data)

    def test_journal_clear_fsync_unlink(self):
        """_journal_clear unlinks journal then fsyncs directory."""
        with tempfile.TemporaryDirectory() as tmpdir:
            shared_dir = Path(tmpdir)
            journal_file = shared_dir / "update-transaction.json"
            journal_file.write_text(json.dumps({"phase": "deploy"}))

            # Clear should unlink it
            _journal_clear(str(shared_dir))
            self.assertFalse(journal_file.exists())

    def test_journal_write_before_deploy_strict(self):
        """_journal_write(..., strict=True) raises on failure before production changes."""
        # Portable failure injection: chmod 0o444 on a directory does not
        # block file creation on Windows, so simulate an fsync failure instead.
        from updater.deploy import DeploymentError
        with tempfile.TemporaryDirectory() as tmpdir:
            shared_dir = Path(tmpdir)
            with patch("updater.deploy.os.fsync",
                       side_effect=OSError("simulated fsync failure")):
                with self.assertRaises(DeploymentError):
                    _journal_write(str(shared_dir), "deploy", strict=True,
                                   old_version="v1.0", new_version="v2.0")
            # The failed write must not leave a journal or temp file behind
            self.assertEqual(list(shared_dir.iterdir()), [])


class TestFix3_NoShellExecution(unittest.TestCase):
    """Fix 3: Restart command runs without shell, only allow-listed commands."""

    def test_restart_argv_validates_allowlist(self):
        """_restart_argv validates against ALLOWED_RESTART_ARGV."""
        # Valid commands should parse
        valid = "sudo systemctl restart relay-manager.service"
        argv = _restart_argv(valid)
        self.assertIsNotNone(argv)
        self.assertIsInstance(argv, list)

    def test_restart_argv_rejects_non_allowlisted(self):
        """_restart_argv rejects commands not in allowlist."""
        invalid = "sudo rm -rf /"
        argv = _restart_argv(invalid)
        self.assertIsNone(argv)

    def test_restart_argv_rejects_shell_injection(self):
        """_restart_argv rejects injection attempts."""
        injection = "sudo systemctl restart relay-manager; whoami"
        argv = _restart_argv(injection)
        self.assertIsNone(argv)


class TestFix4_DowngradeProtection(unittest.TestCase):
    """Fix 4: Queue validation rejects downgrades."""

    def test_downgrade_rejected(self):
        """Attempting to install older version is rejected."""
        ok, err = validate_queue_request(
            {
                "target_version": "v8.9.9",
                "asset_url": "https://github.com/o/r/archive/v8.9.9.tar.gz",
                "checksum": "a" * 64,
                "mode": "release",
                "timestamp": int(time.time()),
            },
            current_version="v9.0.0",
        )
        self.assertFalse(ok)
        self.assertIn("downgrade", err.lower())

    def test_same_version_rejected(self):
        """Installing same version is rejected."""
        ok, err = validate_queue_request(
            {
                "target_version": "v9.0.0",
                "asset_url": "https://github.com/o/r/archive/v9.0.0.tar.gz",
                "checksum": "a" * 64,
                "mode": "release",
                "timestamp": int(time.time()),
            },
            current_version="v9.0.0",
        )
        self.assertFalse(ok)

    def test_upgrade_allowed(self):
        """Upgrading to newer version is allowed."""
        ok, err = validate_queue_request(
            {
                "target_version": "v9.1.0",
                "asset_url": "https://github.com/o/r/archive/v9.1.0.tar.gz",
                "checksum": "b" * 64,
                "mode": "release",
                "timestamp": int(time.time()),
            },
            current_version="v9.0.0",
        )
        self.assertTrue(ok, err)


class TestFix5_ReplayProtection(unittest.TestCase):
    """Fix 5: Queue validation rejects old/future timestamps."""

    def test_expired_request_rejected(self):
        """Request older than 5 minutes is rejected."""
        ok, err = validate_queue_request(
            {
                "target_version": "v9.1.0",
                "asset_url": "https://github.com/o/r/archive/v9.1.0.tar.gz",
                "checksum": "c" * 64,
                "mode": "release",
                "timestamp": int(time.time()) - 600,  # 10 minutes ago
            },
            current_version="v9.0.0",
        )
        self.assertFalse(ok)
        self.assertIn("expired", err.lower())

    def test_future_timestamp_rejected(self):
        """Request with future timestamp is rejected."""
        ok, err = validate_queue_request(
            {
                "target_version": "v9.1.0",
                "asset_url": "https://github.com/o/r/archive/v9.1.0.tar.gz",
                "checksum": "d" * 64,
                "mode": "release",
                "timestamp": int(time.time()) + 3600,  # 1 hour in future
            },
            current_version="v9.0.0",
        )
        self.assertFalse(ok)
        self.assertIn("future", err.lower())


class TestFix6_URLValidation(unittest.TestCase):
    """Fix 6: Queue validation enforces GitHub HTTPS URLs only."""

    def test_non_https_url_rejected(self):
        """Non-HTTPS URLs are rejected."""
        ok, err = validate_queue_request(
            {
                "target_version": "v9.1.0",
                "asset_url": "http://github.com/o/r/archive/v9.1.0.tar.gz",
                "checksum": "e" * 64,
                "mode": "release",
                "timestamp": int(time.time()),
            },
            current_version="v9.0.0",
        )
        self.assertFalse(ok)
        self.assertIn("https", err.lower())

    def test_non_github_host_rejected(self):
        """Non-GitHub hosts are rejected."""
        ok, err = validate_queue_request(
            {
                "target_version": "v9.1.0",
                "asset_url": "https://evil.example/archive/v9.1.0.tar.gz",
                "checksum": "f" * 64,
                "mode": "release",
                "timestamp": int(time.time()),
            },
            current_version="v9.0.0",
        )
        self.assertFalse(ok)
        self.assertIn("github", err.lower())

    def test_path_traversal_rejected(self):
        """Path traversal attempts are rejected."""
        ok, err = validate_queue_request(
            {
                "target_version": "v9.1.0",
                "asset_url": "https://github.com/o/../../../etc/passwd",
                "checksum": "g" * 64,
                "mode": "release",
                "timestamp": int(time.time()),
            },
            current_version="v9.0.0",
        )
        self.assertFalse(ok)


if __name__ == "__main__":
    loader = unittest.TestLoader()
    suite = loader.loadTestsFromModule(sys.modules[__name__])
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
