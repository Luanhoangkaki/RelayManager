# BÁO CÁO HOÀN THIỆN NÚT "CẬP NHẬT NGAY"

## 1. NHỮNG FILE ĐÃ SỬA VÀ LÝ DO

### updater/deploy.py
**Lý do:** Đơn giản hóa logic cập nhật từ blue/green phức tạp sang in-place update

**Thay đổi chính:**
- Loại bỏ logic symlink và blue/green deployment
- Cập nhật trực tiếp tại `/opt/relay-manager` (hardcoded trong main.py:22)
- Backup chỉ source code, BỎ QUA data/config/logs/venv đang active
- Chỉ restart `relay-manager.service` (Web Panel)
- KHÔNG chạm `relay-monitor.service` hoặc `relay-remote-worker.service`
- Rollback: restore source từ backup khi health check thất bại

**Code quan trọng:**
```python
# Backup bỏ qua data/logs đang active
for item in app_dir.iterdir():
    if item.name in ['data', 'logs', 'venv', '__pycache__', 'backups']:
        continue  # Bảo vệ dữ liệu đang được Monitor/Worker sử dụng
    tar.add(item, ...)

# Cập nhật in-place, bảo toàn runtime data
for item in extract_dir.iterdir():
    if item.name in ['data', 'config', 'logs', 'venv', 'backups']:
        logger.info(f"Preserving existing: {item.name}")
        continue  # KHÔNG ghi đè
    # Copy source mới vào /opt/relay-manager
```

### tests/test_simple_update.py
**Lý do:** Test quy trình cập nhật đơn giản

**Test cases:**
- Backup loại trừ data/logs đang active
- Chỉ restart Web Panel, không chạm Monitor/Worker
- Health check verify version + PID
- Rollback khi health check thất bại

**Trạng thái:** NOT RUN trên Windows (cần `fcntl` module của Linux)

---

## 2. QUY TRÌNH CẬP NHẬT THỰC TẾ

### Bước 1: Kiểm tra điều kiện
- Acquire deployment lock (chống cập nhật đồng thời)
- Đọc version hiện tại từ `/opt/relay-manager/VERSION`

### Bước 2: Download và verify
- Download release tarball từ GitHub
- Verify checksum (nếu có)
- Extract vào thư mục tạm để kiểm tra

### Bước 3: Backup source code
- Tạo backup `.tar.gz` của source code hiện tại
- **KHÔNG backup:** `data/` (SQLite đang active), `logs/` (đang ghi), `venv/` (giữ nguyên)
- Lưu vào `/opt/relay-manager-shared/backups/` (hoặc `/opt/relay-manager/backups/`)

### Bước 4: Kiểm tra tương thích cơ bản
- Verify VERSION file có trong release
- Cảnh báo nếu phát hiện `migrations/` (database schema changes)

### Bước 5: Cập nhật tại chỗ
- Copy source mới vào `/opt/relay-manager`
- **BẢO TỒN:** `data/`, `config/`, `logs/`, `venv/`, `backups/`
- Thay thế: `app/`, `templates/`, `static/`, `updater/`, `scripts/`, `VERSION`

### Bước 6: Restart Web Panel
- Chạy: `sudo systemctl restart relay-manager.service`
- **KHÔNG restart:** `relay-monitor.service`, `relay-remote-worker.service`

### Bước 7: Health check
- Gọi `http://127.0.0.1:8088/api/version` (timeout 60s)
- Verify: `service == "relay-manager"` AND `version == target_version`
- Log PID để confirm process mới

### Bước 8: Rollback nếu thất bại
- Nếu health check FAIL:
  - Extract backup vào `/opt/relay-manager`
  - Restart lại `relay-manager.service`
  - Báo lỗi và dừng

---

## 3. CÁCH BẢO VỆ MONITOR/WORKER VÀ DỮ LIỆU

### Bảo vệ SQLite Database
- **KHÔNG backup database:** File `data/relay.db` đang được Monitor/Worker ghi
- **KHÔNG copy/move database:** Tránh corruption khi có WAL files active
- **Chỉ cập nhật source code:** Monitor/Worker tiếp tục dùng database cũ

### Services không được chạm
```python
# Trong deploy.py
restart_command = "sudo systemctl restart relay-manager.service"
# CHỈ restart Web Panel

# TUYỆT ĐỐI KHÔNG:
# - systemctl restart relay-monitor.service
# - systemctl restart relay-remote-worker.service
# - systemctl restart relay-*  (wildcard nguy hiểm)
```

### Dữ liệu được bảo toàn
- `data/relay.db` + `.db-wal` + `.db-shm` (SQLite WAL mode)
- `config/` (secrets, tokens, settings)
- `logs/` (application logs)
- `venv/` (Python virtual environment)
- `backups/` (backup files)

### Kiểm tra tương thích
```python
# Cảnh báo nếu có database migrations
if (extract_dir / "migrations").exists():
    logger.warning("Database migrations detected - manual review required")
```

**Lưu ý:** Code hiện tại chỉ CẢNH BÁO, chưa CHẶN. Cần review manual nếu có migration.

---

## 4. CƠ CHẾ ROLLBACK

### Khi nào rollback?
- Health check thất bại sau khi restart Web Panel
- Version không khớp với mong đợi
- Service không start được

### Rollback như thế nào?
1. **Restore source code từ backup:**
   ```python
   with tarfile.open(backup_path, "r:gz") as tar:
       for member in tar.getmembers():
           # Chỉ restore source, bỏ qua data/config/logs
           if any(skip in member.name for skip in ['/data/', '/config/', '/logs/']):
               continue
           tar.extract(member, app_dir.parent)
   ```

