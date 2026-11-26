#!/bin/bash
# migrate_to_updater.sh — Setup helper for /opt/relay-manager-shared and updater daemon
#
# COMPATIBILITY: Works with in-place per-file update mechanism (execute_update).
# Does NOT create Blue/Green symlink structure. Does NOT move /opt/relay-manager.
# Does NOT move database, config, or venv. Only creates shared directory for IPC.
#
# SAFETY: Pre-checks, data preservation, SQLite WAL handling, clear rollback path
# Run ONLY on production VPS with existing /opt/relay-manager installation.
#
# VERIFIED PRODUCTION STATE:
# - /opt/relay-manager exists (installed manually, real directory, no symlink)
# - VERSION file may or may not exist
# - Service running: relay-manager.service
# - SQLite at /opt/relay-manager/data/relay.db (NOT relay-manager.db)
# - SQLite may be in WAL mode with .db-wal and .db-shm files
# - Runtime data actively being written during migration

set -euo pipefail

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m'

log() { echo -e "${GREEN}[INFO]${NC} $*"; }
warn() { echo -e "${YELLOW}[WARN]${NC} $*"; }
die() { echo -e "${RED}[ERROR]${NC} $*" >&2; exit 1; }

# ============================================================================
# CONFIGURATION
# ============================================================================

APP_DIR="/opt/relay-manager"
SHARED_DIR="/opt/relay-manager-shared"
BACKUP_DIR="/opt/relay-manager-migration-backup"
MIGRATION_LOG="/var/log/relay-manager-migration.log"

# Redirect all output to log file
exec > >(tee -a "$MIGRATION_LOG") 2>&1

log "Migration started at $(date)"
log "Log file: $MIGRATION_LOG"

# ============================================================================
# PRE-FLIGHT CHECKS
# ============================================================================

log "=== PRE-FLIGHT CHECKS ==="

# Must run as root
[[ $EUID -eq 0 ]] || die "Must run as root"

# App dir must exist and must NOT be a symlink
[[ -d "$APP_DIR" ]] || die "$APP_DIR does not exist"
if [[ -L "$APP_DIR" ]]; then
    die "$APP_DIR is a symlink. This script requires a real directory (in-place update model)."
fi

# Check systemd service
if ! systemctl is-active --quiet relay-manager.service; then
    die "relay-manager.service is not running. Start it before migration."
fi

# Detect current version
log "Detecting current version..."
if [[ -f "$APP_DIR/VERSION" ]]; then
    CURRENT_VERSION=$(cat "$APP_DIR/VERSION")
    log "Found VERSION file: $CURRENT_VERSION"
else
    warn "No VERSION file found"
    # Try to detect from main.py fallback
    if grep -q "v8\.9\.9\.65" "$APP_DIR/app/main.py" 2>/dev/null; then
        CURRENT_VERSION="v8.9.9.65"
        log "Detected from main.py: $CURRENT_VERSION"
    else
        # Prompt user to specify version
        read -p "Enter current version (e.g., v8.9.9.66): " CURRENT_VERSION
        [[ -n "$CURRENT_VERSION" ]] || die "Version required for migration"
    fi
fi

log "Current version: $CURRENT_VERSION"

# Check SQLite database with CORRECT name: relay.db (Bug 3 fix)
DB_PATH="$APP_DIR/data/relay.db"
if [[ -f "$DB_PATH" ]]; then
    WAL_MODE=$(sqlite3 "$DB_PATH" "PRAGMA journal_mode;" 2>/dev/null || echo "unknown")
    log "SQLite journal mode: $WAL_MODE"

    # Verify database integrity before migration
    log "Checking database integrity..."
    INTEGRITY=$(sqlite3 "$DB_PATH" "PRAGMA integrity_check;" 2>/dev/null || echo "FAIL")
    if [[ "$INTEGRITY" != "ok" ]]; then
        die "Database integrity check failed: $INTEGRITY"
    fi
    log "Database integrity: OK"

    if [[ "$WAL_MODE" == "wal" ]]; then
        warn "SQLite is in WAL mode - will preserve .db-wal and .db-shm files"

        # Check for active connections
        if lsof "$DB_PATH" >/dev/null 2>&1; then
            warn "SQLite database has active connections"
            warn "Migration will stop service temporarily to ensure data consistency"
        fi
    fi
