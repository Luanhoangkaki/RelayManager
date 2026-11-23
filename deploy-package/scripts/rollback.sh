#!/bin/bash
# rollback.sh — Rollback Update Panel installation
#
# Xóa update panel và restore CHỈ các file đã thay đổi bởi install.sh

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
BACKUP_MARKER="$PACKAGE_DIR/.backup-path"

log "=== ROLLBACK UPDATE PANEL INSTALLATION ==="

# Must run as root
[[ $EUID -eq 0 ]] || die "Phải chạy với quyền root"

# Find backup file từ marker
if [[ -f "$BACKUP_MARKER" ]]; then
    BACKUP_FILE=$(cat "$BACKUP_MARKER")
    log "Tìm thấy backup marker: $BACKUP_FILE"

    if [[ ! -f "$BACKUP_FILE" ]]; then
        warn "Backup file trong marker không tồn tại: $BACKUP_FILE"
        BACKUP_FILE=""
    fi
else
    log "Không tìm thấy backup marker"
    BACKUP_FILE=""
fi

# Fallback: tìm backup gần nhất nếu marker không có
if [[ -z "$BACKUP_FILE" ]]; then
    BACKUP_FILE=$(ls -t /root/relay-manager-pre-update-panel-*.tar.gz 2>/dev/null | head -1 || true)

    if [[ -z "$BACKUP_FILE" ]]; then
        die "Không tìm thấy backup file trong /root/"
    fi

    warn "Sử dụng backup gần nhất: $BACKUP_FILE"
fi

log "Backup file: $BACKUP_FILE"
log "Kích thước: $(du -h "$BACKUP_FILE" | cut -f1)"
echo ""
read -p "Rollback từ backup này? [y/N] " -n 1 -r
echo
[[ $REPLY =~ ^[Yy]$ ]] || die "Hủy rollback"

# Stop service
log "Đang stop relay-manager.service..."
systemctl stop relay-manager.service || warn "Không stop được service (có thể đang dừng)"

# Nếu rollback lỗi giữa chừng, vẫn cố start lại service để panel không chết hẳn
trap 'systemctl start relay-manager.service 2>/dev/null || true' EXIT

sleep 2

# Remove ONLY update panel files (files mới được tạo bởi install.sh)
log "Xóa update panel files mới..."
rm -f "$APP_DIR/app/update_panel.py"
rm -f "$APP_DIR/templates/update_panel.html"
rm -f "$APP_DIR/static/update-panel.css"
rm -rf "$APP_DIR/updater"

log "✓ Update panel files đã xóa"

# Restore CHỈ các file đã bị patch (app/main.py và templates/base.html)
log "Đang restore các file đã thay đổi từ backup..."

# Extract vào temp
TEMP_RESTORE="/tmp/relay-manager-restore-$$"
mkdir -p "$TEMP_RESTORE"

tar -xzf "$BACKUP_FILE" -C "$TEMP_RESTORE" || die "Extract backup thất bại"

# Restore CHỈ app/main.py
if [[ -f "$TEMP_RESTORE/relay-manager/app/main.py" ]]; then
    cp "$TEMP_RESTORE/relay-manager/app/main.py" "$APP_DIR/app/main.py" || die "Restore app/main.py thất bại"
    log "✓ Restored app/main.py"
else
    warn "Backup không chứa app/main.py"
fi

# Restore CHỈ templates/base.html
if [[ -f "$TEMP_RESTORE/relay-manager/templates/base.html" ]]; then
    cp "$TEMP_RESTORE/relay-manager/templates/base.html" "$APP_DIR/templates/base.html" || die "Restore templates/base.html thất bại"
    log "✓ Restored templates/base.html"
else
    warn "Backup không chứa templates/base.html"
fi

# Restore VERSION nếu có trong backup; nếu không thì xóa file mới
if [[ -f "$TEMP_RESTORE/relay-manager/VERSION" ]]; then
    cp "$TEMP_RESTORE/relay-manager/VERSION" "$APP_DIR/VERSION" || die "Restore VERSION thất bại"
    log "✓ Restored VERSION"
else
    rm -f "$APP_DIR/VERSION"
    log "✓ Removed VERSION (không có trong backup)"
fi

# Restore static/update-panel.css nếu đã tồn tại trước khi cài; nếu không thì xóa
if [[ -f "$TEMP_RESTORE/relay-manager/static/update-panel.css" ]]; then
    mkdir -p "$APP_DIR/static"
    cp "$TEMP_RESTORE/relay-manager/static/update-panel.css" "$APP_DIR/static/update-panel.css" || die "Restore update-panel.css thất bại"
    log "✓ Restored static/update-panel.css"
else
    rm -f "$APP_DIR/static/update-panel.css"
    log "✓ Removed static/update-panel.css"
fi

# Clean up temp
rm -rf "$TEMP_RESTORE"

log "✓ Restore hoàn tất"

# Start service
log "Đang start relay-manager.service..."
systemctl start relay-manager.service

sleep 3

if systemctl is-active --quiet relay-manager.service; then
    log "✓ Service đã start thành công"
    trap - EXIT
else
    die "Service không start được - check logs: journalctl -u relay-manager -n 50"
fi

# Verify rollback
log "=== VERIFY ROLLBACK ==="

if [[ -f "$APP_DIR/app/update_panel.py" ]]; then
    die "⚠ update_panel.py vẫn tồn tại - rollback THẤT BẠI"
else
    log "✓ update_panel.py đã bị xóa"
fi

if [[ -d "$APP_DIR/updater" ]]; then
    die "⚠ updater/ vẫn tồn tại - rollback THẤT BẠI"
else
    log "✓ updater/ đã bị xóa"
fi

if grep -q "init_update_panel" "$APP_DIR/app/main.py" 2>/dev/null; then
    die "⚠ app/main.py vẫn có init_update_panel - rollback THẤT BẠI"
else
    log "✓ app/main.py đã được restore"
fi

log ""
log "=== ROLLBACK HOÀN TẤT ==="
log "Update Panel đã được gỡ bỏ hoàn toàn"
log "app/main.py và templates/base.html đã được khôi phục"
log "Service đã restart và đang chạy"
log ""

# Clean up marker
rm -f "$BACKUP_MARKER"
