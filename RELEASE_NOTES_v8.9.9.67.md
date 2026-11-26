# Relay Manager v8.9.9.67

## Thay đổi

- Cải thiện theo dõi tiến trình cập nhật Panel.
- Sửa luồng tự làm mới giao diện sau khi cập nhật.
- Cải thiện kết nối lại khi Panel khởi động lại.
- Hạn chế tải lại trang nhiều lần.
- Bổ sung giới hạn thời gian cho yêu cầu kiểm tra trạng thái.
- Bổ sung script đóng gói Release và xác minh SHA256.
- Giữ nguyên mã nguồn Monitor, Worker và Register Server.
- Giữ nguyên cơ chế sao lưu, rollback và bảo vệ Updater.

## Kiểm thử

- Backend: 153 PASS, 13 SKIP.
- UI Playwright: 6/7 PASS trên mock server.
- Test trạng thái Daemon chưa hoàn tất.
- Chưa xác nhận cập nhật thực tế bản .67 trên production.

## Hướng dẫn cập nhật

1. Mở trang Cập nhật Panel.
2. Nhấn Làm mới.
3. Kiểm tra phiên bản v8.9.9.67.
4. Nhấn Cập nhật ngay.
5. Kiểm tra phiên bản và trạng thái dịch vụ.

Không cần cài lại Panel hoặc giải nén thủ công trên VPS.
Nếu giao diện chưa tự đồng bộ, nhấn F5 sau khi cập nhật hoàn tất.

Yêu cầu Updater: Python 3.10 trở lên.