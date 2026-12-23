"""Exercise Auto Lock with a temporary DB and mocked Cloudflare and IP changes."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
from pathlib import Path
import subprocess
import sys
from threading import Event

import pytest
import requests

from staging_runtime import ip_change_service, load_panel, mock_response
from test_china_display import V4, V6, panel, update
from test_ip_change_service import scenario


def make_pool(panel, pool_id=1, family="A"):
    with closing(panel.db()) as conn, conn:
        conn.execute("""INSERT OR IGNORE INTO cf_domains(id,zone_name,api_token_enc,created_at,updated_at)
            VALUES(1,'example.test',?,'now','now')""", (panel.encrypt_text("fixture"),))
        conn.execute("""INSERT INTO dns_pools(id,name,dns_family,cf_domain_id,control_enabled,created_at,updated_at)
            VALUES(?,?,?,1,1,'now','now')""", (pool_id, f"pool{pool_id}.example.test", family))
        conn.execute("INSERT INTO dns_pool_locals(pool_id,local_code) VALUES(?,'SG')", (pool_id,))


def assign(panel, records, sid, pool_id=1, family="A", *, missing_content=False):
    suffix = "aaaa" if family == "AAAA" else "a"
    field = "current_ipv6" if family == "AAAA" else "current_ip"
    rid = f"record-{sid}"
    with closing(panel.db()) as conn, conn:
        ip = conn.execute(f"SELECT {field} FROM servers WHERE id=?", (sid,)).fetchone()[0]
        conn.execute(f"""INSERT INTO dns_pool_assignments(pool_id,server_id,local_code,record_id_{suffix},
            expected_content_{suffix},assigned_at,updated_at) VALUES(?,?,'SG',?,?,?,?)""",
            (pool_id, sid, rid, None if missing_content else ip, panel.utcnow(), panel.utcnow()))
    records[rid] = dict(type=family, name=f"pool{pool_id}.example.test", content=ip)
    return rid


def add_server(panel, sid, ip):
    with closing(panel.db()) as conn, conn:
        now = panel.utcnow()
        conn.execute("""INSERT INTO servers(id,server_uuid,name,group_name,local_code,status,current_ip,dns_family,
            china_check_enabled,agent_token_hash,last_seen,created_at,updated_at)
            VALUES (?, ?, 'Test', 'Default', 'SG', 'ONLINE', ?, 'A', 1, ?, ?, ?, ?)""",
            (sid, f"test-{sid}", ip, hashlib.sha256(b"agent").hexdigest(), now, now, now))


@pytest.fixture
def records(monkeypatch):
    def install(panel):
        store = {}
        monkeypatch.setattr(panel, "_pool_cf_runtime", lambda *args: ({}, "fixture-zone"))
        monkeypatch.setattr(panel, "cloudflare_get_record_state", lambda cfg, zone, rid:
                            ("FOUND", store[rid]) if rid in store else ("NOT_FOUND", None))
        monkeypatch.setattr(panel, "cloudflare_delete_record", lambda cfg, zone, rid: store.pop(rid))
        return store
    return install


def read_auto_lock(panel, pool_id=1):
    with closing(panel.db()) as conn:
        return panel._autolock_read_events(conn, pool_id)[0], panel._autolock_read_lock(conn, pool_id)


def bound_probe_report(panel, uuid="test", *, reachable=False):
    client = panel.app.test_client()
    headers = {"Authorization": "Bearer " + panel.load_probe_token()}
    targets = client.get("/api/v1/probe/targets", headers=headers).json["targets"]
    reference = next(t["server_uuid"] for t in targets
                     if panel._probe_read_legacy_reference(t["server_uuid"])[0] == uuid)
    return client.post("/api/v1/probe/report", headers=headers,
                       json=dict(server_uuid=reference, reachable=reachable, selected_port=443))


@pytest.mark.parametrize("family", ["A", "AAAA"])
def test_legacy_outbound_is_status_only_until_legacy_probe_verifies_ip(panel, records, monkeypatch, family):
    def unexpected_network(*args, **kwargs):
        pytest.fail("Unexpected HTTP request")

    monkeypatch.setattr(requests.Session, "send", unexpected_network)
    cfg = panel.load_settings()
    cfg.update(china_probe_enabled=True, china_probe_fail_threshold=1, china_target_fail_threshold=1)
    update(panel, dns_family=family, agent_token_hash=hashlib.sha256(b"agent").hexdigest())
    make_pool(panel, family=family)
    assign(panel, records(panel), 1, family=family, missing_content=True)
    client = panel.app.test_client()
    ip = V6 if family == "AAAA" else V4
    uuids = ["test"]
    if family == "A":
        for sid in range(2, 21):
            add_server(panel, sid, f"192.0.2.{sid + 20}")
            uuids.append(f"test-{sid}")
    for uuid in uuids:
        result = client.post("/api/v1/china-target/report", headers={"Authorization": "Bearer agent"},
                             json=dict(server_uuid=uuid, family=family, reachable=False))
        assert result.json["status"] == "BLOCKED"
    panel.dns_pool_controller_cycle(frozen=True)
    with closing(panel.db()) as conn:
        assert not conn.execute("SELECT key FROM settings WHERE key GLOB 'china_check_v102:*' OR "
                                "key GLOB 'dns_autolock_v102:*'").fetchall()
        assert not panel._autolock_pending(conn, 1)

    assert bound_probe_report(panel).json["china_status"] == "BLOCKED"
    panel.dns_pool_controller_cycle(frozen=True)
    events, lock = read_auto_lock(panel)
    assert [(e["fam"], e["ip"]) for e in events] == [(family, ip)]
    assert lock is None


def test_blocked_evidence_survives_heartbeat_and_recovery_before_pool_scan(panel, records):
    panel.load_settings().update(china_probe_enabled=True, china_probe_fail_threshold=1)
    update(panel, agent_token_hash=hashlib.sha256(b"agent").hexdigest())
    make_pool(panel)
    assign(panel, records(panel), 1)
    assert bound_probe_report(panel).json["china_status"] == "BLOCKED"
    client = panel.app.test_client()
    assert client.post("/api/v1/heartbeat", headers={"Authorization": "Bearer agent"},
                       json=dict(server_uuid="test", ip="192.0.2.30")).json["ip_changed"]
    assert bound_probe_report(panel, reachable=True).json["china_status"] == "OK"
    panel.dns_pool_controller_cycle(frozen=True)
    events, lock = read_auto_lock(panel)
    assert [e["ip"] for e in events] == [V4]
    assert lock is None


def test_outbound_requires_address_and_time_before_recording_blocked(panel, records):
    panel.load_settings().update(china_target_fail_threshold=1)
    update(panel, agent_token_hash=hashlib.sha256(b"agent").hexdigest())
    make_pool(panel)
    assign(panel, records(panel), 1)
    client = panel.app.test_client()
    headers = {"Authorization": "Bearer agent"}
    payload = dict(server_uuid="test", family="ipv4", reachable=False)

    def report(**fields):
        return client.post("/api/v1/china-target/report", headers=headers, json=dict(payload, **fields))

    expired = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    assert report(tested_ip=V4).status_code == 400
    assert report(tested_ip=V4, observed_at=expired).status_code == 409
    assert report(tested_ip="192.0.2.99", observed_at=panel.utcnow()).status_code == 409
    with closing(panel.db()) as conn:
        assert not panel._autolock_pending(conn, 1)

    observed = panel.utcnow()
    assert report(tested_ip=V4, observed_at=observed).json["status"] == "BLOCKED"
    assert report(tested_ip=V4, observed_at=observed).json["reason"] == "measurement_already_processed"
    panel.dns_pool_controller_cycle(frozen=True)
    assert [e["ip"] for e in read_auto_lock(panel)[0]] == [V4]


def test_four_distinct_owned_ips_in_24h_are_required_in_the_same_pool(panel, records):
    panel.load_settings().update(china_probe_enabled=True, china_probe_fail_threshold=1)
    dns = records(panel)
    make_pool(panel)
    make_pool(panel, 2)
    assign(panel, dns, 1)
    for sid, ip, pool_id in [(2, V4, 1), (3, "192.0.2.6", 1), (4, "192.0.2.7", 1),
                             (5, "192.0.2.8", 1), (6, "192.0.2.9", 2), (7, "192.0.2.10", 1)]:
        add_server(panel, sid, ip)
        assign(panel, dns, sid, pool_id)
    dns["record-7"] = dict(type="A", content="192.0.2.10", name="externally-edited.example.test")
    with closing(panel.db()) as conn, conn:
        pool = conn.execute("SELECT * FROM dns_pools WHERE id=1").fetchone()
        expired = (datetime.now(timezone.utc) - timedelta(hours=24, minutes=1)).timestamp()
        conn.execute("INSERT INTO settings VALUES (?,?)", (panel._autolock_events_key(1),
            panel._autolock_dump_events([dict(ip="192.0.2.99", fam="A", ts=expired, sid=99)],
                                       panel._autolock_scope(conn, pool), "fixture-zone")))
    for uuid in ("test", "test-2", "test-3", "test-4", "test-6", "test-7"):
        assert bound_probe_report(panel, uuid).json["china_status"] == "BLOCKED"
    panel.dns_pool_controller_cycle(frozen=True)
    events, lock = read_auto_lock(panel)
    assert {e["ip"] for e in events} == {V4, "192.0.2.6", "192.0.2.7"}
    assert lock is None
    assert [e["ip"] for e in read_auto_lock(panel, 2)[0]] == ["192.0.2.9"]
    assert bound_probe_report(panel).json["china_status"] == "BLOCKED"
    assert bound_probe_report(panel, "test-5").json["china_status"] == "BLOCKED"
    panel.dns_pool_controller_cycle(frozen=True)
    new_events, lock = read_auto_lock(panel)
    assert new_events[:3] == events
    assert len(new_events) == lock["count"] == 4
    with closing(panel.db()) as conn:
        assert conn.execute("SELECT control_enabled FROM dns_pools WHERE id=1").fetchone()[0] == 0
        assert conn.execute("SELECT control_enabled FROM dns_pools WHERE id=2").fetchone()[0] == 1


def test_dns_handoff_counts_report_arriving_during_delete_lookup(panel, records, monkeypatch):
    cfg = panel.load_settings()
    cfg.update(china_probe_enabled=True, china_probe_fail_threshold=1, china_target_pool_enabled=False)
    dns = records(panel)
    make_pool(panel)
    old = assign(panel, dns, 1)
    add_server(panel, 2, "192.0.2.20")
    assign(panel, dns, 2)
    assert bound_probe_report(panel, "test-2", reachable=True).json["china_status"] == "OK"
    with closing(panel.db()) as conn, conn:
        conn.execute("""INSERT INTO dns_pool_handoffs(pool_id,local_code,family,old_server_id,new_server_id,phase)
            VALUES(1,'SG','A',1,2,'REMOVING')""")
    get = panel.cloudflare_get_record_state
    report_sent = False

    def lookup(cfg, zone, rid):
        nonlocal report_sent
        if rid == old and not report_sent:
            report_sent = True
            assert bound_probe_report(panel).json["china_status"] == "BLOCKED"
        return get(cfg, zone, rid)

    def delete(cfg, zone, rid):
        assert [e["ip"] for e in read_auto_lock(panel)[0]] == [V4]
        dns.pop(rid)

    monkeypatch.setattr(panel, "cloudflare_get_record_state", lookup)
    monkeypatch.setattr(panel, "cloudflare_delete_record", delete)
    panel.dns_pool_controller_cycle()
    assert report_sent and old not in dns


def test_auto_ip_waits_for_cloudflare_proof_before_grant_or_post(scenario, records, monkeypatch):
    s = scenario
    s.heartbeat(ip=s.row()["current_ip"], traffic_raw_bytes=100)
    s.configure(token=s.token, auto=True)
    make_pool(s.panel)
    dns = records(s.panel)
    assign(s.panel, dns, s.id)
    assert bound_probe_report(s.panel, s.uuid).json["china_status"] == "BLOCKED"
    with monkeypatch.context() as patch:
        patch.setattr(s.panel, "cloudflare_get_record_state", lambda *args: ("ERROR", None))
        assert s.run() == "PENDING"
        assert not s.calls and not s.row()["ip_change_last_request_at"]
        s.panel.dns_pool_controller_cycle()
        assert dns and read_auto_lock(s.panel) == ([], None)
    def provider_result():
        assert [e["ip"] for e in read_auto_lock(s.panel)[0]] == [s.row()["current_ip"]]
        return mock_response(body={"ok": True, "job": "mock"})

    s.responses.append(provider_result)
    assert s.run() == "POLLING"
    assert [call[0] for call in s.calls] == ["POST"]


def test_blocked_report_between_auto_grant_and_post_preserves_the_grant(scenario, records):
    s = scenario
    s.heartbeat(ip=s.row()["current_ip"], traffic_raw_bytes=100)
    s.configure(token=s.token, auto=True)
    make_pool(s.panel)
    dns = records(s.panel)
    assign(s.panel, dns, s.id)
    add_server(s.panel, 2, "192.0.2.22")
    assign(s.panel, dns, 2)
    assert bound_probe_report(s.panel, s.uuid).json["china_status"] == "BLOCKED"
    ip_change_service._enqueue_auto(s.panel, s.id)
    item = ip_change_service._claim(s.panel, s.id)
    assert item and not s.calls
    assert bound_probe_report(s.panel, "test-2").json["china_status"] == "BLOCKED"

    def provider_result():
        assert [entry["ip"] for entry in read_auto_lock(s.panel)[0]] == [s.row()["current_ip"], "192.0.2.22"]
        return mock_response(202, {"ok": True, "job": "same-grant"})

    s.responses.append(provider_result)
    assert ip_change_service._submit(s.panel, *item)
    assert s.row()["ip_change_status"] == "POLLING"
    assert s.calls[0][2]["headers"]["Idempotency-Key"] == item[0]["ip_change_idempotency_key"]
    with closing(s.panel.db()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM ip_change_attempts WHERE server_id=?", (s.id,)).fetchone()[0] == 1


def test_four_blocks_across_restart_and_concurrent_rotation_and_auto_ip(scenario, records, monkeypatch):
    s = scenario
    runtime = Path(s.panel.APP_DIR)
    original_ip = s.row()["current_ip"]
    s.heartbeat(ip=original_ip, traffic_raw_bytes=100)
    s.configure(token=s.token, auto=True)
    dns = records(s.panel)
    make_pool(s.panel)
    make_pool(s.panel, 2)
    old_record = assign(s.panel, dns, s.id)
    for sid in (2, 3, 4, 5, 9):
        add_server(s.panel, sid, f"192.0.2.{sid + 20}")
        assign(s.panel, dns, sid, 2 if sid == 9 else 1)
    assert bound_probe_report(s.panel, s.uuid).json["china_status"] == "BLOCKED"
    assert bound_probe_report(s.panel, "test-2").json["china_status"] == "BLOCKED"
    assert s.panel.app.test_client().post("/api/v1/heartbeat", headers={"Authorization": "Bearer agent"},
        json=dict(server_uuid="test-2", ip="192.0.2.102")).json["ip_changed"]

    # Persist a third result and a lease in a separate Panel process. Exit
    # with the lease still in SQLite so the next controller must reclaim it.
    child = """
