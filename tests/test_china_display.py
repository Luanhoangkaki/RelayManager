"""Exercise the three panel views against the same private SQLite fixture."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
from types import ModuleType

import pytest

from app import ip_change_service, update_panel


ROOT = Path(__file__).resolve().parents[1]
V4 = "192.0.2.5"
V6 = "2001:db8::5"


@pytest.fixture
def panel(tmp_path, monkeypatch):
    config = tmp_path / "config"
    config.mkdir()
    for key in ("session-secret", "api-token", "probe-token"):
        (config / key).write_text("fixture-" + key)
    (tmp_path / "data").mkdir()
    with closing(sqlite3.connect(tmp_path / "data/relay.db")) as conn:
        conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
    monkeypatch.setattr(ip_change_service, "wake_worker", lambda *_: None)
    monkeypatch.setattr(update_panel, "init_update_panel", lambda *a, **kw: None)
    path = ROOT / "app/main.py"
    code = path.read_text(encoding="utf-8").replace('APP_DIR = "/opt/relay-manager"', f"APP_DIR = {str(tmp_path)!r}")
    module = ModuleType("app._china_display_test")
    module.__file__ = str(path)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    exec(compile(code, str(path), "exec"), module.__dict__)
    module.app.template_folder = str(ROOT / "templates")
    module.app.config.update(TESTING=True, LOGIN_DISABLED=True)
    cfg = module.default_settings()
    cfg.update(china_target_pool_enabled=True, china_probe_enabled=False)
    monkeypatch.setattr(module, "load_settings", lambda: cfg)
    with closing(module.db()) as conn, conn:
        conn.execute("""INSERT INTO servers (id,server_uuid,name,current_ip,current_ipv6,status,last_seen,
                     created_at,updated_at,group_name,dns_family,china_check_enabled)
                     VALUES (1,'test','Test',?,?,'ONLINE',?,?,?,'Default','A',1)""",
                     (V4, V6, module.utcnow(), module.utcnow(), module.utcnow()))
        conn.execute("UPDATE vps_groups SET pool_dns_family_managed=1 WHERE name='Default'")
    return module


def update(panel, **fields):
    with closing(panel.db()) as conn, conn:
        conn.execute("UPDATE servers SET " + ", ".join(f"{key}=?" for key in fields) + " WHERE id=1",
                     tuple(fields.values()))


def evidence(panel, source, family, ip, at, state):
    with closing(panel.db()) as conn, conn:
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)",
                     (panel._china_evidence_key(1, family, source), json.dumps(dict(ip=ip, at=at, state=state))))


def check_views(panel, *, blocked, family, status):
    client = panel.app.test_client()
    pages = [client.get(path) for path in ("/ip-change", "/servers?filter=blocked", "/")]
    assert all(page.status_code == 200 for page in pages)
    ip_change, servers, dashboard = (page.get_data(as_text=True) for page in pages)
    assert f'data-china-status="{status}">{status}</span>' in ip_change
    assert f'data-kpi="blocked">{int(blocked)}</b>' in ip_change
    facets = ip_change.split('data-facets="', 1)[1].split('"', 1)[0].split()
    assert ("blocked" in facets) == blocked
    assert f'{family} · {status}"' in servers
    assert f'data-blocked="{int(blocked)}"' in servers
    assert f'<span>Bị chặn</span><strong class="orange">{int(blocked)}</strong>' in servers
    assert f'<small>Blocked / Lỗi</small><b>{int(blocked)}</b>' in dashboard


def test_outbound_only_then_probe_conflict_and_switches(panel):
    now = panel.utcnow()
    update(panel, china_outbound_status="OK", china_outbound_last_check=now, ip_change_outbound_ip=V4,
           china_status="BLOCKED", china_last_check=now)
    evidence(panel, "probe", "A", V4, now, "BLOCKED")
    check_views(panel, blocked=False, family="V4", status="NORMAL")
    panel.load_settings()["china_probe_enabled"] = True
    check_views(panel, blocked=True, family="V4", status="BLOCKED")
    panel.load_settings()["china_target_pool_enabled"] = False
    check_views(panel, blocked=True, family="V4", status="BLOCKED")
    update(panel, china_check_enabled=0)
    check_views(panel, blocked=False, family="V4", status="DISABLED")


def test_aaaa_and_dual_stack_share_counts_and_status(panel):
    now = panel.utcnow()
    update(panel, dns_family="AAAA", china_outbound_status="OK", china_outbound_last_check=now,
           ip_change_outbound_ip=V4, china_outbound_status_v6="BLOCKED", china_outbound_last_check_v6=now)
    check_views(panel, blocked=True, family="V6", status="BLOCKED")
    with closing(panel.db()) as conn, conn:
        conn.execute("""UPDATE vps_groups SET pool_dns_family_managed=0,dns_mode='group',
                     dns_ipv4_enabled=1,dns_ipv6_enabled=1 WHERE name='Default'""")
    check_views(panel, blocked=True, family="V4+V6", status="BLOCKED")


@pytest.mark.parametrize("state", ["OK", "BLOCKED"])
def test_rotated_ipv4_requires_measured_ip_even_for_a_late_report(panel, state):
    now = panel.utcnow()
    old_ip = "192.0.2.2"
    update(panel, previous_ip=old_ip, ip_change_outbound_ip=V4, china_outbound_status=state,
           china_outbound_last_check=now)
    check_views(panel, blocked=False, family="V4", status="UNKNOWN")
    evidence(panel, "outbound", "A", old_ip, now, state)
    check_views(panel, blocked=False, family="V4", status="UNKNOWN")
    evidence(panel, "outbound", "A", V4, now, state)
    label = "NORMAL" if state == "OK" else "BLOCKED"
    check_views(panel, blocked=state == "BLOCKED", family="V4", status=label)


def test_expired_measurement_with_recent_receipt_and_future_report(panel):
    now = datetime.now(timezone.utc)
    observed = (now - timedelta(seconds=130)).isoformat()
    received = (now - timedelta(seconds=20)).isoformat()
    update(panel, china_outbound_status="BLOCKED", china_outbound_last_check=received, ip_change_outbound_ip=V4)
    evidence(panel, "outbound", "A", V4, observed, "BLOCKED")
    check_views(panel, blocked=False, family="V4", status="UNKNOWN")
    update(panel, china_outbound_last_check=(now + timedelta(seconds=60)).isoformat())
    check_views(panel, blocked=False, family="V4", status="UNKNOWN")


def test_heartbeat_rotation_late_legacy_outbound_and_existing_probe_report(panel):
    client = panel.app.test_client()
    update(panel, agent_token_hash=hashlib.sha256(b"agent").hexdigest())
    agent = {"Authorization": "Bearer agent"}
    probe = {"Authorization": "Bearer fixture-probe-token"}
    outbound = dict(server_uuid="test", family="ipv4", reachable=True)
    assert client.post("/api/v1/china-target/report", headers=agent, json=outbound).json["status"] == "OK"
    check_views(panel, blocked=False, family="V4", status="NORMAL")

    panel.load_settings()["china_probe_enabled"] = True
    def target():
        return client.get("/api/v1/probe/targets", headers=probe).json["targets"][0]["server_uuid"]

    old_target = target()
    changed = client.post("/api/v1/heartbeat", headers=agent, json=dict(server_uuid="test", ip="192.0.2.15"))
    assert changed.json["ip_changed"]
    assert client.post("/api/v1/probe/report", headers=probe,
                       json=dict(server_uuid=old_target, reachable=True)).status_code == 409
    assert client.post("/api/v1/china-target/report", headers=agent, json=outbound).json["status"] == "OK"
    check_views(panel, blocked=False, family="V4", status="UNKNOWN")

    report = client.post("/api/v1/probe/report", headers=probe, json=dict(server_uuid=target(), reachable=True))
    assert report.json["china_status"] == "OK"
    check_views(panel, blocked=False, family="V4", status="NORMAL")


@pytest.mark.parametrize("reachable,label", [(True, "NORMAL"), (False, "BLOCKED")])
def test_legacy_outbound_requalifies_after_rotation(panel, monkeypatch, reachable, label):
    start = datetime.now(timezone.utc)
    clock = start

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.astimezone(tz)

    monkeypatch.setattr(panel, "datetime", Clock)
    cfg = panel.load_settings()
    cfg.update(china_target_fail_threshold=2, china_target_recover_threshold=1,
               china_target_pool_v4="192.0.2.1|443", china_target_interval=15)
    wait = ip_change_service.outbound_quarantine(panel, cfg)
    client = panel.app.test_client()
    auth = {"Authorization": "Bearer agent"}
    update(panel, agent_token_hash=hashlib.sha256(b"agent").hexdigest())

    def report():
        response = client.post("/api/v1/china-target/report", headers=auth,
                               json=dict(server_uuid="test", family="ipv4", reachable=reachable))
        assert response.status_code == 200
        if reachable:
            assert response.json["recover_count"] == 1

    def verify(expected):
        check_views(panel, blocked=expected == "BLOCKED", family="V4", status=expected)

    def rotate(ip):
        payload = dict(server_uuid="test", ip=ip)
        assert client.post("/api/v1/heartbeat", json=payload, headers=auth).json["ip_changed"]

    report()
    report()
    verify(label)
    rotate("192.0.2.15")
    verify("UNKNOWN")
    # Even a full streak received inside quarantine must never age into OK/BLOCKED.
    for seconds in (1, 16, 31):
        clock = start + timedelta(seconds=seconds)
        report()
    clock = start + timedelta(seconds=wait + 1)
    verify("UNKNOWN")

    rotate("192.0.2.16")
    clock += timedelta(seconds=wait + 1)
    report()  # one delayed old result, despite a new receipt-time IP marker
    verify("UNKNOWN")
    clock += timedelta(seconds=15)
    report()
    if not reachable:
        verify("UNKNOWN")  # one possibly old failure cannot contribute to the threshold
        clock += timedelta(seconds=15)
        report()
    verify(label)
    clock += timedelta(seconds=121)
    assert client.post("/api/v1/heartbeat", json=dict(server_uuid="test", ip="192.0.2.16"),
                       headers=auth).json["ok"]
    verify("UNKNOWN")


def test_refresh_uses_current_heartbeat_ip_and_preserves_blocked_task_history(panel):
    client = panel.app.test_client()
    now = panel.utcnow()
    update(panel, china_outbound_status="BLOCKED", china_outbound_last_check=now, ip_change_outbound_ip=V4)
    with closing(panel.db()) as conn, conn:
        conn.execute("""INSERT INTO ip_change_history(server_id, mode, status, created_at, old_ipv4)
                        VALUES (1, 'manual', 'NEW_IP_BLOCKED', ?, ?)""", (now, V4))
    check_views(panel, blocked=True, family="V4", status="BLOCKED")

    new_ip = "192.0.2.20"
    update(panel, previous_ip=V4, current_ip=new_ip, ip_change_status="NEW_IP_BLOCKED")
    check_views(panel, blocked=False, family="V4", status="UNKNOWN")
    page = client.get("/ip-change")
    assert page.headers["Cache-Control"] == "no-store"
    assert f'data-ip="{new_ip}"' in page.text and f'class="ip-api-address">{new_ip}</span>' in page.text
    assert f'class="mono-ip">{new_ip}</span>' in client.get("/servers").text
    with closing(panel.db()) as conn:
        history = conn.execute("SELECT status, old_ipv4 FROM ip_change_history WHERE server_id=1").fetchall()
        assert [tuple(row) for row in history] == [("NEW_IP_BLOCKED", V4)]


def test_ip_change_first_read_after_heartbeat_timeout_matches_vps(panel):
    stale = datetime.now(timezone.utc) - timedelta(seconds=panel.OFFLINE_AFTER_SECONDS + 1)
    update(panel, last_seen=stale.isoformat(), china_outbound_status="OK",
           china_outbound_last_check=panel.utcnow(), ip_change_outbound_ip=V4)
    check_views(panel, blocked=False, family="V4", status="OFFLINE")


@pytest.mark.parametrize("source", ["probe", "outbound"])
def test_auto_rejects_blocked_evidence_for_previous_ip(panel, source):
    now = datetime.now(timezone.utc)
    cfg = panel.load_settings()
    cfg.update(china_probe_enabled=source == "probe", china_target_pool_enabled=source == "outbound")
    old_ip = "192.0.2.2"
    prefix = "china" if source == "probe" else "china_outbound"
    update(panel, previous_ip=old_ip, ip_change_ip_since=(now - timedelta(minutes=20)).isoformat(),
           **{f"ip_change_{source}_ip": V4, prefix + "_status": "BLOCKED",
              prefix + "_last_check": now.isoformat()})
    with closing(panel.db()) as conn:
        row = conn.execute("SELECT * FROM servers WHERE id=1").fetchone()
        for ip, expected in ((old_ip, None), (V4, "auto_dns")):
            evidence(panel, source, "A", ip, now.isoformat(), "BLOCKED")
            assert ip_change_service._auto_mode(panel, conn, row, cfg, None, now) == expected


@pytest.mark.parametrize("mode", ["auto_dns", "auto"])
def test_auto_rechecks_block_before_post(panel, monkeypatch, mode):
    now = panel.utcnow()
    token = "fixture-token"
    monkeypatch.setattr(panel, "ip_change_mainland_probe", lambda: ("fixture", "secret", "source"))
    since = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    cfg = panel.load_settings()
    cfg["traffic_data_check_enabled"] = True
    cycle = panel._traffic_cycle_info(cfg, datetime.now(timezone.utc))[0]
    update(panel, ip_change_status="SUBMITTING", ip_change_auto_enabled=1, agent_token_hash="agent",
           traffic_month_key=cycle, traffic_updated_at=now, traffic_last_raw_bytes=0,
           ip_change_mode=mode, ip_change_blocked_ip=V4,
           ip_change_last_request_at=now, ip_change_idempotency_key="attempt",
           ip_change_provider="lala.gg", ip_change_token_enc=panel.encrypt_text(token),
           ip_change_ipv4_confirmed_at=now, ip_change_ip_since=since,
           china_probe_port=443, china_outbound_status="OK", china_outbound_last_check=now, ip_change_outbound_ip=V4)
    with closing(panel.db()) as conn, conn:
        conn.execute("UPDATE vps_groups SET traffic_limit_gb=100 WHERE name='Default'")
        row = dict(conn.execute("SELECT * FROM servers WHERE id=1").fetchone(),
                   grant_at=now, ip_change_last_request_at=None)
        ip_change_service._reserve_key(panel, conn, row, token)
    assert ip_change_service._post_guard(panel, row, token)[0] == "CANCELLED"
    with closing(panel.db()) as conn, conn:
        if mode == "auto":
            conn.execute("""INSERT INTO ip_change_mainland_evidence
                            (server_id,tested_ip,source_id,observed_at,result,tested_port)
                            VALUES (1,?,'source',?,'BLOCKED',443)""", (V4, now))
        else:
            conn.execute("UPDATE servers SET china_outbound_status='BLOCKED' WHERE id=1")
    assert ip_change_service._post_guard(panel, row, token) == (None, None)
