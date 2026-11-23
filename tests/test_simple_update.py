# -*- coding: utf-8 -*-
"""Test In-Place Update Logic

Kiểm tra cập nhật đơn giản: download → backup → replace → restart Web Panel only.
"""

import json
import os
import sys
import tempfile
import tarfile
from pathlib import Path
from unittest.mock import Mock, patch, MagicMock

# Add project root to path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Check if Linux runtime available
IS_LINUX = os.name == 'posix'

# Mock fcntl on Windows để import không lỗi
if not IS_LINUX:
    sys.modules['fcntl'] = Mock()


class TestCompatibilityCheck:
    """Test kiểm tra tương thích giữa bản cũ và bản mới."""

    def test_blocks_database_migration(self):
        """CHẶN cập nhật khi có database migration mới."""
        from updater.deploy import check_compatibility

        with tempfile.TemporaryDirectory() as tmpdir:
            old_dir = Path(tmpdir) / "old"
            new_dir = Path(tmpdir) / "new"
            old_dir.mkdir()
            new_dir.mkdir()

            (new_dir / "migrations").mkdir()
            (new_dir / "migrations" / "001_initial.py").write_text("# migration")

            is_compatible, reason = check_compatibility(old_dir, new_dir)

            assert is_compatible is False
            assert "migration" in reason.lower()

    def test_detects_more_migrations(self):
        """CHẶN khi số lượng migration tăng."""
        from updater.deploy import check_compatibility

        with tempfile.TemporaryDirectory() as tmpdir:
            old_dir = Path(tmpdir) / "old"
            new_dir = Path(tmpdir) / "new"
            old_dir.mkdir()
            new_dir.mkdir()

            (old_dir / "migrations").mkdir()
            (old_dir / "migrations" / "001_initial.py").write_text("# v1")

            (new_dir / "migrations").mkdir()
            (new_dir / "migrations" / "001_initial.py").write_text("# v1")
            (new_dir / "migrations" / "002_new.py").write_text("# v2")

            is_compatible, reason = check_compatibility(old_dir, new_dir)

            assert is_compatible is False
            assert "1" in reason

    def test_blocks_shared_module_changes(self):
        """CHẶN khi shared modules thay đổi."""
        from updater.deploy import check_compatibility

        with tempfile.TemporaryDirectory() as tmpdir:
            old_dir = Path(tmpdir) / "old"
            new_dir = Path(tmpdir) / "new"
            old_dir.mkdir()
            new_dir.mkdir()

            (old_dir / "app").mkdir()
            (new_dir / "app").mkdir()

            (old_dir / "app" / "models.py").write_text("class User: pass")
            (new_dir / "app" / "models.py").write_text("class User:\n    is_active = True")

            is_compatible, reason = check_compatibility(old_dir, new_dir)

            assert is_compatible is False
            assert "models.py" in reason.lower() or "shared" in reason.lower()


class TestDataProtection:
    """Test bảo vệ dữ liệu."""

    def test_safe_extract_checks_path_traversal(self):
        """safe_extract_tarball phải chặn path traversal."""
        from updater.deploy import safe_extract_tarball, DeploymentError

        with tempfile.TemporaryDirectory() as tmpdir:
            tar_path = Path(tmpdir) / "evil.tar.gz"
            with tarfile.open(tar_path, "w:gz") as tar:
                info = tarfile.TarInfo(name="../etc/passwd")
                info.size = 0
                tar.addfile(info)

            dest = Path(tmpdir) / "extract"

            try:
                safe_extract_tarball(tar_path, dest)
                assert False, "Phải raise DeploymentError"
            except DeploymentError as e:
                assert "dangerous" in str(e).lower() or ".." in str(e).lower()

    def test_protected_paths_defined(self):
        """Protected paths được định nghĩa."""
        from updater.deploy import execute_update
        import inspect

        source = inspect.getsource(execute_update)

        assert "protected_paths" in source
        assert "'data'" in source
        assert "'config'" in source
        assert "'logs'" in source
        assert "'venv'" in source


