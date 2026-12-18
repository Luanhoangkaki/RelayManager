"""Manual Pool deletion against a temporary panel DB and in-memory DNS records."""
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
from types import ModuleType
from unittest.mock import Mock

import pytest
import requests

from app import ip_change_service, update_panel


@pytest.fixture
def panel(tmp_path, monkeypatch):
    def block_http(*args, **kwargs):
        pytest.fail("Unexpected HTTP request")

    monkeypatch.setattr(requests.Session, "send", block_http)
    monkeypatch.setattr(ip_change_service, "wake_worker", lambda *_: None)
    monkeypatch.setattr(update_panel, "init_update_panel", lambda *a, **kw: None)
    (tmp_path / "config").mkdir()
    for secret in ("session-secret", "api-token"):
        (tmp_path / "config" / secret).write_text("test-only")
    (tmp_path / "data").mkdir()
    with closing(sqlite3.connect(tmp_path / "data/relay.db")) as conn:
        conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
    path = Path(__file__).resolve().parents[1] / "app/main.py"
    code = path.read_text(encoding="utf-8").replace(
        'APP_DIR = "/opt/relay-manager"', f"APP_DIR = {str(tmp_path)!r}")
    module = ModuleType("app._pool_delete_test")
    module.__file__ = str(path)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    exec(compile(code, str(path), "exec"), module.__dict__)
    module.app.config.update(TESTING=True, LOGIN_DISABLED=True)
    if not sys.platform.startswith("linux"):
        # Model the panel's Linux /proc stat and PID liveness on other test hosts.
        read_text = Path.read_text
        def read_proc(path, *args, **kwargs):
            if path.as_posix() == f"/proc/{module.os.getpid()}/stat":
                return "123 (panel) S " + "0 " * 18 + "4321"
            return read_text(path, *args, **kwargs)
        monkeypatch.setattr(Path, "read_text", read_proc)
        monkeypatch.setattr(module, "_pid_alive", lambda pid: pid == module.os.getpid())
    return module


@pytest.fixture(params=["A", "AAAA"])
def pool(panel, request, monkeypatch):
    family = request.param
    address = "192.0.2.1" if family == "A" else "2001:db8::1"
    with closing(panel.db()) as conn, conn:
        conn.execute("""INSERT INTO cf_domains(id,zone_name,api_token_enc,created_at,updated_at)
                        VALUES(1,'example.test',?,'now','now')""", (panel.encrypt_text("pool-token"),))
        for pid, name in [(1, "pool.example.test"), (2, "other.example.test")]:
            conn.execute("""INSERT INTO dns_pools(id,name,dns_family,cf_domain_id,created_at,updated_at)
                            VALUES(?,?,?,1,'now','now')""", (pid, name, family))
            conn.execute("INSERT INTO dns_pool_locals(pool_id,local_code) VALUES(?,'SG')", (pid,))
            # The unused family's record ID can be blank in existing data.
            ids = (str(pid), "") if family == "A" else (None, str(pid))
            conn.execute("""INSERT INTO dns_pool_assignments(pool_id,local_code,server_id,
                            record_id_a,record_id_aaaa,expected_content_a,expected_content_aaaa,
                            assigned_at,updated_at) VALUES(?,'SG',?,?,?,?,?,'now','now')""",
                         (pid, pid, *ids, address if family == "A" else None,
                          address if family == "AAAA" else None))
        conn.execute("""INSERT INTO dns_pool_handoffs(pool_id,local_code,family,old_server_id,phase)
                        VALUES(1,'SG',?,1,'DONE')""", (family,))
    records = {
        rid: dict(type=family, name=name, content=address)
        for rid, name in [("1", "pool.example.test"), ("2", "other.example.test"), ("manual", "pool.example.test")]
    }
    def zone_id(token, zone):
        assert (token, zone) == ("pool-token", "example.test")
        return "test-zone"

    monkeypatch.setattr(panel, "cloudflare_zone_id_for", zone_id)
    monkeypatch.setattr(panel, "cloudflare_get_record_state", lambda cfg, zone, rid:
                        ("FOUND", records[rid]) if rid in records else ("NOT_FOUND", None))
    delete = Mock(side_effect=lambda cfg, zone, rid: records.pop(rid))
    monkeypatch.setattr(panel, "cloudflare_delete_record", delete)
    return records, delete


def post_delete(panel):
    assert panel.app.test_client().post("/dns-pools/1/delete").status_code == 302