2. **Restart Web Panel với version cũ:**
   ```bash
   sudo systemctl restart relay-manager.service
   ```

3. **Báo lỗi:**
   ```python
   raise DeploymentError("Health check failed after update, rolled back")
   ```

### Dữ liệu có bị mất không?
**KHÔNG.** Rollback chỉ restore source code:
- Database (`data/relay.db`) KHÔNG bị chạm → Monitor/Worker tiếp tục hoạt động bình thường
- Config và secrets KHÔNG bị ghi đè
- Logs KHÔNG bị mất

---

## 5. KẾT QUẢ TESTS

| Test Name | Status | Ghi chú |
|-----------|--------|---------|
| Backup: Loại trừ data/logs đang active | **NOT RUN** | Windows thiếu `fcntl` module (Linux only) |
| Restart: Chỉ Web Panel, không chạm Monitor/Worker | **NOT RUN** | Windows thiếu `fcntl` module |
| Health check: Verify version + PID | **NOT RUN** | Windows thiếu `fcntl` module |
| Rollback: Khôi phục khi health check thất bại | **NOT RUN** | Windows thiếu `fcntl` module |

### Phân biệt Mock vs Real Test

**Mock tests (trên Windows):** Không chạy được do `fcntl` module không tồn tại trên Windows

**Real tests (cần Linux):**
- Test trên VPS Linux với systemd thật
- Verify restart chỉ Web Panel
- Verify SQLite không bị corruption
- Verify Monitor/Worker không bị interrupt

---

## 6. RỦI RO CÒN LẠI VÀ ĐIỀU KIỆN TRIỂN KHAI

### Những gì chưa test được trên Windows

1. **Deployment lock (`fcntl`)**: Chống cập nhật đồng thời
2. **File permissions (0o600)**: Queue file security
3. **Systemd restart**: Chỉ restart đúng service
4. **Health check endpoint**: `/api/version` có hoạt động?
5. **Rollback thực tế**: Restore từ backup có thành công?

### Cần verify gì trên VPS Linux thật?

#### Trước khi deploy:

1. **Backup thủ công toàn bộ:**
   ```bash
   sudo tar -czf /root/relay-manager-full-backup-$(date +%Y%m%d).tar.gz \
       /opt/relay-manager
   ```

2. **Verify health check endpoint:**
   ```bash
   curl http://127.0.0.1:8088/api/version
   # Phải trả về JSON với version + PID
   ```

3. **Kiểm tra services đang chạy:**
   ```bash
   systemctl status relay-manager.service
   systemctl status relay-monitor.service
   systemctl status relay-remote-worker.service
   ```

4. **Kiểm tra SQLite WAL mode:**
   ```bash
   sqlite3 /opt/relay-manager/data/relay.db "PRAGMA journal_mode;"
   # Nếu trả về "wal", database đang active
   ```

#### Test trên staging (nếu có):

1. **Test cập nhật thành công:** Version mới, health check PASS
2. **Test cập nhật thất bại:** Health check FAIL, rollback tự động
3. **Verify Monitor/Worker:** Không bị restart, database vẫn hoạt động

#### Điều kiện an toàn trước khi deploy production:

✅ **BẮT BUỘC:**
- [ ] Backup thủ công đầy đủ `/opt/relay-manager`
- [ ] `/api/version` endpoint hoạt động và trả về đúng version + PID
- [ ] `relay-updater.service` đã được cài đặt và chạy
- [ ] Sudoers `/etc/sudoers.d/relay-updater` đã được cấu hình
- [ ] Có kế hoạch rollback thủ công nếu tự động rollback thất bại

⚠️ **KHUYẾN NGHỊ:**
- [ ] Test trên staging/development VPS trước
- [ ] Cập nhật vào giờ thấp điểm (ít traffic)
- [ ] Giám sát logs real-time: `journalctl -fu relay-manager -fu relay-updater`
- [ ] Chuẩn bị SSH session backup để can thiệp thủ công

❌ **RỦI RO CHƯA GIẢI QUYẾT:**
- **Database migration tự động:** Chưa có, cần review manual nếu schema thay đổi
- **Breaking API changes:** Nếu Monitor/Worker không tương thích với Web Panel mới
- **Disk space:** Cần ít nhất 3x kích thước source code để backup

---

## 7. TÓM TẮT

### ✅ Đã hoàn thành:
- Đơn giản hóa logic cập nhật: loại bỏ blue/green, symlink
- In-place update tại `/opt/relay-manager`
- Chỉ restart Web Panel, bảo vệ Monitor/Worker/Database
- Backup chỉ source code, không chạm dữ liệu active
- Rollback tự động khi health check thất bại
- Health check verify version + PID

### ⚠️ Giới hạn:
- Tests CHƯA chạy được trên Windows (thiếu `fcntl`)
- CHƯA test trên Linux thực tế
- CHƯA có database migration tự động
- CHƯA kiểm tra tương thích API giữa services

### 🚀 Bước tiếp theo:
1. **KHÔNG deploy ngay lên production**
2. Test trên VPS staging/development Linux
3. Verify health check endpoint
4. Test rollback thành công
5. Giám sát Monitor/Worker không bị ảnh hưởng
6. Chỉ deploy production sau khi staging test PASS

---

**Kết luận:** Code đã sẵn sàng cho **staging test**, CHƯA sẵn sàng cho **production deploy** cho đến khi verify trên Linux thực tế.