class TestRollback:
    """Test rollback mechanism với hành vi thực tế."""

    def test_rollback_removes_new_files(self):
        """Rollback phải xóa file mới."""
        from updater.deploy import _rollback
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmpdir:
            app_dir = Path(tmpdir) / "app"
            app_dir.mkdir()

            # Tạo backup archive với file cũ
            backup_dir = Path(tmpdir) / "backup"
            backup_root = backup_dir / "relay-manager"
            backup_root.mkdir(parents=True)
            (backup_root / "old.txt").write_text("old content")
            (backup_root / "VERSION").write_text("v1.0.0")

            backup_archive = Path(tmpdir) / "backup.tar.gz"
            with tarfile.open(backup_archive, "w:gz") as tar:
                tar.add(backup_dir, arcname=".")

            # Tạo file mới trong app_dir (giả lập update tạo file mới)
            (app_dir / "old.txt").write_text("old content")
            (app_dir / "new.txt").write_text("new file created by update")
            (app_dir / "VERSION").write_text("v1.0.0")

            manifest = {
                "created": ["new.txt"],
                "replaced": ["old.txt"],
                "old_version": "v1.0.0"
            }

            # Mock restart và health check
            def mock_restart(cmd): pass
            def mock_health(ver): return True
            def mock_progress(stage, msg): pass

            # Rollback
            success, msg = _rollback(app_dir, backup_archive, manifest,
                                   mock_restart, "", mock_health, mock_progress)

            # Verify: file mới phải bị xóa
            assert not (app_dir / "new.txt").exists(), "File mới chưa bị xóa"
            assert success, f"Rollback failed: {msg}"

        return "PASS"

    def test_rollback_restores_from_backup(self):
        """Rollback restore từ backup."""
        from updater.deploy import _rollback
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmpdir:
            app_dir = Path(tmpdir) / "app"
            app_dir.mkdir()

            # Backup với nội dung cũ
            backup_dir = Path(tmpdir) / "backup"
            backup_root = backup_dir / "relay-manager"
            backup_root.mkdir(parents=True)
            (backup_root / "changed.py").write_text("old version")
            (backup_root / "VERSION").write_text("v1.0.0")

            backup_archive = Path(tmpdir) / "backup.tar.gz"
            with tarfile.open(backup_archive, "w:gz") as tar:
                tar.add(backup_dir, arcname=".")

            # App dir có nội dung mới (giả lập update thay đổi file)
            (app_dir / "changed.py").write_text("new version - should be reverted")
            (app_dir / "VERSION").write_text("v1.0.0")

            manifest = {
                "created": [],
                "replaced": ["changed.py"],
                "old_version": "v1.0.0"
            }

            def mock_restart(cmd): pass
            def mock_health(ver): return True
            def mock_progress(stage, msg): pass

            # Rollback
            success, msg = _rollback(app_dir, backup_archive, manifest,
                                   mock_restart, "", mock_health, mock_progress)

            # Verify: file phải được restore về nội dung cũ
            restored = (app_dir / "changed.py").read_text()
            assert restored == "old version", f"File chưa được restore: {restored}"
            assert success, f"Rollback failed: {msg}"

        return "PASS"

    def test_rollback_protects_data(self):
        """Rollback bảo vệ data/config."""
        from updater.deploy import _rollback
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmpdir:
            app_dir = Path(tmpdir) / "app"
            app_dir.mkdir()

            # Backup có data/config cũ
            backup_dir = Path(tmpdir) / "backup"
            backup_root = backup_dir / "relay-manager"
            (backup_root / "data").mkdir(parents=True)
            (backup_root / "data" / "db.sqlite").write_text("OLD DATABASE")
            (backup_root / "config").mkdir(parents=True)
            (backup_root / "config" / "secrets.json").write_text("OLD SECRETS")
            (backup_root / "VERSION").write_text("v1.0.0")

            backup_archive = Path(tmpdir) / "backup.tar.gz"
            with tarfile.open(backup_archive, "w:gz") as tar:
                tar.add(backup_dir, arcname=".")

            # App dir có data/config mới (phải giữ nguyên, KHÔNG restore)
            (app_dir / "data").mkdir()
            (app_dir / "data" / "db.sqlite").write_text("NEW DATABASE - MUST PRESERVE")
            (app_dir / "config").mkdir()
            (app_dir / "config" / "secrets.json").write_text("NEW SECRETS - MUST PRESERVE")
            (app_dir / "VERSION").write_text("v1.0.0")

            manifest = {
                "created": [],
                "replaced": ["data/db.sqlite", "config/secrets.json"],  # Trong manifest nhưng phải bị skip
                "old_version": "v1.0.0"
            }

            def mock_restart(cmd): pass
            def mock_health(ver): return True
            def mock_progress(stage, msg): pass

            # Rollback
            success, msg = _rollback(app_dir, backup_archive, manifest,
                                   mock_restart, "", mock_health, mock_progress)

            # Verify: data/config KHÔNG được thay đổi
            db_content = (app_dir / "data" / "db.sqlite").read_text()
            assert db_content == "NEW DATABASE - MUST PRESERVE", f"Database bị ghi đè: {db_content}"

            secrets_content = (app_dir / "config" / "secrets.json").read_text()
            assert secrets_content == "NEW SECRETS - MUST PRESERVE", f"Secrets bị ghi đè: {secrets_content}"

            assert success, f"Rollback failed: {msg}"

        return "PASS"


