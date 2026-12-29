# Relay Manager v8.9.9.131

## IPv6-only VPS heartbeat

- Agent heartbeat được gửi khi có ít nhất một địa chỉ IPv4 hoặc IPv6 hợp lệ; chu kỳ heartbeat 20 giây không thay đổi.
- Panel chấp nhận IPv4-only, IPv6-only và dual-stack; lưu `current_ip` và `current_ipv6` độc lập, không tạo IPv4 giả.
- Khi một family tạm thời không discovery được, địa chỉ đã biết của family đó được giữ nguyên.
- Agent legacy gửi IPv6 qua trường `ip` được chuẩn hóa vào `current_ipv6`.
- IPv6-only tiếp tục dùng đúng luồng DNS Pool AAAA và China Check IPv6; không bị chọn vào Pool A.
- Auto IP vẫn chỉ dành cho IPv4 và không được kích hoạt trên VPS IPv6-only.
- ONLINE/OFFLINE, Traffic Counter, resource reporting và các luồng hiện có được giữ nguyên.

## Kiểm thử

- IPv4-only, IPv6-only, dual-stack và Agent legacy.
- Giữ địa chỉ khi discovery tạm thời thất bại.
- DNS Pool A/AAAA, China Check IPv6 và Auto IP IPv4.
- Regression Auto IP và DNS Auto Lock.

Không bao gồm thay đổi Lightsail, UI, DNS Auto Lock hoặc các thay đổi ngoài phạm vi IPv6-only.
