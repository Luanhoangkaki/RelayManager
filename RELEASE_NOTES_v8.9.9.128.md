# Relay Manager v8.9.9.128

## Auto IP lala.gg

- Sau POST 200/202 có Job ID, worker dùng GET theo đúng Job ID. Hàng đợi cấp lượt tiếp sau khi Job đạt trạng thái kết thúc. GET lỗi hoặc trả Job ID khác vẫn giữ khóa tài khoản.
- `409 change_in_progress` là lượt bị provider từ chối trước AWS. Worker đợi cooldown hoặc `Retry-After`, kiểm tra lại điều kiện rồi dùng `Idempotency-Key` mới cho lượt tiếp theo. Khóa cũ chỉ được gỡ khi lịch sử chứng minh lượt đó bị từ chối. Hold của các POST chưa xác minh vẫn được giữ.
- Giữ tối đa 5 slot, cooldown 5 phút, giới hạn 6 lượt Auto trong 24 giờ cho mỗi VPS và `Retry-After` cho HTTP 429.

## Phạm vi

Bản phát hành gồm logic vòng đời Job, phục hồi HTTP 409, kiểm thử liên quan và thông tin phiên bản.
