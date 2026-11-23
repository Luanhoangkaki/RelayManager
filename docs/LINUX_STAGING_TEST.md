# Linux Staging Integration Tests — Relay Manager Update Panel

**Mục đích**: Kiểm chứng 9 fixes bảo mật trên Linux với dữ liệu giả trong thư mục tạm.

**Trạng thái**: Chuẩn bị hoàn tất, chưa chạy thực tế.

---

## Tổng quan

Bộ test này bổ sung cho `tests/test_updater_security.py` (đã PASS 25/26 trên Windows) để kiểm chứng các tính năng chỉ hoạt động trên Linux:

- File permissions 0o600 (Unix mode)
- Atomic filesystem operations
- SQLite WAL checkpoint
- Blue/green symlink atomic switch
- Static analysis của systemd service và sudoers configs

**LƯU Ý**: Đây là **MOCK TESTS** sử dụng dữ liệu giả trong `/tmp/`, KHÔNG phải end-to-end integration tests với service thật.

---

## Yêu cầu môi trường

### System Requirements

```bash
# OS
Linux (POSIX) với Python 3.10+

# Standard packages (thường có sẵn)
tar, sqlite3
```

### Python Dependencies

✅ **Standard library only** — không cần pip install

Modules sử dụng:
- hashlib, json, os, shutil, sqlite3, subprocess, sys, tempfile, time, unittest, pathlib

---

## Cách chạy

### Bước 1: Copy source lên Linux staging

```bash
# From development machine
scp -r C:\relay-manager-source\relay-manager user@staging-linux:/tmp/relay-test

# OR clone từ Git
ssh user@staging-linux
cd /tmp
git clone https://github.com/YOUR_REPO/relay-manager.git relay-test
cd relay-test
```

### Bước 2: Chạy tests bằng user thường

```bash
cd /tmp/relay-test

# Run as regular user (NO sudo needed)
python3 tests/integration_staging_linux.py
```

**LƯU Ý**: Tests chạy bằng user thường, KHÔNG cần sudo. Tất cả thao tác trong `/tmp/relay-staging-*`.

### Bước 3: Đọc kết quả

Expected output:

```
======================================================================
INTEGRATION TEST SUMMARY (Linux Staging)
======================================================================
Tests run: 15
Failures: 0
Errors: 0
Skipped: 1
======================================================================
All tests use mock data in temporary directories.
No production systems were accessed.
======================================================================
```

**Pass criteria**: 14 tests PASS, 1 test SKIPPED (network download)

---

## Test coverage (15 tests)

| # | Test Class | Kiểm chứng | Tests | Loại |
|---|-----------|-----------|-------|------|
| 1 | `TestFlaskQueueIntegration` | Queue creation + 0o600 | 2 | Mock |
| 2 | `TestConcurrentAndReplay` | Concurrent atomic + replay reject | 2 | Mock |
| 3 | `TestSystemdPermissions` | No CAP_SYS_ADMIN + sudoers template | 2 | Static |
| 4 | `TestGitHubReleaseDownload` | Checksum verification | 1+1 skip | Mock |
| 5 | `TestStagingBackupRollback` | Backup + blue/green symlink | 2 | Mock |
| 6 | `TestHealthCheckVerification` | Version/PID validation logic | 1 | Static |
| 7 | `TestDataPreservation` | SQLite WAL + data copy | 2 | Mock |
| 8 | `TestRecoveryScenarios` | Atomic write + persistence | 2 | Mock |

**Total**: 15 tests (13 mock + 2 static analysis, 1 skipped)

---

## Phân loại tests

### Mock Tests (13 tests)

Tests sử dụng dữ liệu giả trong `/tmp/relay-staging-*`:

