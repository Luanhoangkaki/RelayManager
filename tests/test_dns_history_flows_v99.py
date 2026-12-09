"""v8.9.9.99: per-day VPS switch flows derived from existing handoffs (read-only)."""
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta

import pytest

from app import dns_history as dh

NOW = datetime(2026, 12, 9, 18, 0, tzinfo=dh.VN_TZ)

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
INSERT = """INSERT INTO dns_pool_handoffs(pool_id,local_code,family,old_server_id,new_server_id,
            phase,trigger_reason,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)"""
DAY = (2026, 12, 9)


def vn(hms, day="09"):
    """VN-time clock string on 2026-12-<day> -> UTC ISO timestamp stored in the db."""
    h, m, s = (int(x) for x in hms.split(":"))
    dt = datetime(2026, 12, int(day), h, m, s, tzinfo=dh.VN_TZ).astimezone(dh.timezone.utc)
    return dt.isoformat()


def ev(local, family, old, new, hms, reason="IPV4_BLOCKED", phase="DONE", pool=1, day="09"):
    t = vn(hms, day)
    return (pool, local, family, old, new, phase, reason, t, t)


@pytest.fixture(autouse=True)
def fixed_now(monkeypatch):
    monkeypatch.setattr(dh, "vn_now", lambda: NOW)


def make_db(tmp_path, rows, name="relay.db"):
    path = tmp_path / name
    with closing(sqlite3.connect(path)) as c:
        c.executescript(SCHEMA)
        c.execute("INSERT INTO dns_pools(name,source_group,dns_family,created_at) VALUES(?,?,?,?)",
                  ("intd1.example.com", "Default", "A", "2026-01-01T00:00:00+00:00"))
        c.execute("INSERT INTO dns_pools(name,source_group,dns_family,created_at) VALUES(?,?,?,?)",
                  ("intd6.example.com", "Default", "AAAA", "2026-01-01T00:00:00+00:00"))
        c.executemany("INSERT INTO servers(id,name) VALUES(?,?)", [(i, f"vps-{i:02d}") for i in range(1, 15)])
        c.executemany(INSERT, rows)
        c.commit()
    return path


def flows(path, day=DAY[2], pool=1):
    with closing(dh.open_readonly(path)) as conn:
        p = conn.execute("SELECT * FROM dns_pools WHERE id=?", (pool,)).fetchone()
        return dh.flows_for_day(conn, p, 2026, 12, day)


def pairs(flow):
    return [(e["old_server_id"], e["new_server_id"]) for e in flow["events"]]


def test_matching_vps_ids_are_unidentified_in_time_order(tmp_path):
    p = make_db(tmp_path, [ev("JP", "A", 2, 4, "11:00:00"), ev("JP", "A", 1, 2, "10:00:00"),
                           ev("JP", "A", 4, 2, "12:00:00", "OFFLINE")])
    d = flows(p)
    assert d["flow_count"] == 0 and d["total"] == 3 and d["unidentified"]["total"] == 3
    f = d["unidentified"]
    assert pairs(f) == [(1, 2), (2, 4), (4, 2)]
    assert all("step" not in e and e["local"] == "JP" for e in f["events"])
    assert f["events"][0]["old_server"] == "vps-01" and f["events"][0]["new_server"] == "vps-02"
    assert f["events"][2]["reason"] == dh.CATEGORY_LABELS["offline"] and f["events"][2]["phase_label"] == "Hoàn tất"


def test_interleaved_switches_do_not_prove_two_flows(tmp_path):
    p = make_db(tmp_path, [
        ev("JP", "A", 1, 2, "10:00:00"), ev("JP", "A", 5, 6, "10:05:00"),
        ev("JP", "A", 2, 3, "11:00:00"), ev("JP", "A", 6, 7, "11:05:00"),
        ev("JP", "A", 3, 8, "12:00:00")])
    d = flows(p)
    assert d["flow_count"] == 0 and d["unidentified"]["total"] == d["total"] == 5
    assert pairs(d["unidentified"]) == [(1, 2), (5, 6), (2, 3), (6, 7), (3, 8)]


