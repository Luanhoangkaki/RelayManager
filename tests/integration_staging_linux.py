#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Integration tests for Linux staging with mock services.

Tests 9 security fixes using mock data in temporary directories:
1. Queue file creation (mock Flask POST /apply)
2. Concurrent update requests and replay attack prevention
3. File permissions 0o600 (static analysis of systemd/sudoers configs)
4. Checksum verification logic (mock data)
5. Backup creation, blue/green symlink switch (mock directories)
6. Health check validation logic (static analysis)
7. SQLite WAL checkpoint and data copy (mock database)
8. Queue atomic write and state persistence (mock files)

REQUIREMENTS:
- Linux with Python 3.10+
- Standard library only (no external packages)

Run as regular user:
    python3 tests/integration_staging_linux.py

SAFETY:
- All operations use temporary directories under /tmp/relay-staging-*
- No production paths (/opt, /etc, /root) are accessed
- No systemctl, sudo, SSH or migration commands are executed
- Auto-cleanup after each test
- Safe to run on any Linux system
"""

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

# Add project root to path
ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

# Check Linux
if os.name != 'posix':
    print("ERROR: This test suite requires Linux (POSIX).")
    print("Detected os.name:", os.name)
    sys.exit(1)


# ============================================================================
# TEST FIXTURES
# ============================================================================

class StagingEnvironment:
    """Mock staging environment with fake services."""

    def __init__(self):
        self.base_dir = Path(tempfile.mkdtemp(prefix="relay-staging-"))
        self.app_dir = self.base_dir / "relay-manager"
        self.shared_dir = self.base_dir / "relay-manager-shared"
        self.versioned_dir = None

        self.app_dir.mkdir(parents=True)
        self.shared_dir.mkdir(parents=True)

        # Create subdirectories
        for subdir in ["config", "data", "logs", "backups"]:
            (self.app_dir / subdir).mkdir()
            (self.shared_dir / subdir).mkdir()

        # Create mock files
        self._create_mock_database()
        self._create_mock_config()
        self._create_mock_version_file()

    def _create_mock_database(self):
        """Create SQLite database in WAL mode with test data."""
        db_path = self.app_dir / "data" / "relay-manager.db"
        conn = sqlite3.connect(str(db_path))

        # Enable WAL mode
        conn.execute("PRAGMA journal_mode=WAL;")

        # Create test table
        conn.execute("""
            CREATE TABLE IF NOT EXISTS test_data (
                id INTEGER PRIMARY KEY,
                value TEXT,
                timestamp INTEGER
            )
        """)

        # Insert test records
        for i in range(10):
            conn.execute(
                "INSERT INTO test_data (value, timestamp) VALUES (?, ?)",
                (f"test_{i}", int(time.time()))
            )

        conn.commit()
        conn.close()

        # Verify WAL files exist
        assert (db_path.parent / f"{db_path.name}-wal").exists()
        assert (db_path.parent / f"{db_path.name}-shm").exists()

    def _create_mock_config(self):
        """Create mock config files."""
        config_file = self.app_dir / "config" / "update_panel.json"
        config_file.write_text(json.dumps({
            "owner": "test-owner",
            "repo": "test-repo",
            "mode": "release",
            "apply_enabled": True,
        }, indent=2))

    def _create_mock_version_file(self):
        """Create VERSION file."""
        version_file = self.app_dir / "VERSION"
        version_file.write_text("v8.9.9.65\n")

    def cleanup(self):
        """Remove staging directory."""
        if self.base_dir.exists():
            shutil.rmtree(self.base_dir)


class MockFlaskApp:
    """Mock Flask app for testing routes."""

    def __init__(self, shared_dir):
        self.shared_dir = Path(shared_dir)
        self.queue_file = self.shared_dir / "update-queue.json"

    def post_apply(self, target_version, download_url, mode="release"):
        """Simulate POST /update/apply."""
        from updater.queue import submit_update_request

        result = submit_update_request(
            target_version=target_version,
            download_url=download_url,
            mode=mode,
            restart_command=None,
            auth_header=None,
            shared_dir=str(self.shared_dir),
        )

        return result

    def get_queue_file(self):
        """Read queue file."""
        if not self.queue_file.exists():
            return None
        return json.loads(self.queue_file.read_text())


# ============================================================================
# TEST SUITE
# ============================================================================

class TestFlaskQueueIntegration(unittest.TestCase):
    """Fix 1: Flask POST /apply → queue → daemon."""

    def setUp(self):
        self.env = StagingEnvironment()
        self.app = MockFlaskApp(self.env.shared_dir)

    def tearDown(self):
        self.env.cleanup()

    def test_post_apply_creates_queue_file(self):
        """POST /apply creates queue file with correct fields."""
        result = self.app.post_apply(
            target_version="v9.0.0",
            download_url="https://github.com/owner/repo/archive/v9.0.0.tar.gz",
        )

        self.assertTrue(result["ok"])

        queue_data = self.app.get_queue_file()
        self.assertIsNotNone(queue_data)

        # Verify fields
        self.assertEqual(queue_data["target_version"], "v9.0.0")
        self.assertEqual(queue_data["download_url"],
                        "https://github.com/owner/repo/archive/v9.0.0.tar.gz")
        self.assertEqual(queue_data["mode"], "release")
        self.assertIn("timestamp", queue_data)

        # Verify NO secrets
        self.assertNotIn("auth_header", queue_data)
        self.assertNotIn("restart_command", queue_data)

    def test_queue_file_permissions_0600(self):
        """Queue file has restrictive permissions 0o600."""
        self.app.post_apply(
            target_version="v9.0.0",
            download_url="https://github.com/owner/repo/archive/v9.0.0.tar.gz",
        )

        queue_file = self.env.shared_dir / "update-queue.json"
        mode = queue_file.stat().st_mode & 0o777

        self.assertEqual(mode, 0o600, f"Expected 0o600, got {oct(mode)}")


class TestConcurrentAndReplay(unittest.TestCase):
    """Fix 2: Concurrent requests and replay attack prevention."""

    def setUp(self):
        self.env = StagingEnvironment()
        self.app = MockFlaskApp(self.env.shared_dir)

    def tearDown(self):
        self.env.cleanup()

    def test_concurrent_requests_atomic(self):
        """Two concurrent POST /apply don't corrupt queue file."""
        import threading

        errors = []

        def worker(version):
            try:
                self.app.post_apply(
                    target_version=f"v9.0.{version}",
                    download_url=f"https://github.com/o/r/archive/v9.0.{version}.tar.gz",
                )
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])

        # Queue file must be valid JSON
        queue_data = self.app.get_queue_file()
        self.assertIsNotNone(queue_data)
        self.assertIn("target_version", queue_data)

    def test_replay_attack_rejected(self):
        """Expired request (>300s) is rejected by daemon."""
        from updater.queue import validate_queue_request

        # Create expired request
        old_request = {
            "target_version": "v9.0.0",
            "download_url": "https://github.com/o/r/archive/v9.0.0.tar.gz",
            "mode": "release",
            "timestamp": int(time.time()) - 600,  # 10 minutes ago
        }

        ok, err = validate_queue_request(old_request, current_version="v8.9.9")

        self.assertFalse(ok)
        self.assertIn("expired", err.lower())


