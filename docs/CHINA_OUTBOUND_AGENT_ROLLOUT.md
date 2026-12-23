# Cập nhật Agent China Outbound theo Pool

Kế hoạch dùng hàng đợi `UPDATE_AGENT` của Panel. Remote Worker sử dụng thông tin SSH đã lưu để tải installer của Panel và khởi động lại dịch vụ `relay-agent`. Luồng này giữ nguyên UUID và token của VPS, không chạy Nyanpass và không cần đăng nhập từng VPS.

## Panel trước

1. Qua Update Panel, chọn bản public `v8.9.9.130`, kiểm tra checksum và chạy cập nhật trong cửa sổ vận hành đã duyệt. Lưu vị trí backup/manifest từ lịch sử updater để có thể khôi phục bản Panel trước.
2. Chờ updater hoàn tất. Xác nhận `/api/version` trả về `v8.9.9.130` với tiến trình Panel mới và heartbeat Agent cũ vẫn đến. Dịch vụ Remote Worker sẽ tải installer qua `/install-agent.sh` từ URL Panel đã cấu hình. Kiểm tra đúng URL đó và giữ hàng đợi khi Panel hoặc URL installer chưa sẵn sàng.
3. Updater chỉ restart `relay-manager.service`. Nếu có `relay-monitor.service` hoặc `relay-remote-worker.service` chạy riêng, lên lịch restart chúng trên máy Panel sau khi chu kỳ hoặc job đang chạy đã hoàn tất để chúng nạp module v130. Đợi cả hai dịch vụ được dùng trở lại ổn định trước khi chạy batch. Trường hợp máy Panel lỗi health check, theo dõi rollback của updater trước khi cập nhật Agent.

## Cập nhật toàn bộ một Pool thí điểm

1. Chụp danh sách ID của một Pool gồm các assignment `ACTIVE` và VPS đủ điều kiện dự phòng cùng Group, Local và họ A/AAAA. Loại VPS đang có assignment hoặc ownership dự phòng ở Pool khác. Ghi lại `last_seen`, trạng thái và IP của từng VPS. Chuẩn bị backup Agent trên từng VPS trong danh sách và kiểm tra Panel có quyền quản trị từ xa trước khi đưa vào batch.
2. Trong trang VPS, bấm **Cập nhật Agent đã tích** với đúng ID của đợt. Panel gửi `target_mode=selected` cùng `server_ids` vào hàng đợi `UPDATE_AGENT`. Bắt đầu với một VPS dự phòng và một VPS đang phục vụ, rồi đưa toàn bộ ID còn lại của Pool vào các batch nối tiếp khi hai máy đầu đạt các kiểm tra bên dưới. Theo dõi từng job bằng trang batch. Các VPS bị bỏ qua vì thiếu dữ liệu SSH vẫn nằm trong danh sách chờ để đối soát trước khi xác nhận Pool hoàn tất.
3. Sau mỗi job `SUCCESS`, dùng **Remote Command** từ Panel để chạy `systemctl is-active relay-agent`, `systemctl show relay-agent -p ActiveEnterTimestamp -p ExecStart` và `sha256sum /opt/relay-agent/agent.py`. Tiến trình phải chạy script đúng đường dẫn và được khởi động trong lượt cập nhật. Đồng thời, đợi `last_seen` tăng ít nhất hai lần sau khi Agent khởi động. Hai heartbeat giúp tách Agent đang chạy thật khỏi job cài đặt đã kết thúc nhưng service chưa gửi dữ liệu.
4. Phiên bản Agent được xác nhận theo SHA256 của script cài đặt. Agent chưa có trường phiên bản động và giữ nguyên User-Agent cũ. v130 là `9933810f12e9a2fd55b23b6184d31be46ddda1c28fd044f2a890261288775866`. SHA256 tham chiếu của Agent trong v129 là `2c57dc65150d8af29f6b02443b7bb3356d84f06205867afb7345c2bd1cf78e33`.
5. Xác nhận lần kiểm tra Outbound mới vẫn đến theo họ IP của Pool. Trên VPS đường ra trực tiếp có phép đo đủ thông tin, đọc `china_check_v102:<server_id>:<A|AAAA>:outbound` trong DB và kiểm tra `started_at`, `at`, `ip` mới. Tách riêng các VPS tiếp tục chỉ gửi trạng thái vì nguồn chưa xác minh được. Pool hoàn tất khi danh sách ID đã đối soát đủ, heartbeat ổn định và coverage bằng chứng đã được ghi nhận riêng.

