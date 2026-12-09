"""DNS Pool switch history: read-only access, counts, filters, CSV and endpoints."""
import sqlite3
from contextlib import closing
from datetime import datetime

import pytest

from app import dns_history as dh

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=dh.VN_TZ)

SCHEMA = """
CREATE TABLE dns_pools(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, source_group TEXT,
  dns_family TEXT, created_at TEXT);
CREATE TABLE servers(id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE dns_pool_locals(pool_id INTEGER, local_code TEXT, active_slots INTEGER DEFAULT 1,
  PRIMARY KEY(pool_id, local_code));
CREATE TABLE dns_pool_handoffs(id INTEGER PRIMARY KEY AUTOINCREMENT, pool_id INTEGER, local_code TEXT,
  family TEXT, old_server_id INTEGER, new_server_id INTEGER, phase TEXT, trigger_reason TEXT,
  created_at TEXT, updated_at TEXT);
"""
INSERT_HANDOFF = """INSERT INTO dns_pool_handoffs(pool_id,local_code,family,old_server_id,new_server_id,
                    phase,trigger_reason,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)"""

# (pool, local, family, old, new, phase, reason, created_at, updated_at)
HANDOFFS = [
    (1, "JP", "A", 1, 2, "DONE", "IPV4_BLOCKED", "2026-12-08T17:20:00+00:00", "2026-12-08T17:30:00+00:00"),  # VN 09/12 00:30
    (1, "JP", "A", 2, 4, "DONE", "TRAFFIC_EXHAUSTED", "2026-12-08T16:00:00+00:00", "2026-12-08T16:30:00+00:00"),  # VN 08/12 23:30
    (1, "JP", "A", 4, 2, "DONE", "OFFLINE", "2026-11-30T16:00:00+00:00", "2026-11-30T16:59:00+00:00"),  # VN 30/11 23:59
    (1, "JP", "A", 2, None, "DONE", "MANUAL", "2026-12-02T23:00:00+00:00", "2026-12-03T00:00:00+00:00"),  # no new VPS
    (1, "JP", "A", 2, None, "ERROR", "IPV4_BLOCKED", "2026-12-02T00:00:00+00:00", "2026-12-02T00:05:00+00:00"),
    (1, "SG", "A", 3, 1, "ADDING", "", "2026-12-09T01:00:00+00:00", "2026-12-09T01:00:00+00:00"),  # in progress
    (2, "JP", "AAAA", 1, 2, "DONE", "IPV6_BLOCKED", "2026-12-03T00:00:00+00:00", "2026-12-03T00:00:00+00:00"),  # created before pool 2
    (2, "JP", "AAAA", 2, 1, "DONE", "IPV6_BLOCKED", "2026-12-06T00:00:00+00:00", "2026-12-06T00:00:00+00:00"),
]


@pytest.fixture(autouse=True)
def fixed_now(monkeypatch):
    monkeypatch.setattr(dh, "vn_now", lambda: NOW)


@pytest.fixture
def db_file(tmp_path):
    folder = tmp_path / "db dir #1"
    folder.mkdir()
    path = folder / "relay.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(SCHEMA)
        conn.execute("INSERT INTO dns_pools(name,source_group,dns_family,created_at) VALUES(?,?,?,?)",
                     ("intd1.example.com", "Default", "A", "2026-11-01T00:00:00+00:00"))
        conn.execute("INSERT INTO dns_pools(name,source_group,dns_family,created_at) VALUES(?,?,?,?)",
                     ("intd6.example.com", "Default", "AAAA", "2026-12-05T00:00:00+00:00"))
        conn.executemany("INSERT INTO servers(id,name) VALUES(?,?)",
                         [(1, "jp-01"), (2, "jp-02"), (3, "=evil"), (4, "sg-01")])
        conn.executemany("INSERT INTO dns_pool_locals(pool_id,local_code) VALUES(?,?)",
                         [(1, "JP"), (1, "SG"), (2, "JP")])
        conn.executemany(INSERT_HANDOFF, HANDOFFS)
        conn.commit()
    return path


@pytest.fixture
def conn(db_file):
    c = sqlite3.connect(db_file)
    c.row_factory = sqlite3.Row
    yield c
    c.close()


def _pool(conn, pid):
    return conn.execute("SELECT * FROM dns_pools WHERE id=?", (pid,)).fetchone()


def _insert(db_file, rows, sql=INSERT_HANDOFF):
    with closing(sqlite3.connect(db_file)) as c, c:
        c.executemany(sql, rows)