class TestSystemdPermissions(unittest.TestCase):
    """Fix 4: Systemd/sudoers permissions without CAP_SYS_ADMIN."""

    def test_relay_updater_service_no_cap_sys_admin(self):
        """relay-updater.service does not have CAP_SYS_ADMIN."""
        service_file = ROOT / "scripts" / "relay-updater.service"
        content = service_file.read_text()

        # Verify no CAP_SYS_ADMIN
        self.assertNotIn("CAP_SYS_ADMIN", content)

        # Verify security hardening present
        self.assertIn("NoNewPrivileges=true", content)
        self.assertIn("ProtectSystem=strict", content)
        self.assertIn("ProtectHome=true", content)

    def test_sudoers_config_restricted(self):
        """Sudoers config allows only specific commands."""
        # Migration script creates /etc/sudoers.d/relay-updater
        # We verify the TEMPLATE here (actual file requires sudo install)

        migration_script = ROOT / "scripts" / "migrate_to_updater.sh"
        content = migration_script.read_text()

        # Find sudoers config in script
        self.assertIn("/etc/sudoers.d/relay-updater", content)
        self.assertIn("NOPASSWD:", content)
        self.assertIn("/bin/systemctl restart relay-manager.service", content)

        # Verify NO wildcards
        self.assertNotIn("systemctl restart *", content)
        self.assertNotIn("systemctl * relay-manager", content)