def test_many_flows_across_locals_and_ordering_by_first_event(tmp_path):
    p = make_db(tmp_path, [
        ev("SG", "A", 9, 10, "08:00:00"), ev("JP", "A", 1, 2, "07:00:00"),
        ev("HK", "A", 12, 13, "10:00:00")])
    d = flows(p)
    assert [(f["label"], f["local"], f["total"]) for f in d["flows"]] == [
        ("Luồng 01", "JP", 1), ("Luồng 02", "SG", 1), ("Luồng 03", "HK", 1)]
    assert d["total"] == 3


def test_simultaneous_events_same_second_are_ordered_by_id(tmp_path):
    p = make_db(tmp_path, [ev("JP", "A", 1, 2, "10:00:00"), ev("JP", "A", 2, 3, "10:00:00"),
                           ev("SG", "A", 5, 6, "10:00:00"), ev("SG", "A", 6, 7, "10:00:00")])
    d = flows(p)
    assert d["flow_count"] == 0 and d["unidentified"]["total"] == 4
    assert [e["id"] for e in d["unidentified"]["events"]] == [1, 2, 3, 4]


def test_disconnected_switches_at_identical_timestamp_do_not_prove_distinct_flows(tmp_path):
    p = make_db(tmp_path, [ev("JP", "A", 1, 2, "10:00:00"), ev("JP", "A", 5, 6, "10:00:00")])
    d = flows(p)
    assert d["flows"] == []
    assert pairs(d["unidentified"]) == [(1, 2), (5, 6)]


def test_vps_moving_between_locals_does_not_cross_link(tmp_path):
    p = make_db(tmp_path, [ev("JP", "A", 1, 2, "10:00:00"), ev("SG", "A", 2, 3, "10:30:00")])
    d = flows(p)
    assert d["flow_count"] == 2 and d["unidentified"]["total"] == 0
    assert {(f["local"], tuple(pairs(f))) for f in d["flows"]} == {
        ("JP", ((1, 2),)), ("SG", ((2, 3),))}


def test_broken_sequential_chains_go_to_unidentified(tmp_path):
    # 1->2 then 7->8 in the same Local+family: could be one slot with a missing link.
    p = make_db(tmp_path, [ev("JP", "A", 1, 2, "10:00:00"), ev("JP", "A", 7, 8, "11:00:00")])
    d = flows(p)
    assert d["flow_count"] == 0 and d["total"] == 2 and d["unidentified"]["total"] == 2
    assert {e["why"] for e in d["unidentified"]["events"]} == {"unverified"}
    assert all(e["why_label"] for e in d["unidentified"]["events"])
    # Matching IDs in each apparent chain still do not establish continuity.
    p2 = make_db(tmp_path, name="b.db", rows=[
        ev("JP", "A", 1, 2, "10:00:00"), ev("JP", "A", 2, 3, "10:10:00"),
        ev("JP", "A", 7, 8, "11:00:00"), ev("JP", "A", 8, 9, "11:10:00")])
    d2 = flows(p2)
    assert d2["flow_count"] == 0 and d2["unidentified"]["total"] == 4


def test_isolated_switch_represents_only_the_selected_day(tmp_path):
    p = make_db(tmp_path, [ev("JP", "A", 1, 2, "10:00:00")])
    d = flows(p)
    assert d["flow_count"] == 1 and d["flows"][0]["total"] == 1 and d["unidentified"]["total"] == 0
    # An unrelated older chain cannot confirm or extend the selected day's single event.
    p2 = make_db(tmp_path, name="x.db", rows=[
        ev("JP", "A", 5, 6, "10:00:00", day="01"), ev("JP", "A", 6, 7, "10:00:00", day="02"),
        ev("JP", "A", 1, 2, "10:00:00")])
    d2 = flows(p2)
    assert d2["flow_count"] == 1 and d2["unidentified"]["total"] == 0
    assert pairs(d2["flows"][0]) == [(1, 2)]


def test_unrelated_history_does_not_confirm_an_apparent_link(tmp_path):
    p = make_db(tmp_path, [ev("JP", "A", 5, 6, "10:00:00", day="01"),
                           ev("JP", "A", 1, 2, "10:00:00"), ev("JP", "A", 2, 3, "11:00:00")])
    d = flows(p)
    assert d["flow_count"] == 0 and pairs(d["unidentified"]) == [(1, 2), (2, 3)]


