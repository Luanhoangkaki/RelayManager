# Hướng dẫn sử dụng Update Panel

Update Panel là tính năng tự động kiểm tra phiên bản mới từ GitHub và cho phép cập nhật Relay Manager bằng một nút nhấn.

## Cơ chế hoạt động

### 1. Kiểm tra phiên bản tự động

- Chạy nền theo chu kỳ cấu hình (mặc định 60 phút)
- Gọi GitHub API để lấy thông tin release/tag mới nhất hoặc commit của branch
- So sánh với phiên bản hiện tại (file `VERSION`)
- Hiển thị badge đỏ trên sidebar và topbar nếu có bản mới

### 2. Cập nhật thủ công

Khi nhấn nút **"Cập nhật ngay"**, hệ thống thực hiện:

1. **Download tarball**: Tải source code archive từ GitHub qua HTTPS
2. **Extract to staging**: Giải nén vào thư mục tạm `/tmp/relay-staging-*`
3. **Verify**: Kiểm tra file VERSION tồn tại và cú pháp Python hợp lệ
4. **Backup**: Sao lưu phiên bản hiện tại vào `backups/relay-manager-{timestamp}.tar.gz`
5. **Atomic deploy**: Thay thế `/opt/relay-manager` bằng staging mới
6. **Restart services**: Khởi động lại các dịch vụ theo thứ tự (nếu bật)
7. **Health check**: Kiểm tra `http://127.0.0.1:8088/health`
8. **Rollback**: Khôi phục từ backup nếu có lỗi

## Ưu điểm so với git pull

- ✅ **Không cần Git credentials**: Tải tarball công khai qua HTTPS
- ✅ **Không cần .git directory**: Production không chứa lịch sử Git
- ✅ **Atomic deployment**: Swap toàn bộ thư mục, không conflict
- ✅ **Có backup tự động**: Rollback được nếu lỗi
- ✅ **Verify trước khi deploy**: Kiểm tra cú pháp, VERSION file

## Cấu hình

### GitHub Repository

- **Owner**: Tên tổ chức hoặc user GitHub
- **Repository**: Tên repo (thường là `relay-manager`)
- **Branch**: Tên branch (mặc định `main`)
- **Chế độ so sánh**:
  - `Release / Tag mới nhất`: So sánh theo semantic version (khuyến nghị)
  - `Commit mới nhất của branch`: So sánh theo commit SHA

### GitHub Token (tùy chọn)

- **Public repo**: Không cần token (60 API requests/giờ)
- **Private repo**: Cần token có quyền:
  - Fine-grained: `Contents` + `Metadata` read
  - Classic: `repo` read

Token được mã hóa bằng Fernet cipher và lưu trong `config/update-settings.json`.

### Cập nhật thủ công

- **Cho phép nút cập nhật**: Bật/tắt nút "Cập nhật ngay"
- **Tự khởi động lại dịch vụ**: Tự động restart sau khi cập nhật
- **Lệnh khởi động lại**: Lệnh shell để restart (ví dụ: `systemctl restart relay-manager relay-monitor relay-remote-worker`)

## Chu kỳ kiểm tra

Mặc định: **60 phút**

Bạn có thể điều chỉnh từ 5 phút đến 1440 phút (24 giờ).

Kiểm tra thủ công luôn được phép bất kể chu kỳ tự động.

## Trạng thái áp dụng

- **Chưa chạy**: Chưa từng cập nhật
- **Đang chạy**: Đang tải và triển khai (tự reload trang sau 5 giây)
- **Thành công**: Cập nhật hoàn tất
- **Lỗi**: Cập nhật thất bại (xem chi tiết lỗi)

## Badge thông báo

- **Sidebar**: Chấm đỏ bên cạnh menu "Cập nhật Panel"
- **Topbar**: Badge màu cam với hiệu ứng pulse
- Hiển thị phiên bản mới nhất khi hover

## Lưu ý bảo mật

- Token được mã hóa, không hiển thị lại trong form
- Backup được lưu trong `backups/` (nên định kỳ dọn dẹp)
- Lệnh restart được parse bằng `shlex`, không qua shell
- Tarball được verify đường dẫn an toàn (không chứa `..` hay absolute path)

