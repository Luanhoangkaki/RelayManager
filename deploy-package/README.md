# GÓI TÍCH HỢP UPDATE PANEL CHO RELAY MANAGER

**Version:** v1.0.1 (đã kiểm tra & sửa lỗi đóng gói)  
**Ngày:** 2026-11-22  
**Mục đích:** Thêm tính năng "Cập nhật Panel" vào Web Panel production hiện tại

## ⚠️ CẢNH BÁO

- **PHẢI backup toàn bộ /opt/relay-manager TRƯỚC KHI cài đặt**
- **PHẢI có production source để đối chiếu trước khi apply patch**
- **KHÔNG cài đặt trực tiếp lên production chưa test**
- Chỉ áp dụng cho production đã verify: Python 3.10+, Flask app, không có update panel

## NỘI DUNG GÓI

```
deploy-package/
├── app/
│   └── update_panel.py          # Module Update Panel
├── templates/
│   └── update_panel.html        # Giao diện Update Panel
├── static/
│   └── update-panel.css         # CSS badge + panel
├── updater/
│   ├── __init__.py              # Package marker
│   ├── queue.py                 # Queue submission logic
│   ├── deploy.py                # In-place update logic
│   └── daemon.py                # Updater daemon
├── scripts/
│   ├── relay-updater.service    # Systemd service (tùy chọn)
│   ├── install.sh               # Script cài đặt tự động
│   └── rollback.sh              # Script rollback
├── patches/
│   ├── main.py.patch            # Patch cho app/main.py (thêm hook)
│   └── base.html.patch          # Patch cho templates/base.html (thêm menu)
├── VERSION                      # Version tracking file
└── README.md                    # File này
```

## YÊU CẦU HỆ THỐNG

- **OS:** Linux (Ubuntu/Debian)
- **Python:** 3.10+
- **Flask:** 3.0.0 (đã có trong requirements.txt production)
- **User:** relay (hoặc user chạy relay-manager.service)
- **Cấu trúc:** `/opt/relay-manager` tồn tại, không phải symlink

## CÁC FILE CẦN PATCH

### 1. app/main.py

**Vị trí:** Sau dòng import Flask, trước khởi tạo app  
**Mục đích:** Thêm hook import update_panel module

**⚠️ LƯU Ý:** Production chưa có hook này → CẦN đối chiếu source production trước khi patch

### 2. templates/base.html

**Vị trí:** Trong menu navigation  
**Mục đích:** Thêm link "Cập nhật Panel" với update badge

**⚠️ LƯU Ý:** Cần xem cấu trúc menu production trước khi patch

## CÁCH SỬ DỤNG

### A. CHUẨN BỊ (BẮT BUỘC)

```bash
# 1. Backup toàn bộ
tar -czf /root/relay-manager-backup-$(date +%Y%m%d-%H%M%S).tar.gz /opt/relay-manager

# 2. Download production source để đối chiếu
scp -r root@vps:/opt/relay-manager /tmp/production-source

# 3. So sánh cấu trúc
ls -la /tmp/production-source/app/
ls -la /tmp/production-source/templates/
```

### B. CÀI ĐẶT THỦ CÔNG (AN TOÀN NHẤT)

