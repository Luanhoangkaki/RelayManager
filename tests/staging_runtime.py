"""Local panel fixture used by HTTP, restart and migration regression tests."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import secrets
import sqlite3
import sys
from types import ModuleType
from unittest.mock import patch

from requests import Response
from werkzeug.security import generate_password_hash

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))  # Also used by fresh Python processes started in tests/.
from app import ip_change_service, update_panel


def prepare_runtime(runtime, source=ROOT, *, checks=False):
    config = runtime / "config"
    config.mkdir(parents=True)
    (runtime / "data").mkdir()
    with closing(sqlite3.connect(runtime / "data/relay.db")) as conn:
        conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
    (runtime / "VERSION").write_bytes((source / "VERSION").read_bytes())
    password = secrets.token_urlsafe(24)
    for name in ("session-secret", "api-token", "probe-token"):
        (config / name).write_text(secrets.token_urlsafe(32), encoding="utf-8")
    (config / "admin-password.hash").write_text(generate_password_hash(password), encoding="utf-8")
    settings = dict(panel_url="http://127.0.0.1", china_probe_enabled=checks, china_target_pool_enabled=False,
                    china_probe_fail_threshold=1, traffic_data_check_enabled=True)
    (config / "system-settings.json").write_text(json.dumps(settings), encoding="utf-8")
    return password


def load_panel(runtime, source=ROOT):
    path = source / "app/main.py"
    code = path.read_text(encoding="utf-8")
    path_setting = 'APP_DIR = "/opt/relay-manager"'
    assert code.count(path_setting) == 1
    code = code.replace(path_setting, f"APP_DIR = {str(runtime)!r}")
    panel = ModuleType("app._staging_" + secrets.token_hex(8))
    panel.__file__, panel.__package__ = str(path), "app"
    sys.modules[panel.__name__] = panel
    with patch.dict(os.environ, RELAY_UPDATE_DISABLE_AUTOCHECK="1"), patch.dict(
            update_panel._config, shared_dir=str(runtime / "shared")):
        exec(compile(code, str(path), "exec"), panel.__dict__)
    panel.app.template_folder = str(source / "templates")
    panel.app.static_folder = str(source / "static")
    panel.app.testing = True
    return panel


def seed_server(panel, name="Relay SG 01", ip="203.0.113.11", family="A", local="SG", *, server_uuid=None):
    token = secrets.token_urlsafe(24)
    uuid = server_uuid or secrets.token_hex(16)
    now = panel.utcnow()
    with closing(panel.db()) as conn, conn:
        conn.execute("UPDATE vps_groups SET traffic_limit_gb=1500 WHERE name='Default' AND traffic_limit_gb IS NULL")
        result = conn.execute("""INSERT INTO servers(server_uuid,name,current_ip,current_ipv6,
            status,last_seen,created_at,updated_at,agent_token_hash,local_code,local_source,actual_location_code,
            group_name,dns_family,china_check_enabled,ssh_auth_type,traffic_month_bytes,traffic_limit_override_gb,
            resource_cpu_pct,resource_ram_used_bytes,resource_ram_total_bytes,resource_disk_used_bytes,
            resource_disk_total_bytes,resource_updated_at)
            VALUES (?,?,?,'2001:db8:1::11','ONLINE',?,?,?,?,?,'manual',?,'Default',?,1,'none',
                    734439407616,1500,24,1288490188,4294967296,12068841562,42949672960,?)""",
                              (uuid, name, ip, now, now, now, hashlib.sha256(token.encode()).hexdigest(),
                               local, local, family, now))
    return result.lastrowid, uuid, token


def mock_response(status=200, body=None, headers=None):
    response = Response()
    response.status_code = status
    response._content = json.dumps(body).encode()
    response.headers.update(headers or {})
    return response
