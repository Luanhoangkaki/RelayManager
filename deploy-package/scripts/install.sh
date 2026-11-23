#!/bin/bash
# install.sh — Cài đặt Update Panel vào Relay Manager production
#
# CẢNH BÁO: Script này sẽ thay đổi /opt/relay-manager
# Phải backup trước khi chạy: tar -czf /root/relay-manager-backup-$(date +%Y%m%d-%H%M%S).tar.gz /opt/relay-manager

set -euo pipefail

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m'

log() { echo -e "${GREEN}[INFO]${NC} $*"; }
warn() { echo -e "${YELLOW}[WARN]${NC} $*"; }
die() { echo -e "${RED}[ERROR]${NC} $*" >&2; exit 1; }

APP_DIR="/opt/relay-manager"
PACKAGE_DIR="$(cd "$(dirname "$0")/.." && pwd)"
BACKUP_FILE="/root/relay-manager-pre-update-panel-$(date +%Y%m%d-%H%M%S).tar.gz"
BACKUP_MARKER="$PACKAGE_DIR/.backup-path"

log "=== CÀI ĐẶT UPDATE PANEL CHO RELAY MANAGER ==="
log "Package: $PACKAGE_DIR"
log "Target: $APP_DIR"

# ============================================================================
# PRE-FLIGHT CHECKS
# ============================================================================

log "=== PRE-FLIGHT CHECKS ==="

# Must run as root
[[ $EUID -eq 0 ]] || die "Phải chạy với quyền root"

# App dir must exist
[[ -d "$APP_DIR" ]] || die "$APP_DIR không tồn tại"

# Check relay-manager service
if ! systemctl is-active --quiet relay-manager.service; then
    die "relay-manager.service không chạy. Start service trước khi cài đặt."
fi

# Verify production CHƯA có update panel
if [[ -f "$APP_DIR/app/update_panel.py" ]]; then
    die "Update panel đã tồn tại tại $APP_DIR/app/update_panel.py - không cần cài đặt lại"
fi

if grep -q "init_update_panel" "$APP_DIR/app/main.py" 2>/dev/null; then
    warn "app/main.py đã có init_update_panel hook - có thể đã được patch"
    read -p "Tiếp tục? [y/N] " -n 1 -r
    echo
    [[ $REPLY =~ ^[Yy]$ ]] || die "Hủy cài đặt"
fi

# Check package files
log "Kiểm tra package files..."
[[ -f "$PACKAGE_DIR/app/update_panel.py" ]] || die "Thiếu app/update_panel.py"
[[ -f "$PACKAGE_DIR/templates/update_panel.html" ]] || die "Thiếu templates/update_panel.html"
[[ -d "$PACKAGE_DIR/updater" ]] || die "Thiếu updater/"
[[ -f "$PACKAGE_DIR/VERSION" ]] || die "Thiếu VERSION"
[[ -f "$PACKAGE_DIR/patches/main.py.patch" ]] || die "Thiếu patches/main.py.patch"
[[ -f "$PACKAGE_DIR/patches/base.html.patch" ]] || die "Thiếu patches/base.html.patch"
[[ -f "$PACKAGE_DIR/static/update-panel.css" ]] || die "Thiếu static/update-panel.css"
[[ ! -e "$APP_DIR/updater" ]] || die "$APP_DIR/updater đã tồn tại - chạy rollback.sh trước khi cài lại"

# ============================================================================
# BACKUP (BẮT BUỘC - TUYỆT ĐỐI KHÔNG BỎ QUA)
# ============================================================================

log "=== BACKUP ==="
log "Đang tạo backup: $BACKUP_FILE"

# Backup CHỈ source code, KHÔNG bao gồm data/config/logs/venv/backups.
# LƯU Ý: pattern phải là đường dẫn TƯƠNG ĐỐI so với -C /opt (tar không so khớp
# đường dẫn tuyệt đối /opt/... với tên thành viên "relay-manager/...").
tar -czf "$BACKUP_FILE" \
    --exclude="relay-manager/data" \
    --exclude="relay-manager/config" \
    --exclude="relay-manager/logs" \
    --exclude="relay-manager/venv" \
    --exclude="relay-manager/backups" \
    --exclude="*/__pycache__" \
    --exclude="*.pyc" \
    -C /opt relay-manager || die "Backup thất bại"

