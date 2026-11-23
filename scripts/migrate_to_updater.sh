#!/bin/bash
# migrate_to_updater.sh — Migrate existing /opt/relay-manager to blue/green with standalone updater
#
# SAFETY: Pre-checks, data preservation, SQLite WAL handling, clear rollback path
# Run ONLY on production VPS with existing /opt/relay-manager installation.
#
# VERIFIED PRODUCTION STATE:
# - /opt/relay-manager exists (installed manually, no .git)
# - No VERSION file exists (version tracking not set up)
# - Service running: relay-manager.service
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

# App dir must exist
[[ -d "$APP_DIR" ]] || die "$APP_DIR does not exist"

# Check systemd service
if ! systemctl is-active --quiet relay-manager.service; then
    die "relay-manager.service is not running. Start it before migration."
fi

# Detect current version (no VERSION file exists in production)
log "Detecting current version..."
if [[ -f "$APP_DIR/VERSION" ]]; then
    CURRENT_VERSION=$(cat "$APP_DIR/VERSION")
    log "Found VERSION file: $CURRENT_VERSION"
else
    warn "No VERSION file found (expected in verified production)"
    # Try to detect from main.py
    if grep -q "FALLBACK_VERSION.*v8\.9\.9\.65" "$APP_DIR/app/main.py" 2>/dev/null; then
        CURRENT_VERSION="v8.9.9.65"
        log "Detected from main.py: $CURRENT_VERSION"
    else
        # Prompt user to specify version
        read -p "Enter current version (e.g., v8.9.9.65): " CURRENT_VERSION
        [[ -n "$CURRENT_VERSION" ]] || die "Version required for migration"
    fi
fi

log "Current version: $CURRENT_VERSION"

# Check SQLite database and WAL mode
DB_PATH="$APP_DIR/data/relay-manager.db"
if [[ -f "$DB_PATH" ]]; then
    WAL_MODE=$(sqlite3 "$DB_PATH" "PRAGMA journal_mode;" 2>/dev/null || echo "unknown")
    log "SQLite journal mode: $WAL_MODE"

    if [[ "$WAL_MODE" == "wal" ]]; then
        warn "SQLite is in WAL mode - will preserve .db-wal and .db-shm files"

        # Check for active connections
        if lsof "$DB_PATH" >/dev/null 2>&1; then
            warn "SQLite database has active connections"
            warn "Migration will stop service temporarily to ensure data consistency"
        fi
    fi
else
    warn "Database not found at $DB_PATH"
fi

# Check disk space (need 3x app size: backup + old + new structure)
APP_SIZE=$(du -sb "$APP_DIR" | cut -f1)
AVAILABLE=$(df --output=avail -B1 /opt | tail -1)
REQUIRED=$((APP_SIZE * 3))

log "Disk space check:"
log "  App size: $(numfmt --to=iec $APP_SIZE)"
log "  Required: $(numfmt --to=iec $REQUIRED)"
log "  Available: $(numfmt --to=iec $AVAILABLE)"

if [[ $AVAILABLE -lt $REQUIRED ]]; then
    die "Insufficient disk space: need $(numfmt --to=iec $REQUIRED), have $(numfmt --to=iec $AVAILABLE)"
fi

# Inventory runtime files outside standard directories
log "Scanning for runtime files outside standard directories..."
EXTERNAL_FILES=$(find /opt -maxdepth 2 \( -name '*relay-agent*' -o -name '*relay-china-probe*' -o -name '*relay*' \) \
    ! -path "$APP_DIR/*" -type f 2>/dev/null || true)

if [[ -n "$EXTERNAL_FILES" ]]; then
    warn "Found external runtime files:"
    echo "$EXTERNAL_FILES"
    warn "These will NOT be automatically migrated to shared directory"
    read -p "Continue migration? [y/N] " -n 1 -r
    echo
    [[ $REPLY =~ ^[Yy]$ ]] || die "Migration aborted by user"
fi

# Check Python version
PYTHON_VERSION=$(python3 --version 2>&1 | grep -oP '\d+\.\d+' || echo "0.0")
if [[ $(echo "$PYTHON_VERSION < 3.10" | bc -l) -eq 1 ]]; then
    die "Python 3.10+ required, found $PYTHON_VERSION"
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

log "Stopping relay-manager.service to ensure data integrity..."
systemctl stop relay-manager.service

# Wait for SQLite WAL checkpoint
if [[ "$WAL_MODE" == "wal" ]] && [[ -f "$DB_PATH" ]]; then
    log "Waiting for SQLite WAL checkpoint..."
    sleep 2

    # Force checkpoint
    sqlite3 "$DB_PATH" "PRAGMA wal_checkpoint(TRUNCATE);" 2>/dev/null || warn "WAL checkpoint failed"

    # Verify WAL files
    if [[ -f "$DB_PATH-wal" ]]; then
        WAL_SIZE=$(stat -f%z "$DB_PATH-wal" 2>/dev/null || stat -c%s "$DB_PATH-wal" 2>/dev/null || echo 0)
        log "WAL file size: $WAL_SIZE bytes"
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

BACKUP_SIZE=$(stat -f%z "$BACKUP_FILE" 2>/dev/null || stat -c%s "$BACKUP_FILE" 2>/dev/null)
log "Backup completed: $(numfmt --to=iec $BACKUP_SIZE)"

# Verify backup integrity
if ! tar -tzf "$BACKUP_FILE" >/dev/null 2>&1; then
    die "Backup verification failed"
fi

log "Backup verified: $BACKUP_FILE"

