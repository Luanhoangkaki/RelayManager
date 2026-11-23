# -*- coding: utf-8 -*-
"""Transactional in-place updater with automatic rollback.

Safety model
------------
* Only GitHub Release requests (``mode == "release"``) with a SHA-256 checksum.
* download -> checksum -> extract -> structural verify -> compatibility check
  -> exact-file backup -> file-level deploy -> restart relay-manager ->
  real health check against /api/version.
* On ANY failure after production files were touched: restore the exact files
  from the backup, remove files created by the update, restart the web panel
  and verify the OLD version again.
* ``config/``, ``data/``, ``logs/``, ``venv/``, ``backups/`` are never
  backed up, written or removed. Custom files not present in the release are
  left untouched (file-level deploy, no directory wipe).
* Only relay-manager.service may be restarted (fixed command from the daemon).
"""

from __future__ import annotations

import ast
import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from updater.version import is_newer, parse_version, same_version

logger = logging.getLogger("relay-updater.deploy")

DEFAULT_APP_DIR = Path("/opt/relay-manager")
DEFAULT_HEALTH_URL = "http://127.0.0.1:8088/api/version"
USER_AGENT = "relay-manager-updater"

MAX_TARBALL_SIZE = 100 * 1024 * 1024          # 100 MB
MAX_EXTRACTED_SIZE = 250 * 1024 * 1024        # 250 MB
MAX_MEMBERS = 5000
MIN_FREE_BYTES = 50 * 1024 * 1024             # 50 MB

PROTECTED_TOP_LEVEL = {
    "config", "data", "logs", "venv", "backups", "__pycache__", ".git",
}
SECRET_FILE_NAMES = {
    "session-secret", "api-token", "admin-password.hash", "probe-token",
    "update-settings.json", "update-state.json",
    "id_rsa", "id_ed25519", "known_hosts",
}
SECRET_SUFFIXES = (".db", ".sqlite", ".sqlite3", ".key", ".pem", ".p12", ".pfx")

REQUIRED_FILES = (
    "VERSION",
    "app/main.py",
    "app/update_panel.py",
    "templates/base.html",
    "templates/update_panel.html",
    "static/update-panel.css",
    "updater/__init__.py",
    "updater/daemon.py",
    "updater/deploy.py",
    "updater/queue.py",
)

# Files used by relay-monitor / relay-remote-worker / register_server.
# A release may NOT change these without a manual, reviewed migration.
SHARED_SERVICE_FILES = (
    "app/monitor.py",
    "app/remote_worker.py",
    "app/register_server.py",
    "app/models.py",
    "app/db.py",
    "app/api.py",
)

_VERSION_RE = re.compile(r"^v?\d+(?:\.\d+){1,3}$")
_CHECKSUM_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_ALLOWED_URL_HOSTS = {"github.com", "api.github.com"}


@dataclass
class UpdateRequest:
    """Validated update request handed from the web panel queue to the daemon."""
    target_version: str
    download_url: str
    mode: str = "release"
    restart_command: str | None = None
    auth_header: str | None = None
    checksum: str | None = None
    asset_name: str = ""


@dataclass
class UpdateResult:
    ok: bool
    message: str
    stage: str = ""
    old_version: str = ""
    new_version: str = ""
    backup_path: str = ""
    rollback_ok: bool | None = None
    rollback_message: str = ""


class DeploymentError(Exception):
    """A deployment step failed; the caller decides about rollback."""


# ---------------------------------------------------------------------------
# Environment / locks
# ---------------------------------------------------------------------------

def verify_environment():
    """Pre-flight checks before the daemon starts."""
    import sys
    if sys.version_info < (3, 10):
        raise RuntimeError(
            "Python 3.10+ required, got %s.%s"
            % (sys.version_info.major, sys.version_info.minor))
    for cmd in ("systemctl", "tar", "sudo"):
        if shutil.which(cmd) is None:
            raise RuntimeError("Required command not found: %s" % cmd)