def test_chain_spanning_days_only_shows_that_days_events(tmp_path):
    p = make_db(tmp_path, [ev("JP", "A", 1, 2, "23:00:00", day="08"), ev("JP", "A", 2, 3, "01:00:00"),
                           ev("JP", "A", 3, 4, "02:00:00"), ev("JP", "A", 4, 5, "09:00:00")])
    d = flows(p)
    assert d["flow_count"] == 0 and pairs(d["unidentified"]) == [(2, 3), (3, 4), (4, 5)]
    assert flows(p, day=8)["flows"][0]["total"] == 1


def test_vps_reuse_with_two_recorded_destinations_stays_unidentified(tmp_path):
    p = make_db(tmp_path, [ev("JP", "A", 1, 2, "10:00:00"), ev("JP", "A", 5, 2, "10:05:00"),
                           ev("JP", "A", 2, 9, "11:00:00")])
    d = flows(p)
    assert d["flow_count"] == 0 and d["unidentified"]["total"] == 3
    assert {e["why"] for e in d["unidentified"]["events"]} == {"unverified"}
    assert pairs(d["unidentified"]) == [(1, 2), (5, 2), (2, 9)]


def test_reassignment_without_a_handoff_cannot_merge_slots(tmp_path):
    p = make_db(tmp_path, [
        ev("JP", "A", 1, 2, "09:00:00"),  # slot 1
        ev("JP", "A", 5, 6, "09:05:00"),  # slot 2
        # Unrecorded in handoffs: slot 1 is refilled with VPS 9 and
        # slot 2 is refilled with VPS 2 after both replacements are detached.
        ev("JP", "A", 2, 3, "11:00:00"),  # slot 2
        ev("JP", "A", 9, 10, "12:00:00"),  # slot 1
    ])
    response = _client(p)[0].get("/dns-pools/1/history-flows.json?day=9")
    assert response.status_code == 200
    d = response.get_json()
    assert d["flows"] == [] and d["total"] == d["unidentified"]["total"] == 4
    assert pairs(d["unidentified"]) == [(1, 2), (5, 6), (2, 3), (9, 10)]


def test_reused_vps_across_days_remains_unidentified(tmp_path):
    p = make_db(tmp_path, [ev("JP", "A", 3, 1, "10:00:00", day="08"), ev("JP", "A", 1, 2, "12:00:00", day="08"),
                           ev("JP", "A", 1, 2, "00:30:00"), ev("JP", "A", 2, 4, "06:00:00"),
                           ev("JP", "A", 4, 1, "13:00:00")])
    d = flows(p)
    assert d["flow_count"] == 0 and d["unidentified"]["total"] == 3
    assert pairs(d["unidentified"]) == [(1, 2), (2, 4), (4, 1)]
    assert flows(p, day=8)["unidentified"]["total"] == 2


def test_ipv4_and_ipv6_are_never_mixed(tmp_path):
    rows = [ev("JP", "A", 1, 2, "10:00:00"), ev("JP", "AAAA", 2, 3, "10:15:00", "IPV6_BLOCKED")]
    p = make_db(tmp_path, rows)
    d = flows(p)
    assert d["flow_count"] == 2
    by_family = {f["family"]: f for f in d["flows"]}
    assert by_family["A"]["family_label"] == "IPv4 (A)" and by_family["AAAA"]["family_label"] == "IPv6 (AAAA)"
    assert {e["family"] for e in by_family["AAAA"]["events"]} == {"IPv6 (AAAA)"}
    assert {e["family"] for e in by_family["A"]["events"]} == {"IPv4 (A)"}
    assert by_family["AAAA"]["events"][0]["reason_code"] == "IPV6_BLOCKED"


def test_pool_scope_is_respected(tmp_path):
    p = make_db(tmp_path, [ev("JP", "A", 1, 2, "10:00:00"), ev("JP", "A", 2, 3, "11:00:00"),
                           ev("JP", "A", 1, 2, "10:00:00", pool=2)])
    first, second = flows(p, pool=1), flows(p, pool=2)
    assert first["total"] == first["unidentified"]["total"] == 2
    assert second["total"] == 1 and [e["id"] for e in second["flows"][0]["events"]] == [3]