def test_delete_owned_record(panel, pool):
    records, delete = pool
    post_delete(panel)
    delete.assert_called_once()
    assert delete.call_args.args[1:] == ("test-zone", "1")
    assert set(records) == {"2", "manual"}
    with closing(panel.db()) as conn:
        for table, col in [("dns_pools", "id"), ("dns_pool_assignments", "pool_id"),
                           ("dns_pool_locals", "pool_id")]:
            assert [r[0] for r in conn.execute(f"SELECT {col} FROM {table}")] == [2]
        assert conn.execute("SELECT phase FROM dns_pool_handoffs").fetchone()[0] == "DONE"


@pytest.mark.parametrize("failure", ["delete", "unconfirmed", "name", "type", "content"])
def test_failure_keeps_configuration_and_ownership(panel, pool, failure):
    records, delete = pool
    if failure == "delete":
        delete.side_effect = RuntimeError("simulated API error")
    elif failure == "unconfirmed":
        delete.side_effect = None  # The API accepted DELETE but GET still finds the ID.
    else:
        records["1"][failure] = {"name": "other.example", "type": "TXT", "content": "changed"}[failure]
    post_delete(panel)
    if failure in ("name", "type", "content"):
        delete.assert_not_called()
    assert set(records) == {"1", "2", "manual"}
    with closing(panel.db()) as conn:
        assert conn.execute("SELECT count(*) FROM dns_pools").fetchone()[0] == 2
        assert conn.execute("SELECT count(*) FROM dns_pool_locals").fetchone()[0] == 2
        ids = conn.execute("SELECT record_id_a,record_id_aaaa FROM dns_pool_assignments WHERE pool_id=1").fetchone()
        assert ids and "1" in tuple(ids)
        assert conn.execute("SELECT count(*) FROM dns_pool_cycle_leases").fetchone()[0] == 0


def test_partial_failure_can_retry(panel, pool):
    records, delete = pool
    with closing(panel.db()) as conn, conn:
        conn.execute("""INSERT INTO dns_pool_assignments(pool_id,local_code,server_id,record_id_a,
                        record_id_aaaa,expected_content_a,expected_content_aaaa,assigned_at,updated_at)
                        SELECT 1,'SG',3,CASE WHEN record_id_a='1' THEN '3' END,
                               CASE WHEN record_id_aaaa='1' THEN '3' END,
                               expected_content_a,expected_content_aaaa,'now','now'
                        FROM dns_pool_assignments WHERE pool_id=1""")
    records["3"] = dict(records["1"], content="changed")
    post_delete(panel)
    with closing(panel.db()) as conn:
        assert conn.execute("SELECT count(*) FROM dns_pool_assignments WHERE pool_id=1").fetchone()[0] == 2
        assert conn.execute("SELECT count(*) FROM dns_pool_locals WHERE pool_id=1").fetchone()[0] == 1
    assert set(records) == {"2", "manual", "3"}
    records["3"]["content"] = records["manual"]["content"]
    post_delete(panel)
    assert [call.args[-1] for call in delete.call_args_list] == ["1", "3"]
    assert set(records) == {"2", "manual"}
    with closing(panel.db()) as conn:
        assert conn.execute("SELECT id FROM dns_pools WHERE id=1").fetchone() is None


def test_record_already_missing(panel, pool):
    records, delete = pool
    del records["1"]
    post_delete(panel)
    delete.assert_not_called()
    with closing(panel.db()) as conn:
        assert conn.execute("SELECT id FROM dns_pools WHERE id=1").fetchone() is None


def test_freeze_blocks_delete(panel, pool, monkeypatch):
    records, delete = pool
    monkeypatch.setattr(panel, "dns_delete_allowed", lambda: False)
    post_delete(panel)
    delete.assert_not_called()
    assert "1" in records
    with closing(panel.db()) as conn:
        assert conn.execute("SELECT id FROM dns_pools WHERE id=1").fetchone()


def add_handoff(conn, pid=1, phase="ADDING", new_server=None):
    return conn.execute("""
        INSERT INTO dns_pool_handoffs(pool_id,local_code,family,old_server_id,new_server_id,
                                      phase,trigger_reason,error,created_at,updated_at)
        SELECT id,'SG',dns_family,?,?,?,'OFFLINE','prior diagnostic','before','before'
        FROM dns_pools WHERE id=?""", (pid, new_server, phase, pid)).lastrowid