# ============================================================================
# CREATE SHARED RUNTIME DIRECTORY
# ============================================================================

log "=== CREATING SHARED RUNTIME DIRECTORY ==="

mkdir -p "$SHARED_DIR"/{config,data,logs,backups}

log "Moving runtime directories to shared (data preservation)..."

# Move config (encrypted tokens, settings)
if [[ -d "$APP_DIR/config" ]]; then
    log "  Moving config..."
    cp -a "$APP_DIR/config" "$SHARED_DIR/"
    # Keep original until verified
fi

# Move data (SQLite database with WAL/SHM files)
if [[ -d "$APP_DIR/data" ]]; then
    log "  Moving data..."
    cp -a "$APP_DIR/data" "$SHARED_DIR/"

    # Verify SQLite database integrity
    if [[ -f "$SHARED_DIR/data/relay-manager.db" ]]; then
        if sqlite3 "$SHARED_DIR/data/relay-manager.db" "PRAGMA integrity_check;" | grep -q "ok"; then
            log "  SQLite integrity check: OK"
        else
            die "SQLite integrity check failed after copy"
        fi
    fi
fi

# Move logs
if [[ -d "$APP_DIR/logs" ]]; then
    log "  Moving logs..."
    cp -a "$APP_DIR/logs" "$SHARED_DIR/"
fi

# Move backups if exists
if [[ -d "$APP_DIR/backups" ]]; then
    log "  Moving backups..."
    cp -a "$APP_DIR/backups" "$SHARED_DIR/"
fi

# Copy venv to shared (deployment will use this)
if [[ -d "$APP_DIR/venv" ]]; then
    log "  Copying venv..."
    cp -a "$APP_DIR/venv" "$SHARED_DIR/"
fi

# Set correct ownership
chown -R relay:relay "$SHARED_DIR"
chmod 750 "$SHARED_DIR"
chmod 700 "$SHARED_DIR/config"  # Sensitive data

log "Shared directory created and populated"

# ============================================================================
# CONVERT TO BLUE/GREEN STRUCTURE
# ============================================================================

log "=== CONVERTING TO BLUE/GREEN STRUCTURE ==="

VERSIONED_DIR="/opt/relay-manager-$CURRENT_VERSION"

# Check if versioned dir already exists
if [[ -e "$VERSIONED_DIR" ]]; then
    die "$VERSIONED_DIR already exists. Manual cleanup required."
fi

log "Renaming $APP_DIR to $VERSIONED_DIR..."
mv "$APP_DIR" "$VERSIONED_DIR"

# Remove original data directories (now in shared)
log "Removing original data directories from app (now in shared)..."
rm -rf "$VERSIONED_DIR/config" "$VERSIONED_DIR/data" "$VERSIONED_DIR/logs"

# Create symlinks pointing to shared
log "Creating symlinks to shared directories..."
ln -sf "$SHARED_DIR/config" "$VERSIONED_DIR/config"
ln -sf "$SHARED_DIR/data" "$VERSIONED_DIR/data"
ln -sf "$SHARED_DIR/logs" "$VERSIONED_DIR/logs"

# Create main symlink
log "Creating main symlink: $APP_DIR -> $VERSIONED_DIR"
ln -sf "$VERSIONED_DIR" "$APP_DIR"

# Create VERSION file if missing
if [[ ! -f "$VERSIONED_DIR/VERSION" ]]; then
    log "Creating VERSION file: $CURRENT_VERSION"
    echo "$CURRENT_VERSION" > "$VERSIONED_DIR/VERSION"
fi

# Verify symlink structure
if [[ ! -L "$APP_DIR" ]]; then
    die "Failed to create main symlink"
fi

if [[ $(readlink -f "$APP_DIR") != "$VERSIONED_DIR" ]]; then
    die "Symlink points to wrong target"
fi

log "Blue/green structure created successfully"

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

log "Creating restricted sudoers configuration..."
cat > "$SUDOERS_FILE" <<'EOF'
# Allow relay user to restart relay-manager service ONLY
# NO wildcards - fixed command only
relay ALL=(ALL) NOPASSWD: /bin/systemctl restart relay-manager.service
relay ALL=(ALL) NOPASSWD: /bin/systemctl status relay-manager.service
EOF

chmod 0440 "$SUDOERS_FILE"

# Validate sudoers syntax
if ! visudo -cf "$SUDOERS_FILE"; then
    rm -f "$SUDOERS_FILE"
    die "Invalid sudoers configuration"
fi

log "Sudoers configured (restricted to specific commands)"

# ============================================================================
# RESTART AND VERIFY
# ============================================================================

log "=== RESTARTING AND VERIFYING ==="

log "Starting relay-manager.service..."
systemctl start relay-manager.service

sleep 5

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
        warn "Version mismatch: expected $CURRENT_VERSION, got $VERSION_FROM_API"
    fi
else
    die "Health check failed: $HEALTH_RESPONSE"
fi

# ============================================================================
# SUMMARY
# ============================================================================

echo ""
log "=========================================="
log "MIGRATION COMPLETED SUCCESSFULLY"
log "=========================================="
echo ""
log "Structure:"
log "  Current:  $APP_DIR -> $VERSIONED_DIR"
log "  Shared:   $SHARED_DIR"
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
log "  2. Remove new structure: rm -rf $VERSIONED_DIR $APP_DIR $SHARED_DIR"
log "  3. Restore backup: tar -xzf $BACKUP_FILE -C /opt"
log "  4. Start service: systemctl start relay-manager"
echo ""
log "Migration log: $MIGRATION_LOG"