def test_empty_day(tmp_path):
    p = make_db(tmp_path, [ev("JP", "A", 1, 2, "10:00:00")])
    d = flows(p, day=3)
    assert d["total"] == 0 and d["flows"] == [] and d["unidentified"] == {"total": 0, "events": []}
    assert d["incomplete"] == 0 and d["date"] == "2026-12-03"


def test_completion_time_is_utc7_to_the_second(tmp_path):
    rows = [(1, "JP", "A", 1, 2, "DONE", "IPV4_BLOCKED", "2026-12-08T17:20:00+00:00", "2026-12-08T17:30:45+00:00")]
    d = flows(make_db(tmp_path, rows))
    assert d["flows"][0]["events"][0]["time"] == "2026-12-09 00:30:45"
    assert d["flows"][0]["first_time"] == d["flows"][0]["last_time"] == "2026-12-09 00:30:45"


def test_day_query_matches_legacy_formats_and_exact_midnight_bounds(tmp_path):
    base = ev("JP", "A", 1, 2, "10:00:00")[:7]
    rows = [base + (created, updated) for created, updated in [
        ("2026-12-08T17:00:00+00:00", None),
        ("2026-12-01T17:00:00+00:00", "2026-12-09T16:59:59.999999+00:00"),
        ("2026-12-09T17:00:00.000000+00:00", None),
        ("2026-12-08T16:59:59.999999+00:00", None),
        ("2026-12-08 17:00:00", "invalid"),
        ("2026-12-01T10:00:00Z", "2026-12-10T06:30:00+14:00"),
        ("2026-12-01T10:00:00Z", "2026-12-08T05:00:00-12:00"),
        (None, "2026-W50-3T04:00:00Z"),
        (vn("10:00:00"), "2026-12-01T17:00:00+00:00"),
        (vn("10:00:00"), "2026-12-09T17:00:00+00:00"),
        (" \t2026-12-08T17:00:00Z ", None),
    ]]
    p = make_db(tmp_path, rows)
    with closing(dh.open_readonly(p)) as conn:
        pool = conn.execute("SELECT * FROM dns_pools WHERE id=1").fetchone()
        old = dh.history(conn, pool, *DAY)
        d = dh.flows_for_day(conn, pool, *DAY)
    expected = {1, 2, 5, 6, 7, 11}
    if dh.parse_ts(rows[7][-1]) is not None:
        expected.add(8)  # ISO week-date support depends on the Python runtime.
    assert {e["id"] for e in old["all_events"]} == expected
    assert {e["id"] for e in d["unidentified"]["events"]} == expected
    assert d["total"] == len(expected)


def test_missing_scope_does_not_verify_even_an_isolated_event(tmp_path):
    p = make_db(tmp_path, [ev("", "A", 1, 2, "10:00:00"),
                           ev("JP", "", 3, 4, "11:00:00")])
    d = flows(p)
    assert d["flows"] == []
    assert pairs(d["unidentified"]) == [(1, 2), (3, 4)]


def test_incomplete_and_stale_events_are_not_counted(tmp_path):
    rows = [ev("JP", "A", 1, 2, "10:00:00"), ev("JP", "A", 2, 3, "11:00:00"),
            ev("JP", "A", 3, 4, "12:00:00", phase="ERROR"), ev("JP", "A", 3, 4, "12:30:00", phase="ADDING"),
            ev("JP", "A", 3, None, "13:00:00"),  # DONE without a new VPS
            (1, "JP", "A", 8, 9, "DONE", "OFFLINE", "2025-12-01T00:00:00+00:00", vn("14:00:00"))]  # created before pool
    d = flows(make_db(tmp_path, rows))
    assert d["total"] == d["unidentified"]["total"] == 2 and d["incomplete"] == 3