## Xử lý sự cố

### Lỗi "Tải tarball thất bại (HTTP 404)"

- Kiểm tra repo owner/name đúng chưa
- Kiểm tra mode: nếu chọn "Release" nhưng repo chưa có release/tag → đổi sang "Branch"

### Lỗi "Giải nén tarball thất bại"

- File tarball bị corrupt (thử lại)
- Không đủ dung lượng `/tmp`

### Lỗi "Đọc VERSION thất bại"

- Tarball không đúng cấu trúc (không phải Relay Manager)

### Cập nhật thành công nhưng web panel không hoạt động

Kiểm tra logs:
```bash
sudo journalctl -u relay-manager -n 50 --no-pager
```

Khôi phục từ backup code (GIỮ NGUYÊN config/data/logs):
```bash
sudo systemctl stop relay-manager relay-monitor relay-remote-worker

cd /opt/relay-manager

# Backup protected dirs
sudo tar -czf /tmp/protected-$(date +%s).tar.gz config/ data/ logs/ backups/ venv/ *.db 2>/dev/null || true

# Xóa source code (GIỮ NGUYÊN protected dirs) - sử dụng loop an toàn
for item in app templates static docs tests *.py *.md *.txt *.json VERSION gunicorn_config.py; do
  if [ -e "$item" ]; then
    sudo rm -r "$item"
  fi
done

# Extract backup
sudo tar -xzf /opt/backups/relay-manager-code-YYYYMMDD_HHMMSS.tar.gz -C /opt --strip-components=1

# Restore protected dirs
if [ ! -d config ]; then
  sudo tar -xzf /tmp/protected-*.tar.gz -C /opt/relay-manager
fi

sudo systemctl start relay-manager relay-monitor relay-remote-worker
```

## Rollback thủ công

**LƯU Ý**: Không sử dụng lệnh xóa nguy hiểm trên production. Chỉ thay thế source code, giữ nguyên config/data/logs/backups/venv.

### Khôi phục từ backup code

```bash
# Xem danh sách backup
ls -lh /opt/backups/relay-manager-code-*.tar.gz

# Stop services
sudo systemctl stop relay-manager relay-monitor relay-remote-worker

# Tạo backup protected dirs ra ngoài
cd /opt/relay-manager
sudo tar -czf /tmp/protected-$(date +%s).tar.gz config/ data/ logs/ backups/ venv/ *.db 2>/dev/null || true

# Xóa source code cũ (GIỮ NGUYÊN protected dirs) - sử dụng danh sách rõ ràng
for item in app templates static docs tests *.py *.md *.txt *.json VERSION gunicorn_config.py; do
  if [ -e "$item" ]; then
    sudo rm -r "$item"
  fi
done

# Extract backup code
BACKUP_FILE="relay-manager-code-20261120_143000.tar.gz"
sudo tar -xzf /opt/backups/$BACKUP_FILE -C /opt --strip-components=1

# Khôi phục protected dirs nếu bị mất
if [ ! -d config ]; then
  sudo tar -xzf /tmp/protected-*.tar.gz -C /opt/relay-manager
fi

# Start services
sudo systemctl start relay-manager relay-monitor relay-remote-worker
```

## Best Practices

1. **Test trên staging trước**: Nếu có môi trường staging, test bản mới trước khi deploy production
2. **Backup định kỳ**: Giữ 3-5 backup gần nhất, xóa cũ
3. **Giám sát logs**: Theo dõi logs sau khi cập nhật
4. **Semantic versioning**: Dùng tag dạng `v1.2.3` cho dễ quản lý
5. **Release notes**: Viết release notes trên GitHub để biết có gì mới

## API Endpoint (dành cho automation)

### POST /update/check
Kiểm tra phiên bản mới (yêu cầu CSRF token)

### POST /update/apply
Áp dụng cập nhật (yêu cầu CSRF token, apply_enabled=true, update_available=true)

### GET /update
Xem trạng thái (yêu cầu login)