1. **test_post_apply_creates_queue_file**: Mock Flask POST /apply → queue file
2. **test_queue_file_permissions_0600**: Verify file mode 0o600
3. **test_concurrent_requests_atomic**: 5 threads concurrent writes
4. **test_replay_attack_rejected**: Validation function với timestamp cũ
5. **test_checksum_verification_mock**: Checksum logic với mock data
6. **test_backup_before_migration**: Tạo tar.gz backup của mock directory
7. **test_blue_green_symlink_switch**: Atomic symlink replace
8. **test_sqlite_wal_checkpoint**: WAL checkpoint với mock database
9. **test_data_copy_preserves_wal_files**: Copy .db/.db-wal/.db-shm files
10. **test_queue_file_atomic_write**: 10× writes không corrupt JSON
11. **test_state_persistence_across_restart**: Simulate restart bằng read file
12-13. *(2 tests khác trong mock categories)*

### Static Analysis Tests (2 tests)

Tests chỉ đọc source code, KHÔNG thực thi:

1. **test_relay_updater_service_no_cap_sys_admin**: Read `scripts/relay-updater.service`, assert không có CAP_SYS_ADMIN
2. **test_sudoers_config_restricted**: Read `scripts/migrate_to_updater.sh`, verify sudoers template không có wildcards

### Skipped Test (1 test)

1. **test_download_real_github_release**: Cần network + real Release URL → SKIPPED trong automated run

---

## Chi tiết từng test

### Mock Tests

#### 1-2. TestFlaskQueueIntegration

**test_post_apply_creates_queue_file**:
- Mock Flask app gọi `submit_update_request()`
- Verify queue file tạo với 5 fields: target_version, download_url, mode, checksum, timestamp
- Verify KHÔNG có auth_header/restart_command

**test_queue_file_permissions_0600**:
- Tương tự test 1, sau đó check file mode
- Assert `stat().st_mode & 0o777 == 0o600`
- User thường hoàn toàn có thể tạo và verify file 0o600 trong `/tmp/`

**Filesystem impact**: Ghi `/tmp/relay-staging-*/relay-manager-shared/update-queue.json`

---

#### 3-4. TestConcurrentAndReplay

**test_concurrent_requests_atomic**:
- Spawn 5 threads gọi `post_apply()` đồng thời
- Verify queue file vẫn valid JSON (không corrupt)

**test_replay_attack_rejected**:
- Call `validate_queue_request()` với timestamp 10 phút trước
- Verify trả False + "expired" message

**Filesystem impact**: Test 3 ghi queue file, test 4 không có I/O

---

#### 5. TestGitHubReleaseDownload

**test_checksum_verification_mock**:
- Tạo temp file với nội dung mock
- Tính SHA256 checksum
- Call `verify_checksum()` → verify True với correct hash, False với wrong hash

**test_download_real_github_release**:
- SKIPPED với decorator `@unittest.skip("Requires network access")`

**Filesystem impact**: Tạo và xóa temp file

---

#### 6-7. TestStagingBackupRollback

**test_backup_before_migration**:
- Tạo tar.gz từ mock app directory
- Verify integrity: `tar -tzf` chứa `relay-manager/VERSION`

**test_blue_green_symlink_switch**:
- Copy mock dir → `relay-manager-v9.0.0`
- Tạo symlink → old version
- Tạo temp symlink → new version
- Atomic replace: `temp_symlink.replace(symlink)`
- Verify symlink trỏ đúng new version

**Filesystem impact**: Tạo directories, tar archives, symlinks trong temp dir

---

#### 8-9. TestDataPreservation

**test_sqlite_wal_checkpoint**:
- Connect mock SQLite database (đã ở WAL mode từ setup)
- Verify: `PRAGMA journal_mode;` → "WAL"
- Force checkpoint: `PRAGMA wal_checkpoint(TRUNCATE);`
- Verify integrity: `PRAGMA integrity_check;` → "ok"

**test_data_copy_preserves_wal_files**:
- `shutil.copytree()` toàn bộ data directory
- Verify 3 files tồn tại: .db, .db-wal, .db-shm
- Connect destination database, count records → expect 10