def test_totals_reconcile_with_history_stats_every_day(tmp_path):
    rows = [
        ev("JP", "A", 1, 2, "00:00:00", day="01"), ev("JP", "A", 2, 3, "10:00:00", day="01"),
        ev("JP", "A", 7, 8, "11:00:00", day="01"),
        ev("JP", "A", 3, 4, "10:00:00", day="05"), ev("SG", "A", 9, 10, "10:00:00", day="05"),
        ev("SG", "A", 10, 11, "10:30:00", day="05"), ev("JP", "AAAA", 1, 2, "10:00:00", day="05"),
        ev("JP", "A", 4, 5, "23:59:59", day="08"), ev("JP", "A", 5, 6, "00:00:00", day="09"),
        ev("JP", "A", 6, 1, "17:59:59", day="09"), ev("JP", "A", 1, 2, "12:00:00", day="09", phase="ERROR"),
        ev("JP", "A", 5, 2, "10:05:00", day="02"), ev("JP", "A", 2, 9, "11:00:00", day="02"),
    ]
    path = make_db(tmp_path, rows)
    with closing(dh.open_readonly(path)) as conn:
        pool = conn.execute("SELECT * FROM dns_pools WHERE id=1").fetchone()
        hist = dh.history(conn, pool, 2026, 12)
        for day in range(1, 10):
            d = dh.flows_for_day(conn, pool, 2026, 12, day)
            stat = hist["per_day"][day - 1]["total"]
            assert d["total"] == stat, day
            assert sum(f["total"] for f in d["flows"]) + d["unidentified"]["total"] == stat, day
            ids = [e["id"] for f in d["flows"] for e in f["events"]]
            ids += [e["id"] for e in d["unidentified"]["events"]]
            expected = [e["id"] for e in hist["all_events"]
                        if e["time"].startswith(f"2026-12-{day:02}") and e["phase"] == "DONE"
                        and e["new_server_id"] is not None]
            assert sorted(ids) == sorted(expected)
            if day == 9:
                assert stat == 2 and d["incomplete"] == 1


def test_flows_for_day_is_read_only(tmp_path):
    p = make_db(tmp_path, [ev("JP", "A", 1, 2, "10:00:00"), ev("JP", "A", 2, 3, "11:00:00")])
    mtime = p.stat().st_mtime_ns
    with closing(dh.open_readonly(p)) as conn:
        pool = conn.execute("SELECT * FROM dns_pools WHERE id=1").fetchone()
        before = conn.total_changes
        assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("DELETE FROM dns_pool_handoffs")
        dh.flows_for_day(conn, pool, 2026, 12, 9)
        assert conn.total_changes == before
    assert p.stat().st_mtime_ns == mtime


def test_existing_history_payload_unchanged_by_flow_module(tmp_path):
    p = make_db(tmp_path, [ev("JP", "A", 1, 2, "10:00:00"), ev("JP", "A", 2, 3, "11:00:00")])
    with closing(dh.open_readonly(p)) as conn:
        pool = conn.execute("SELECT * FROM dns_pools WHERE id=1").fetchone()
        d = dh.history(conn, pool, 2026, 12, day=9)
    assert d["total_events"] == 2 and d["month_total"] == 2 and "flows" not in d
    assert len(dh.to_csv(d["all_events"]).strip().splitlines()) == 3


# --- routes ---------------------------------------------------------------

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


def test_flows_route(tmp_path):
    p = make_db(tmp_path, [ev("JP", "A", 1, 2, "10:00:00"), ev("SG", "A", 2, 3, "11:00:00")])
    c, state = _client(p)
    mtime = p.stat().st_mtime_ns
    url = "/dns-pools/1/history-flows.json?year=2026&month=12&day=9"
    r = c.get(url)
    assert r.status_code == 200 and r.headers["Cache-Control"] == "no-store"
    j = r.get_json()
    assert j["total"] == j["flow_count"] == 2 and j["flows"][0]["label"] == "Luồng 01"
    assert c.get("/dns-pools/1/history-flows.json?year=2026&month=12").status_code == 400  # day required
    assert c.get("/dns-pools/1/history-flows.json?day=10").status_code == 400  # future day
    assert c.get("/dns-pools/1/history-flows.json?day=x").status_code == 400
    assert c.get("/dns-pools/99/history-flows.json?day=9").status_code == 404
    state["auth"] = False
    assert c.get(url).status_code == 401
    assert p.stat().st_mtime_ns == mtime


def test_flows_route_503_without_fallback(tmp_path):
    missing = tmp_path / "data" / "relay.db"
    c, _ = _client(missing)
    r = c.get("/dns-pools/1/history-flows.json?day=9")
    assert r.status_code == 503 and r.get_json()["message"] == dh.UNAVAILABLE_MESSAGE
    assert not missing.exists() and not missing.parent.exists()