@pytest.mark.parametrize("phase", ["ADDING", "CONFIRMED", "REMOVING", "ERROR"])
def test_delete_with_pending_handoff(panel, pool, phase):
    records, delete = pool
    with closing(panel.db()) as conn, conn:
        add_handoff(conn, 2, "CONFIRMED")
        unaffected = list(map(tuple, conn.execute("SELECT * FROM dns_pool_handoffs ORDER BY id")))
        new_server = None if phase == "ADDING" else 3
        hid = add_handoff(conn, 1, phase, new_server)
        if new_server:
            records["3"] = dict(records["1"])
            conn.execute("""INSERT INTO dns_pool_assignments(pool_id,local_code,server_id,
                    record_id_a,record_id_aaaa,expected_content_a,expected_content_aaaa,assigned_at,updated_at)
                    SELECT 1,'SG',3,CASE WHEN record_id_a='1' THEN '3' END,
                    CASE WHEN record_id_aaaa='1' THEN '3' END,expected_content_a,expected_content_aaaa,
                    'now','now' FROM dns_pool_assignments WHERE pool_id=1""")
    post_delete(panel)
    assert [call.args[-1] for call in delete.call_args_list] == (["1", "3"] if new_server else ["1"])
    assert set(records) == {"manual", "2"}
    with closing(panel.db()) as conn:
        assert list(map(tuple, conn.execute(
            "SELECT * FROM dns_pool_handoffs WHERE id<>? ORDER BY id", (hid,)))) == unaffected
        h = conn.execute("SELECT * FROM dns_pool_handoffs WHERE id=?", (hid,)).fetchone()
        assert (h["phase"], h["old_server_id"], h["new_server_id"]) == ("CANCELLED", 1, new_server)
        assert h["trigger_reason"] == "OFFLINE" and "prior diagnostic" in h["error"]
        assert [r[0] for r in conn.execute("SELECT id FROM dns_pools")] == [2]
        assert [r[0] for r in conn.execute("SELECT server_id FROM dns_pool_assignments")] == [2]


def test_handoff_orphan_failure_keeps_reservations_for_retry(panel, pool):
    records, delete = pool
    with closing(panel.db()) as conn, conn:
        hid = add_handoff(conn, new_server=3)
        for rid, server, reason in [("3", 3, "verified"), ("4", 4, "UNPROVEN_AMBIGUOUS_POST_MULTI")]:
            records[rid] = dict(records["1"])
            conn.execute("""INSERT INTO dns_pool_orphan_records(pool_id,local_code,server_id,family,
                            record_id,expected_content,reason,created_at,updated_at)
                            VALUES(1,'SG',?,?,?,?,?,'now','now')""",
                         (server, records[rid]["type"], rid, records[rid]["content"], reason))
    client = panel.app.test_client()
    response = client.post("/dns-pools/1/delete")
    assert response.location.endswith("/dns-pools?pool=1")
    with client.session_transaction() as session:
        assert any("Bản ghi dự phòng 4" in msg and "ownership" in msg for _, msg in session["_flashes"])
    with closing(panel.db()) as conn:
        assert conn.execute("SELECT phase FROM dns_pool_handoffs WHERE id=?", (hid,)).fetchone()[0] == "CANCELLED"
        assert conn.execute("SELECT count(*) FROM dns_pool_orphan_records WHERE pool_id=1").fetchone()[0] == 2
        assert conn.execute("SELECT 1 FROM dns_pool_assignments WHERE pool_id=1").fetchone()
        assert conn.execute("SELECT 1 FROM dns_pool_locals WHERE pool_id=1").fetchone()
    assert set(records) == {"1", "2", "4", "manual"}
    del records["4"]  # Operator resolves the ambiguous record before retrying.
    post_delete(panel)
    assert [call.args[-1] for call in delete.call_args_list] == ["3", "1"]
    with closing(panel.db()) as conn:
        assert conn.execute("SELECT 1 FROM dns_pool_orphan_records").fetchone() is None
        assert conn.execute("SELECT 1 FROM dns_pools WHERE id=1").fetchone() is None