```bash
# 1. Upload gói lên VPS
scp -r deploy-package root@vps:/tmp/

# 2. SSH vào VPS
ssh root@vps

# 3. Kiểm tra production KHÔNG có update panel
ls /opt/relay-manager/app/update_panel.py  # phải FAIL (file not found)
grep -n "init_update_panel" /opt/relay-manager/app/main.py  # phải FAIL (không tìm thấy)

# 4. Copy files MỚI
cp /tmp/deploy-package/VERSION /opt/relay-manager/
cp /tmp/deploy-package/app/update_panel.py /opt/relay-manager/app/
cp /tmp/deploy-package/templates/update_panel.html /opt/relay-manager/templates/
mkdir -p /opt/relay-manager/static
cp /tmp/deploy-package/static/update-panel.css /opt/relay-manager/static/
cp -r /tmp/deploy-package/updater /opt/relay-manager/
chown -R relay:relay /opt/relay-manager/app/update_panel.py
chown -R relay:relay /opt/relay-manager/updater/
chown -R relay:relay /opt/relay-manager/templates/update_panel.html
chown relay:relay /opt/relay-manager/static/update-panel.css
chown relay:relay /opt/relay-manager/VERSION

# 5. ĐỐI CHIẾU và PATCH app/main.py
# XEM production source trước:
grep -A5 -B5 "app = Flask" /opt/relay-manager/app/main.py

# NẾU production chưa có hook init_update_panel:
# (phải đứng trong /opt/relay-manager vì patch dùng đường dẫn a/app/main.py)
cd /opt/relay-manager
patch -p1 --batch --forward --dry-run < /tmp/deploy-package/patches/main.py.patch  # TEST trước
patch -p1 --batch --forward < /tmp/deploy-package/patches/main.py.patch            # Apply thật nếu dry-run OK

# 6. ĐỐI CHIẾU và PATCH templates/base.html
# XEM cấu trúc menu production:
grep -n "nav-item" /opt/relay-manager/templates/base.html

# Apply patch nếu cấu trúc khớp (thêm CSS link + menu sidebar + badge topbar):
cd /opt/relay-manager
patch -p1 --batch --forward --dry-run < /tmp/deploy-package/patches/base.html.patch
patch -p1 --batch --forward < /tmp/deploy-package/patches/base.html.patch

# 7. Restart relay-manager.service
systemctl restart relay-manager.service
systemctl status relay-manager.service

# 8. Kiểm tra /update có load không
curl -I http://127.0.0.1:8088/update
```

### C. CÀI ĐẶT TỰ ĐỘNG (CHỈ SAU KHI ĐÃ TEST THỦ CÔNG)

```bash
cd /tmp/deploy-package/scripts
chmod +x install.sh
./install.sh
```

## KIỂM TRA SAU CÀI ĐẶT

```bash
# 1. Web Panel có load không
curl http://127.0.0.1:8088/update

# 2. Các service khác vẫn chạy không
systemctl status relay-manager.service
systemctl status relay-monitor.service
systemctl status relay-remote-worker.service

# 3. Database còn nguyên không
sqlite3 /opt/relay-manager/data/relay.db "PRAGMA integrity_check;"

# 4. Menu có hiển thị "Cập nhật Panel" không
curl http://127.0.0.1:8088/ | grep -i "cập nhật"

# 5. Check logs
journalctl -u relay-manager -n 50 --no-pager
```

## ROLLBACK

```bash
# Nếu Web Panel không start
cd /tmp/deploy-package/scripts
chmod +x rollback.sh
./rollback.sh

# Hoặc rollback thủ công từ backup
systemctl stop relay-manager.service
rm -rf /opt/relay-manager
tar -xzf /root/relay-manager-backup-*.tar.gz -C /
systemctl start relay-manager.service
```

## CÀI ĐẶT UPDATER DAEMON (TÙY CHỌN)

**Chỉ cài nếu muốn auto-update. Web Panel vẫn hoạt động không cần daemon.**

```bash
# 1. Tạo shared directory
mkdir -p /opt/relay-manager-shared/{backups,logs}
ln -s /opt/relay-manager/venv /opt/relay-manager-shared/venv
chown -R relay:relay /opt/relay-manager-shared

# 2. Setup sudoers
cat > /etc/sudoers.d/relay-updater << 'EOF'
relay ALL=(ALL) NOPASSWD: /bin/systemctl restart relay-manager.service
EOF
chmod 0440 /etc/sudoers.d/relay-updater

# 3. Cài service (file service đã trỏ --config-dir=/opt/relay-manager/config
#    để daemon ghi update-state.json cho panel hiển thị trạng thái)
cp /tmp/deploy-package/scripts/relay-updater.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable relay-updater.service
systemctl start relay-updater.service
systemctl status relay-updater.service
```

