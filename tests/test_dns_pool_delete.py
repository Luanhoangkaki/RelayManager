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