def test_classify():
    assert dh.classify("IPV4_BLOCKED") == "block"
    assert dh.classify("IPV6_BLOCKED") == "block"
    assert dh.classify("TRAFFIC_EXHAUSTED") == "exhausted"
    assert dh.classify("QUOTA") == "exhausted"
    assert dh.classify("OFFLINE") == "offline"
    assert dh.classify("MANUAL") == "paused"
    assert dh.classify("") == "other" and dh.classify(None) == "other"
    assert dh.reason_label("") == "Không ghi nhận lý do"


def test_terminal_event_uses_created_at_when_updated_at_is_missing():
    created = "2026-12-07T01:00:00+00:00"
    for missing in (None, "", "not-a-date"):
        assert dh._event_time({"phase": "DONE", "created_at": created,
                               "updated_at": missing}) == dh.parse_ts(created)


def test_pool_counts_today_month_and_block(conn):
    c = dh.pool_counts(conn, [_pool(conn, 1), _pool(conn, 2)])
    # 00:30 VN today counts; 23:30 VN yesterday counts for month only; 30/11 23:59 VN excluded;
    # DONE without new_server_id, ERROR and in-progress rows never count.
    assert c[1] == dict(today_total=1, today_block=1, month_total=2, month_block=1, stale=0)
    # Handoff created before pool 2 existed is stale; the later one counts.
    assert c[2] == dict(today_total=0, today_block=0, month_total=1, month_block=1, stale=1)


@pytest.mark.parametrize("handoff_created,pool_created,expected", [
    ("2026-12-03T00:00:00+00:00", "2026-12-05T00:00:00+00:00", True),
    ("2026-12-06T00:00:00+00:00", "2026-12-05T00:00:00+00:00", False),
    (None, "2026-12-05T00:00:00+00:00", False),
    ("", "2026-12-05T00:00:00+00:00", False),
    ("not-a-date", "2026-12-05T00:00:00+00:00", False),
    ("2026-12-03T00:00:00+00:00", None, False),
    ("2026-12-03T00:00:00+00:00", "garbage", False),
])
def test_stale_rule_needs_both_timestamps(handoff_created, pool_created, expected):
    assert dh._is_stale({"created_at": handoff_created}, dh.parse_ts(pool_created)) is expected


def test_rows_with_unreadable_timestamps_are_kept(db_file):
    _insert(db_file, [(2, "JP", "AAAA", 1, 2, "DONE", "IPV6_BLOCKED", None, "2026-12-07T00:00:00+00:00"),
                      (2, "JP", "AAAA", 2, 1, "DONE", "OFFLINE", "garbage", "2026-12-07T01:00:00+00:00")])
    _insert(db_file, [("",)], "UPDATE dns_pools SET created_at=? WHERE id=1")
    with closing(dh.open_readonly(db_file)) as conn:
        c = dh.pool_counts(conn, [_pool(conn, 1), _pool(conn, 2)])
        d = dh.history(conn, _pool(conn, 2), 2026, 12)
    assert c[2]["month_total"] == 3 and c[2]["month_block"] == 2 and c[2]["stale"] == 1
    assert c[1]["month_total"] == 2 and c[1]["stale"] == 0
    assert d["month_total"] == 3 and d["stale_excluded"] == 1


def test_history_month_summary(conn):
    d = dh.history(conn, _pool(conn, 1), 2026, 12)
    assert d["pool"] == dict(id=1, domain="intd1.example.com", group="Default", locals=["JP", "SG"], family="A")
    assert d["today"] == "2026-12-09"
    assert (d["today_total"], d["today_block"], d["current_month_total"], d["current_month_block"]) == (1, 1, 2, 1)
    assert d["month_total"] == 2 and d["month_block"] == 1 and d["blocked_vps"] == 1
    assert d["days_in_month"] == 31 and d["max_day"] == 9
    assert d["by_category"] == dict(block=1, exhausted=1, offline=0, paused=0, other=0)
    assert d["block_rate"] == 50.0
    assert len(d["per_day"]) == 31
    assert d["per_day"][8]["total"] == 1 and d["per_day"][8]["block"] == 1
    assert d["per_day"][7]["exhausted"] == 1
    assert d["per_day"][2]["total"] == 0  # DONE without new VPS is listed, not counted
    assert d["total_events"] == 5 and d["pages"] == 1
    times = [e["time"] for e in d["events"]]
    assert times == sorted(times, reverse=True)
    first = d["events"][0]
    assert first["phase"] == "ADDING" and first["time"] == "2026-12-09 08:00:00"
    assert first["reason"] == "Không ghi nhận lý do" and first["category"] == "other"
    done = d["events"][1]
    assert done["time"] == "2026-12-09 00:30:00" and done["old_server"] == "jp-01" and done["new_server"] == "jp-02"
    assert done["reason"] == "Bị chặn (China Check)" and done["reason_code"] == "IPV4_BLOCKED"
    assert done["family"] == "IPv4 (A)" and done["phase_label"] == "Hoàn tất"
    assert d["ip_note"]


