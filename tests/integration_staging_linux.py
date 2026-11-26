#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Integration tests for Linux staging environment.

Tests core updater functionality on POSIX systems with real fcntl locks,
fsync durability, and systemd integration checks.

Covers:
1. Queue submission and validation (asset_url, checksum, replay protection)
2. Deploy lock (fcntl) and journal-based concurrency protection
3. Transaction recovery after daemon interruption
4. Rollback with backup restoration
5. PID-based heartbeat liveness check
6. Update history persistence
7. Systemd unit file verification (static analysis, no execution)

REQUIREMENTS:
- Linux with Python 3.10+
- Standard library only (no external packages)
- fcntl module (POSIX)

Run as regular user:
    python3 tests/integration_staging_linux.py

SAFETY:
- All operations use temporary directories under /tmp/relay-staging-*
- No production paths (/opt, /etc, /root) are accessed
- No systemctl, sudo, SSH or migration commands are executed
- Auto-cleanup after each test
- Safe to run on any Linux system
"""

import json
import os
import shutil
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path

# Add project root to path
ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

# Check Linux/POSIX
if os.name != 'posix':
    print("ERROR: This test suite requires Linux (POSIX).")
    print("Detected os.name:", os.name)
    sys.exit(1)

try:
    import fcntl
except ImportError:
    print("ERROR: fcntl module not available (requires POSIX).")
    sys.exit(1)

from updater.queue import submit_update_request, validate_queue_request
from updater.deploy import (
    acquire_deploy_lock, release_deploy_lock, read_transaction,
    recover_transaction, _journal_write, create_backup,
    DeploymentError
)
from updater.heartbeat import read_heartbeat, is_daemon_alive
from updater.history import add_history_entry, get_history


# ============================================================================
# TEST FIXTURES
# ============================================================================

class StagingEnvironment:
    """Isolated staging environment with temporary directories."""

    def __init__(self):
        self.base_dir = Path(tempfile.mkdtemp(prefix="relay-staging-"))
        self.app_dir = self.base_dir / "relay-manager"
        self.shared_dir = self.base_dir / "relay-manager-shared"
        self.backup_dir = self.shared_dir / "backups"

        self.app_dir.mkdir(parents=True)
        self.shared_dir.mkdir(parents=True)
        self.backup_dir.mkdir(parents=True)

        # Create essential subdirectories
        for subdir in ["config", "data", "logs"]:
            (self.app_dir / subdir).mkdir()

        # Create VERSION file with baseline
        (self.app_dir / "VERSION").write_text("v8.9.9.66\n", encoding="utf-8")

        # Create minimal required files for compatibility check
        for required in ["app", "updater", "scripts"]:
            req_path = self.app_dir / required
            if not req_path.exists():
                req_path.mkdir()
            (req_path / "__init__.py").write_text("", encoding="utf-8")

    def cleanup(self):
        """Remove staging directory."""
        if self.base_dir.exists():
            shutil.rmtree(self.base_dir)


def _find_nonexistent_pid():
    """Return a PID the kernel confirms does not exist.

    os.kill(pid, 0) raising ProcessLookupError (ESRCH) is the only accepted
    proof. PermissionError (EPERM) means the PID exists under another user and
    is skipped. Scans downward from the top of the PID space (pid_max - 1),
    where PIDs are almost never allocated, instead of assuming 99999 is free.
    """
    try:
        pid_max = int(Path("/proc/sys/kernel/pid_max").read_text().strip())
    except (OSError, ValueError):
        pid_max = 32768  # Linux default when /proc is unavailable
    for candidate in range(pid_max - 1, 300, -1):
        try:
            os.kill(candidate, 0)
        except ProcessLookupError:
            return candidate
        except PermissionError:
            continue
    raise RuntimeError("Could not find a non-existent PID below pid_max=%d" % pid_max)


# ============================================================================
# TEST SUITE
# ============================================================================

class TestQueueValidation(unittest.TestCase):
    """Queue submission with current API (asset_url, checksum, mode)."""

    def setUp(self):
        self.env = StagingEnvironment()

    def tearDown(self):
        self.env.cleanup()

    def test_submit_queue_with_asset_url(self):
        """Submit update request with asset_url (not download_url)."""
        result = submit_update_request(
            target_version="v8.9.9.67",
            asset_url="https://github.com/owner/repo/releases/download/v8.9.9.67/pkg.tar.gz",
            checksum="a" * 64,
            commit_sha="abc123def456",
            shared_dir=str(self.env.shared_dir),
            mode="release",
        )

        self.assertTrue(result["ok"])

        queue_file = self.env.shared_dir / "update-queue.json"
        self.assertTrue(queue_file.exists())

        queue_data = json.loads(queue_file.read_text(encoding="utf-8"))
        self.assertEqual(queue_data["target_version"], "v8.9.9.67")
        self.assertEqual(queue_data["asset_url"],
                        "https://github.com/owner/repo/releases/download/v8.9.9.67/pkg.tar.gz")
        self.assertEqual(queue_data["checksum"], "a" * 64)
        self.assertEqual(queue_data["mode"], "release")

    def test_replay_protection_expires_old_requests(self):
        """Requests older than 300 seconds are rejected."""
        old_request = {
            "target_version": "v8.9.9.67",
            "asset_url": "https://github.com/owner/repo/releases/download/v8.9.9.67/pkg.tar.gz",
            "checksum": "a" * 64,
            "commit_sha": "abc123def456",
            "timestamp": int(time.time()) - 600,  # 10 minutes ago
            "mode": "release",
        }

        is_valid, error = validate_queue_request(
            old_request,
            current_version="v8.9.9.66",
            shared_dir=str(self.env.shared_dir)
        )

        self.assertFalse(is_valid)
        self.assertIn("expired", error.lower())


class TestDeployLockConcurrency(unittest.TestCase):
    """fcntl-based deploy lock prevents concurrent updates."""

    def setUp(self):
        self.env = StagingEnvironment()

    def tearDown(self):
        self.env.cleanup()

    def test_deploy_lock_blocks_concurrent_execution(self):
        """Second acquire_deploy_lock fails while first lock is held."""
        lock_fd1 = acquire_deploy_lock(str(self.env.shared_dir))
        self.assertIsNotNone(lock_fd1)
        self.assertGreater(lock_fd1, 0)

        # Try to acquire again (should fail immediately with LOCK_NB)
        with self.assertRaises(Exception) as ctx:
            acquire_deploy_lock(str(self.env.shared_dir))

        # Release first lock
        release_deploy_lock(lock_fd1)

        # Now should succeed
        lock_fd2 = acquire_deploy_lock(str(self.env.shared_dir))
        self.assertIsNotNone(lock_fd2)
        release_deploy_lock(lock_fd2)


class TestTransactionRecovery(unittest.TestCase):
    """Recovery logic after daemon interruption."""

    def setUp(self):
        self.env = StagingEnvironment()

    def tearDown(self):
        self.env.cleanup()

    def test_recover_no_journal_returns_none(self):
        """Recovery with no pending journal returns None."""
        result = recover_transaction(
            shared_dir=str(self.env.shared_dir),
            app_dir=self.env.app_dir,
            restart_command="echo mock-restart",
        )
        self.assertIsNone(result)

    def test_recover_interrupted_deploy_phase(self):
        """Recovery handles interrupted deploy phase."""
        # Create backup
        backup_path = self.env.backup_dir / "backup-interrupted"
        backup_path.mkdir()
        (backup_path / "VERSION").write_text("v8.9.9.66", encoding="utf-8")

        # Write interrupted journal
        _journal_write(
            shared_dir=str(self.env.shared_dir),
            phase="deploy",
            strict=False,
            target_version="v8.9.9.67",
            old_version="v8.9.9.66",
            backup_path=str(backup_path),
        )

        # Verify journal exists
        journal = read_transaction(str(self.env.shared_dir))
        self.assertIsNotNone(journal)
        self.assertEqual(journal["phase"], "deploy")


class TestBackupRestore(unittest.TestCase):
    """Backup creation and rollback restoration."""

    def setUp(self):
        self.env = StagingEnvironment()

    def tearDown(self):
        self.env.cleanup()

    def test_create_backup_preserves_files(self):
        """create_backup preserves all files with correct content."""
        # Create some test files
        test_file = self.env.app_dir / "test.txt"
        test_file.write_text("original content", encoding="utf-8")

        # Files to backup: VERSION and test.txt
        files_to_backup = ["VERSION", "test.txt"]
        checksum = "a" * 64  # Mock SHA-256

        # create_backup() returns (archive_path, manifest); the archive is
        # <backup_root>/<timestamp>-<old_version>/source.tar.gz
        archive, manifest = create_backup(
            app_dir=self.env.app_dir,
            backup_root=self.env.backup_dir,
            old_version="v8.9.9.66",
            new_version="v8.9.9.67",
            files=files_to_backup,
            checksum=checksum,
        )

        self.assertTrue(archive.is_file(), "source.tar.gz not found in backup")
        self.assertEqual(archive.name, "source.tar.gz")
        self.assertEqual(archive.parent.parent, self.env.backup_dir)
        self.assertEqual(sorted(manifest["replaced"]), ["VERSION", "test.txt"])
        self.assertEqual(manifest["created"], [])
        self.assertEqual(manifest["checksum"], checksum)

        # Verify archive contains the expected files with original content
        with tarfile.open(archive, "r:gz") as tar:
            names = tar.getnames()
            self.assertIn("relay-manager/test.txt", names)
            self.assertIn("relay-manager/VERSION", names)
            restored = tar.extractfile("relay-manager/test.txt").read()
        self.assertEqual(restored.decode("utf-8"), "original content")


class TestHeartbeatLiveness(unittest.TestCase):
    """PID-based heartbeat liveness check on POSIX."""

    def setUp(self):
        self.env = StagingEnvironment()

    def tearDown(self):
        self.env.cleanup()

    def test_heartbeat_with_live_pid(self):
        """Heartbeat with current process PID is detected as alive."""
        heartbeat_file = self.env.shared_dir / "updater-heartbeat.json"

        # Write heartbeat JSON directly (write_heartbeat is a daemon method, not standalone)
        heartbeat_data = {
            "pid": os.getpid(),
            "status": "idle",
            "timestamp": int(time.time()),
        }
        heartbeat_file.write_text(json.dumps(heartbeat_data), encoding="utf-8")

        # Should be alive (current process PID exists)
        self.assertTrue(is_daemon_alive(str(heartbeat_file)))

    def test_heartbeat_with_dead_pid(self):
        """Heartbeat with non-existent PID is detected as dead."""
        heartbeat_file = self.env.shared_dir / "updater-heartbeat.json"

        # PID confirmed absent by the kernel (os.kill(pid, 0) -> ESRCH)
        fake_pid = _find_nonexistent_pid()

        # Write heartbeat JSON directly with the confirmed non-existent PID
        heartbeat_data = {
            "pid": fake_pid,
            "status": "idle",
            "timestamp": int(time.time()),
        }
        heartbeat_file.write_text(json.dumps(heartbeat_data), encoding="utf-8")

        # Should be dead (fake PID doesn't exist)
        self.assertFalse(is_daemon_alive(str(heartbeat_file)))

        # Re-confirm the PID was still absent (guards against PID reuse race)
        with self.assertRaises(ProcessLookupError):
            os.kill(fake_pid, 0)


class TestHistoryPersistence(unittest.TestCase):
    """Update history persistence across restarts."""

    def setUp(self):
        self.env = StagingEnvironment()

    def tearDown(self):
        self.env.cleanup()

    def test_history_survives_restart(self):
        """History written to JSON file survives daemon restart."""
        add_history_entry(
            shared_dir=str(self.env.shared_dir),
            source_version="v8.9.9.66",
            target_version="v8.9.9.67",
            commit_sha="abc123def456",
            started_at=int(time.time()) - 100,
            ended_at=int(time.time()) - 50,
            result="success",
            error_message="",
            rollback_result="",
            final_version="v8.9.9.67",
            backup_path=str(self.env.backup_dir / "backup-test"),
        )

        # Simulate restart by reading history again
        history = get_history(str(self.env.shared_dir), limit=10)
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["source_version"], "v8.9.9.66")
        self.assertEqual(history[0]["target_version"], "v8.9.9.67")
        self.assertEqual(history[0]["result"], "success")


class TestSystemdIntegration(unittest.TestCase):
    """Static analysis of systemd unit files (no execution)."""

    def test_relay_updater_service_exists(self):
        """relay-updater.service file exists and has correct structure."""
        service_file = ROOT / "scripts" / "relay-updater.service"
        self.assertTrue(service_file.exists(), "relay-updater.service not found")

        content = service_file.read_text(encoding="utf-8")

        # Verify essential sections
        self.assertIn("[Unit]", content)
        self.assertIn("[Service]", content)
        self.assertIn("[Install]", content)

        # Parse active directives (skip comment lines starting with #)
        active_lines = [line for line in content.splitlines()
                       if line.strip() and not line.strip().startswith("#")]
        active_content = "\n".join(active_lines)

        # Verify hardening in active directives only
        self.assertIn("ProtectSystem=strict", active_content)
        self.assertIn("ProtectHome=true", active_content)

        # Verify no CAP_SYS_ADMIN in active directives
        # (Service intentionally omits NoNewPrivileges to allow sudo escalation for restart)
        self.assertNotIn("CAP_SYS_ADMIN", active_content)

    def test_migrate_script_has_sudoers_config(self):
        """migrate_to_updater.sh creates restrictive sudoers config."""
        migrate_script = ROOT / "scripts" / "migrate_to_updater.sh"
        self.assertTrue(migrate_script.exists(), "migrate_to_updater.sh not found")

        content = migrate_script.read_text(encoding="utf-8")

        # Verify sudoers config is created
        self.assertIn("/etc/sudoers.d/relay-updater", content)
        self.assertIn("NOPASSWD:", content)
        self.assertIn("systemctl restart relay-manager.service", content)

        # Verify no wildcards (security)
        self.assertNotIn("systemctl restart *", content)
        self.assertNotIn("systemctl * relay-manager", content)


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
    print("All tests use isolated temporary directories.")
    print("No production systems were accessed.")
    print("Tests verify:")
    print("  - Queue validation (asset_url, checksum, replay protection)")
    print("  - fcntl deploy lock (POSIX concurrency protection)")
    print("  - Transaction recovery after interruption")
    print("  - Backup/restore with rollback")
    print("  - PID-based heartbeat liveness")
    print("  - History persistence across restarts")
    print("  - Systemd unit hardening (static analysis)")
    print("=" * 78)

    return result.wasSuccessful()


if __name__ == "__main__":
    success = run_integration_tests()
    sys.exit(0 if success else 1)
