# Hướng dẫn chuyển sang Update Panel (VPS production không có Git)

**CHÚ Ý**: Tài liệu này dành cho VPS production đang chạy Relay Manager **KHÔNG CÓ .git directory** và muốn bật Update Panel để cập nhật tự động từ GitHub.

## Hiện trạng production đã xác minh

- `/opt/relay-manager/` chứa source code nhưng **KHÔNG CÓ thư mục .git**
- **KHÔNG CÓ file VERSION** ở thư mục gốc
- `config/`, `data/`, `logs/`, `backups/`, `venv/` đang hoạt động bình thường
- Services: `relay-manager`, `relay-monitor`, `relay-remote-worker` đều active
- `/health` endpoint trả về HTTP 200
- Python 3.10.12 trên Ubuntu

## Mục tiêu

Bật Update Panel để tự động kiểm tra phiên bản mới từ GitHub Public và cho phép cập nhật bằng một nút nhấn, **GIỮ NGUYÊN** toàn bộ config, data, logs, backups, venv và database.

## Cơ chế hoạt động của Update Panel

Update Panel **KHÔNG SỬ DỤNG GIT**. Thay vào đó:

1. Tải tarball (source code archive) từ GitHub qua HTTPS
2. Giải nén vào thư mục staging tạm
3. Kiểm tra cú pháp Python và file VERSION
4. Backup source code hiện tại (chỉ source, không backup config/data/logs)
5. Triển khai atomic: thay thế source code, **GIỮ NGUYÊN** config/data/logs/backups/venv/database
6. Khởi động lại services
7. Kiểm tra health endpoint
8. Rollback tự động nếu health check thất bại

## Các bước thực hiện

### Bước 1: Backup toàn bộ hệ thống

```bash
# Tạo backup đầy đủ trước khi thay đổi
cd /opt
sudo tar -czf relay-manager-full-backup-$(date +%Y%m%d_%H%M%S).tar.gz relay-manager/
sudo cp relay-manager-full-backup-*.tar.gz /root/

# Xác nhận backup thành công
ls -lh /root/relay-manager-full-backup-*.tar.gz
```

### Bước 2: Tạo file VERSION nếu chưa có

Production có thể không có file VERSION. Tạo file này để Update Panel biết phiên bản hiện tại:

```bash
cd /opt/relay-manager

# Kiểm tra xem có file VERSION chưa
if [ ! -f VERSION ]; then
  # Tạo VERSION với phiên bản hiện tại (thay v8.9.9.65 bằng phiên bản thực tế)
  echo "v8.9.9.65" | sudo tee VERSION
  sudo chmod 644 VERSION
fi

# Xác nhận
cat VERSION
```

### Bước 3: Kiểm tra source code có module Update Panel

```bash
cd /opt/relay-manager

# Kiểm tra xem source hiện tại đã có Update Panel chưa
if [ -f app/update_panel.py ]; then
  echo "✅ Update Panel đã có sẵn"
else
  echo "❌ Cần cập nhật source code trước"
  exit 1
fi
```

**Nếu chưa có `app/update_panel.py`**: Bạn cần deploy source code mới từ GitHub bằng tay một lần duy nhất. Sau đó Update Panel sẽ tự động hoạt động cho các lần cập nhật tiếp theo.

### Bước 4: Cài đặt dependencies mới (nếu có)

```bash
cd /opt/relay-manager
sudo venv/bin/pip install -r requirements.txt --upgrade

# Kiểm tra dependencies quan trọng
sudo venv/bin/pip show cryptography requests
```

### Bước 5: Restart services để tải module mới

```bash
sudo systemctl restart relay-manager
sudo systemctl restart relay-monitor
sudo systemctl restart relay-remote-worker

# Đợi services khởi động
sleep 5

# Kiểm tra services chạy ổn
sudo systemctl status relay-manager
curl http://127.0.0.1:8088/health
```

Kết quả mong đợi từ `/health`:
```json
{"status": "ok", "version": "v8.9.9.65"}
```

### Bước 6: Cấu hình Update Panel qua web interface

Truy cập web panel → menu **Cập nhật Panel**:

#### 6.1. Cấu hình GitHub Repository

1. Bật **"Tự động kiểm tra phiên bản mới"**
2. Điền thông tin repo:
   - Owner: `<your-github-org>` (ví dụ: `mycompany`)
   - Repository: `relay-manager`
   - Branch: `main`
   - Chế độ: **Release / Tag mới nhất** (khuyến nghị)
3. **GitHub Token**: để trống (public repo không cần token)
4. Chu kỳ kiểm tra: `60` phút
5. Nhấn **Lưu cấu hình**

#### 6.2. Cấu hình cập nhật thủ công

1. Bật **"Cho phép nút cập nhật thủ công"**
2. Bật **"Tự khởi động lại dịch vụ"**
3. Lệnh khởi động lại: `systemctl restart relay-manager relay-monitor relay-remote-worker`
4. Nhấn **Lưu cấu hình**

