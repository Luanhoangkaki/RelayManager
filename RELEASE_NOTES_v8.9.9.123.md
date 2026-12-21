# Relay Manager v8.9.9.123 — Auto IP account barrier separation

## Thay đổi

- Phân biệt lỗi cục bộ đã xác định của một VPS với kết quả provider chưa xác minh.
- `INVALID_TOKEN`, `TOKEN_UNAVAILABLE`, `CANCELLED` và review cục bộ có bằng chứng HTTP 400/401/403 giữ khóa VPS đó nhưng không chặn VPS khác đủ điều kiện.
- `ACCOUNT_BUSY`, POST in-flight, Job chưa kết thúc, POST không chắc chắn, legacy review marker chưa được đối soát và Retry-After vẫn chặn toàn tài khoản.
- Giữ tuần tự POST, Idempotency-Key, cooldown, giới hạn 6 lượt/24h và recovery lock v122.

## Kiểm thử

- Auto IP queue/recovery regression: **36 PASS**, 47 test không thuộc phạm vi không chạy.
- Không gọi API thật; transport được giả lập.

## Phạm vi phát hành

Chỉ Auto IP: `VERSION`, `app/ip_change_service.py`, `tests/test_ip_change_service.py`, `tests/test_lala_queue.py` và release notes này. Không đưa module/giao diện AWS Lightsail hoặc thay đổi chức năng khác vào bản phát hành.

Chưa push, release hoặc deploy.