def test_history_previous_month_boundary(conn):
    d = dh.history(conn, _pool(conn, 1), 2026, 11)
    assert d["month_total"] == 1 and d["by_category"]["offline"] == 1
    assert d["per_day"][29]["offline"] == 1 and len(d["per_day"]) == 30
    assert d["days_in_month"] == 30 and d["max_day"] == 30
    assert d["today_total"] == 1 and d["current_month_total"] == 2  # always the current period


def test_history_stale_rows_excluded(conn):
    d = dh.history(conn, _pool(conn, 2), 2026, 12)
    assert d["month_total"] == 1 and d["stale_excluded"] == 1 and d["total_events"] == 1
    assert d["month_block"] == 1 and d["blocked_vps"] == 1
    assert d["events"][0]["family"] == "IPv6 (AAAA)"


def test_blocked_vps_counts_distinct_old_servers(db_file):
    _insert(db_file, [(1, "JP", "A", 1, 3, "DONE", "IPV4_BLOCKED", "2026-12-04T00:00:00+00:00", "2026-12-04T00:10:00+00:00"),
                      (1, "JP", "A", 3, 2, "DONE", "CHINA_CHECK", "2026-12-05T00:00:00+00:00", "2026-12-05T00:10:00+00:00")])
    with closing(dh.open_readonly(db_file)) as conn:
        d = dh.history(conn, _pool(conn, 1), 2026, 12)
    assert d["month_total"] == 4 and d["month_block"] == 3 and d["blocked_vps"] == 2
    assert d["block_rate"] == 75.0


@pytest.mark.parametrize("kw,expected", [
    (dict(reason="block"), 2),
    (dict(status="DONE"), 3),
    (dict(day=9), 2),
    (dict(q="SG"), 2),
    (dict(q="evil"), 1),
    (dict(day=1), 0),
])
def test_history_filters(conn, kw, expected):
    d = dh.history(conn, _pool(conn, 1), 2026, 12, **kw)
    assert d["total_events"] == expected
    assert d["month_total"] == 2  # summary/chart ignore list filters


def test_history_pagination_clamps(conn):
    d = dh.history(conn, _pool(conn, 1), 2026, 12, page=3, per_page=2)
    assert (d["page"], d["pages"], len(d["events"]), len(d["all_events"])) == (3, 3, 1, 5)
    d = dh.history(conn, _pool(conn, 1), 2026, 12, page=9, per_page=2)
    assert d["page"] == 3 and len(d["events"]) == 1
    d = dh.history(conn, _pool(conn, 1), 2026, 12, day=1)
    assert d["page"] == 1 and d["pages"] == 1 and d["events"] == []


def test_history_is_read_only(conn):
    before = conn.total_changes
    dh.history(conn, _pool(conn, 1), 2026, 12)
    dh.pool_counts(conn, [_pool(conn, 1)])
    assert conn.total_changes == before


def test_open_readonly_rejects_writes(db_file):
    mtime = db_file.stat().st_mtime_ns
    with closing(dh.open_readonly(db_file)) as conn:
        assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM dns_pool_handoffs")
    assert db_file.stat().st_mtime_ns == mtime


def test_open_readonly_missing_or_invalid_never_creates(tmp_path):
    missing = tmp_path / "nope" / "relay.db"
    with pytest.raises(dh.HistoryUnavailable):
        dh.open_readonly(missing)
    assert not missing.exists() and not missing.parent.exists()
    bad = tmp_path / "bad.db"
    bad.write_bytes(b"not a sqlite database " * 20)
    before = bad.read_bytes()
    with pytest.raises(dh.HistoryUnavailable):
        dh.open_readonly(bad)
    assert bad.read_bytes() == before
    empty = tmp_path / "empty.db"
    with closing(sqlite3.connect(empty)) as c:
        c.execute("CREATE TABLE other(x)")
    with pytest.raises(dh.HistoryUnavailable):
        dh.open_readonly(empty)