**Filesystem impact**: Đọc/ghi mock SQLite database trong temp dir

---

#### 10-11. TestRecoveryScenarios

**test_queue_file_atomic_write**:
- Loop 10 lần: gọi `submit_update_request()`
- Verify queue file luôn valid JSON
- Verify không có temp files (*.tmp) rác

**test_state_persistence_across_restart**:
- Ghi state.json với apply_status/target_version
- "Simulate restart": đọc lại file
- Verify data persist đúng

**Filesystem impact**: Ghi queue file và state file trong temp dir

---

### Static Analysis Tests

#### 12. test_relay_updater_service_no_cap_sys_admin

- Read file: `scripts/relay-updater.service`
- Assert KHÔNG chứa "CAP_SYS_ADMIN"
- Assert chứa: "NoNewPrivileges=true", "ProtectSystem=strict", "ProtectHome=true"

**Filesystem impact**: READ-ONLY

---

#### 13. test_sudoers_config_restricted

- Read file: `scripts/migrate_to_updater.sh`
- Assert chứa: `/etc/sudoers.d/relay-updater`, `NOPASSWD:`, fixed command paths
- Assert KHÔNG chứa wildcards: `systemctl restart *`, `systemctl * relay-manager`

**Filesystem impact**: READ-ONLY

**LƯU Ý**: Test kiểm tra TEMPLATE trong migration script, KHÔNG tạo `/etc/sudoers.d/` thật

---

#### 14. test_health_check_logic

- Read file: `updater/deploy.py`
- Assert chứa: `data.get("version")`, `data.get("service")`, `data.get("pid")`

**Filesystem impact**: READ-ONLY

---

## An toàn

### ✅ Tests AN TOÀN vì

1. ✅ **100% thư mục tạm**: `tempfile.mkdtemp(prefix="relay-staging-")` → `/tmp/relay-staging-*`
2. ✅ **100% dữ liệu giả**: Mock SQLite database, mock config, mock VERSION file
3. ✅ **Auto-cleanup**: `shutil.rmtree(self.base_dir)` trong `tearDown()`
4. ✅ **KHÔNG chạm production**: Không có `/opt/relay-manager`, `/etc/`, `/root`
5. ✅ **KHÔNG systemctl**: Không gọi systemctl start/stop/restart thật
6. ✅ **KHÔNG sudo commands**: Không gọi sudo trong tests
7. ✅ **KHÔNG SSH**: Không có SSH connection
8. ✅ **KHÔNG migration thật**: Không chạy `migrate_to_updater.sh` với root privileges
9. ✅ **User thường**: Chạy bằng user thường, không cần sudo

### ⚠️ Subprocess calls giới hạn

Chỉ có 2 subprocess calls, cả 2 đều AN TOÀN:

1. `tar -czf` backup từ temp directory
2. `tar -tzf` list nội dung tarball (read-only)

**Không có**: systemctl, sudo, rm -rf, hoặc lệnh nguy hiểm khác

---

## Những gì KHÔNG kiểm chứng

### ❌ Tests KHÔNG cover end-to-end

1. **Queue → Daemon → Deploy pipeline thực tế**:
   - Tests chỉ tạo queue file
   - KHÔNG chạy daemon process
   - KHÔNG chạy `apply_update()` function
   - KHÔNG deploy tarball thật

2. **Systemd service behavior**:
   - Tests chỉ static analysis service file
   - KHÔNG install vào `/etc/systemd/system/`
   - KHÔNG `systemctl start/stop` thật

3. **Sudoers configuration**:
   - Tests chỉ verify template
   - KHÔNG ghi `/etc/sudoers.d/` thật
   - KHÔNG test `sudo systemctl` từ relay user

4. **Health check endpoint**:
   - Tests chỉ static analysis source code
   - KHÔNG HTTP request `/health` thật

