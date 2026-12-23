# Relay Manager v8.9.9.130

## China Outbound và DNS Auto Lock

- Agent gửi IP nguồn, khoảng thời gian đo và lần gán IP khi xác minh được đầy đủ. Đích, chu kỳ và số lượt TCP/ICMP giữ theo cấu hình hiện có.
- Panel dùng China Outbound làm nguồn bằng chứng độc lập cho DNS Auto Lock. Kết quả đủ ngưỡng được lưu trước DNS Rotation hoặc Auto IP và đối chiếu với bản ghi Cloudflare. Pool khóa khi đủ 4 IP khác nhau trong 24 giờ.
- Agent legacy và lượt đo thiếu bằng chứng vẫn cập nhật China Check. VPS chỉ thấy địa chỉ private sau NAT cần xác nhận ánh xạ đường ra trước khi kết quả được tính cho Auto Lock.

## Cập nhật

Cập nhật Panel trước, rồi dùng hàng đợi cập nhật Agent cho một Pool thí điểm. [Quy trình kiểm tra và khôi phục Agent](https://github.com/Luanhoangkaki/RelayManager/blob/v8.9.9.130/docs/CHINA_OUTBOUND_AGENT_ROLLOUT.md)