else
    warn "Database not found at $DB_PATH (expected relay.db, NOT relay-manager.db)"
fi

# Check disk space (need 2x app size: backup + shared structure)
APP_SIZE=$(du -sb "$APP_DIR" | cut -f1)
AVAILABLE=$(df --output=avail -B1 /opt | tail -1)
REQUIRED=$((APP_SIZE * 2))

log "Disk space check:"
log "  App size: $(numfmt --to=iec $APP_SIZE)"
log "  Required: $(numfmt --to=iec $REQUIRED)"
log "  Available: $(numfmt --to=iec $AVAILABLE)"

if [[ $AVAILABLE -lt $REQUIRED ]]; then
    die "Insufficient disk space: need $(numfmt --to=iec $REQUIRED), have $(numfmt --to=iec $AVAILABLE)"
fi

# Check Python version
PYTHON_VERSION=$(python3 -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>/dev/null || echo "0.0")
PYTHON_MAJOR=$(echo "$PYTHON_VERSION" | cut -d. -f1)
PYTHON_MINOR=$(echo "$PYTHON_VERSION" | cut -d. -f2)

if [[ $PYTHON_MAJOR -lt 3 ]] || [[ $PYTHON_MAJOR -eq 3 && $PYTHON_MINOR -lt 10 ]]; then
    die "Python 3.10+ required, found $PYTHON_VERSION"
fi

# Check venv Python matches or is newer
if [[ -f "$APP_DIR/venv/bin/python3" ]]; then
    VENV_PYTHON_VERSION=$("$APP_DIR/venv/bin/python3" -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>/dev/null || echo "0.0")
    VENV_PYTHON_MAJOR=$(echo "$VENV_PYTHON_VERSION" | cut -d. -f1)
    VENV_PYTHON_MINOR=$(echo "$VENV_PYTHON_VERSION" | cut -d. -f2)
    log "Venv Python version: $VENV_PYTHON_VERSION"
    if [[ $VENV_PYTHON_MAJOR -lt 3 ]] || [[ $VENV_PYTHON_MAJOR -eq 3 && $VENV_PYTHON_MINOR -lt 10 ]]; then
        warn "Venv Python $VENV_PYTHON_VERSION < 3.10. Updater may fail. Consider recreating venv."
    fi
else
    warn "No venv found at $APP_DIR/venv. Updater daemon expects venv in app directory."
fi

log "Pre-flight checks passed"
echo ""
read -p "Ready to begin migration. Continue? [y/N] " -n 1 -r
echo
[[ $REPLY =~ ^[Yy]$ ]] || die "Migration aborted by user"

# ============================================================================
# STOP SERVICE FOR DATA CONSISTENCY
# ============================================================================

log "=== STOPPING SERVICE FOR DATA CONSISTENCY ==="

# If the script exits for any reason after this point (die, set -e, Ctrl-C)
# while the Panel is down, bring it back up so the host is not left offline.
PANEL_STOPPED=0
restore_panel_on_exit() {
    local rc=$?
    if [[ $PANEL_STOPPED -eq 1 ]]; then
        echo "[WARN] Migration exited (code $rc) with Panel stopped - restarting relay-manager.service..." >&2
        if ! systemctl start relay-manager.service; then
            echo "[ERROR] Could not restart relay-manager.service - start it manually" >&2
        fi
    fi
    exit $rc
}
trap restore_panel_on_exit EXIT

log "Stopping relay-manager.service to ensure data integrity..."
PANEL_STOPPED=1
systemctl stop relay-manager.service

# Wait for SQLite WAL checkpoint with CORRECT database name
if [[ "$WAL_MODE" == "wal" ]] && [[ -f "$DB_PATH" ]]; then
    log "Waiting for SQLite WAL checkpoint..."
    sleep 2

    # Force checkpoint on the CORRECT database
    CHECKPOINT_RESULT=$(sqlite3 "$DB_PATH" "PRAGMA wal_checkpoint(TRUNCATE);" 2>&1)
    CHECKPOINT_EXIT=$?

    if [[ $CHECKPOINT_EXIT -ne 0 ]]; then
        die "WAL checkpoint failed: $CHECKPOINT_RESULT"
    fi

    log "WAL checkpoint completed: $CHECKPOINT_RESULT"

    # Verify WAL files
    if [[ -f "$DB_PATH-wal" ]]; then
        WAL_SIZE=$(stat -c%s "$DB_PATH-wal" 2>/dev/null || echo 0)
        log "WAL file size: $WAL_SIZE bytes"
        if [[ $WAL_SIZE -gt 0 ]]; then
            warn "WAL file still has data after checkpoint - may indicate active transactions"
        fi
    fi