5. **Rollback procedure**:
   - Tests chỉ verify backup tạo thành công
   - KHÔNG restore từ backup thật
   - KHÔNG restart service sau rollback

---

## Manual tests (KHÔNG tự động)

Nếu cần test systemd/sudoers/migration thực tế, thực hiện thủ công trên **VM/container Linux cô lập**:

### Môi trường yêu cầu

- ✅ VM hoặc container Linux **CÔ LẬP**
- ✅ KHÔNG có dữ liệu production
- ✅ KHÔNG có services đang serve traffic thật
- ✅ Có quyền root/sudo
- ✅ Có thể snapshot/rollback toàn bộ VM

### Kiểm tra an toàn trước khi chạy

```bash
# PHẢI kiểm tra trước khi chạy bất kỳ manual test nào
# Nếu bất kỳ check nào trả TRUE → DỪNG LẠI, không chạy test

# Check 1: Có phải production VPS?
[ -f /opt/relay-manager/config/production.json ] && echo "DANGER: Production detected!" && exit 1

# Check 2: Có services đang chạy?
systemctl is-active relay-manager.service && echo "DANGER: Service running!" && exit 1

# Check 3: Có dữ liệu thật trong /opt?
[ -f /opt/relay-manager/data/relay-manager.db ] && echo "DANGER: Real data detected!" && exit 1

echo "Safety checks PASSED. Safe to run manual tests."
```

### Manual Test 1: Systemd Service

```bash
# Create test environment
sudo mkdir -p /opt/relay-manager-test/{config,data,logs}
echo "v8.9.9.65" | sudo tee /opt/relay-manager-test/VERSION

# Install service (MODIFIED for test path)
sudo cp scripts/relay-updater.service /etc/systemd/system/relay-updater-test.service
# EDIT service file: replace /opt/relay-manager → /opt/relay-manager-test
sudo systemctl daemon-reload
sudo systemctl start relay-updater-test.service

# Verify
sudo systemctl status relay-updater-test.service
systemctl show relay-updater-test.service | grep -E 'NoNewPrivileges|ProtectSystem|CapabilityBoundingSet'

# Cleanup
sudo systemctl stop relay-updater-test.service
sudo systemctl disable relay-updater-test.service
sudo rm /etc/systemd/system/relay-updater-test.service
sudo systemctl daemon-reload
sudo rm -rf /opt/relay-manager-test
```

### Manual Test 2: Sudoers Config

```bash
# Create test user
sudo useradd -r -s /bin/bash -m relay-test

# Create sudoers config (TEST version)
sudo tee /etc/sudoers.d/relay-updater-test << 'EOF'
# TEST ONLY - DO NOT USE IN PRODUCTION
relay-test ALL=(ALL) NOPASSWD: /bin/systemctl restart relay-manager-test.service
relay-test ALL=(ALL) NOPASSWD: /bin/systemctl status relay-manager-test.service
EOF

sudo chmod 0440 /etc/sudoers.d/relay-updater-test

# Validate syntax
sudo visudo -cf /etc/sudoers.d/relay-updater-test

# Test (phải có relay-manager-test.service đã tạo ở Manual Test 1)
sudo -u relay-test sudo systemctl status relay-manager-test.service
# Expected: Success

# Test forbidden command
sudo -u relay-test sudo systemctl stop relay-manager-test.service 2>&1 | grep "not allowed"
# Expected: Permission denied

# Cleanup
sudo rm /etc/sudoers.d/relay-updater-test
sudo userdel -r relay-test
```

### Manual Test 3: Migration Dry Run

**⚠️ CHỈ CHẠY TRÊN VM/CONTAINER CÔ LẬP**

