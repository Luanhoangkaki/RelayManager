# Hướng dẫn triển khai Relay Manager từ GitHub Public lần đầu

**CHÚ Ý QUAN TRỌNG**: Tài liệu này dành cho cài đặt mới trên VPS chưa có Relay Manager. Nếu VPS của bạn đã chạy Relay Manager, vui lòng xem tài liệu `UPDATE_EXISTING.md`.

## Yêu cầu hệ thống

- **OS**: Ubuntu 20.04+ hoặc Debian 11+
- **Python**: 3.10+
- **Git**: 2.34+
- **Systemd**: để quản lý services
- **Port**: 8088 cho web panel (hoặc tùy chỉnh)
- **Disk**: Tối thiểu 2GB trống

## Bước 1: Tải source code

```bash
cd /opt
sudo git clone https://github.com/<owner>/relay-manager.git
cd relay-manager
```

## Bước 2: Cài đặt Python dependencies

```bash
sudo python3 -m venv venv
sudo venv/bin/pip install --upgrade pip
sudo venv/bin/pip install -r requirements.txt
```

## Bước 3: Tạo thư mục và cấu hình bắt buộc

```bash
sudo mkdir -p config/ssh-keys data logs backups
sudo chmod 700 config config/ssh-keys
```

### config/session-secret (bắt buộc)
```bash
sudo python3 -c "import secrets; print(secrets.token_hex(32))" | sudo tee config/session-secret
sudo chmod 600 config/session-secret
```

### config/admin-password.hash (bắt buộc)
```bash
# Thay YOUR_PASSWORD bằng mật khẩu mạnh của bạn
sudo python3 -c "from werkzeug.security import generate_password_hash; print(generate_password_hash('YOUR_PASSWORD'))" | sudo tee config/admin-password.hash
sudo chmod 600 config/admin-password.hash
```

### config/api-token (tùy chọn)
```bash
# GitHub token để đọc API (tùy chọn cho public repo, bắt buộc cho private repo)
echo "ghp_YOUR_TOKEN_HERE" | sudo tee config/api-token
sudo chmod 600 config/api-token
```

### config/probe-token (bắt buộc nếu dùng monitor)
```bash
sudo python3 -c "import secrets; print(secrets.token_urlsafe(32))" | sudo tee config/probe-token
sudo chmod 600 config/probe-token
```

### config/system-settings.json (bắt buộc)
```bash
sudo tee config/system-settings.json <<'EOF'
{
  "dns_provider": "cloudflare",
  "cloudflare_api_token": "",
  "cloudflare_zone_id": "",
  "ssh_user": "root",
  "ssh_port": 22
}
EOF
sudo chmod 600 config/system-settings.json
```

## Bước 4: Kiểm tra cấu hình Gunicorn

Xem file `gunicorn_config.py` và đảm bảo cấu hình phù hợp:

```python
bind = "0.0.0.0:8088"
workers = 2
timeout = 120
```

## Bước 5: Tạo systemd services

### relay-manager.service (Web Panel)
```bash
sudo tee /etc/systemd/system/relay-manager.service <<'EOF'
[Unit]
Description=Relay Manager Web Panel
After=network.target

[Service]
Type=notify
User=root
WorkingDirectory=/opt/relay-manager
Environment="PATH=/opt/relay-manager/venv/bin:/usr/local/bin:/usr/bin:/bin"
ExecStart=/opt/relay-manager/venv/bin/gunicorn -c gunicorn_config.py app.main:app
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
```

### relay-monitor.service (tùy chọn)
```bash
sudo tee /etc/systemd/system/relay-monitor.service <<'EOF'
[Unit]
Description=Relay Monitor Service
After=network.target

[Service]
Type=simple
User=root
WorkingDirectory=/opt/relay-manager
Environment="PATH=/opt/relay-manager/venv/bin:/usr/local/bin:/usr/bin:/bin"
ExecStart=/opt/relay-manager/venv/bin/python -m app.monitor
Restart=always
RestartSec=30

[Install]
WantedBy=multi-user.target
EOF
```

### relay-remote-worker.service (tùy chọn)
```bash
sudo tee /etc/systemd/system/relay-remote-worker.service <<'EOF'
[Unit]
Description=Relay Remote Worker
After=network.target

[Service]
Type=simple
User=root
WorkingDirectory=/opt/relay-manager
Environment="PATH=/opt/relay-manager/venv/bin:/usr/local/bin:/usr/bin:/bin"
ExecStart=/opt/relay-manager/venv/bin/python -m app.remote_worker
Restart=always
RestartSec=30

[Install]
WantedBy=multi-user.target
EOF
```

## Bước 6: Khởi động services

```bash
sudo systemctl daemon-reload
sudo systemctl enable relay-manager
sudo systemctl start relay-manager
```

Nếu cần monitor và worker:
```bash
sudo systemctl enable relay-monitor relay-remote-worker
sudo systemctl start relay-monitor relay-remote-worker
```

Kiểm tra trạng thái:
```bash
sudo systemctl status relay-manager
sudo journalctl -u relay-manager -f
```

## Bước 7: Kiểm tra health endpoint

```bash
curl http://127.0.0.1:8088/health
```

Kết quả mong đợi:
```json
{"status": "ok", "version": "v8.9.9.65"}
```

## Bước 8: Truy cập web panel

Mở trình duyệt: `http://<IP-VPS>:8088`

Đăng nhập bằng:
- Username: `admin`
- Password: mật khẩu đã tạo ở Bước 3

## Bước 9: Cấu hình Update Panel

1. Vào menu **Cập nhật Panel**
2. Bật **"Tự động kiểm tra phiên bản mới"**
3. Điền thông tin repo:
   - Owner: `<github-owner>`
   - Repository: `relay-manager`
   - Branch: `main`
   - Chế độ: `Release / Tag mới nhất`
4. GitHub Token: để trống nếu public repo
5. Bật **"Cho phép nút cập nhật thủ công"**
6. Bật **"Tự khởi động lại dịch vụ"**
7. Lệnh khởi động lại: `systemctl restart relay-manager relay-monitor relay-remote-worker`
8. Nhấn **Lưu cấu hình**

## Xử lý sự cố

### Service không khởi động

```bash
sudo journalctl -u relay-manager -n 50 --no-pager
```

Kiểm tra:
- File config/session-secret tồn tại và có quyền 600
- File config/admin-password.hash tồn tại
- Python dependencies đã cài đủ

### Port 8088 đã được sử dụng

Sửa `gunicorn_config.py`:
```python
bind = "0.0.0.0:8089"  # Đổi port
```

Sau đó restart service.

### Permission denied trên config/

```bash
sudo chown -R root:root /opt/relay-manager
sudo chmod 700 config config/ssh-keys
sudo chmod 600 config/*
```

## Bảo mật

- ✅ Đặt mật khẩu admin mạnh (tối thiểu 16 ký tự)
- ✅ Không public port 8088 ra Internet, dùng reverse proxy (Nginx/Caddy)
- ✅ Bật firewall và chỉ cho phép IP cần thiết
- ✅ Backup định kỳ thư mục `/opt/relay-manager/backups/`
- ✅ Giữ GitHub token ở mức quyền tối thiểu (read-only cho Contents + Metadata)

## Tiếp theo

Sau khi cài đặt xong, xem tài liệu `UPDATE_NEXT.md` để hiểu cách sử dụng Update Panel và cập nhật phiên bản mới.