### Bước 7: Kiểm tra Update Panel hoạt động

Nhấn nút **"Kiểm tra ngay"** để xác nhận kết nối GitHub thành công.

Nếu hiển thị:
- ✅ "Panel đang ở bản mới nhất" → Thành công
- ❌ "Lỗi kiểm tra: ..." → Xem phần xử lý sự cố bên dưới

## Cơ chế bảo vệ dữ liệu

Update Panel **KHÔNG BAO GIỜ XÓA** các thư mục và file sau:

- `config/` (toàn bộ cấu hình, token, SSH keys, secrets)
- `data/` (database và dữ liệu runtime)
- `logs/` (log files)
- `backups/` (các bản backup trước đó)
- `venv/` (Python virtual environment)
- `*.db`, `*.sqlite`, `*.sqlite3` (database files)

Khi cập nhật:
1. Move các thư mục trên ra ngoài tạm
2. Xóa source code cũ
3. Copy source code mới từ staging
4. Move các thư mục đã lưu trở lại
5. Khởi động lại services
6. Kiểm tra health endpoint
7. Rollback nếu health check thất bại

## Xử lý sự cố

### Lỗi "Tải tarball thất bại (HTTP 404)"

Kiểm tra:
- Repo owner/name đúng chưa?
- Nếu chọn "Release" nhưng repo chưa có release/tag → đổi sang "Branch"

### Lỗi "Staging thiếu file VERSION"

Tarball tải về không có file VERSION. Kiểm tra:
- Branch có file VERSION ở thư mục gốc không?
- Nếu không có, tạo file VERSION trong source code repository

### Cập nhật thành công nhưng web panel không hoạt động

Kiểm tra logs:
```bash
sudo journalctl -u relay-manager -n 100 --no-pager
```

Khôi phục từ backup:
```bash
# Stop services
sudo systemctl stop relay-manager relay-monitor relay-remote-worker

# Giải nén backup (GIỮ NGUYÊN config/data/logs hiện tại)
cd /opt
sudo tar -xzf /root/relay-manager-full-backup-*.tar.gz --strip-components=1 -C relay-manager/

# Restart
sudo systemctl start relay-manager relay-monitor relay-remote-worker
sudo systemctl status relay-manager
```

### Rollback thủ công từ Update Panel backup

Update Panel tự động tạo backup source code trong `backups/relay-manager-code-*.tar.gz`:

```bash
# Xem danh sách backup
ls -lh /opt/backups/relay-manager-code-*.tar.gz

# Stop services
sudo systemctl stop relay-manager relay-monitor relay-remote-worker

# Backup config/data/logs hiện tại ra ngoài
cd /opt/relay-manager
sudo tar -czf /tmp/protected-$(date +%s).tar.gz config/ data/ logs/ backups/ venv/ *.db 2>/dev/null || true

# Giải nén backup code
BACKUP_FILE="relay-manager-code-20261120_143000.tar.gz"
cd /opt
sudo tar -xzf backups/$BACKUP_FILE --strip-components=1 -C relay-manager/

# Khôi phục protected dirs nếu bị mất
cd /opt/relay-manager
if [ ! -d config ]; then
  sudo tar -xzf /tmp/protected-*.tar.gz
fi

# Start services
sudo systemctl start relay-manager relay-monitor relay-remote-worker
```

## Lưu ý quan trọng

1. **KHÔNG sử dụng git pull trên production**: Update Panel dùng tarball, không cần Git
2. **KHÔNG chạy các lệnh xóa nguy hiểm** như `rm -rf` hoặc `find -delete` trên thư mục production
3. **Backup định kỳ**: Giữ 3-5 backup gần nhất trong `/opt/backups/`
4. **Kiểm tra health sau mỗi lần cập nhật**: `curl http://127.0.0.1:8088/health`
5. **Theo dõi logs**: `sudo journalctl -u relay-manager -f`

## Best Practices

1. **Test trên staging trước**: Nếu có môi trường staging, test bản mới trước khi deploy production
2. **Cập nhật vào giờ thấp điểm**: Tránh cập nhật khi có nhiều traffic
3. **Sử dụng Release/Tag**: Dễ quản lý hơn so với theo dõi commit
4. **Đọc Release Notes**: Kiểm tra breaking changes trước khi cập nhật
5. **Giám sát sau cập nhật**: Theo dõi logs và metrics trong 30 phút đầu

## Giới hạn và lưu ý

- **Tarball size limit**: 100MB (đủ cho hầu hết dự án Python)
- **Concurrent updates**: Chỉ một tiến trình cập nhật tại một thời điểm (inter-process lock)
- **Health check timeout**: 30 giây
- **Automatic rollback**: Nếu health check thất bại sau restart

---

**Ngày cập nhật**: 2026-11-20  
**Phiên bản tài liệu**: 2.0 (cho production không có Git)