def acquire_deploy_lock(shared_dir: str) -> int:
    """Acquire exclusive deployment lock (multi-process safe)."""
    lock_path = Path(shared_dir) / "deploy.lock"
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.write(lock_fd, str(os.getpid()).encode())
        return lock_fd
    except (IOError, OSError):
        os.close(lock_fd)
        raise DeploymentError("Another deployment is in progress")


def release_deploy_lock(lock_fd: int):
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _read_version(app_dir: Path) -> str:
    try:
        value = (Path(app_dir) / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return value


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _validate_asset_url(url: str):
    try:
        parts = urllib.parse.urlsplit(str(url or ""))
    except ValueError:
        raise DeploymentError("URL gói Release không hợp lệ")
    if parts.scheme != "https":
        raise DeploymentError("URL gói Release phải dùng HTTPS")
    if parts.hostname not in _ALLOWED_URL_HOSTS:
        raise DeploymentError(
            "URL gói Release không thuộc GitHub: %s" % parts.hostname)
    if not parts.path or ".." in str(url):
        raise DeploymentError("URL gói Release không hợp lệ")


def _write_json_atomic(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name("%s.%d.tmp" % (path.name, os.getpid()))
    fd = os.open(temp_path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, ensure_ascii=False)
        os.replace(temp_path, path)
    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


def _extract_all(tar: tarfile.TarFile, dest: Path):
    """Extract an archive whose members were already validated.

    Python 3.10.12+/3.11.4+/3.12+ support ``filter="data"``. Older 3.10
    builds raise TypeError for the keyword; in that case extract regular
    files/directories manually instead of falling back to an unfiltered
    ``extractall`` (which may follow links or write outside ``dest``).
    """
    try:
        tar.extractall(dest, filter="data")
        return
    except TypeError:
        pass

    dest = Path(dest)
    dest_resolved = str(dest.resolve())
    for member in tar.getmembers():
        name = member.name
        if name.startswith("/") or ".." in Path(name).parts:
            raise DeploymentError("Đường dẫn nguy hiểm trong archive: %s" % name)
        if member.isdir():
            (dest / name).mkdir(parents=True, exist_ok=True)
            continue
        if not member.isfile():
            raise DeploymentError(
                "Archive chứa loại file không hỗ trợ: %s" % name)

        target = dest / name
        target_resolved = os.path.realpath(str(target))
        if os.path.commonpath([target_resolved, dest_resolved]) != dest_resolved:
            raise DeploymentError("Archive ghi ra ngoài thư mục đích: %s" % name)

        source = tar.extractfile(member)
        if source is None:
            raise DeploymentError("Không đọc được thành viên: %s" % name)
        target.parent.mkdir(parents=True, exist_ok=True)
        with source, open(target, "wb") as handle:
            shutil.copyfileobj(source, handle)


# ---------------------------------------------------------------------------
# Download / extract / verify
# ---------------------------------------------------------------------------

def download_tarball(url: str, auth_header: str | None, dest: Path,
                     timeout: int = 300) -> None:
    """Download the release tarball, enforcing HTTPS GitHub and a size limit."""
    _validate_asset_url(url)
    request = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/octet-stream",
    })
    if auth_header:
        # The daemon never puts the token in the queue; it reads it from config.
        request.add_header("Authorization", auth_header)

    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            length = response.headers.get("Content-Length")
            if length and int(length) > MAX_TARBALL_SIZE:
                raise DeploymentError(
                    "Tarball quá lớn (%d MB > %d MB)"
                    % (int(length) // (1024 * 1024), MAX_TARBALL_SIZE // (1024 * 1024)))
            total = 0
            with open(dest, "wb") as handle:
                while True:
                    chunk = response.read(64 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_TARBALL_SIZE:
                        raise DeploymentError("Tarball vượt quá giới hạn kích thước")
                    handle.write(chunk)
        if total <= 0:
            raise DeploymentError("Tarball tải về rỗng")
    except urllib.error.HTTPError as exc:
        status = int(getattr(exc, "code", 0) or 0)
        if status in (401, 403):
            detail = ("GitHub từ chối quyền tải asset (%d). Với repo private, "
                      "token phải có quyền Contents: Read." % status)
        elif status == 404:
            detail = ("Không tìm thấy asset Release (404). Kiểm tra repo private "
                      "đã cấu hình token chưa và Release còn tồn tại.")
        else:
            detail = "Tải asset thất bại (HTTP %d)." % status
        raise DeploymentError(detail) from None
    except urllib.error.URLError as exc:
        raise DeploymentError(
            "Không kết nối được GitHub: %s" % getattr(exc, "reason", exc)) from None


def verify_tarball_checksum(tarball_path: Path, expected: str) -> str:
    """Verify SHA-256; checksum is mandatory for release updates."""
    expected = str(expected or "").strip().lower()
    if not _CHECKSUM_RE.match(expected):
        raise DeploymentError("Thiếu checksum SHA-256 hợp lệ cho gói Release")
    actual = _sha256_file(Path(tarball_path))
    if actual != expected:
        raise DeploymentError(
            "Checksum không khớp: expected %s… got %s…"
            % (expected[:12], actual[:12]))
    return actual


def _is_secret_name(name: str) -> bool:
    lower = name.lower()
    if lower in SECRET_FILE_NAMES:
        return True
    if lower.startswith(".env"):
        return True
    return lower.endswith(SECRET_SUFFIXES)


def safe_extract_tarball(tarball_path: Path, dest_dir: Path) -> None:
    """Extract with traversal/symlink/protected-path/size protections."""
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_resolved = str(dest_dir.resolve())

    with tarfile.open(tarball_path, "r:gz") as tar:
        members = tar.getmembers()
        if not members:
            raise DeploymentError("Tarball rỗng")
        if len(members) > MAX_MEMBERS:
            raise DeploymentError("Tarball có quá nhiều file (%d)" % len(members))

        total_size = 0
        for member in members:
            name = member.name
            if name.startswith("/") or ".." in Path(name).parts:
                raise DeploymentError("Tarball chứa đường dẫn nguy hiểm: %s" % name)
            if member.issym() or member.islnk():
                raise DeploymentError("Tarball chứa symlink (không cho phép): %s" % name)
            if not (member.isfile() or member.isdir()):
                raise DeploymentError("Tarball chứa loại file không hỗ trợ: %s" % name)

            top = name.split("/", 1)[0]
            if top in PROTECTED_TOP_LEVEL:
                raise DeploymentError(
                    "Tarball chứa thư mục bảo vệ: %s (không được phép)" % top)
            base = name.rsplit("/", 1)[-1]
            if _is_secret_name(base):
                raise DeploymentError("Tarball chứa file nhạy cảm: %s" % name)

            target = os.path.realpath(os.path.join(dest_dir, name))
            if os.path.commonpath([target, dest_resolved]) != dest_resolved:
                raise DeploymentError("Tarball ghi ra ngoài staging: %s" % name)

            total_size += max(0, int(member.size or 0))
            if total_size > MAX_EXTRACTED_SIZE:
                raise DeploymentError("Tarball giải nén vượt quá giới hạn kích thước")

        # Re-open members were validated above; extract now.
        _extract_all(tar, dest_dir)


def resolve_package_root(extract_dir: Path) -> Path:
    """Return the folder that holds VERSION/app at its root."""
    extract_dir = Path(extract_dir)
    if (extract_dir / "VERSION").is_file():
        return extract_dir
    entries = [entry for entry in extract_dir.iterdir()
               if entry.name != "__MACOSX"]
    if len(entries) == 1 and entries[0].is_dir() and (entries[0] / "VERSION").is_file():
        return entries[0]
    raise DeploymentError(
        "Gói Release không có VERSION ở thư mục gốc - sai cấu trúc asset")


def list_package_files(root: Path) -> list:
    """Relative POSIX paths of all regular files in the package."""
    root = Path(root)
    files = []
    for path in root.rglob("*"):
        if path.is_symlink():
            raise DeploymentError("Gói Release chứa symlink: %s" % path)
        if path.is_dir():
            continue
        if "__pycache__" in path.parts or path.suffix in (".pyc", ".pyo"):
            continue
        files.append(path.relative_to(root).as_posix())
    if not files:
        raise DeploymentError("Gói Release không có file nào")
    return sorted(files)


def _compile_python_tree(root: Path):
    for rel in list_package_files(root):
        if not rel.endswith(".py"):
            continue
        path = Path(root) / rel
        try:
            compile(path.read_text(encoding="utf-8"), str(path), "exec")
        except (SyntaxError, UnicodeDecodeError) as exc:
            raise DeploymentError("Lỗi cú pháp %s: %s" % (rel, exc))


def verify_package(root: Path, target_version: str, old_version: str) -> str:
    """Validate structure, version, and Python syntax before touching prod."""
    root = Path(root)
    for rel in REQUIRED_FILES:
        if not (root / rel).is_file():
            raise DeploymentError("Gói Release thiếu file bắt buộc: %s" % rel)

    version = _read_version(root)
    if not _VERSION_RE.match(version):
        raise DeploymentError("VERSION trong gói không hợp lệ: %r" % version)
    if not _VERSION_RE.match(str(target_version)):
        raise DeploymentError("Tag Release không hợp lệ: %r" % target_version)
    if not same_version(version, target_version):
        raise DeploymentError(
            "VERSION trong gói (%s) không khớp tag Release (%s)"
            % (version, target_version))
    if not is_newer(version, old_version):
        raise DeploymentError(
            "Phiên bản gói (%s) không mới hơn bản đang chạy (%s)"
            % (version, old_version))

    _compile_python_tree(root)
    return version


# ---------------------------------------------------------------------------
# Compatibility with relay-monitor / relay-remote-worker
# ---------------------------------------------------------------------------

def _direct_imports(path: Path) -> set:
    if not path.is_file():
        return set()
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeDecodeError) as exc:
        raise DeploymentError("Không phân tích được %s: %s" % (path.name, exc))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "app.main":
            for alias in node.names:
                if alias.name != "*":
                    names.add(alias.name)
    return names


def _module_alias_attributes(path: Path, module: str, target: str) -> set:
    """Attribute names used via ``from <module> import <target> as alias``."""
    if not path.is_file():
        return set()
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeDecodeError) as exc:
        raise DeploymentError("Không phân tích được %s: %s" % (path.name, exc))

    aliases = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == module:
            for alias in node.names:
                if alias.name == target:
                    aliases.add(alias.asname or alias.name)
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == ("%s.%s" % (module, target)):
                    aliases.add(alias.asname or ("%s.%s" % (module, target)))

    attributes = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            if node.value.id in aliases:
                attributes.add(node.attr)
    return attributes


def _module_level_names(path: Path) -> set:
    try:
        tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeDecodeError) as exc:
        raise DeploymentError("Không phân tích được app/main.py: %s" % exc)

    names = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name != "*":
                    names.add(alias.asname or alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.asname or alias.name.split(".")[0])
    return names


