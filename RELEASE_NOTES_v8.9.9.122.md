# Relay Manager v8.9.9.122 — Auto IP recovery-probe lock safety

## Thay đổi

- Recovery-probe lock gắn với process ID, incarnation của process và VPS mục tiêu.
- Không hết hạn lock chỉ dựa trên wall-clock timeout: HTTP socket timeout không bảo đảm thời hạn tổng của POST.
- Chỉ thu hồi khi xác định process owner đã kết thúc/thay incarnation; đặt Retry-After quarantine, giữ tác vụ ở trạng thái cần đối soát và không tự gửi lại POST.
- Giữ tuần tự hóa POST, Idempotency-Key, điều kiện Auto và Retry-After hiện có.

## Kiểm thử

- Recovery-probe/crash/race staging: **7 PASS**.
- Các test được chạy với transport giả lập; không gọi API thật.

## Phạm vi gói

Chỉ gồm thay đổi Auto IP trong `app/ip_change_service.py` và test liên quan trong `tests/test_ip_change_service.py`, cùng VERSION. Không đưa module/giao diện AWS Lightsail vào release này.

## Đóng gói và phát hành (chưa thực hiện)

Sau khi commit riêng các file trên, tạo package từ commit Auto IP:

```powershell
$version = 'v8.9.9.122'
$autoIpFiles = @('VERSION', 'app/ip_change_service.py', 'tests/test_ip_change_service.py', "RELEASE_NOTES_$version.md")

# Chỉ stage/commit danh sách trên; không stage app/main.py, templates/base.html,
# app/lightsail_accounts.py, static/lightsail.* hoặc templates/lightsail.html.
git add -- $autoIpFiles
if (git diff --cached --name-only | Where-Object { $_ -notin $autoIpFiles }) {
    throw 'Index có file ngoài phạm vi Auto IP'
}
git diff --cached --check
if ($LASTEXITCODE -ne 0) { throw 'Diff staged không hợp lệ' }

# Sau khi duyệt và commit riêng Auto IP:
.\scripts\package-release.ps1 -Commit HEAD -OutputDir dist
$archive = "dist\relay-manager-$version.tar.gz"
$checksum = "$archive.sha256"
$actual = (Get-FileHash $archive -Algorithm SHA256).Hash.ToLowerInvariant()
$recorded = ((Get-Content $checksum -Raw).Trim() -split '\s+')[0].ToLowerInvariant()
if ($actual -ne $recorded) { throw 'SHA256 không khớp' }
```

Không push, tạo release hay deploy production từ bước này.
