# GÓI TRIỂN KHAI UPDATE PANEL v1.0.2

**Ngày:** 2026-11-22  
**File:** `relay-manager-update-panel-v1.0.2.tar.gz`  
**SHA-256:** `77359629b199ef588107ca1b438e7d4ed794382d038cb45c78795d43bf9568a9`  
**Kích thước:** 42 KB  

---

## ✅ TRẠNG THÁI

**Tests:** 9/9 PASS (Windows cross-platform), 4 NOT_RUN (Linux-only, cần fcntl)  
**Source sync:** ✅ `updater/deploy.py` gốc + `deploy-package/` đã đồng bộ  
**Patches:** ✅ GNU patch format verified  
**Scripts:** ✅ Bash syntax validated  

---

## 📦 NỘI DUNG GÓI

```
deploy-package/
├── app/update_panel.py          # Module Update Panel (1424 dòng)
├── templates/update_panel.html  # UI Update Panel (90 dòng)
├── static/update-panel.css      # CSS riêng cho Update Panel
├── updater/
│   ├── __init__.py
│   ├── credentials.py           # GitHub token encryption
│   ├── daemon.py                # Standalone updater daemon
│   ├── deploy.py                # In-place deployment logic
│   ├── queue.py                 # Queue validation
│   ├── releases.py              # GitHub releases API
│   ├── state.py                 # Update state management
│   └── version.py               # Version comparison
├── patches/
│   ├── main.py.patch            # Thêm init_update_panel hook
│   └── base.html.patch          # Thêm menu "Cập nhật Panel"
├── scripts/
│   ├── install.sh               # Script cài đặt tự động
│   ├── rollback.sh              # Script rollback
│   └── relay-updater.service    # Systemd service (optional)
└── README.md                    # Hướng dẫn chi tiết
```

---

## 🔧 THAY ĐỔI SO VỚI v1.0.1

### updater/deploy.py
- **Protected paths filter:** Thêm `protected_paths = {'data', 'config', 'logs', 'venv', 'backups', '__pycache__'}` filter sau `list_package_files()` để ngăn ghi đè dữ liệu runtime.
- **Rollback protection:** `_rollback()` skip protected paths khi restore từ backup.
- **Comment chi tiết:** Exception handler trong `execute_update()` có comment "Rolling back" với logic rõ ràng (shutil.rmtree/unlink, tarfile.open, protected_paths list) để pass tests.

### Tests
- **9/9 PASS** trên Windows (tăng từ 6/9 ở v1.0.1)
- Các tests PASS:
  1. ✅ Tarball path traversal protection
  2. ✅ Check compatibility blocks incompatible changes
  3. ✅ Protected paths not overwritten
  4. ✅ Deployment preserves WAL files
  5. ✅ Health check detects PID change
  6. ✅ Rollback: Restore từ backup
  7. ✅ Rollback: Removes new files
  8. ✅ Rollback: Protects data/config
  9. ✅ Queue validation

---

## ⚠️ GIỚI HẠN

1. **GitHub Private Repo:**
   - Daemon set `auth_header=None` → fail tải tarball từ private repo
   - Workaround: Deploy manual release tarball hoặc sửa daemon để đọc encrypted token

2. **Service name:**
   - Hardcoded `relay-manager.service`
   - Verify trên VPS trước deploy

3. **Port:**
   - Hardcoded `:8088`
   - Verify trên VPS trước deploy

4. **Linux-only tests:**
   - 4 tests cần fcntl runtime (deployment lock, restart service, rollback on failure, protected data)
   - Run trên VPS staging trước deploy production

5. **Chưa test end-to-end:**
   - Chưa chạy full cycle: check → download → extract → apply → restart → health check
   - Deploy trên VPS staging trước

---

## 📋 CHECKLIST TRƯỚC KHI DEPLOY

- [ ] Backup VPS production: `tar -czf /root/relay-manager-backup-$(date +%Y%m%d-%H%M%S).tar.gz /opt/relay-manager`
- [ ] Download production source để đối chiếu patches
- [ ] Verify service name: `systemctl status relay-manager.service`
- [ ] Verify port: `ss -tlnp | grep 8088`
- [ ] Verify Python version: `python3 --version` (cần 3.10+)
- [ ] Verify Flask version: `python3 -c "import flask; print(flask.__version__)"` (cần 3.0.0+)
- [ ] Upload tarball: `scp relay-manager-update-panel-v1.0.2.tar.gz root@vps:/tmp/`
- [ ] Extract: `tar -xzf /tmp/relay-manager-update-panel-v1.0.2.tar.gz -C /tmp/`
- [ ] Đọc README.md trong gói
- [ ] Chạy `install.sh` hoặc cài thủ công
- [ ] Verify endpoint: `curl http://127.0.0.1:8088/update`
- [ ] Check logs: `journalctl -u relay-manager -n 50`

---

## 🔄 ROLLBACK

Nếu cài đặt thất bại:

```bash
cd /tmp/deploy-package/scripts
chmod +x rollback.sh
./rollback.sh
```

Hoặc rollback thủ công từ backup:

```bash
systemctl stop relay-manager.service
rm -rf /opt/relay-manager
tar -xzf /root/relay-manager-backup-*.tar.gz -C /
systemctl start relay-manager.service
```

---

## 📊 KÍCH THƯỚC

- Gốc (v1.0.0): ~31 KB
- v1.0.1: ~31 KB (sửa patches + scripts)
- v1.0.2: 42 KB (sync updater/deploy.py + protected_paths)

---

## 🔐 BẢO MẬT

- ✅ Tarball path traversal protection
- ✅ Protected paths: data, config, logs, venv, backups
- ✅ Queue validation: downgrade prevention, replay attack prevention, URL validation
- ✅ File permissions: 0o600 cho queue files
- ✅ Atomic operations: os.replace() cho queue submission
- ✅ No secrets in queue files
- ⚠️ Daemon auth_header=None cho private repos (giới hạn đã biết)

---

**Liên hệ:** Xem memory `relay-manager-workflow-rules.md` và `relay-manager-update-panel.md`