fi

log "Service stopped"

# ============================================================================
# BACKUP CURRENT INSTALLATION
# ============================================================================

log "=== CREATING FULL BACKUP ==="

mkdir -p "$BACKUP_DIR"

BACKUP_FILE="$BACKUP_DIR/relay-manager-pre-migration-$(date +%Y%m%d-%H%M%S).tar.gz"
log "Creating backup: $BACKUP_FILE"

# Backup entire directory with all runtime data
tar -czf "$BACKUP_FILE" -C /opt relay-manager

BACKUP_SIZE=$(stat -c%s "$BACKUP_FILE" 2>/dev/null)
log "Backup completed: $(numfmt --to=iec $BACKUP_SIZE)"

# Verify backup integrity
if ! tar -tzf "$BACKUP_FILE" >/dev/null 2>&1; then
    die "Backup verification failed"
fi

log "Backup verified: $BACKUP_FILE"

# ============================================================================
# CREATE SHARED IPC DIRECTORY (NO DATA MOVE)
# ============================================================================

log "=== CREATING SHARED IPC DIRECTORY ==="

# Create shared structure if it doesn't exist
if [[ -d "$SHARED_DIR" ]]; then
    warn "$SHARED_DIR already exists. Using existing directory."
else
    mkdir -p "$SHARED_DIR/backups"
    log "Created $SHARED_DIR with subdirectories"
fi

# Set correct ownership (only on new shared directory, not production data)
if id -u relay >/dev/null 2>&1; then
    chown -R relay:relay "$SHARED_DIR"
    log "Set ownership: relay:relay on $SHARED_DIR"
else
    warn "User 'relay' not found. Skipping chown. Adjust ownership manually."
fi

chmod 750 "$SHARED_DIR"

log "Shared IPC directory ready at $SHARED_DIR"
log "NOTE: Database, data, logs, config, venv remain in $APP_DIR (in-place update model)"

# ============================================================================
# CREATE VERSION FILE IF MISSING
# ============================================================================

if [[ ! -f "$APP_DIR/VERSION" ]]; then
    log "Creating VERSION file: $CURRENT_VERSION"
    echo "$CURRENT_VERSION" > "$APP_DIR/VERSION"
fi

# ============================================================================
# INSTALL UPDATER SERVICE
# ============================================================================

log "=== INSTALLING UPDATER SERVICE ==="

SERVICE_FILE="/etc/systemd/system/relay-updater.service"

if [[ -f "$SERVICE_FILE" ]]; then
    warn "relay-updater.service already exists, backing up..."
    cp "$SERVICE_FILE" "$SERVICE_FILE.bak"
fi

log "Installing relay-updater.service..."
cp "$APP_DIR/scripts/relay-updater.service" "$SERVICE_FILE"

systemctl daemon-reload
systemctl enable relay-updater.service

log "Starting relay-updater.service..."
systemctl start relay-updater.service

sleep 2

if systemctl is-active --quiet relay-updater.service; then
    log "relay-updater.service started successfully"
else
    warn "relay-updater.service failed to start"
    journalctl -u relay-updater.service --no-pager -n 20
fi

# ============================================================================
# UPDATE SUDOERS (RESTRICTED)
# ============================================================================

log "=== CONFIGURING SUDOERS (RESTRICTED) ==="

SUDOERS_FILE="/etc/sudoers.d/relay-updater"

if [[ -f "$SUDOERS_FILE" ]]; then
    log "Sudoers file already exists: $SUDOERS_FILE"
else
    log "Creating restricted sudoers configuration..."
    cat > "$SUDOERS_FILE" <<'EOF'