class TestHealthCheck:
    """Test health check với mock."""

    def test_health_check_verifies_version_and_pid(self):
        """Health check verify version + PID."""
        from updater.deploy import health_check

        with patch("updater.deploy.urllib.request.urlopen") as mock_urlopen:
            # Version đúng → PASS
            mock_response = MagicMock()
            mock_response.status = 200
            mock_response.read.return_value = json.dumps({
                "service": "relay-manager",
                "version": "v9.0.0",
                "pid": 12345,
            }).encode()
            mock_urlopen.return_value.__enter__.return_value = mock_response

            result = health_check("v9.0.0", timeout=5)
            assert result is True

            # Version sai → FAIL
            mock_response.read.return_value = json.dumps({
                "service": "relay-manager",
                "version": "v8.9.9.65",
                "pid": 12345,
            }).encode()

            result = health_check("v9.0.0", timeout=5)
            assert result is False


# ============================================================================
# LINUX-ONLY TESTS (cần fcntl runtime thật)
# ============================================================================

class TestLinuxOnlyRuntime:
    """Tests này CẦN Linux runtime thật (fcntl.flock, os.open)."""

    def test_deployment_lock_linux_only(self):
        """[LINUX ONLY] Deployment lock với fcntl."""
        if not IS_LINUX:
            return "NOT_RUN"

        from updater.deploy import acquire_deploy_lock, release_deploy_lock, DeploymentError

        with tempfile.TemporaryDirectory() as tmpdir:
            lock_fd = acquire_deploy_lock(tmpdir)
            assert lock_fd is not None

            try:
                acquire_deploy_lock(tmpdir)
                assert False, "Phải raise DeploymentError"
            except DeploymentError:
                pass

            release_deploy_lock(lock_fd)

        return "PASS"

    def test_only_restart_web_panel_linux_only(self):
        """[LINUX ONLY] Chỉ restart relay-manager.service."""
        # UNSAFE: Không thể cô lập /opt/relay-manager mà không sửa production code
        if not IS_LINUX:
            return "NOT_RUN"

        return "UNSAFE: Cannot isolate /opt/relay-manager without modifying production code"

    def test_rollback_on_health_check_failure_linux_only(self):
        """[LINUX ONLY] Rollback khi health check fail."""
        # UNSAFE: Không thể cô lập /opt/relay-manager mà không sửa production code
        if not IS_LINUX:
            return "NOT_RUN"

        return "UNSAFE: Cannot isolate /opt/relay-manager without modifying production code"

    def test_protected_data_preserved_linux_only(self):
        """[LINUX ONLY] Data/config được bảo toàn trong update."""
        # UNSAFE: Không thể cô lập /opt/relay-manager mà không sửa production code
        if not IS_LINUX:
            return "NOT_RUN"

        return "UNSAFE: Cannot isolate /opt/relay-manager without modifying production code"


# ============================================================================
# TEST RUNNER
# ============================================================================