**Lưu ý:** Service không bật `NoNewPrivileges` vì daemon restart service qua
`sudo` (sudoers ở trên); bật cờ đó sẽ chặn sudo nâng quyền và mọi lần cập nhật
sẽ thất bại ở bước restart.

## BẢO VỆ DỮ LIỆU

Các thư mục/file TUYỆT ĐỐI KHÔNG bị thay đổi:
- `data/` — SQLite database + WAL/SHM files
- `config/` — Secrets, tokens, settings
- `logs/` — Application logs
- `venv/` — Python virtual environment
- `backups/` — Backup files
- `app/monitor.py` — Monitor service
- `app/remote_worker.py` — Worker service

## HARDCODED PATHS

- `app/main.py` — `APP_DIR = "/opt/relay-manager"`
- `updater/deploy.py` — `app_dir = Path("/opt/relay-manager")`
- `updater/daemon.py` — đọc `/opt/relay-manager/VERSION`
- `app/update_panel.py` — health check `http://127.0.0.1:8088`

→ **Phải chạy đúng trên /opt/relay-manager, port 8088, không hỗ trợ custom path**

## HỖ TRỢ

- Đọc logs: `journalctl -u relay-manager -f`
- Test syntax: `python -m py_compile /opt/relay-manager/app/update_panel.py`
- Kiểm tra import: `python -c "from app.update_panel import init_update_panel; print('OK')"`

## GIỚI HẠN

- ❌ KHÔNG tự động migrate database
- ❌ KHÔNG kiểm tra tương thích API giữa services
- ❌ KHÔNG hỗ trợ blue/green deployment
- ❌ KHÔNG backup database (chỉ backup source code)

---

## SỬA LỖI TRONG BẢN v1.0.1

- `patches/main.py.patch`: sửa hunk header (`-60,5`) — trước đó patch bị
  "malformed", khiến `install.sh` dừng ngay ở bước patch.
- `patches/base.html.patch`: sửa hunk header, thêm CSS link và badge topbar
  (trước đó thiếu 2 mục này so với source).
- `install.sh`: `--exclude` của tar đổi sang đường dẫn tương đối (bản cũ dùng
  `/opt/...` nên backup vẫn gom cả data/config/logs/venv); copy
  `static/update-panel.css`; `patch --batch --forward`; kiểm tra cú pháp cả 4
  module; chown theo owner của `app/main.py`; chặn cài đè `updater/`.
- `rollback.sh`: sửa lỗi `set -e` + `ls | head` khiến script thoát im lặng;
  restore `VERSION` và CSS từ backup (thay vì xóa mất VERSION gốc); tự start
  lại service nếu rollback lỗi giữa chừng.
- `updater/deploy.py`: đi vào thư mục gốc của tarball GitHub (trước đó copy cả
  folder `owner-repo-ref/` vào `/opt/relay-manager`, update không có tác dụng);
  health check dùng VERSION thực trong tarball (branch mode); backup không gom
  `config/`; tương thích `tarfile.extractall(filter=...)` trên Python cũ.
- `updater/queue.py`: branch mode không bị chặn nhầm bởi kiểm tra downgrade
  semver (tên branch như `main` bị coi là version cũ).
- `updater/daemon.py`: ghi `update-state.json` (running/success/error) để panel
  hiển thị đúng trạng thái thay vì kẹt "queued".
- `relay-updater.service`: `--config-dir` trỏ `/opt/relay-manager/config`; bỏ
  `NoNewPrivileges` (xung đột với sudoers restart).
- `app/update_panel.py`: trạng thái `queued` quá 15 phút được coi là lỗi (không
  khóa nút vĩnh viễn khi chưa có daemon).

---

**Khuyến nghị:** Test trên VPS staging trước khi apply lên production.
