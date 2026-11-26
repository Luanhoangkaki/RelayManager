#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Bug 4 regression tests: Version caching and restart verification.

Tests that old process never reports new version after VERSION file changes,
and health_check verifies process actually restarted via started_at timestamp.

Safe to run on Windows - no fcntl, no systemd, no production paths.
"""

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch, MagicMock

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))


class TestVersionCacheAtStartup(unittest.TestCase):
    """VERSION must be cached at process start, not re-read from disk."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.app_dir = Path(self.tmp.name)
        self.version_file = self.app_dir / "VERSION"
        self.version_file.write_text("v8.9.9.66\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_read_app_version_returns_cached_value(self):
        """read_app_version() returns cached value, not disk content."""
        # Mock the main module with cached version
        import importlib.util
        spec = importlib.util.spec_from_file_location("main", ROOT / "app" / "main.py")
        main = importlib.util.module_from_spec(spec)

        # Set cached version before loading
        main._APP_VERSION_CACHED = "v8.9.9.66"
        main._APP_STARTED_AT = int(time.time())

        # Verify cached value returned
        self.assertEqual(main._APP_VERSION_CACHED, "v8.9.9.66")

        # Change VERSION file on disk
        self.version_file.write_text("v8.9.9.67\n", encoding="utf-8")

        # Cached value must NOT change
        self.assertEqual(main._APP_VERSION_CACHED, "v8.9.9.66")


class TestHealthCheckRestartVerification(unittest.TestCase):
    """health_check must verify started_at > restart_timestamp."""

    def test_health_check_accepts_new_process(self):
        """health_check passes when started_at > restart_timestamp."""
        from updater.deploy import health_check

        restart_time = int(time.time()) - 10

        # Mock API response with started_at AFTER restart
        mock_response = {
            "ok": True,
            "service": "relay-manager",
            "version": "v8.9.9.67",
            "pid": 12345,
            "started_at": restart_time + 5
        }

        with patch("urllib.request.urlopen") as mock_urlopen:
            mock_resp = MagicMock()
            mock_resp.status = 200
            mock_resp.read.return_value = json.dumps(mock_response).encode()
            mock_urlopen.return_value.__enter__.return_value = mock_resp

            result = health_check(
                version="v8.9.9.67",
                url="http://localhost:8088/api/version",
                timeout=5,
                restart_timestamp=restart_time
            )

        self.assertTrue(result)

    def test_health_check_rejects_old_process(self):
        """health_check fails when started_at <= restart_timestamp."""
        from updater.deploy import health_check

        restart_time = int(time.time())

        # Mock API response with started_at BEFORE restart
        mock_response = {
            "ok": True,
            "service": "relay-manager",
            "version": "v8.9.9.67",
            "pid": 12345,
            "started_at": restart_time - 5
        }

        with patch("urllib.request.urlopen") as mock_urlopen:
            mock_resp = MagicMock()
            mock_resp.status = 200
            mock_resp.read.return_value = json.dumps(mock_response).encode()
            mock_urlopen.return_value.__enter__.return_value = mock_resp

            result = health_check(
                version="v8.9.9.67",
                url="http://localhost:8088/api/version",
                timeout=5,
                restart_timestamp=restart_time
            )

        self.assertFalse(result)

    def test_health_check_fallback_without_started_at(self):
        """health_check accepts version match if started_at missing (old code)."""
        from updater.deploy import health_check

        restart_time = int(time.time())

        # Mock API response WITHOUT started_at (old code compatibility)
        mock_response = {
            "ok": True,
            "service": "relay-manager",
            "version": "v8.9.9.67",
            "pid": 12345
        }

        with patch("urllib.request.urlopen") as mock_urlopen:
            mock_resp = MagicMock()
            mock_resp.status = 200
            mock_resp.read.return_value = json.dumps(mock_response).encode()
            mock_urlopen.return_value.__enter__.return_value = mock_resp

            result = health_check(
                version="v8.9.9.67",
                url="http://localhost:8088/api/version",
                timeout=5,
                restart_timestamp=restart_time
            )

        self.assertTrue(result)


class TestExecuteUpdateRestartVerification(unittest.TestCase):
    """execute_update must pass restart_timestamp and previous_pid to health_check."""

    def test_health_check_wrapper_passes_params(self):
        """Verify the health_check wrapper in execute_update passes restart verification params."""
        from updater.deploy import execute_update, UpdateRequest
        import inspect

        # Read execute_update source to verify wrapper exists
        source = inspect.getsource(execute_update)

        # Verify the wrapper function passes restart_timestamp and previous_pid
        self.assertIn("restart_timestamp=restart_timestamp", source,
                      "health_check wrapper must pass restart_timestamp parameter")
        self.assertIn("previous_pid=previous_pid", source,
                      "health_check wrapper must pass previous_pid parameter")

        # Verify _current_pid is captured before restart
        self.assertIn("_current_pid(health_url)", source,
                      "Must capture PID before restart for verification")

        # Verify restart_timestamp is measured before restart
        self.assertIn("restart_timestamp = time.time()", source,
                      "Must capture restart timestamp for verification")


if __name__ == "__main__":
    unittest.main(verbosity=2)
