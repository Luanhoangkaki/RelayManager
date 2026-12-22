# Relay Manager v8.9.9.127

## Auto IP

- HTTP 409 tạm hoãn hàng đợi trong 5 phút, hoặc lâu hơn nếu `Retry-After` yêu cầu. Với dữ liệu v126, worker lấy mốc từ phản hồi 409 đã lưu và dùng thời điểm POST nếu thiếu bản ghi phản hồi.
- Khi hết thời gian chờ, worker tiếp tục xử lý các VPS đủ điều kiện. Lượt 409 thiếu Job ID vẫn giữ khóa riêng của VPS. Worker không tự gửi lại POST cho lượt chưa xác minh.
- Giữ POST tuần tự, tối đa 5 slot và giới hạn 6 lượt Auto trong 24 giờ cho mỗi VPS.

## Kiểm thử

Đợt kiểm thử bản sửa trước khi tách phạm vi phát hành đạt 106 test. Mô phỏng VPS 16 ở `PROVIDER_REVIEW`, HTTP 409, `NO_JOB`, không có POST đang chạy và không có legacy hold. Cả 5 VPS `PENDING` tiếp tục theo FIFO **9 → 40 → 61 → 14 → 60** sau cooldown hoặc `Retry-After`, mỗi VPS nhận một POST giả lập. VPS 16 giữ khóa và không nhận POST mới.

Chỉ đưa bản sửa HTTP 409, phục hồi hàng đợi và test liên quan vào phiên bản này.
