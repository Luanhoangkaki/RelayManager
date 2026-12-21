# Relay Manager v8.9.9.124 — Auto IP recovery lock

- Worker kiểm tra PID và định danh tiến trình của chủ recovery lock. POST đang chạy ở tiến trình khác tiếp tục ở `SUBMITTING` và chuyển sang `POLLING` khi nhận Job ID hợp lệ.
- Giữ cơ chế fail-closed và cách ly tài khoản khi recovery probe bị gián đoạn. Worker không tự gửi lại POST.
- Test hồi quy dùng hai tiến trình chung SQLite và mô phỏng phản hồi HTTP của provider.