import sys
from contextlib import closing
from pathlib import Path
from staging_runtime import load_panel, ip_change_service
from test_dns_autolock import bound_probe_report

ip_change_service.wake_worker = lambda *a, **kw: None
panel = load_panel(Path(sys.argv[1]))
assert bound_probe_report(panel, 'test-3').json['china_status'] == 'BLOCKED'
with closing(panel.db()) as conn:
    assert len(panel._autolock_pending(conn, 1)) == 3
    if sys.platform == 'win32':
        panel._proc_start_ticks = lambda pid: str(pid)
    assert panel._pool_cycle_lease_begin(conn, 1)[0]
"""
    result = subprocess.run([sys.executable, "-c", child, str(runtime)], cwd=Path(__file__).parent,
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    s.panel = load_panel(runtime)
    p = s.panel
    if sys.platform == "win32":
        # Model Linux PID/incarnation checks, including eviction of the child's lease.
        monkeypatch.setattr(p, "_proc_start_ticks", lambda pid: str(pid))
        monkeypatch.setattr(p, "_pid_alive", lambda pid: pid == p.os.getpid())
    records(p).update(dns)
    assert bound_probe_report(p, "test-5", reachable=True).json["china_status"] == "OK"
    assert bound_probe_report(p, "test-9").json["china_status"] == "BLOCKED"
    p.dns_pool_controller_cycle(frozen=True)
    expected = [original_ip, "192.0.2.22", "192.0.2.23"]
    assert [entry["ip"] for entry in read_auto_lock(p)[0]] == expected
    assert read_auto_lock(p)[1] is None
    assert [entry["ip"] for entry in read_auto_lock(p, 2)[0]] == ["192.0.2.29"]

    with closing(p.db()) as conn, conn:
        conn.execute("""INSERT INTO dns_pool_handoffs(pool_id,local_code,family,old_server_id,new_server_id,phase)
            VALUES(1,'SG','A',?,5,'REMOVING')""", (s.id,))
    lookup_started = Event()
    resume_lookup = Event()
    get = p.cloudflare_get_record_state
    delete = p.cloudflare_delete_record
    deleted = []

    def lookup(cfg, zone, rid):
        if rid == old_record and not lookup_started.is_set():
            lookup_started.set()
            assert resume_lookup.wait(10)
        return get(cfg, zone, rid)

    def tracked_delete(cfg, zone, rid):
        assert [entry["ip"] for entry in read_auto_lock(p)[0]] == expected
        deleted.append(rid)
        return delete(cfg, zone, rid)

    monkeypatch.setattr(p, "cloudflare_get_record_state", lookup)
    monkeypatch.setattr(p, "cloudflare_delete_record", tracked_delete)
    with ThreadPoolExecutor(max_workers=2) as executor:
        rotation = executor.submit(p.dns_pool_controller_cycle)
        try:
            assert lookup_started.wait(10)
            assert bound_probe_report(p, "test-4").json["china_status"] == "BLOCKED"
            assert bound_probe_report(p, "test-4").json["china_status"] == "BLOCKED"
            expected.append("192.0.2.24")
            assert executor.submit(s.run).result(10) == "PENDING"
            assert not s.calls and not s.row()["ip_change_last_request_at"]
        finally:
            resume_lookup.set()
        rotation.result(10)
    events, lock = read_auto_lock(p)
    assert [entry["ip"] for entry in events] == expected
    assert lock["count"] == 4
    assert old_record not in deleted  # threshold intercepted the normal handoff removal
    assert read_auto_lock(p, 2)[1] is None
    with closing(p.db()) as conn:
        assert not p._autolock_pending(conn, 1)
        assert [row[0] for row in conn.execute("SELECT control_enabled FROM dns_pools ORDER BY id")] == [0, 1]

    def provider_result():
        assert [entry["ip"] for entry in read_auto_lock(p)[0]] == expected
        return mock_response(202, {"ok": True, "job": "mock-job-after-autolock"})

    s.responses.append(provider_result)
    assert s.run() == "POLLING"
    assert s.row()["ip_change_provider_job_id"] == "mock-job-after-autolock"
    assert [call[0] for call in s.calls] == ["POST"]


def test_sequential_ips_in_one_dns_slot_lock_before_fourth_removal(panel, records, monkeypatch):
    panel.load_settings().update(china_probe_enabled=True, china_probe_fail_threshold=1,
                                 china_target_pool_enabled=False, traffic_data_check_enabled=False)
    make_pool(panel)
    dns = records(panel)
    assign(panel, dns, 1)
    for sid in (2, 3, 4):
        add_server(panel, sid, f"192.0.2.{sid + 20}")
        assert bound_probe_report(panel, f"test-{sid}", reachable=True).json["china_status"] == "OK"

    def list_records(cfg, zone, name, family):
        return [dict(record, id=rid) for rid, record in dns.items()
                if record["name"] == name and record["type"] == family]

    def create(cfg, zone, family, content, name, ttl):
        rid = "created-" + content
        dns[rid] = dict(type=family, name=name, content=content)
        return rid

    def delete(cfg, zone, rid):
        events, lock = read_auto_lock(panel)
        assert dns[rid]["content"] in {entry["ip"] for entry in events}
        assert (lock is not None) == (len(events) == 4)
        dns.pop(rid)

    monkeypatch.setattr(panel, "cloudflare_list_records_for_name", list_records)
    monkeypatch.setattr(panel, "cloudflare_create_typed_record", create)
    monkeypatch.setattr(panel, "cloudflare_delete_record", delete)
    expected = [V4, "192.0.2.22", "192.0.2.23", "192.0.2.24"]
    for step, uuid in enumerate(("test", "test-2", "test-3", "test-4"), start=1):
        assert {r["content"] for r in dns.values()} == {expected[step - 1]}
        assert bound_probe_report(panel, uuid).json["china_status"] == "BLOCKED"
        panel.dns_pool_controller_cycle()
        if step < 4:
            panel.dns_pool_controller_cycle()
        events, lock = read_auto_lock(panel)
        assert [entry["ip"] for entry in events] == expected[:step]
        assert (lock is not None) == (step == 4)
    assert not dns
    assert read_auto_lock(panel)[1]["cleanup"] == "DONE"


def test_healthy_and_duplicate_reports_add_no_cloudflare_lookups(panel, records, monkeypatch):
    panel.load_settings().update(china_probe_enabled=True, china_probe_fail_threshold=1)
    dns = records(panel)
    make_pool(panel)
    assign(panel, dns, 1)
    for sid in range(2, 21):
        add_server(panel, sid, f"192.0.2.{sid + 20}")
        assign(panel, dns, sid)
    get = panel.cloudflare_get_record_state
    lookups = []

    def lookup(cfg, zone, rid):
        lookups.append(rid)
        return get(cfg, zone, rid)

    monkeypatch.setattr(panel, "cloudflare_get_record_state", lookup)
    assert bound_probe_report(panel, reachable=True).json["china_status"] == "OK"
    for _ in range(10):
        panel.dns_pool_controller_cycle(frozen=True)
    assert lookups == []
    assert bound_probe_report(panel).json["china_status"] == "BLOCKED"
    panel.dns_pool_controller_cycle(frozen=True)
    for _ in range(10):
        assert bound_probe_report(panel).json["china_status"] == "BLOCKED"
        panel.dns_pool_controller_cycle(frozen=True)
    assert lookups == ["record-1"]