# Allow relay user to restart relay-manager service ONLY
# NO wildcards - fixed command only
relay ALL=(ALL) NOPASSWD: /bin/systemctl restart relay-manager.service
relay ALL=(ALL) NOPASSWD: /bin/systemctl status relay-manager.service
relay ALL=(ALL) NOPASSWD: /usr/bin/systemctl restart relay-manager.service
relay ALL=(ALL) NOPASSWD: /usr/bin/systemctl status relay-manager.service
EOF

    chmod 0440 "$SUDOERS_FILE"

    # Validate sudoers syntax
    if ! visudo -cf "$SUDOERS_FILE"; then
        rm -f "$SUDOERS_FILE"
        die "Invalid sudoers configuration"
    fi

    log "Sudoers configured (restricted to specific commands)"
fi

# ============================================================================
# RESTART AND VERIFY
# ============================================================================

log "=== RESTARTING AND VERIFYING ==="

log "Starting relay-manager.service..."
if ! systemctl start relay-manager.service; then
    die "Failed to start relay-manager.service"
fi
PANEL_STOPPED=0

sleep 5

# Verify Panel service is running
if ! systemctl is-active --quiet relay-manager.service; then
    die "relay-manager.service failed to start after migration"
fi

# Health check
log "Running health check..."
HEALTH_RESPONSE=$(curl -sf http://127.0.0.1:8088/api/version 2>/dev/null || echo "FAIL")

if echo "$HEALTH_RESPONSE" | grep -q "relay-manager"; then
    VERSION_FROM_API=$(echo "$HEALTH_RESPONSE" | python3 -c "import sys, json; print(json.load(sys.stdin).get('version', 'unknown'))" 2>/dev/null || echo "unknown")
    PID_FROM_API=$(echo "$HEALTH_RESPONSE" | python3 -c "import sys, json; print(json.load(sys.stdin).get('pid', 'unknown'))" 2>/dev/null || echo "unknown")

    log "${GREEN}✓${NC} Health check passed"
    log "  Version: $VERSION_FROM_API"
    log "  PID: $PID_FROM_API"

    if [[ "$VERSION_FROM_API" != "$CURRENT_VERSION" ]]; then
        die "Version mismatch: expected $CURRENT_VERSION, got $VERSION_FROM_API"
    fi
else
    die "Health check failed: $HEALTH_RESPONSE"
fi

# Verify updater daemon is running
sleep 2
if ! systemctl is-active --quiet relay-updater.service; then
    warn "relay-updater.service is not running"
    journalctl -u relay-updater.service --no-pager -n 20
    die "Migration incomplete: updater daemon failed to start"
fi

log "${GREEN}✓${NC} relay-updater.service is running"

# ============================================================================
# SUMMARY
# ============================================================================

echo ""
log "=========================================="
log "MIGRATION COMPLETED SUCCESSFULLY"
log "=========================================="
echo ""
log "Structure (in-place update model):"
log "  App:      $APP_DIR (real directory, NOT symlink)"
log "  Shared:   $SHARED_DIR (IPC: queue, heartbeat, backups)"
log "  Database: $APP_DIR/data/relay.db (stays in place)"
log "  Config:   $APP_DIR/config (original, used by all services)"
log "  Venv:     $APP_DIR/venv (original, used by all services)"
log "  Backup:   $BACKUP_FILE"
echo ""
log "Services:"
log "  relay-manager:  $(systemctl is-active relay-manager.service)"
log "  relay-updater:  $(systemctl is-active relay-updater.service)"
echo ""
log "Next steps:"
log "  1. Verify Update Panel: http://YOUR_VPS:8088/update"
log "  2. Configure GitHub repo settings in UI"
log "  3. Enable 'apply_enabled' in Update Panel settings"
log "  4. Test update with a new release"
echo ""
log "Rollback instructions (if needed):"
log "  1. Stop services: systemctl stop relay-manager relay-updater"
log "  2. Disable updater: systemctl disable relay-updater"
log "  3. Restore from backup: tar -xzf $BACKUP_FILE -C /opt"
log "  4. Remove shared directory: rm -rf $SHARED_DIR"
log "  5. Remove sudoers: rm -f /etc/sudoers.d/relay-updater"
log "  6. Start Panel: systemctl start relay-manager"
echo ""
log "Migration log: $MIGRATION_LOG"