def test_handoff_verify_error_then_retry(panel, pool, monkeypatch):
    records, delete = pool
    with closing(panel.db()) as conn, conn:
        # The stale link alone does not confer ownership over Pool 2's record.
        hid = add_handoff(conn, phase="REMOVING", new_server=2)
    lookup = panel.cloudflare_get_record_state
    def verify_error(cfg, zone, rid):
        return lookup(cfg, zone, rid) if rid in records else ("ERROR", {"error": "timeout"})

    monkeypatch.setattr(panel, "cloudflare_get_record_state", verify_error)
    client = panel.app.test_client()
    client.post("/dns-pools/1/delete")
    with client.session_transaction() as session:
        assert any("VPS #1" in msg and "sau DELETE" in msg for _, msg in session["_flashes"])
    with closing(panel.db()) as conn:
        ids = conn.execute("SELECT record_id_a,record_id_aaaa FROM dns_pool_assignments WHERE pool_id=1").fetchone()
        assert ids and "1" in tuple(ids)
        assert conn.execute("SELECT phase FROM dns_pool_handoffs WHERE id=?", (hid,)).fetchone()[0] == "CANCELLED"
    monkeypatch.setattr(panel, "cloudflare_get_record_state", lookup)
    post_delete(panel)
    delete.assert_called_once()
    assert set(records) == {"2", "manual"}
    with closing(panel.db()) as conn:
        assert [r[0] for r in conn.execute("SELECT id FROM dns_pools")] == [2]


@pytest.mark.parametrize("guard", ["controller", "rotation", "freeze", "active lease", "legacy lease"])
def test_guards_preserve_pending_handoff(panel, pool, monkeypatch, guard):
    _, delete = pool
    with closing(panel.db()) as conn, conn:
        hid = add_handoff(conn)
        if guard == "controller":
            conn.execute("UPDATE dns_pools SET control_enabled=1 WHERE id=1")
        elif guard == "rotation":
            conn.execute("UPDATE dns_pools SET rotation_enabled=1 WHERE id=1")
        elif guard == "freeze":
            monkeypatch.setattr(panel, "dns_delete_allowed", lambda: False)
        else:
            pid = panel.os.getpid()
            ticks = panel._proc_start_ticks(pid) if guard == "active lease" else None
            conn.execute("""INSERT INTO dns_pool_cycle_leases
                (pool_id,source_group,token,owner_pid,owner_start_ticks,started_at,updated_at)
                VALUES(1,'Default','worker',?,?,'now','now')""", (pid, ticks))
    post_delete(panel)
    delete.assert_not_called()
    with closing(panel.db()) as conn:
        assert conn.execute("SELECT phase FROM dns_pool_handoffs WHERE id=?", (hid,)).fetchone()[0] == "ADDING"
        if "lease" in guard:
            assert conn.execute("SELECT token FROM dns_pool_cycle_leases").fetchone()[0] == "worker"


def test_off_and_overlapping_requests(panel, pool):
    records, delete = pool
    with closing(panel.db()) as conn, conn:
        hid = add_handoff(conn)
        conn.execute("UPDATE dns_pools SET control_enabled=1 WHERE id=1")
    client = panel.app.test_client()
    client.post("/dns-pools/1/controller", data={"action": "disable"})
    delete.assert_not_called()
    with closing(panel.db()) as conn, conn:
        assert conn.execute("SELECT phase FROM dns_pool_handoffs WHERE id=?", (hid,)).fetchone()[0] == "ADDING"
        # Simulate a stale Linux lease from a previous incarnation of this PID.
        conn.execute("""INSERT INTO dns_pool_cycle_leases
                    (pool_id,source_group,owner_pid,owner_start_ticks,token,started_at,updated_at)
                    VALUES(1,'Default',?,'old start','old token','before','before')""", (panel.os.getpid(),))

    def during_delete(cfg, zone, rid):
        with closing(panel.db()) as conn:
            assert conn.execute("SELECT phase FROM dns_pool_handoffs WHERE id=?", (hid,)).fetchone()[0] == "CANCELLED"
            assert not panel._pool_cycle_lease_is_live(conn, 1, "old token")
            assert panel._pool_cycle_lease_begin(conn, 1) == (None, None)
        post_delete(panel)
        panel.app.test_client().post("/dns-pools/1/controller", data={"action": "enable"})
        with closing(panel.db()) as conn:
            assert conn.execute("SELECT control_enabled FROM dns_pools WHERE id=1").fetchone()[0] == 0
            assert conn.execute("SELECT 1 FROM dns_pool_assignments WHERE pool_id=1").fetchone()
        records.pop(rid)

    delete.side_effect = during_delete
    post_delete(panel)
    delete.assert_called_once()
    assert set(records) == {"2", "manual"}
    with closing(panel.db()) as conn:
        assert conn.execute("SELECT 1 FROM dns_pools WHERE id=1").fetchone() is None