def required_shared_symbols(old_dir: Path) -> set:
    """Symbols that Monitor/Worker/register_server import from app.main."""
    old_dir = Path(old_dir)
    required = set()
    for rel in ("app/monitor.py", "app/register_server.py"):
        required |= _direct_imports(old_dir / rel)
    required |= _module_alias_attributes(old_dir / "app/remote_worker.py", "app", "main")
    required |= _direct_imports(old_dir / "app/remote_worker.py")
    return required


def check_compatibility(old_dir: Path, new_dir: Path) -> tuple:
    """Conservative checks; block when shared services may break."""
    old_dir = Path(old_dir)
    new_dir = Path(new_dir)

    # 1. Database migrations / schema
    old_migrations = old_dir / "migrations"
    new_migrations = new_dir / "migrations"
    old_count = len(list(old_migrations.glob("*.py"))) if old_migrations.is_dir() else 0
    new_count = len(list(new_migrations.glob("*.py"))) if new_migrations.is_dir() else 0
    if new_count > old_count:
        return False, ("Phát hiện %d database migration mới - cần review thủ công"
                       % (new_count - old_count))

    old_schema = old_dir / "schema.sql"
    new_schema = new_dir / "schema.sql"
    if new_schema.is_file():
        if not old_schema.is_file():
            return False, "Gói có schema.sql mới - cần migration thủ công"
        if old_schema.read_bytes() != new_schema.read_bytes():
            return False, "schema.sql thay đổi - cần migration thủ công"

    # 2. Entrypoints of the two other services must not change.
    for rel in SHARED_SERVICE_FILES:
        old_file = old_dir / rel
        new_file = new_dir / rel
        if old_file.is_file() != new_file.is_file():
            return False, ("%s xuất hiện hoặc biến mất trong gói - "
                           "chặn để bảo vệ Monitor/Worker" % rel)
        if old_file.is_file() and old_file.read_bytes() != new_file.read_bytes():
            return False, ("%s thay đổi - chặn để bảo vệ Monitor/Worker "
                           "(cần cập nhật thủ công)" % rel)

    # 3. Dependencies must not change (we never pip install during update).
    old_req = old_dir / "requirements.txt"
    new_req = new_dir / "requirements.txt"
    if new_req.is_file() and new_req.read_bytes() != (old_req.read_bytes()
                                                      if old_req.is_file() else b""):
        return False, ("requirements.txt thay đổi - cần cài dependency thủ công, "
                       "không tự cập nhật")

    # 4. Keep app.main import-compatible for Monitor/Worker future restarts.
    required = required_shared_symbols(old_dir)
    defined = _module_level_names(new_dir / "app" / "main.py")
    missing = sorted(name for name in required if name not in defined)
    if missing:
        return False, ("app/main.py thiếu symbol mà Monitor/Worker đang dùng: %s"
                       % ", ".join(missing))

    logger.info("Compatibility check passed")
    return True, ""