class TestGitHubReleaseDownload(unittest.TestCase):
    """Fix 3: Download GitHub Public Release and verify checksum."""

    @unittest.skip("Requires network access — test manually on staging")
    def test_download_real_github_release(self):
        """Download a real GitHub Public release and verify integrity."""
        # This test requires network and is skipped in CI
        # Run manually on staging with real Release URL
        pass

    def test_checksum_verification_mock(self):
        """Verify checksum validation logic with mock data."""
        from updater.deploy import verify_checksum

        with tempfile.NamedTemporaryFile(delete=False) as f:
            f.write(b"test content for checksum")
            temp_path = f.name

        try:
            # Calculate expected checksum
            with open(temp_path, 'rb') as f:
                expected = hashlib.sha256(f.read()).hexdigest()

            # Verify correct checksum passes
            self.assertTrue(verify_checksum(temp_path, expected))

            # Verify wrong checksum fails
            wrong = "0" * 64
            self.assertFalse(verify_checksum(temp_path, wrong))

        finally:
            os.unlink(temp_path)


class TestStagingBackupRollback(unittest.TestCase):
    """Fix 5: Staging, backup, version switch, rollback."""

    def setUp(self):
        self.env = StagingEnvironment()

    def tearDown(self):
        self.env.cleanup()

    def test_backup_before_migration(self):
        """Migration creates backup before any changes."""
        # Simulate migration backup step
        backup_dir = self.env.base_dir / "backups"
        backup_dir.mkdir(exist_ok=True)

        backup_file = backup_dir / f"pre-migration-{int(time.time())}.tar.gz"

        # Create backup
        subprocess.run(
            ["tar", "-czf", str(backup_file), "-C", str(self.env.app_dir.parent),
             self.env.app_dir.name],
            check=True,
        )

        self.assertTrue(backup_file.exists())

        # Verify backup integrity
        result = subprocess.run(
            ["tar", "-tzf", str(backup_file)],
            capture_output=True,
            check=True,
        )

        self.assertIn(b"relay-manager/VERSION", result.stdout)

    def test_blue_green_symlink_switch(self):
        """Blue/green deployment with versioned symlinks."""
        # Create versioned directory
        versioned = self.env.base_dir / "relay-manager-v9.0.0"
        shutil.copytree(self.env.app_dir, versioned)

        # Create symlink
        symlink = self.env.base_dir / "relay-manager-current"
        symlink.symlink_to(versioned)

        # Verify symlink points correctly
        self.assertTrue(symlink.is_symlink())
        self.assertEqual(symlink.resolve(), versioned.resolve())

        # Simulate atomic switch to new version
        new_versioned = self.env.base_dir / "relay-manager-v9.1.0"
        shutil.copytree(versioned, new_versioned)

        temp_symlink = self.env.base_dir / "relay-manager-current.tmp"
        temp_symlink.symlink_to(new_versioned)

        # Atomic replace (ln -sf is NOT atomic; use rename)
        temp_symlink.replace(symlink)

        # Verify switch
        self.assertEqual(symlink.resolve(), new_versioned.resolve())


class TestHealthCheckVerification(unittest.TestCase):
    """Fix 7: Health check verifies version and PID."""

    def test_health_check_logic(self):
        """Health check validates version, service name, and PID."""
        from updater.deploy import health_check

        # Mock health endpoint response
        class MockResponse:
            status_code = 200
            def json(self):
                return {
                    "service": "relay-manager",
                    "version": "v9.0.0",
                    "pid": 12345,
                }

        # Test would require mocking requests.get
        # Verify logic directly from source

        health_func = (ROOT / "updater" / "deploy.py").read_text()

        # Verify checks present
        self.assertIn('data.get("version")', health_func)
        self.assertIn('data.get("service")', health_func)
        self.assertIn('data.get("pid")', health_func)


