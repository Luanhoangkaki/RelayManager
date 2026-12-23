# Relay Manager v8.9.9.129

## DNS Auto Lock

- Panel lưu bằng chứng China BLOCKED gắn với IP và bản ghi DNS đang phục vụ. Bằng chứng chờ đối chiếu được giữ qua heartbeat, kết quả China Check mới và lần khởi động lại Panel.
- DNS Rotation và Auto IP đối chiếu quyền sở hữu bản ghi trên Cloudflare trước thao tác tự động có thể làm mất dấu IP cũ. Lỗi tra cứu tạm thời giữ bằng chứng để thử lại.
- Pool khóa khi có đủ 4 IP khác nhau trong cửa sổ trượt 24 giờ. Phép đo lặp giữ nguyên thời điểm đã ghi.
- China Outbound legacy tiếp tục cập nhật trạng thái. Auto Lock yêu cầu phép đo có IP và thời điểm hợp lệ hoặc kết quả từ China Probe đã xác thực đích đo. Các trạng thái legacy trước đó cần phép đo mới để được tính.