def test_flows_route_rejects_invalid_pool_id_before_opening_sqlite(tmp_path):
    c, _ = _client(tmp_path / "missing.db")
    for pool_id in ("0", "-1", "x", "9223372036854775808", "9" * 5000):
        r = c.get(f"/dns-pools/{pool_id}/history-flows.json?day=9")
        assert r.status_code == 400 and r.get_json()["error"] == "invalid pool_id"


def test_day_query_passes_only_the_selected_day_to_python(tmp_path, monkeypatch):
    before_day = [ev("JP", "A", 2 * i + 1, 2 * i + 2, "09:00:00", day="01")
                  for i in range(5000)]
    selected_day = [ev("JP", "A", 10001 + i, 10002 + i, "10:00:00") for i in range(1200)]
    path = make_db(tmp_path, before_day + selected_day)
    parsed = []
    parse = dh._event_time

    def track(row):
        parsed.append(row["updated_at"])
        return parse(row)

    monkeypatch.setattr(dh, "_event_time", track)
    with closing(dh.open_readonly(path)) as conn:
        pool = conn.execute("SELECT * FROM dns_pools WHERE id=1").fetchone()
        queries = []
        conn.set_trace_callback(queries.append)
        empty = dh.flows_for_day(conn, pool, 2026, 12, 8)
        assert empty["total"] == 0 and parsed == []
        d = dh.flows_for_day(conn, pool, *DAY)

    assert set(parsed) == {vn("10:00:00")}
    assert d["total"] == d["unidentified"]["total"] == len(selected_day)
    assert [e["id"] for e in d["unidentified"]["events"]] == list(range(5001, 6201))
    assert sum("FROM dns_pool_handoffs" in q for q in queries) == 2
    assert sum("FROM servers" in q for q in queries) == 3


def test_eight_thousand_disconnected_switches_report_limit_without_partial_totals(tmp_path):
    start, _ = dh.day_bounds(*DAY)
    rows = []
    for i in range(8000):
        ts = (start + timedelta(seconds=i)).isoformat()
        rows.append((1, "JP", "A", 2 * i + 1, 2 * i + 2, "DONE", "IPV4_BLOCKED", ts, ts))
    c, _ = _client(make_db(tmp_path, rows))
    r = c.get("/dns-pools/1/history-flows.json?day=9")
    assert r.status_code == 422 and r.headers["Cache-Control"] == "no-store"
    assert r.get_json() == {"error": "flow_limit", "message": dh.FLOW_LIMIT_MESSAGE}
    assert c.get("/dns-pools/1/history.json?day=9").get_json()["total_events"] == len(rows)


def test_scan_budget_limits_empty_day_and_clears_after_interruption(tmp_path, monkeypatch):
    rows = [ev("JP", "A", 1, 2, "10:00:00", day="01")] * 300
    p = make_db(tmp_path, rows)
    c, _ = _client(p)
    monkeypatch.setattr(dh, "FLOW_SCAN_BUDGET", 1000)
    r = c.get("/dns-pools/1/history-flows.json?day=9")
    assert r.status_code == 422 and r.get_json()["error"] == "flow_limit"
    with closing(dh.open_readonly(p)) as conn:
        pool = conn.execute("SELECT * FROM dns_pools WHERE id=1").fetchone()
        with pytest.raises(dh.FlowLimitExceeded):
            dh.flows_for_day(conn, pool, *DAY)
        assert conn.execute("SELECT count(*) FROM dns_pool_handoffs").fetchone()[0] == len(rows)


def test_flow_failure_is_isolated_from_history_routes(tmp_path, monkeypatch):
    p = make_db(tmp_path, [ev("JP", "A", 1, 2, "10:00:00")])
    c, _ = _client(p)

    def boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(dh, "flows_for_day", boom)
    r = c.get("/dns-pools/1/history-flows.json?day=9")
    assert r.status_code == 500 and r.get_json()["error"] == "flow_error"
    assert c.get("/dns-pools/1/history.json?day=9").status_code == 200
    assert c.get("/dns-pools/1/history.csv").status_code == 200