def run_tests():
    """Chạy tests và báo cáo PASS/FAIL/NOT RUN."""
    results = []

    windows_tests = [
        ("Compatibility: CHẶN database migration", TestCompatibilityCheck().test_blocks_database_migration),
        ("Compatibility: CHẶN khi migration tăng", TestCompatibilityCheck().test_detects_more_migrations),
        ("Compatibility: CHẶN shared module changes", TestCompatibilityCheck().test_blocks_shared_module_changes),
        ("Data Protection: Chặn path traversal", TestDataProtection().test_safe_extract_checks_path_traversal),
        ("Data Protection: Protected paths defined", TestDataProtection().test_protected_paths_defined),
        ("Rollback: Xóa file mới", TestRollback().test_rollback_removes_new_files),
        ("Rollback: Restore từ backup", TestRollback().test_rollback_restores_from_backup),
        ("Rollback: Bảo vệ data", TestRollback().test_rollback_protects_data),
        ("Health check: Version + PID", TestHealthCheck().test_health_check_verifies_version_and_pid),
    ]

    linux_tests = [
        ("Deployment lock [LINUX]", TestLinuxOnlyRuntime().test_deployment_lock_linux_only),
        ("Restart: Chỉ Web Panel [LINUX]", TestLinuxOnlyRuntime().test_only_restart_web_panel_linux_only),
        ("Rollback on failure [LINUX]", TestLinuxOnlyRuntime().test_rollback_on_health_check_failure_linux_only),
        ("Protected data preserved [LINUX]", TestLinuxOnlyRuntime().test_protected_data_preserved_linux_only),
    ]

    print("\n" + "=" * 80)
    print("RELAY MANAGER UPDATER TEST REPORT")
    print("=" * 80 + "\n")

    print("=== CROSS-PLATFORM TESTS ===\n")

    for name, test_fn in windows_tests:
        try:
            test_fn()
            results.append((name, "PASS", None))
            print(f"[PASS] {name}")
        except AssertionError as e:
            results.append((name, "FAIL", str(e)))
            print(f"[FAIL] {name}")
            print(f"       {e}")
        except Exception as e:
            results.append((name, "FAIL", f"Exception: {e}"))
            print(f"[FAIL] {name}")
            print(f"       {e}")

    print("\n=== LINUX-ONLY TESTS (fcntl runtime required) ===\n")

    for name, test_fn in linux_tests:
        try:
            status = test_fn()
            if status == "NOT_RUN":
                results.append((name, "NOT RUN", "Requires Linux (fcntl.flock)"))
                print(f"[NOT RUN] {name}")
                print(f"          Requires Linux with fcntl runtime")
            elif status and status.startswith("UNSAFE"):
                results.append((name, "UNSAFE", status))
                print(f"[UNSAFE] {name}")
                print(f"         {status}")
            elif status == "PASS":
                results.append((name, "PASS", None))
                print(f"[PASS] {name}")
        except AssertionError as e:
            results.append((name, "FAIL", str(e)))
            print(f"[FAIL] {name}")
            print(f"       {e}")
        except Exception as e:
            results.append((name, "FAIL", f"{e}"))
            print(f"[FAIL] {name}")
            print(f"       {e}")

    passed = sum(1 for _, s, _ in results if s == "PASS")
    failed = sum(1 for _, s, _ in results if s == "FAIL")
    not_run = sum(1 for _, s, _ in results if s == "NOT RUN")
    unsafe = sum(1 for _, s, _ in results if s == "UNSAFE")

    print("\n" + "=" * 80)
    print(f"SUMMARY: {passed} PASS, {failed} FAIL, {not_run} NOT RUN, {unsafe} UNSAFE")
    print("=" * 80 + "\n")

    if failed > 0:
        print("⚠ Tests FAILED - cần sửa code\n")
    elif unsafe > 0:
        print(f"⚠ {unsafe} tests UNSAFE - không thể cô lập /opt/relay-manager\n")
        print("  Chỉ chạy được trên Linux test environment với mock đầy đủ\n")
    elif not_run > 0:
        print(f"ℹ {not_run} tests cần Linux VPS để chạy đầy đủ\n")
    else:
        print("✓ Tất cả tests PASS\n")

    return failed == 0


if __name__ == "__main__":
    if sys.platform == 'win32':
        sys.stdout.reconfigure(encoding='utf-8')

    success = run_tests()
    sys.exit(0 if success else 1)