# Ghi đường dẫn backup để rollback.sh sử dụng
echo "$BACKUP_FILE" > "$BACKUP_MARKER"

log "✓ Backup hoàn tất: $BACKUP_FILE ($(du -h "$BACKUP_FILE" | cut -f1))"

# ============================================================================
# INSTALL FILES
# ============================================================================

log "=== CÀI ĐẶT FILES MỚI ==="

# Copy VERSION
log "Cài đặt VERSION file..."
cp "$PACKAGE_DIR/VERSION" "$APP_DIR/" || die "Copy VERSION thất bại"

# Copy update_panel module
log "Cài đặt app/update_panel.py..."
cp "$PACKAGE_DIR/app/update_panel.py" "$APP_DIR/app/" || die "Copy update_panel.py thất bại"

# Copy template
log "Cài đặt templates/update_panel.html..."
cp "$PACKAGE_DIR/templates/update_panel.html" "$APP_DIR/templates/" || die "Copy template thất bại"

# Copy static CSS (badge + panel styles)
log "Cài đặt static/update-panel.css..."
mkdir -p "$APP_DIR/static"
cp "$PACKAGE_DIR/static/update-panel.css" "$APP_DIR/static/" || die "Copy update-panel.css thất bại"

# Copy updater package
log "Cài đặt updater/..."
cp -r "$PACKAGE_DIR/updater" "$APP_DIR/" || die "Copy updater/ thất bại"

# Giữ quyền sở hữu giống app hiện tại (thường là relay:relay)
APP_OWNER=$(stat -c '%U:%G' "$APP_DIR/app/main.py" 2>/dev/null || true)
if [[ -n "$APP_OWNER" ]]; then
    chown "$APP_OWNER" "$APP_DIR/VERSION" "$APP_DIR/app/update_panel.py" \
        "$APP_DIR/templates/update_panel.html" \
        "$APP_DIR/static/update-panel.css" || warn "Không chown được file mới (không ảnh hưởng chạy)"
    chown -R "$APP_OWNER" "$APP_DIR/updater" || warn "Không chown được updater/"
fi

log "✓ Files đã được cài đặt"

# ============================================================================
# PATCH app/main.py (BẮT BUỘC)
# ============================================================================

log "=== PATCH app/main.py ==="

cd "$APP_DIR"

# Test patch trước
if ! patch -p1 --batch --forward --dry-run < "$PACKAGE_DIR/patches/main.py.patch" >/dev/null 2>&1; then
    warn "Patch main.py.patch không apply được - có thể cấu trúc khác với dự kiến"
    die "Cài đặt DỪNG - rollback với: $PACKAGE_DIR/scripts/rollback.sh"
fi

# Apply patch
if ! patch -p1 --batch --forward < "$PACKAGE_DIR/patches/main.py.patch"; then
    die "Apply patch main.py.patch thất bại - rollback với: $PACKAGE_DIR/scripts/rollback.sh"
fi

log "✓ Patch app/main.py thành công"

# ============================================================================
# PATCH templates/base.html (BẮT BUỘC)
# ============================================================================

log "=== PATCH templates/base.html ==="

if [[ ! -f "$PACKAGE_DIR/patches/base.html.patch" ]]; then
    die "Thiếu patches/base.html.patch - cài đặt DỪNG"
fi

cd "$APP_DIR"

# Test patch trước
if ! patch -p1 --batch --forward --dry-run < "$PACKAGE_DIR/patches/base.html.patch" >/dev/null 2>&1; then
    warn "Patch base.html.patch không apply được - có thể đã có menu hoặc cấu trúc khác"
    die "Cài đặt DỪNG - rollback với: $PACKAGE_DIR/scripts/rollback.sh"
fi

# Apply patch
if ! patch -p1 --batch --forward < "$PACKAGE_DIR/patches/base.html.patch"; then
    die "Apply patch base.html.patch thất bại - rollback với: $PACKAGE_DIR/scripts/rollback.sh"
fi

log "✓ Patch templates/base.html thành công"