def test_no_writable_fallback(db_file, monkeypatch):
    calls = []
    real = sqlite3.connect

    def spy(*a, **k):
        calls.append((a, k))
        return real(*a, **k)

    monkeypatch.setattr(dh.sqlite3, "connect", spy)
    with closing(dh.open_readonly(db_file)):
        pass

    def refuse(*a, **k):
        calls.append((a, k))
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(dh.sqlite3, "connect", refuse)
    with pytest.raises(dh.HistoryUnavailable):
        dh.open_readonly(db_file)
    assert dh.pool_counts_readonly(db_file, [{"id": 1, "created_at": None}]) is None
    # Every attempt was a read-only URI open; nothing retried with a writable handle.
    assert len(calls) == 3
    assert all(k.get("uri") is True and str(a[0]).endswith("?mode=ro") for a, k in calls)


def test_pool_counts_readonly(db_file):
    with closing(dh.open_readonly(db_file)) as conn:
        pools = [dict(_pool(conn, 1)), dict(_pool(conn, 2))]
    res = dh.pool_counts_readonly(db_file, pools)
    assert res[1]["month_total"] == 2 and res[2]["month_block"] == 1
    assert dh.pool_counts_readonly(db_file.parent / "missing.db", pools) is None


def test_csv_bom_and_formula_escape(conn):
    d = dh.history(conn, _pool(conn, 1), 2026, 12)
    out = dh.to_csv(d["all_events"])
    assert out.startswith("﻿Thời gian,")
    assert "'=evil" in out and ",=evil" not in out
    assert len(out.strip().splitlines()) == 6


def test_parse_params_defaults_and_clamps():
    p = dh.parse_params({})
    assert (p["year"], p["month"], p["day"], p["page"], p["per_page"]) == (2026, 12, None, 1, 25)
    p = dh.parse_params({"page": "0", "per_page": "1000", "q": "a" * 200})
    assert p["page"] == 1 and p["per_page"] == 100 and len(p["q"]) == 80
    assert dh.parse_params({"day": "9"})["day"] == 9
    assert dh.parse_params({"year": "2026", "month": "11", "day": "30"})["day"] == 30


@pytest.mark.parametrize("args", [
    {"year": "2027", "month": "1"},
    {"month": "13"},
    {"month": "x"},
    {"day": "10"},  # future day in the current month
    {"day": "0"},
    {"year": "2026", "month": "2", "day": "29"},
    {"reason": "bogus"},
    {"status": "DROP TABLE"},
])
def test_parse_params_rejects(args):
    with pytest.raises(ValueError):
        dh.parse_params(args)


def _client(db_path):
    flask = pytest.importorskip("flask")
    fl = pytest.importorskip("flask_login")
    app = flask.Flask(__name__)
    app.secret_key = "test"
    lm = fl.LoginManager(app)
    state = {"auth": True}

    class User(fl.UserMixin):
        id = "admin"

    lm.user_loader(lambda _id: None)
    lm.request_loader(lambda _req: User() if state["auth"] else None)
    dh.register_routes(app, lambda: str(db_path))
    return app.test_client(), state


def test_routes(db_file):
    c, state = _client(db_file)
    mtime = db_file.stat().st_mtime_ns

    state["auth"] = False
    r = c.get("/dns-pools/1/history.json")
    assert r.status_code == 401 and r.get_json()["message"]
    state["auth"] = True
    r = c.get("/dns-pools/1/history.json")
    assert r.status_code == 200 and r.headers["Cache-Control"] == "no-store"
    j = r.get_json()
    assert j["month_total"] == 2 and j["month_block"] == 1 and j["blocked_vps"] == 1
    assert j["today_total"] == 1 and j["today_block"] == 1 and j["max_day"] == 9
    assert "all_events" not in j and j["total_events"] == 5 and j["pages"] == 1
    r = c.get("/dns-pools/99/history.json")
    assert r.status_code == 404 and r.get_json()["message"]
    assert c.get("/dns-pools/1/history.json?month=13").status_code == 400
    assert c.get("/dns-pools/1/history.json?day=10").status_code == 400
    r = c.get("/dns-pools/1/history.csv?reason=block")
    assert r.status_code == 200 and r.mimetype == "text/csv"
    assert "attachment" in r.headers["Content-Disposition"]
    body = r.data.decode("utf-8")
    assert body.startswith("﻿") and len(body.strip().splitlines()) == 3
    assert db_file.stat().st_mtime_ns == mtime


def test_routes_503_without_fallback(tmp_path):
    missing = tmp_path / "data" / "relay.db"
    c, _ = _client(missing)
    for url in ("/dns-pools/1/history.json", "/dns-pools/1/history.csv"):
        r = c.get(url)
        assert r.status_code == 503
        assert r.get_json() == {"error": "unavailable", "message": dh.UNAVAILABLE_MESSAGE}
    assert not missing.exists() and not missing.parent.exists()
