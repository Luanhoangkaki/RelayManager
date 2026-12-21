"""Exercise the elected worker against SQLite and a scripted lala.gg endpoint."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
import requests

from app import ip_change_service as service
from test_china_display import panel


def change(panel, sid, **fields):
    with closing(panel.db()) as conn, conn:
        conn.execute("UPDATE servers SET " + ", ".join(f"{key}=?" for key in fields) + " WHERE id=?",
                     (*fields.values(), sid))


def row(panel, sid):
    with closing(panel.db()) as conn:
        return conn.execute("SELECT * FROM servers WHERE id=?", (sid,)).fetchone()


def reply(label=None, *, job="one", status=200, body=None, delay=None):
    body = body if body is not None else {"ok": True, "job": {"id": job, "status": label}}
    return Mock(status_code=status, headers={} if delay is None else {"Retry-After": str(delay)},
                json=lambda: body)


@pytest.fixture
def queue(panel, monkeypatch):
    now = panel.utcnow()
    cfg = panel.load_settings()
    cfg["traffic_data_check_enabled"] = True
    cycle = panel._traffic_cycle_info(cfg, datetime.now(timezone.utc))[0]
    with closing(panel.db()) as conn, conn:
        conn.execute("UPDATE vps_groups SET traffic_limit_gb=100 WHERE name='Default'")
        for sid in (2, 3):
            conn.execute("""INSERT INTO servers (id,server_uuid,name,current_ip,status,last_seen,
                         created_at,updated_at,group_name,dns_family,china_check_enabled)
                         VALUES (?,?,?,?,'ONLINE',?,?,?,'Default','A',1)""",
                         (sid, str(sid), str(sid), f"192.0.2.{sid}", now, now, now))
    for sid in (1, 2, 3):
        change(panel, sid, ip_change_provider="lala.gg", ip_change_token_enc=panel.encrypt_text(f"token-{sid}"),
               agent_token_hash="agent", traffic_updated_at=now, traffic_last_raw_bytes=0, traffic_month_key=cycle)
    http = Mock(side_effect=[])
    monkeypatch.setattr(requests, "request", http)
    return panel, http


def enable_auto(panel, sid):
    change(panel, sid, ip_change_auto_enabled=1, china_outbound_status="BLOCKED",
           china_outbound_last_check=panel.utcnow(), ip_change_outbound_ip=row(panel, sid)["current_ip"])


def due(panel, sid):
    change(panel, sid, ip_change_poll_after=panel.utcnow())
    service._worker_cycle(panel)


def review(panel, sid, outcome):
    with closing(panel.db()) as conn:
        reference = service.recovery_reference(panel, row(panel, sid), service.auto_hold(conn, sid))
    return service.approve_recovery(panel, sid, reference, outcome)[0]


def test_local_vps_error_does_not_block_other_account_slot(queue):
    panel, _ = queue
    change(panel, 1, ip_change_status="INVALID_TOKEN", ip_change_last_error="Provider từ chối API Token.")
    with closing(panel.db()) as conn:
        assert not service._provider_busy(conn)
    change(panel, 1, ip_change_status="PROVIDER_REVIEW",
           ip_change_last_error="Chưa rõ kết quả POST. Cần đối soát.")
    with closing(panel.db()) as conn:
        assert service._provider_busy(conn)


def test_legacy_marker_with_unverified_attempt_still_blocks_account(queue):
    panel, _ = queue
    change(panel, 1, ip_change_status="PROVIDER_REVIEW",
           ip_change_idempotency_key="review-key", ip_change_last_error="Chưa rõ kết quả POST.")
    with closing(panel.db()) as conn:
        conn.execute("INSERT INTO settings(key,value) VALUES(?,?)",
                     (service.LEGACY_REVIEW_PREFIX + "1:review-key", "review-key"))
        assert service._provider_busy(conn)


def test_31_legacy_holds_release_account_after_provider_completion(queue):
    panel, http = queue
    now = datetime.now(timezone.utc)
    statuses = ["VERIFIED"] * 16 + ["NEW_IP_BLOCKED"] * 8 + ["NEEDS_VERIFICATION"] * 7
    with closing(panel.db()) as conn, conn:
        for sid, status in enumerate(statuses, start=4):
            attempt = f"attempt-{sid}"
            job = f"job-{sid}"
            conn.execute("""INSERT INTO servers(id,server_uuid,name,created_at,updated_at,
                            ip_change_status,ip_change_idempotency_key,ip_change_provider_job_id)
                            VALUES (?,?,?,?,?,?,?,?)""",
                         (sid, attempt, attempt, now.isoformat(), now.isoformat(), status, attempt, job))
            server = conn.execute("SELECT * FROM servers WHERE id=?", (sid,)).fetchone()
            service._hold_auto(conn, server)
            conn.execute("INSERT INTO settings(key,value) VALUES (?,?)",
                         (service.LEGACY_REVIEW_PREFIX + f"{sid}:{attempt}", attempt))
            terminal = "Trạng thái lala.gg: completed."
            if sid % 2:
                terminal = "Đã nhận kết quả GET. Chờ heartbeat và kiểm tra kết nối IPv4. " + terminal
            service._insert_history(conn, server, "NEEDS_VERIFICATION", terminal, now, job)
            service._insert_history(conn, server, status, "Kết quả xác minh IPv4.", now, job)
        conn.execute("INSERT INTO settings(key,value) VALUES (?,?)",
                     (service.ACCOUNT_RETRY_AFTER, (now + timedelta(minutes=5)).isoformat()))

    enable_auto(panel, 1)
    http.side_effect = [reply("queued")]
    service._worker_cycle(panel)
    assert row(panel, 1)["ip_change_status"] == "PENDING"
    http.assert_not_called()
    with closing(panel.db()) as conn, conn:
        conn.execute("UPDATE settings SET value=? WHERE key=?", (now.isoformat(), service.ACCOUNT_RETRY_AFTER))

    service._worker_cycle(panel)
    service._worker_cycle(panel)
    assert row(panel, 1)["ip_change_status"] == "POLLING"
    assert [c.args[0] for c in http.call_args_list] == ["POST"]
    with closing(panel.db()) as conn:
        assert set(service.auto_holds(conn)) == set(range(4, 35))
        assert conn.execute("SELECT COUNT(*) FROM settings WHERE key GLOB ?",
                            (service.LEGACY_REVIEW_PREFIX + "*",)).fetchone()[0] == 31
    assert review(panel, 4, "finished")
    with closing(panel.db()) as conn:
        assert not service.auto_hold(conn, 4)
        assert service.auto_hold(conn, 5)


@pytest.mark.parametrize("evidence", ["china_ok", "running", "other_attempt", "legacy_conflict"])
def test_legacy_connectivity_history_without_provider_proof_blocks_post(queue, evidence):
    panel, http = queue
    now = datetime.now(timezone.utc)
    change(panel, 1, ip_change_status="VERIFIED", ip_change_idempotency_key="old",
           ip_change_provider_job_id="job")
    server = row(panel, 1)
    with closing(panel.db()) as conn, conn:
        service._hold_auto(conn, server)
        conn.execute("INSERT INTO settings(key,value) VALUES (?,?)", (service.LEGACY_REVIEW_PREFIX + "1:old", "old"))
        if evidence == "running":
            service._insert_history(conn, server, "POLLING", "Trạng thái lala.gg: running.", now, "job")
        elif evidence == "other_attempt":
            service._insert_history(conn, dict(server, ip_change_idempotency_key="other"), "NEEDS_VERIFICATION",
                                    "Trạng thái lala.gg: completed.", now, "job")
        elif evidence == "legacy_conflict":
            service._insert_history(conn, server, "POLLING", "[Chẩn đoán: conflict, HTTP 409]", now, "job")
            service._insert_history(conn, server, "NEEDS_VERIFICATION",
                                    "Đã nhận kết quả GET. Chờ heartbeat và kiểm tra kết nối IPv4. "
                                    "Trạng thái lala.gg: completed.", now, "job")
        service._insert_history(conn, server, "VERIFIED", "Đã xác minh kết nối IPv4 mới.", now, "job")
    enable_auto(panel, 2)
    service._worker_cycle(panel)
    assert row(panel, 2)["ip_change_status"] == "PENDING"
    http.assert_not_called()


@pytest.mark.parametrize("terminal", ["completed", "succeeded", "success", "failed", "cancelled", "canceled"])
def test_auto_manual_fifo_until_terminal(queue, terminal):
    panel, http = queue
    enable_auto(panel, 1)
    http.side_effect = [reply("queued"), reply("running"), reply(terminal), reply("queued", job="three")]
    service._worker_cycle(panel)
    assert row(panel, 1)["ip_change_mode"] == "auto_dns"
    for sid in (3, 2):  # Arrival order differs from server ID order.
        assert service.start_change(panel, sid)[0]
    key = row(panel, 3)["ip_change_idempotency_key"]
    change(panel, 1, ip_change_last_request_at="2000-01-01T00:00:00+00:00",
           current_ip="192.0.2.44", ip_change_seen_ip="192.0.2.44")
    panel.ensure_schema()  # Simulate initialization over persisted work.
    service._worker_cycle(panel)
    assert http.call_count == 1
    due(panel, 1)
    assert row(panel, 1)["ip_change_status"] == "POLLING"
    assert row(panel, 3)["ip_change_status"] == "PENDING"
    due(panel, 1)
    assert [c.args[0] for c in http.call_args_list] == ["POST", "GET", "GET", "POST"]
    assert all(c.kwargs["timeout"] == 8 for c in http.call_args_list)
    assert http.call_args.kwargs["headers"]["Idempotency-Key"] == key
    assert row(panel, 2)["ip_change_status"] == "PENDING"


@pytest.mark.parametrize("stale", [
    {"ip_change_auto_enabled": 0}, {"china_outbound_status": "OK"}, {"dns_status": "MISMATCH"},
    {"status": "OFFLINE"}, {"ip_change_outbound_ip": "192.0.2.99"},
    {"ip_change_auto_locked_until": "2099-01-01T00:00:00+00:00"},
])
def test_recheck_queued_auto_before_spending_grant(queue, stale):
    panel, http = queue
    assert service.start_change(panel, 1)[0]
    enable_auto(panel, 2)
    http.side_effect = [reply("queued"), reply("completed"), reply("queued", job="three")]
    service._worker_cycle(panel)
    assert row(panel, 2)["ip_change_status"] == "PENDING"
    assert service.start_change(panel, 3)[0]
    change(panel, 2, **stale)
    due(panel, 1)
    assert row(panel, 2)["ip_change_status"] == "CANCELLED"
    assert row(panel, 3)["ip_change_status"] == "POLLING"
    assert [c.args[0] for c in http.call_args_list] == ["POST", "GET", "POST"]
    with closing(panel.db()) as conn:
        assert not conn.execute("SELECT 1 FROM ip_change_attempts WHERE server_id=2").fetchone()


@pytest.mark.parametrize("bad", [
    requests.ReadTimeout(), reply("completed", job="elsewhere"), reply("undocumented"),
    reply(body={"ok": True}), reply(body={"ok": False, "job": {"status": "completed"}}),
    reply(body={"ok": True, "job_id": "other", "job": {"status": "success"}}),
])
def test_uncertain_get_keeps_slot_and_spacing(queue, bad):
    panel, http = queue
    http.side_effect = [reply("queued"), bad]
    for sid in (1, 2):
        assert service.start_change(panel, sid)[0]
    service._worker_cycle(panel)
    due(panel, 1)
    panel.ensure_schema()
    service._worker_cycle(panel)
    assert row(panel, 1)["ip_change_status"] == "POLLING"
    assert row(panel, 2)["ip_change_status"] == "PENDING"
    assert service._parse(row(panel, 1)["ip_change_poll_after"]) > datetime.now(timezone.utc)
    assert [c.args[0] for c in http.call_args_list] == ["POST", "GET"]


@pytest.mark.parametrize("error,state", [
    (requests.ReadTimeout(), "PROVIDER_REVIEW"), (requests.ConnectTimeout(), "PROVIDER_REVIEW"),
    (reply(status=409, body={"error": {"code": "change_in_progress"}, "job": "external"}), "ACCOUNT_BUSY"),
    (reply(status=409, body={"error": "change_in_progress"}), "ACCOUNT_BUSY"),
    (reply(status=409, body={"code": 409, "error_code": "change_in_progress", "job_id": "external"}), "ACCOUNT_BUSY"),
])
def test_uncertain_post_blocks_account_until_review(queue, error, state):
    panel, http = queue
    http.side_effect = [error, reply("queued", job="two")]
    for sid in (1, 2):
        assert service.start_change(panel, sid)[0]
    service._worker_cycle(panel)
    change(panel, 1, ip_change_last_request_at="2000-01-01T00:00:00+00:00",
           current_ip="192.0.2.44", ip_change_seen_ip="192.0.2.44")
    panel.ensure_schema()
    service._worker_cycle(panel)
    assert row(panel, 1)["ip_change_status"] == state
    assert not service.start_change(panel, 1)[0]
    assert service.key_change_problem(row(panel, 1), datetime.now(timezone.utc))
    if state == "ACCOUNT_BUSY":
        assert not review(panel, 1, "not_accepted")
    assert http.call_count == 1
    assert review(panel, 1, "finished")
    service._worker_cycle(panel)
    assert row(panel, 2)["ip_change_status"] == "POLLING"
    assert http.call_count == 2


def test_migrates_multiple_old_jobs_and_keeps_historical_hold(queue):
    panel, http = queue
    for sid in (1, 2):
        change(panel, sid, ip_change_status="VERIFIED_PENDING_DNS", ip_change_idempotency_key=f"key-{sid}",
               ip_change_provider_job_id=str(sid), ip_change_token_verified_at=panel.utcnow())
    with closing(panel.db()) as conn, conn:
        conn.execute("DELETE FROM settings WHERE key='ip_change_lala_queue_v119'")
        service._hold_auto(conn, dict(row(panel, 1), ip_change_idempotency_key="older"))
    panel.ensure_schema()
    assert service.start_change(panel, 3)[0]
    http.side_effect = [reply("completed", job="1"), reply("running", job="2"),
                        reply("completed", job="2"), reply("queued", job="3")]
    service._worker_cycle(panel)
    assert row(panel, 2)["ip_change_status"] == "POLLING"
    due(panel, 2)
    panel.ensure_schema()
    assert row(panel, 3)["ip_change_status"] == "PENDING"
    assert review(panel, 1, "finished")
    service._worker_cycle(panel)
    assert [c.args[0] for c in http.call_args_list] == ["GET", "GET", "GET", "POST"]


def test_concurrent_claim_and_duplicate_submit(queue):
    panel, http = queue
    for sid in (1, 2):
        assert service.start_change(panel, sid)[0]
    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(lambda sid: service._claim(panel, sid), (1, 2)))
        [claim] = [item for item in claims if item]
        http.side_effect = [reply("queued")]
        list(pool.map(lambda _: service._submit(panel, *claim), (1, 2)))
    assert http.call_count == 1
    with closing(panel.db()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM ip_change_attempts").fetchone()[0] == 1


def test_legacy_conflict_job_is_never_polled_as_the_submitted_job(queue):
    panel, http = queue
    change(panel, 1, ip_change_status="POLLING", ip_change_provider_job_id="other-job",
           ip_change_token_verified_at=panel.utcnow(), ip_change_idempotency_key="old")
    with closing(panel.db()) as conn, conn:
        conn.execute("DELETE FROM settings WHERE key='ip_change_lala_queue_v119'")
        service._insert_history(conn, row(panel, 1), "POLLING", "[Chẩn đoán: conflict, HTTP 409, provider_code=redacted]",
                                datetime.now(timezone.utc), job_id="other-job")
    panel.ensure_schema()
    assert service.start_change(panel, 2)[0]
    service._worker_cycle(panel)
    assert row(panel, 1)["ip_change_status"] == "ACCOUNT_BUSY"
    assert not review(panel, 1, "not_accepted")
    http.assert_not_called()


def test_sixth_auto_grant_and_account_retry_after(queue):
    panel, http = queue
    enable_auto(panel, 1)
    now = datetime.now(timezone.utc)
    with closing(panel.db()) as conn, conn:
        for grant in range(5):
            conn.execute("INSERT INTO ip_change_attempts VALUES(?,?,?,?)",
                         (1, str(grant), "auto", (now - timedelta(hours=1)).isoformat()))
    http.side_effect = [reply("completed", delay=720), reply("queued", job="two")]
    service._worker_cycle(panel)
    first = row(panel, 1)
    assert first["ip_change_status"] == "NEEDS_VERIFICATION"
    assert service._parse(first["ip_change_auto_locked_until"]) >= now + timedelta(hours=24)
    assert service.start_change(panel, 2)[0]
    panel.ensure_schema()
    service._worker_cycle(panel)
    assert http.call_count == 1
    with closing(panel.db()) as conn, conn:
        assert service._auto_used(conn, 1, datetime.now(timezone.utc)) == 6
        deadline = conn.execute("SELECT value FROM settings WHERE key=?", (service.ACCOUNT_RETRY_AFTER,)).fetchone()[0]
        assert service._parse(deadline) >= now + timedelta(seconds=720)
        conn.execute("UPDATE settings SET value=? WHERE key=?", (now.isoformat(), service.ACCOUNT_RETRY_AFTER))
    service._worker_cycle(panel)
    assert row(panel, 2)["ip_change_status"] == "POLLING"


def test_auto_disabled_after_claim_never_posts(queue):
    panel, http = queue
    enable_auto(panel, 1)
    service._enqueue_auto(panel, 1)
    item = service._claim(panel, 1)
    assert item
    change(panel, 1, ip_change_auto_enabled=0)
    service._submit(panel, *item)
    assert row(panel, 1)["ip_change_status"] == "CANCELLED"
    http.assert_not_called()