```bash
# Pre-flight checks (MUST PASS)
[ -f /opt/relay-manager/config/production.json ] && echo "ABORT: Production!" && exit 1
systemctl is-active relay-manager.service && echo "ABORT: Service running!" && exit 1

# Create mock /opt/relay-manager
sudo mkdir -p /opt/relay-manager/{config,data,logs,backups}
echo "v8.9.9.65" | sudo tee /opt/relay-manager/VERSION

# Create mock database
sudo sqlite3 /opt/relay-manager/data/relay-manager.db << 'EOF'
PRAGMA journal_mode=WAL;
CREATE TABLE test (id INTEGER PRIMARY KEY, value TEXT);
INSERT INTO test VALUES (1, 'test');
EOF

# Run migration script
cd /tmp/relay-test
sudo bash -x scripts/migrate_to_updater.sh 2>&1 | tee /tmp/migration.log

# Verify
grep "Pre-flight checks passed" /tmp/migration.log
grep "Backup completed" /tmp/migration.log
grep "SQLite integrity check: OK" /tmp/migration.log

# Check structure
ls -la /opt/relay-manager*
ls -la /opt/relay-manager-shared

# Cleanup
sudo systemctl stop relay-updater.service 2>/dev/null || true
sudo rm -rf /opt/relay-manager* /tmp/migration.log
```

---

## Troubleshooting

### Error: "This test suite requires Linux (POSIX)"

```bash
# Check OS
uname -s
# Expected: Linux

# If on Windows/Mac, use Linux VM or WSL
```

### Error: "ModuleNotFoundError: No module named 'updater'"

```bash
# Ensure running from project root
cd /tmp/relay-test
python3 tests/integration_staging_linux.py
```

### Error: "Permission denied" khi tạo /tmp/relay-staging-*

```bash
# Check /tmp permissions
ls -ld /tmp
# Expected: drwxrwxrwt (sticky bit set)

# Check user có thể tạo directory
mkdir /tmp/test-$$ && rmdir /tmp/test-$$ && echo "OK" || echo "FAIL"
```

### Tests PASS nhưng muốn verify cleanup

```bash
# Check không có temp directories rác
ls /tmp/relay-staging-* 2>/dev/null
# Expected: "No such file or directory"
```

---

## Expected results

### Automated tests

```
test_post_apply_creates_queue_file ... ok
test_queue_file_permissions_0600 ... ok
test_concurrent_requests_atomic ... ok
test_replay_attack_rejected ... ok
test_relay_updater_service_no_cap_sys_admin ... ok
test_sudoers_config_restricted ... ok
test_checksum_verification_mock ... ok
test_download_real_github_release ... skipped 'Requires network access'
test_backup_before_migration ... ok
test_blue_green_symlink_switch ... ok
test_health_check_logic ... ok
test_sqlite_wal_checkpoint ... ok
test_data_copy_preserves_wal_files ... ok
test_queue_file_atomic_write ... ok
test_state_persistence_across_restart ... ok

----------------------------------------------------------------------
Ran 15 tests in 2.5s

OK (skipped=1)
======================================================================
All tests use mock data in temporary directories.
No production systems were accessed.
======================================================================
```

**Pass criteria**: 14 PASS, 1 SKIP, 0 FAIL

---

## Next steps

Sau khi automated tests PASS:

1. ✅ Document kết quả
2. ✅ Commit tests vào Git
3. ⏭️ (Optional) Chạy manual tests trên VM/container cô lập
4. ⏭️ Deploy lên staging VPS riêng với dữ liệu giả
5. ⏭️ Test end-to-end với daemon thật + mock data
6. ⏭️ Production deployment (sau khi staging tests PASS)

---

## Liên hệ

**Câu hỏi về tests**: Xem `tests/integration_staging_linux.py` docstrings  
**Bug reports**: Ghi log output + environment details  
**Staging access**: Contact DevOps team

---

**Cảnh báo**:
- ✅ Automated tests AN TOÀN chạy trên bất kỳ Linux nào
- ⚠️ Manual tests CHỈ chạy trên VM/container cô lập
- ❌ KHÔNG chạy manual tests trên production VPS
- ❌ KHÔNG chạy migration script với dữ liệu thật
