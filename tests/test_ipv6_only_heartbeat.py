from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys

import pytest

from app import ip_change_service
from staging_runtime import load_panel, prepare_runtime, seed_server


@pytest.fixture
def panel_env(tmp_path):
    prepare_runtime(tmp_path)
    panel = load_panel(tmp_path)
    return panel, seed_server(panel)


def _heartbeat(panel, uuid, token, **fields):
    payload = {"server_uuid": uuid}
    payload.update(fields)
    return panel.app.test_client().post(
        "/api/v1/heartbeat", json=payload,
        headers={"Authorization": f"Bearer {token}"},
    )


def _row(panel, server_id):
    with closing(panel.db()) as conn:
        return conn.execute("SELECT * FROM servers WHERE id=?", (server_id,)).fetchone()


def test_ipv4_only_heartbeat_preserves_ipv6(panel_env):
    panel, (server_id, uuid, token) = panel_env
    response = _heartbeat(panel, uuid, token, ip="198.51.100.10", ipv6="")
    assert response.status_code == 200
    row = _row(panel, server_id)
    assert row["current_ip"] == "198.51.100.10"
    assert row["current_ipv6"] == "2001:db8:1::11"
    assert row["status"] == "ONLINE"


def test_ipv6_only_heartbeat_is_online(panel_env):
    panel, (server_id, uuid, token) = panel_env
    with closing(panel.db()) as conn, conn:
        conn.execute("UPDATE servers SET current_ip=NULL WHERE id=?", (server_id,))
    response = _heartbeat(panel, uuid, token, ip="", ipv6="2001:db8:2::22")
    assert response.status_code == 200
    row = _row(panel, server_id)
    assert row["current_ip"] is None
    assert row["current_ipv6"] == "2001:db8:2::22"
    assert row["status"] == "ONLINE"


def test_dual_stack_heartbeat_updates_both_families(panel_env):
    panel, (server_id, uuid, token) = panel_env
    response = _heartbeat(panel, uuid, token, ip="198.51.100.12", ipv6="2001:db8:3::33")
    assert response.status_code == 200
    row = _row(panel, server_id)
    assert row["current_ip"] == "198.51.100.12"
    assert row["current_ipv6"] == "2001:db8:3::33"


def test_heartbeat_rejects_missing_both_addresses(panel_env):
    panel, (_, uuid, token) = panel_env
    response = _heartbeat(panel, uuid, token, ip="", ipv6="")
    assert response.status_code == 400
    assert response.get_json()["error"] == "ip or ipv6 required"


def test_ipv6_only_heartbeat_preserves_existing_ipv4_on_partial_discovery(panel_env):
    panel, (server_id, uuid, token) = panel_env
    response = _heartbeat(panel, uuid, token, ip="", ipv6="2001:db8:4::44")
    assert response.status_code == 200
    row = _row(panel, server_id)
    assert row["current_ip"] == "203.0.113.11"
    assert row["current_ipv6"] == "2001:db8:4::44"
    assert row["status"] == "ONLINE"


def test_legacy_agent_ipv6_in_ip_is_normalized_without_fake_ipv4(panel_env):
    panel, (server_id, uuid, token) = panel_env
    response = _heartbeat(panel, uuid, token, ip="2001:db8:5::55", ipv6="")
    assert response.status_code == 200
    row = _row(panel, server_id)
    assert row["current_ip"] == "203.0.113.11"
    assert row["current_ipv6"] == "2001:db8:5::55"


def _insert_pool(panel, pool_id, family):
    with closing(panel.db()) as conn, conn:
        conn.execute(
            """INSERT INTO dns_pools(
                id,name,source_group,enabled,control_enabled,dns_family,created_at,updated_at
            ) VALUES(?,?,?,1,1,?,?,?)""",
            (pool_id, f"pool{pool_id}.example.test", "Default", family,
             panel.utcnow(), panel.utcnow()),
        )
        return conn.execute("SELECT * FROM dns_pools WHERE id=?", (pool_id,)).fetchone()


def test_ipv6_only_is_eligible_for_aaaa_and_rejected_by_a(panel_env):
    panel, (server_id, _, _) = panel_env
    with closing(panel.db()) as conn, conn:
        conn.execute("UPDATE servers SET current_ip=NULL,dns_family='AAAA' WHERE id=?", (server_id,))
        server = conn.execute("SELECT * FROM servers WHERE id=?", (server_id,)).fetchone()
    cfg = panel.load_settings()
    aaaa = _insert_pool(panel, 1, "AAAA")
    pool_a = _insert_pool(panel, 2, "A")
    ok, reason = panel._pool_server_eligible(server, aaaa, cfg, enforce_traffic=False)
    assert (ok, reason) == (True, "OK")
    ok, reason = panel._pool_server_eligible(server, pool_a, cfg, enforce_traffic=False)
    assert not ok
    assert reason == "FAMILY_MISMATCH"


def test_china_check_ipv6_config_and_report_use_ipv6_state(panel_env, monkeypatch):
    panel, (server_id, uuid, token) = panel_env
    with closing(panel.db()) as conn, conn:
        conn.execute("UPDATE servers SET current_ip=NULL,dns_family='AAAA' WHERE id=?", (server_id,))
        conn.execute("UPDATE vps_groups SET pool_dns_family_managed=1,pool_dns_family='AAAA' WHERE name='Default'")
    cfg = panel.load_settings()
    cfg.update(
        china_target_pool_enabled=True,
        china_target_pool_v4="198.51.100.1|443",
        china_target_pool_v6="2001:db8::1|443",
        china_target_fail_threshold=1,
        china_target_recover_threshold=1,
    )
    monkeypatch.setattr(panel, "load_settings", lambda: cfg)
    client = panel.app.test_client()
    headers = {"Authorization": f"Bearer {token}"}
    config = client.get(f"/api/v1/china-target/config?server_uuid={uuid}", headers=headers)
    assert config.status_code == 200
    body = config.get_json()
    assert body["ipv4_enabled"] is False
    assert body["ipv6_enabled"] is True
    assert body["targets_v6"] == [{"ip": "2001:db8::1", "port": 443}]

    report = client.post(
        "/api/v1/china-target/report",
        headers=headers,
        json={"server_uuid": uuid, "family": "ipv6", "reachable": False},
    )
    assert report.status_code == 200
    assert report.get_json()["status"] == "BLOCKED"
    row = _row(panel, server_id)
    assert row["china_outbound_status_v6"] == "BLOCKED"
    assert row["china_outbound_status"] != "BLOCKED"


def test_ipv6_only_cannot_request_ipv4_auto_change(panel_env):
    panel, (server_id, _, _) = panel_env
    with closing(panel.db()) as conn, conn:
        conn.execute(
            """UPDATE servers SET current_ip=NULL,ip_change_provider='lala.gg',
                ip_change_token_enc=?,ip_change_status='IDLE' WHERE id=?""",
            (panel.encrypt_text("fixture-token"), server_id),
        )
        row = conn.execute("SELECT * FROM servers WHERE id=?", (server_id,)).fetchone()
    problem = ip_change_service.request_problem(row, datetime.now(timezone.utc))
    assert problem == "VPS chưa báo IPv4 hiện tại."


def test_agent_source_sends_ipv6_only_heartbeat():
    source = (Path(__file__).resolve().parents[1] / "app/main.py").read_text(encoding="utf-8")
    assert 'if cached_ip or cached_ipv6:' in source
    assert '"ip or ipv6 required"' in source