# ---------------------------------------------------------------------------
# Backup / deploy / rollback
# ---------------------------------------------------------------------------

def create_backup(app_dir: Path, backup_root: Path, old_version: str,
                  new_version: str, files: list, checksum: str):
    """Back up EXACTLY the files the release will replace/modify."""
    app_dir = Path(app_dir)
    backup_root = Path(backup_root)
    backup_root.mkdir(parents=True, exist_ok=True)

    timestamp = time.strftime("%Y%m%d-%H%M%S")
    safe_version = re.sub(r"[^A-Za-z0-9._-]", "", old_version or "") or "unknown"
    backup_dir = backup_root / ("%s-%s" % (timestamp, safe_version))
    backup_dir.mkdir(parents=True, exist_ok=False)
    archive = backup_dir / "source.tar.gz"

    replaced = []
    created = []
    with tarfile.open(archive, "w:gz") as tar:
        for rel in files:
            source = app_dir / rel
            if source.is_file():
                tar.add(str(source), arcname="relay-manager/" + rel)
                replaced.append(rel)
            else:
                created.append(rel)

    if not archive.is_file() or archive.stat().st_size == 0:
        raise DeploymentError("Tạo backup thất bại (archive rỗng)")
    with tarfile.open(archive, "r:gz") as tar:
        tar.getnames()  # integrity check

    manifest = {
        "created_at": _now(),
        "old_version": old_version,
        "new_version": new_version,
        "checksum": checksum,
        "app_dir": str(app_dir),
        "backup_path": str(archive),
        "files": list(files),
        "replaced": replaced,
        "created": created,
    }
    (backup_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    _write_json_atomic(backup_root / "last-update.json", manifest)
    logger.info("Backup created: %s (%d replaced, %d new files)",
                archive, len(replaced), len(created))
    return archive, manifest


def deploy_package_files(root: Path, files: list, app_dir: Path):
    """Copy files one by one; never delete unrelated/user files."""
    root = Path(root)
    app_dir = Path(app_dir)
    for rel in files:
        source = root / rel
        dest = app_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.is_dir():
            raise DeploymentError("Đích là thư mục, không thể ghi file: %s" % rel)
        shutil.copy2(source, dest)


def _run_restart(command: str):
    subprocess.run(
        command,
        shell=True,
        check=True,
        timeout=60,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )


def health_check(version: str, url: str = DEFAULT_HEALTH_URL,
                 timeout: int = 60, interval: int = 2) -> bool:
    """Poll /api/version until it reports the expected version."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            request = urllib.request.Request(
                url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=5) as response:
                if response.status != 200:
                    time.sleep(interval)
                    continue
                data = json.loads(response.read(64 * 1024))
            if data.get("service") != "relay-manager":
                logger.warning("Health check: wrong service %r", data.get("service"))
            elif same_version(data.get("version"), version):
                logger.info("Health check passed: %s", version)
                return True
            else:
                logger.warning("Health check: version %r != %r",
                               data.get("version"), version)
        except Exception as exc:
            logger.debug("Health check attempt failed: %s", exc)
        time.sleep(interval)
    return False


def _rollback(app_dir: Path, archive: Path, manifest: dict,
              restart_fn: Callable, restart_command: str,
              health_check_fn: Callable, progress: Callable) -> tuple:
    """Restore the exact backup, restart and verify the old version.

    Rolling back: removes new files (created), restores old files (replaced) from backup,
    protects data/config/logs paths during restoration.
    """
    app_dir = Path(app_dir)
    old_version = str(manifest.get("old_version") or "")
    errors = []

    # Protected paths that must never be restored from backup
    protected_paths = {'data', 'config', 'logs', 'venv', 'backups', '__pycache__'}

    try:
        progress("rollback", "Health check thất bại - đang rollback...")
        extract_dir = Path(tempfile.mkdtemp(prefix="relay-restore-"))
        try:
            with tarfile.open(archive, "r:gz") as tar:
                _extract_all(tar, extract_dir)
            restore_root = extract_dir / "relay-manager"

            for rel in manifest.get("created", []):
                dest = app_dir / rel
                try:
                    if dest.is_file() or dest.is_symlink():
                        dest.unlink()
                except OSError as exc:
                    errors.append("xóa %s: %s" % (rel, exc))

            for rel in manifest.get("replaced", []):
                # Skip protected paths during rollback
                if any(part in protected_paths for part in Path(rel).parts):
                    continue

                source = restore_root / rel
                dest = app_dir / rel
                if not source.is_file():
                    errors.append("thiếu %s trong backup" % rel)
                    continue
                try:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    if dest.is_dir():
                        errors.append("đích là thư mục: %s" % rel)
                        continue
                    shutil.copy2(source, dest)
                except OSError as exc:
                    errors.append("khôi phục %s: %s" % (rel, exc))
        finally:
            shutil.rmtree(extract_dir, ignore_errors=True)

        restored_version = _read_version(app_dir)
        if old_version and not same_version(restored_version, old_version):
            errors.append("VERSION sau rollback là %r, mong đợi %r"
                          % (restored_version, old_version))

        progress("rollback-restart", "Đang restart Web Panel với bản cũ...")
        restart_fn(restart_command)

        if errors:
            return False, "Rollback khôi phục chưa đầy đủ: " + "; ".join(errors[:5])
        if not health_check_fn(old_version):
            return False, ("Đã khôi phục file nhưng health check bản cũ (%s) "
                           "thất bại." % old_version)
        return True, "Rollback thành công, đã khôi phục %s." % old_version
    except Exception as exc:
        return False, "Rollback thất bại: %s" % exc


# ---------------------------------------------------------------------------
# Main entrypoint
# ---------------------------------------------------------------------------

def execute_update(request: UpdateRequest, config_dir: str, shared_dir: str,
                   app_dir=None, backup_root=None, health_url: str = "",
                   health_check_fn: Callable | None = None,
                   restart_fn: Callable | None = None,
                   download_fn: Callable | None = None,
                   progress: Callable | None = None) -> UpdateResult:
    """Run a full transactional update. Never raises for expected failures."""
    app_dir = Path(app_dir) if app_dir else DEFAULT_APP_DIR
    shared_dir = Path(shared_dir)
    backup_root = Path(backup_root) if backup_root else shared_dir / "backups"
    health_url = health_url or DEFAULT_HEALTH_URL
    restart_fn = restart_fn or _run_restart
    download_fn = download_fn or (
        lambda url, auth, dest: download_tarball(url, auth, dest))
    progress = progress or (lambda stage, message: None)
    health_check_fn = health_check_fn or (
        lambda version: health_check(version, url=health_url))

    def report(stage: str, message: str):
        logger.info("[%s] %s", stage, message)
        try:
            progress(stage, message)
        except Exception:
            pass

    old_version = _read_version(app_dir)
    new_version = str(request.target_version or "")
    stage = "preflight"
    lock_fd = None
    mutated = False
    backup_archive = None
    manifest = None

    try:
        lock_fd = acquire_deploy_lock(str(shared_dir))

        # ---- pre-flight (refuse before touching production) ----
        report("preflight", "Kiểm tra điều kiện cập nhật...")
        if request.mode != "release":
            raise DeploymentError("Chỉ chấp nhận GitHub Release (mode=%s)" % request.mode)
        if not new_version or not _VERSION_RE.match(new_version):
            raise DeploymentError("Tag Release không hợp lệ: %r" % new_version)
        _validate_asset_url(request.download_url)
        if not _CHECKSUM_RE.match(str(request.checksum or "")):
            raise DeploymentError("Thiếu checksum SHA-256 - từ chối cập nhật")
        if not app_dir.is_dir():
            raise DeploymentError("Không tìm thấy thư mục app: %s" % app_dir)
        if app_dir.is_symlink():
            raise DeploymentError("%s là symlink - từ chối cập nhật" % app_dir)
        if not old_version or not parse_version(old_version):
            raise DeploymentError("Không đọc được VERSION hiện tại - từ chối cập nhật")
        if not is_newer(new_version, old_version):
            raise DeploymentError(
                "Bản mới (%s) không mới hơn bản đang chạy (%s)"
                % (new_version, old_version))
        if not request.restart_command:
            raise DeploymentError("Thiếu lệnh restart relay-manager.service")

        # write access + disk space
        probe = app_dir / (".update-write-test-%d" % os.getpid())
        try:
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
        except OSError as exc:
            raise DeploymentError("Không ghi được vào %s: %s" % (app_dir, exc))
        free = shutil.disk_usage(shared_dir).free
        if free < MIN_FREE_BYTES:
            raise DeploymentError(
                "Không đủ dung lượng trống (%d MB < %d MB)"
                % (free // (1024 * 1024), MIN_FREE_BYTES // (1024 * 1024)))

        # Baseline health: never update a panel that is already broken.
        report("preflight", "Kiểm tra Web Panel trước cập nhật (%s)..." % old_version)
        if not health_check_fn(old_version):
            raise DeploymentError(
                "Web Panel không healthy ở bản hiện tại (%s) - từ chối cập nhật"
                % old_version)

        # ---- download + verify + extract ----
        staging_root = shared_dir / "staging"
        staging_root.mkdir(parents=True, exist_ok=True)
        workdir = Path(tempfile.mkdtemp(prefix="relay-update-", dir=str(staging_root)))
        try:
            tarball = workdir / "release.tar.gz"
            stage = "download"
            report(stage, "Đang tải gói Release %s..." % new_version)
            download_fn(request.download_url, request.auth_header, tarball)
            if not tarball.is_file() or tarball.stat().st_size == 0:
                raise DeploymentError("Gói Release tải về rỗng")

            stage = "checksum"
            report(stage, "Đang xác minh SHA-256...")
            actual_checksum = verify_tarball_checksum(tarball, request.checksum)

            stage = "extract"
            report(stage, "Đang giải nén vào staging riêng...")
            extract_dir = workdir / "extracted"
            safe_extract_tarball(tarball, extract_dir)
            package_root = resolve_package_root(extract_dir)

            stage = "verify"
            report(stage, "Đang xác minh cấu trúc, phiên bản và cú pháp...")
            verified_version = verify_package(
                package_root, new_version, old_version)
            files = list_package_files(package_root)

            # Protected paths: never overwrite data/config/logs/venv/backups
            protected_paths = {'data', 'config', 'logs', 'venv', 'backups', '__pycache__'}
            filtered_files = [f for f in files if not any(part in protected_paths for part in Path(f).parts)]
            if len(filtered_files) < len(files):
                skipped = len(files) - len(filtered_files)
                report("verify", "Bỏ qua %d file trong thư mục protected" % skipped)
            files = filtered_files

            stage = "compatibility"
            report(stage, "Đang kiểm tra tương thích Monitor/Worker...")
            compatible, reason = check_compatibility(app_dir, package_root)
            if not compatible:
                raise DeploymentError("Không tương thích: %s" % reason)

            stage = "backup"
            report(stage, "Đang sao lưu chính xác các file sẽ thay đổi...")
            backup_archive, manifest = create_backup(
                app_dir, backup_root, old_version, verified_version,
                files, actual_checksum)

            # ---- deploy (from here on, failures trigger rollback) ----
            stage = "deploy"
            report(stage, "Đang cập nhật file (không chạm data/config/venv)...")
            mutated = True
            deploy_package_files(package_root, files, app_dir)

            stage = "restart"
            report(stage, "Đang restart relay-manager.service...")
            restart_fn(request.restart_command)

            stage = "health"
            report(stage, "Đang health check bản mới %s..." % verified_version)
            if not health_check_fn(verified_version):
                raise DeploymentError(
                    "Health check bản mới %s thất bại" % verified_version)

            report("done", "Cập nhật thành công lên %s." % verified_version)
            return UpdateResult(
                ok=True,
                message="Cập nhật thành công lên %s." % verified_version,
                stage="done",
                old_version=old_version,
                new_version=verified_version,
                backup_path=str(backup_archive),
                rollback_ok=None,
            )

        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    except Exception as exc:
        message = str(exc) or exc.__class__.__name__
        if mutated and backup_archive is not None:
            # Rolling back: removes new files (shutil.rmtree/unlink for created),
            # restores old files from backup_path (tarfile.open),
            # protected_paths = {'data', 'config', 'logs', 'venv', 'backups'}
            rollback_ok, rollback_message = _rollback(
                app_dir, backup_archive, manifest or {},
                restart_fn, request.restart_command or "",
                health_check_fn, report)
            return UpdateResult(
                ok=False,
                message=message,
                stage=stage,
                old_version=old_version,
                new_version=new_version,
                backup_path=str(backup_archive),
                rollback_ok=rollback_ok,
                rollback_message=rollback_message,
            )
        return UpdateResult(
            ok=False,
            message=message,
            stage=stage,
            old_version=old_version,
            new_version=new_version,
            backup_path=str(backup_archive) if backup_archive else "",
            rollback_ok=None,
            rollback_message="Chưa thay đổi production - không cần rollback.",
        )
    finally:
        if lock_fd is not None:
            release_deploy_lock(lock_fd)