# ============================================================================
# VERIFY INSTALLATION
# ============================================================================

log "=== VERIFY INSTALLATION ==="

log "Kiểm tra syntax Python..."
for py_file in app/update_panel.py updater/queue.py updater/deploy.py updater/daemon.py; do
    if ! python3 -m py_compile "$APP_DIR/$py_file" 2>/dev/null; then
        die "$py_file có lỗi syntax - rollback với: $PACKAGE_DIR/scripts/rollback.sh"
    fi
done

log "✓ Python syntax OK"

# ============================================================================
# RESTART SERVICE
# ============================================================================

log "=== RESTART RELAY-MANAGER SERVICE ==="

log "Đang restart relay-manager.service..."
if ! systemctl restart relay-manager.service; then
    die "Restart service thất bại - rollback với: $PACKAGE_DIR/scripts/rollback.sh"
fi

sleep 3

if ! systemctl is-active --quiet relay-manager.service; then
    die "Service không start được - check logs: journalctl -u relay-manager -n 50"
fi

log "✓ Service đã restart thành công"

# ============================================================================
# POST-INSTALL CHECKS
# ============================================================================

log "=== POST-INSTALL CHECKS ==="

# Check /update endpoint
log "Kiểm tra endpoint /update..."
ENDPOINT_CHECK=$(curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:8088/update 2>/dev/null || echo "000")

if [[ "$ENDPOINT_CHECK" == "200" ]]; then
    log "✓ Endpoint /update hoạt động (HTTP 200)"
elif [[ "$ENDPOINT_CHECK" == "302" ]]; then
    log "✓ Endpoint /update hoạt động (HTTP 302 - redirect đăng nhập)"
else
    die "Endpoint /update không hoạt động (HTTP $ENDPOINT_CHECK) - cài đặt THẤT BẠI"
fi

# Check menu trong base.html
if grep -q "Cập nhật Panel" "$APP_DIR/templates/base.html" 2>/dev/null; then
    log "✓ Menu 'Cập nhật Panel' đã có trong base.html"
else
    die "Menu 'Cập nhật Panel' KHÔNG có trong base.html - cài đặt THẤT BẠI"
fi

# Check CSS
if grep -q "update-panel.css" "$APP_DIR/templates/base.html" 2>/dev/null \
        && [[ -f "$APP_DIR/static/update-panel.css" ]]; then
    log "✓ static/update-panel.css đã được cài và tham chiếu"
else
    die "CSS update-panel.css thiếu hoặc chưa được tham chiếu - cài đặt THẤT BẠI"
fi

# Check other services
log "Kiểm tra các service khác..."
for service in relay-monitor relay-remote-worker; do
    if systemctl list-units --full -all | grep -q "$service.service"; then
        if systemctl is-active --quiet "$service.service"; then
            log "✓ $service.service vẫn chạy"
        else
            warn "$service.service không chạy"
        fi
    fi
done

# ============================================================================
# SUMMARY
# ============================================================================

log ""
log "=== CÀI ĐẶT HOÀN TẤT ==="
log ""
log "✓ Update Panel đã được cài đặt"
log "✓ Backup: $BACKUP_FILE"
log ""
log "⚠ LƯU Ý VỀ TÍNH NĂNG CẬP NHẬT:"
log "  - Nút 'Cập nhật ngay' CHỈ gửi yêu cầu vào queue"
log "  - CẦN cài đặt relay-updater.service (daemon) để thực thi cập nhật"
log "  - KHÔNG có daemon = yêu cầu nằm queue, không được xử lý"
log ""
log "KIỂM TRA:"
log "  1. Truy cập Web Panel: http://YOUR_VPS:8088/update"
log "  2. Xem logs: journalctl -u relay-manager -n 50"
log "  3. Rollback nếu cần: $PACKAGE_DIR/scripts/rollback.sh"
log ""
log "CÀI ĐẶT DAEMON (BẮT BUỘC để cập nhật hoạt động):"
log "  - Xem hướng dẫn trong README.md phần 'CÀI ĐẶT UPDATER DAEMON'"
log "  - Daemon yêu cầu /opt/relay-manager-shared và sudoers config"
log ""