## Backup và khôi phục Agent qua Panel

Chạy đoạn sau bằng **Remote Command** từ Panel trên các VPS trong batch trước khi enqueue. Thư mục backup phải mới cho lần rollout này. Ghi lại SHA256 in ra cho từng ID. File cấu hình chứa token nên được lưu với quyền `600` và không in nội dung.

```sh
set -eu
backup=/opt/relay-agent/.rollback-before-v130
mkdir -m 700 "$backup"
install -m 700 /opt/relay-agent/agent.py "$backup/agent.py"
install -m 600 /opt/relay-agent/config "$backup/config"
install -m 644 /etc/systemd/system/relay-agent.service "$backup/relay-agent.service"
sha256sum "$backup/agent.py"
```

Khi job lỗi, fingerprint sai, heartbeat ngừng hoặc Outbound không quay lại theo chu kỳ, dừng enqueue đợt sau và đợi job trên VPS đó kết thúc trước khi restore. Khôi phục đúng bản của VPS đó qua **Remote Command** của Panel. Cách này dùng lại thông tin SSH đã lưu dù Agent đang ngừng báo heartbeat.

```sh
set -eu
backup=/opt/relay-agent/.rollback-before-v130
test -s "$backup/agent.py"
test -s "$backup/config"
test -s "$backup/relay-agent.service"
install -m 700 "$backup/agent.py" /opt/relay-agent/agent.py.restore
install -m 600 "$backup/config" /opt/relay-agent/config.restore
install -m 644 "$backup/relay-agent.service" /etc/systemd/system/relay-agent.service.restore
mv -f /opt/relay-agent/agent.py.restore /opt/relay-agent/agent.py
mv -f /opt/relay-agent/config.restore /opt/relay-agent/config
mv -f /etc/systemd/system/relay-agent.service.restore /etc/systemd/system/relay-agent.service
systemctl daemon-reload
systemctl restart relay-agent
systemctl is-active relay-agent
sha256sum /opt/relay-agent/agent.py
```

So sánh checksum với bản backup của VPS, rồi xác nhận heartbeat mới trên Panel. Nếu Panel cũng mất đường SSH đến VPS thì dùng kênh quản trị của nhà cung cấp để khôi phục từ cùng bản backup. Agent cũ sau khi restore tiếp tục gửi trạng thái cho Panel v130 theo giao thức legacy.

## Điều kiện của bằng chứng

- TCP ghi nhận địa chỉ từ socket thực hiện kết nối. ICMP dùng địa chỉ công khai mà kernel chọn cho đích, trùng địa chỉ Panel đã cấp cho họ IP đó. Khi có địa chỉ đủ điều kiện, `ping` dùng chính địa chỉ đã chọn. Tra cứu route chỉ truy vấn kernel cục bộ. Số lượt ping/TCP, đích, thời gian chờ và chu kỳ giữ theo cấu hình hiện có.
- Diễn giải địa chỉ trên máy là IP nguồn công khai áp dụng cho đường ra trực tiếp. VPS chỉ có IP private sau NAT, nguồn thay đổi giữa các đích hoặc máy thiếu tra cứu route cho ICMP tiếp tục gửi trạng thái legacy. Muốn tính IP sau NAT cần nguồn tin cậy chứng minh ánh xạ IP công khai trên chính đường tới các đích China trong khoảng đo. Heartbeat và IP peer của Panel chỉ mô tả đường đi đến dịch vụ tương ứng.
- Panel kiểm tra generation địa chỉ, thời gian cả lượt đo và thứ tự mẫu. Chỉ kết quả đủ ngưỡng China Check từ phép đo có bằng chứng mới vào nhật ký Auto Lock. Bằng chứng đã ghi trước khi heartbeat đổi IP được giữ để đối chiếu với bản ghi DNS cũ. Report đến sau khi generation đã đổi bị từ chối cho IP hiện tại.
- Khi Agent dùng cấu hình trước lần đổi IP, nó tiếp tục gửi report legacy cho đến khi nhận cấu hình mới theo chu kỳ hiện có. Các trạng thái lịch sử và kết quả thiếu nguồn không được chuyển thành bằng chứng hồi tố.
