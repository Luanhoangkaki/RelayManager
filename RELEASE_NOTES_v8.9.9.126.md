# Relay Manager v8.9.9.126

## Auto IP

- Marker lịch sử `NO_JOB` chỉ giữ khóa của VPS mang marker. Các marker này không còn làm `PROVIDER_BUSY` chặn cả tài khoản. Trạng thái `VERIFIED` hoặc `NEW_IP_BLOCKED` phản ánh kết quả kiểm tra kết nối và chưa đủ để xác nhận provider đã xử lý POST.
- POST hiện tại chưa rõ kết quả vẫn cần đối soát. Worker theo dõi bằng GET khi có Job ID gắn với đúng lượt. Khi thiếu bằng chứng từ provider, worker giữ khóa và không tự gửi lại POST. Khóa cấp tài khoản tiếp tục bảo vệ tác vụ provider đang chạy, kết quả POST chưa rõ và `Retry-After`.
- Hàng đợi nhận tối đa 5 tác vụ và gửi POST tuần tự. Giữ giới hạn 6 lượt Auto trong 24 giờ cho mỗi VPS, cooldown 5 phút, `Retry-After` và bảo vệ `Idempotency-Key`.

## Phục hồi tập trung

Tại **RM Panel → Auto IP → Khôi phục Auto IP**, admin có thể kiểm tra bằng chứng trong lịch sử và xác nhận một lần cho nhiều lượt có cùng kết quả từ provider. Worker cũng tự đối chiếu lịch sử. Panel chỉ tự gỡ hold khi có kết quả kết thúc gắn với đúng lượt và Job ID, hoặc có xác nhận đối soát đã ghi cho đúng lượt. Kết quả China Check, heartbeat và phản hồi GET cũ thiếu thông tin kiểm tra Job ID không đủ căn cứ.

Cả 7 VPS `BLOCKED` ở production đều có Auto hold. Với lượt chưa có bằng chứng, chọn các mục mà provider đã xác nhận là đã kết thúc hoặc chưa được tiếp nhận. Lượt hiện tại báo tài khoản bận cần xác nhận tác vụ đã kết thúc. Panel ghi lịch sử cho từng hold được giải phóng. Không cần xóa khóa thủ công trong DB. Sau khi giải phóng hold của lượt hiện tại, Auto đợi heartbeat xác nhận IPv4 và China Check mới. Đối soát lượt lịch sử giữ nguyên trạng thái POST hiện tại của cùng VPS.

## Kiểm thử đã thực hiện

- 10 ca mới đã đạt với provider giả lập. Mô phỏng 31 marker `NO_JOB` với 16 `VERIFIED`, 8 `NEW_IP_BLOCKED` và 7 `NEEDS_VERIFICATION`. Cả 7 VPS `BLOCKED` trong mô phỏng đều có Auto hold từ đầu.
- Mô phỏng chạy cả hai trường hợp có 0 và 2 lượt đủ bằng chứng. Chỉ lượt có bằng chứng tự gỡ hold. Các lượt còn lại đợi xác nhận tập trung. Mỗi VPS đủ điều kiện được gửi đúng một POST sau khi có dữ liệu kiểm tra mới. POST mới đang chưa rõ kết quả vẫn giữ khóa khi các hold lịch sử của cùng VPS được giải phóng.
- Chỉ chạy test cho phần phục hồi tập trung. Mốc hồi quy trước đó là 214 test đạt.

## Phạm vi thay đổi

`app/ip_change_service.py`, `app/main.py`, `templates/ip_change.html`, `static/ip-api.css`, `tests/test_ip_change_service.py`, `tests/test_lala_queue.py`, `VERSION` và release notes này. Patch `auto-ip-main-v8.9.9.126.patch` chứa riêng các hunk Auto IP của `app/main.py`.