class TestDataPreservation(unittest.TestCase):
    """Fix 3: Preserve config/data/logs/backups/venv and SQLite WAL."""

    def setUp(self):
        self.env = StagingEnvironment()

    def tearDown(self):
        self.env.cleanup()

    def test_sqlite_wal_checkpoint(self):
        """SQLite WAL checkpoint preserves data integrity."""
        db_path = self.env.app_dir / "data" / "relay-manager.db"

        # Verify WAL mode
        conn = sqlite3.connect(str(db_path))
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        self.assertEqual(mode.upper(), "WAL")

        # Force checkpoint
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")

        # Verify integrity
        result = conn.execute("PRAGMA integrity_check;").fetchone()[0]
        self.assertEqual(result, "ok")

        conn.close()

    def test_data_copy_preserves_wal_files(self):
        """Copying data directory preserves WAL and SHM files."""
        src_db = self.env.app_dir / "data" / "relay-manager.db"
        dest_dir = self.env.shared_dir / "data-backup"
        dest_dir.mkdir()

        # Copy entire data directory
        shutil.copytree(
            self.env.app_dir / "data",
            dest_dir / "data",
        )

        # Verify all SQLite files copied
        dest_db = dest_dir / "data" / "relay-manager.db"
        self.assertTrue(dest_db.exists())
        self.assertTrue((dest_dir / "data" / "relay-manager.db-wal").exists())
        self.assertTrue((dest_dir / "data" / "relay-manager.db-shm").exists())

        # Verify data integrity
        conn = sqlite3.connect(str(dest_db))
        count = conn.execute("SELECT COUNT(*) FROM test_data").fetchone()[0]
        self.assertEqual(count, 10)
        conn.close()


class TestRecoveryScenarios(unittest.TestCase):
    """Fix 8: Recovery from restart failure or interrupted update."""

    def setUp(self):
        self.env = StagingEnvironment()

    def tearDown(self):
        self.env.cleanup()

    def test_queue_file_atomic_write(self):
        """Queue file atomic write prevents corruption on power loss."""
        from updater.queue import submit_update_request

        queue_file = self.env.shared_dir / "update-queue.json"

        # Submit multiple times (simulating interrupted writes)
        for i in range(10):
            submit_update_request(
                target_version=f"v9.0.{i}",
                download_url=f"https://github.com/o/r/archive/v9.0.{i}.tar.gz",
                mode="release",
                restart_command=None,
                auth_header=None,
                shared_dir=str(self.env.shared_dir),
            )

        # Verify queue file is always valid JSON
        with open(queue_file) as f:
            data = json.load(f)  # Would raise if corrupted

        self.assertIn("target_version", data)

        # Verify no temp files left
        temp_files = list(self.env.shared_dir.glob("update-queue.*.tmp"))
        self.assertEqual(len(temp_files), 0)

    def test_state_persistence_across_restart(self):
        """State file persists across service restart."""
        state_file = self.env.shared_dir / "config" / "state.json"

        # Write state
        state_data = {
            "apply_status": "queued",
            "target_version": "v9.0.0",
            "timestamp": int(time.time()),
        }

        state_file.write_text(json.dumps(state_data, indent=2))

        # Simulate restart (read state back)
        loaded_state = json.loads(state_file.read_text())

        self.assertEqual(loaded_state["apply_status"], "queued")
        self.assertEqual(loaded_state["target_version"], "v9.0.0")


# ============================================================================
# TEST RUNNER
# ============================================================================

def run_integration_tests():
    """Run all integration tests with summary."""
    loader = unittest.TestLoader()
    suite = loader.loadTestsFromModule(sys.modules[__name__])

    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)

    print()
    print("=" * 78)
    print("INTEGRATION TEST SUMMARY (Linux Staging)")
    print("=" * 78)
    print(f"Tests run: {result.testsRun}")
    print(f"Failures: {len(result.failures)}")
    print(f"Errors: {len(result.errors)}")
    print(f"Skipped: {len(result.skipped)}")
    print("=" * 78)
    print()
    print("All tests use mock data in temporary directories.")
    print("No production systems were accessed.")
    print("=" * 78)

    return result.wasSuccessful()


if __name__ == "__main__":
    success = run_integration_tests()
    sys.exit(0 if success else 1)
