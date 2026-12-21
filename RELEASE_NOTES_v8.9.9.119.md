# Relay Manager v8.9.9.119

## Thay đổi

- Tuần tự hóa hàng đợi đổi IP lala.gg; kiểm tra lại điều kiện Auto trước khi cấp lượt và ngay trước POST.
- Bảo vệ Idempotency-Key và ngăn gửi trùng khi worker chạy đồng thời hoặc khởi động lại.
- Chỉ tiếp tục polling khi Job ID từ phản hồi khớp Job đang theo dõi; kết quả POST/GET không chắc chắn giữ tác vụ ở trạng thái cần đối soát.
- Khóa Auto và hàng đợi khi provider báo tài khoản đang có lượt đổi IP hoặc chưa rõ kết quả; tôn trọng `Retry-After`.

## Kiểm thử

- Auto IP staging/regression: **95 PASS**.
- Các test dùng SQLite và provider giả lập; không gọi API thật.

## Phát hành

- Phiên bản: `v8.9.9.119`
- SHA256 của tarball sẽ được tạo và xác minh bằng `scripts/package-release.ps1` từ commit đã chốt.
- Chưa push, tạo GitHub Release hoặc deploy.

## Lệnh PowerShell phát hành

Chạy sau khi các thay đổi đã được commit và commit được push lên GitHub. Thay `<OWNER/REPO>` bằng repository public chính xác. Lệnh đóng gói commit `HEAD`, xác minh checksum, rồi tạo release public cùng tarball và file checksum:

```powershell
$ErrorActionPreference = 'Stop'
$version = (Get-Content .\VERSION -Raw).Trim()
if ($version -ne 'v8.9.9.119') { throw "VERSION không đúng: $version" }
if (git status --porcelain) { throw 'Working tree còn thay đổi chưa commit' }

.\scripts\package-release.ps1 -Commit HEAD
$archive = "dist\relay-manager-$version.tar.gz"
$checksum = "$archive.sha256"
if (!(Test-Path $archive) -or !(Test-Path $checksum)) { throw 'Thiếu tarball hoặc checksum' }
$actual = (Get-FileHash $archive -Algorithm SHA256).Hash.ToLowerInvariant()
$expected = ((Get-Content $checksum -Raw).Trim() -split '\s+')[0].ToLowerInvariant()
if ($actual -ne $expected) { throw 'SHA256 không khớp' }

$tag = $version
$releaseNotes = "RELEASE_NOTES_$version.md"
gh release create $tag $archive $checksum --repo '<OWNER/REPO>' `
  --title "Relay Manager $version" --notes-file $releaseNotes
```

`gh release create` là bước public bên ngoài, vì vậy chỉ chạy sau khi đã được duyệt phát hành.

**Lưu ý:** packaging script lấy nội dung từ Git commit, không lấy thay đổi working tree. Cần commit/push trước khi chạy lệnh phát hành; hiện chưa thực hiện bước nào trong số đó.
```