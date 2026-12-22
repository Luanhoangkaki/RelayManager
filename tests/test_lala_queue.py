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
        assert not service._provider_busy(conn)


def test_legacy_marker_with_unverified_attempt_blocks_only_target(queue):
    panel, _ = queue
    change(panel, 1, ip_change_status="PROVIDER_REVIEW",
           ip_change_idempotency_key="review-key", ip_change_last_error="Chưa rõ kết quả POST.")
    with closing(panel.db()) as conn:
        conn.execute("INSERT INTO settings(key,value) VALUES(?,?)",
                     (service.LEGACY_REVIEW_PREFIX + "1:review-key", "review-key"))
        assert not service._provider_busy(conn)
    assert not service.start_change(panel, 1)[0]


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


@pytest.mark.parametrize("proven_count", [0, 2])
def test_production_bulk_recovery_31_markers_seven_held_blocked(queue, monkeypatch, proven_count):
    panel, http = queue
    now = datetime.now(timezone.utc)
    old = (now - timedelta(days=3)).isoformat()
    statuses = ["VERIFIED"] * 16 + ["NEW_IP_BLOCKED"] * 8 + ["NEEDS_VERIFICATION"] * 7
    blocked = range(28, 35)
    source = row(panel, 1)
    monkeypatch.setattr(service, "wake_worker", Mock())
    with closing(panel.db()) as conn, conn:
        for sid, status in enumerate(statuses, start=4):
            ip = f"192.0.2.{sid}"
            conn.execute("""INSERT INTO servers (id,server_uuid,name,current_ip,status,last_seen,created_at,updated_at,
                group_name,dns_family,china_check_enabled,ip_change_provider,ip_change_token_enc,
                agent_token_hash,traffic_updated_at,traffic_last_raw_bytes,traffic_month_key,
                ip_change_status,ip_change_idempotency_key,ip_change_provider_job_id,ip_change_last_request_at,
                ip_change_blocked_ip,ip_change_mode)
                VALUES (?,?,?,?,'ONLINE',?,?,?,'Default','A',1,'lala.gg',?, 'agent',?,0,?,?,?,?,?,?, 'auto_dns')""",
                         (sid, f"legacy-{sid}", f"Legacy {sid}", ip, now.isoformat(), old, old,
                          panel.encrypt_text(f"token-{sid}"), now.isoformat(), source["traffic_month_key"],
                          status, f"old-{sid}", None if sid % 2 else "", old, ip))
            server = conn.execute("SELECT * FROM servers WHERE id=?", (sid,)).fetchone()
            service._hold_auto(conn, server)
            conn.execute("INSERT INTO settings VALUES (?,?)",
                         (f"{service.LEGACY_REVIEW_PREFIX}{sid}:old-{sid}", f"old-{sid}"))
            if sid in blocked[:proven_count]:
                status_from_provider, message = ("NEEDS_VERIFICATION", "Trạng thái lala.gg: completed.")
                if sid != blocked[0]:
                    status_from_provider = "POLLING"
                    message = "Đã nhận Job ID. Chờ kiểm tra và heartbeat. Trạng thái lala.gg: completed."
                service._insert_history(conn, server, status_from_provider, message,
                                        now - timedelta(days=3), f"previous-job-{sid}")
            service._insert_history(conn, server, status, "Kết quả kiểm tra IPv4 cũ.", now)
        conn.execute("INSERT INTO settings VALUES (?,?)",
                     (service.ACCOUNT_RETRY_AFTER, (now + timedelta(minutes=10)).isoformat()))
    for sid in blocked:
        enable_auto(panel, sid)
    panel.ensure_schema()
    with closing(panel.db()) as conn:
        assert set(service.auto_holds(conn)) == set(range(4, 35))
    assert all(not row(panel, sid)["ip_change_provider_job_id"] for sid in blocked)

    client = panel.app.test_client()
    assert client.post("/ip-change/legacy-recovery", data={"action": "check"}).status_code == 403
    with client.session_transaction() as session:
        session["_user_id"] = "admin"
    page = client.get("/ip-change")
    assert "31 lượt cũ thiếu Job ID" in page.text
    assert page.text.count("Có bằng chứng kết thúc") == proven_count
    with client.session_transaction() as session:
        csrf = session["ip_change_csrf"]

    # The worker releases only what is backed by evidence. It cannot POST for either group yet.
    service._worker_cycle(panel)
    http.assert_not_called()
    with closing(panel.db()) as conn:
        assert set(service.auto_holds(conn)) == set(range(4, 35)) - set(blocked[:proven_count])
        refs = [item["reference"] for item in service.legacy_recovery_items(panel, conn)
                if item["server_id"] in blocked]
    assert len(refs) == 7 - proven_count
    for ref in refs:
        assert f'value="{ref}"' in page.text

    form = {"csrf_token": csrf, "action": "confirm", "provider_outcome": "finished", "attempt": refs}
    # A stale or forged selection must roll back the whole batch.
    assert client.post("/ip-change/legacy-recovery", data=dict(form, attempt=[*refs, "invalid"])).status_code == 302
    with closing(panel.db()) as conn:
        assert all(service.auto_hold(conn, sid) for sid in blocked[proven_count:])
    assert client.post("/ip-change/legacy-recovery", data=form).status_code == 302
    assert client.post("/ip-change/legacy-recovery", data=form).status_code == 302  # Replay is stale.
    http.assert_not_called()
    assert [row(panel, sid)["ip_change_status"] for sid in blocked] == ["RECOVERY_APPROVED"] * 7
    with closing(panel.db()) as conn:
        assert set(service.auto_holds(conn)) == set(range(4, 28))
        assert conn.execute("SELECT COUNT(*) FROM ip_change_history WHERE status='RECOVERY_APPROVED'").fetchone()[0] == 7

    with closing(panel.db()) as conn, conn:
        conn.execute("UPDATE settings SET value=? WHERE key=?", (old, service.ACCOUNT_RETRY_AFTER))
        assert not service._provider_busy(conn)
    service._worker_cycle(panel)
    http.assert_not_called()  # Evidence used before approval cannot authorize a new POST.
    for sid in blocked:
        change(panel, sid, last_seen=panel.utcnow(), ip_change_ipv4_confirmed_at=panel.utcnow())
        enable_auto(panel, sid)

    http.side_effect = [response for sid in blocked
                        for response in (reply("queued", job=f"job-{sid}"), reply("completed", job=f"job-{sid}"))]
    service._worker_cycle(panel)
    service._worker_cycle(panel)
    assert [call.args[0] for call in http.call_args_list] == ["POST"]
    assert sum(row(panel, sid)["ip_change_status"] in service.QUEUE_STATES for sid in blocked) == 5
    for sid in blocked:
        assert row(panel, sid)["ip_change_status"] == "POLLING"
        due(panel, sid)
        current = row(panel, sid)
        assert current["ip_change_status"] == "NEEDS_VERIFICATION"
        assert service.request_wait_until(current) >= service._parse(current["ip_change_last_request_at"]) + service.COOLDOWN
        assert sum(row(panel, other)["ip_change_status"] in service.QUEUE_STATES for other in blocked) <= 5

    calls = http.call_args_list
    assert [call.args[0] for call in calls] == ["POST", "GET"] * 7
    assert [call.kwargs["headers"]["Authorization"] for call in calls[::2]] == [
        f"Bearer token-{sid}" for sid in blocked]
    assert len({call.kwargs["headers"]["Idempotency-Key"] for call in calls[::2]}) == 7
    assert all(call.args[1].endswith(f"?id=job-{sid}") for call, sid in zip(calls[1::2], blocked))
    assert [row(panel, sid)["ip_change_status"] for sid in range(4, 28)] == statuses[:24]
    assert not service.start_change(panel, 4)[0]
    with closing(panel.db()) as conn:
        assert set(service.auto_holds(conn)) == set(range(4, 28))
        assert conn.execute("SELECT COUNT(*) FROM settings WHERE key GLOB ?",
                            (service.LEGACY_REVIEW_PREFIX + "*",)).fetchone()[0] == 24
        assert conn.execute("SELECT COUNT(*) FROM ip_change_attempts WHERE mode='auto_dns'").fetchone()[0] == 7
    service._worker_cycle(panel)
    assert http.call_count == 14


def test_legacy_review_requires_new_heartbeat_and_china_check_for_auto(queue):
    panel, http = queue
    enable_auto(panel, 1)
    now = panel.utcnow()
    server = row(panel, 1)
    change(panel, 1, ip_change_status="VERIFIED", ip_change_idempotency_key="old",
           ip_change_ipv4_confirmed_at=now)
    with closing(panel.db()) as conn, conn:
        conn.execute("INSERT INTO settings VALUES (?,?)", (service.LEGACY_REVIEW_PREFIX + "1:old", "old"))
        conn.execute("INSERT INTO settings VALUES (?,?)",
                     (service._key_reservation(panel, "token-1"), "1:old:post"))
    service._worker_cycle(panel)
    http.assert_not_called()
    assert not service.start_change(panel, 1)[0]
    with closing(panel.db()) as conn, conn:
        with pytest.raises(ValueError, match=service.LEGACY_REVIEW_MESSAGE):
            panel._ip_change_save(conn, row(panel, 1), "lala.gg", "replacement", None, True)
    assert review(panel, 1, "finished")
    with closing(panel.db()) as conn:
        assert not service.server_has_reserved_key(conn, 1)
    service._worker_cycle(panel)
    http.assert_not_called()

    change(panel, 1, last_seen=panel.utcnow(), ip_change_ipv4_confirmed_at=panel.utcnow())
    service._worker_cycle(panel)
    http.assert_not_called()

    enable_auto(panel, 1)
    service._enqueue_auto(panel, 1)
    assert row(panel, 1)["ip_change_status"] == "PENDING"
    change(panel, 1, china_outbound_last_check=now)
    service._worker_cycle(panel)
    assert row(panel, 1)["ip_change_status"] == "CANCELLED"
    http.assert_not_called()

    enable_auto(panel, 1)
    http.side_effect = [reply("queued")]
    service._worker_cycle(panel)
    assert row(panel, 1)["ip_change_status"] == "POLLING"
    assert http.call_count == 1
    assert row(panel, 1)["current_ip"] == server["current_ip"]


@pytest.mark.parametrize("unreliable", ["connectivity", "different_attempt", "conflict", "other_job",
                                        "legacy_get", "later_poll", "later_post"])
def test_legacy_evidence_does_not_clear_uncertain_attempt(queue, unreliable):
    panel, http = queue
    enable_auto(panel, 1)
    change(panel, 1, ip_change_status="VERIFIED", ip_change_idempotency_key="old")
    now = datetime.now(timezone.utc)
    server = row(panel, 1)
    with closing(panel.db()) as conn, conn:
        service._hold_auto(conn, server)
        conn.execute("INSERT INTO settings VALUES (?,?)", (service.LEGACY_REVIEW_PREFIX + "1:old", "old"))
        if unreliable == "connectivity":
            service._insert_history(conn, server, "VERIFIED", "Đã xác minh kết nối IPv4 mới.", now)
        elif unreliable == "different_attempt":
            service._insert_history(conn, dict(server, ip_change_idempotency_key="different"),
                                    "NEEDS_VERIFICATION", "Trạng thái lala.gg: completed.", now, "job")
        elif unreliable == "legacy_get":
            service._insert_history(conn, server, "NEEDS_VERIFICATION",
                                    "Đã nhận kết quả GET. Chờ heartbeat và kiểm tra kết nối IPv4. "
                                    "Trạng thái lala.gg: completed.", now, "job")
        else:
            if unreliable == "conflict":
                service._insert_history(conn, server, "POLLING", "[Chẩn đoán: conflict, HTTP 409]", now, "job")
            service._insert_history(conn, server, "NEEDS_VERIFICATION", "Trạng thái lala.gg: completed.", now, "job")
            if unreliable == "other_job":
                service._insert_history(conn, server, "NEEDS_VERIFICATION", "Trạng thái lala.gg: completed.", now, "other")
            if unreliable == "later_poll":
                service._insert_history(conn, server, "POLLING", "Trạng thái lala.gg: running.", now, "job")
            if unreliable == "later_post":
                service._insert_history(conn, server, "SUBMITTING", "Đang gửi yêu cầu tới provider.", now)
    assert service.recover_proven_legacy(panel) == 0
    service._worker_cycle(panel)
    http.assert_not_called()
    assert not service.start_change(panel, 1)[0]
    with closing(panel.db()) as conn:
        assert service.legacy_recovery_items(panel, conn)[0]["proven"] is False


def test_legacy_bulk_recovery_keeps_newer_uncertain_post(queue, monkeypatch):
    panel, http = queue
    monkeypatch.setattr(service, "wake_worker", Mock())
    change(panel, 1, ip_change_status="PROVIDER_REVIEW", ip_change_idempotency_key="current",
           ip_change_last_error="Chưa rõ kết quả POST.")
    server = row(panel, 1)
    now = datetime.now(timezone.utc)
    with closing(panel.db()) as conn, conn:
        service._hold_auto(conn, server)
        service._reserve_key(panel, conn, server, "token-1")
        for attempt in ("proven", "unknown", "another"):
            conn.execute("INSERT INTO settings VALUES (?,?)",
                         (f"{service.LEGACY_REVIEW_PREFIX}1:{attempt}", attempt))
        service._insert_history(conn, dict(server, ip_change_idempotency_key="proven"), "NEEDS_VERIFICATION",
                                "Trạng thái lala.gg: completed.", now, "old-job")
    client = panel.app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = "admin"
    client.get("/ip-change")
    with client.session_transaction() as session:
        csrf = session["ip_change_csrf"]
    assert client.post("/ip-change/legacy-recovery", data={"action": "check", "csrf_token": csrf}).status_code == 302
    with closing(panel.db()) as conn:
        remaining = service.legacy_recovery_items(panel, conn)
        assert len(remaining) == 2
        assert all(not item["current"] and not item["proven"] for item in remaining)
        refs = [item["reference"] for item in remaining]
    assert service.approve_legacy_batch(panel, refs, "not_accepted")[0] == 2
    assert row(panel, 1)["ip_change_status"] == "PROVIDER_REVIEW"
    assert row(panel, 1)["ip_change_idempotency_key"] == "current"
    assert service.start_change(panel, 2)[0]
    http.side_effect = [reply("queued", job="unrelated")]
    service._worker_cycle(panel)
    assert [call.args[0] for call in http.call_args_list] == ["POST"]
    assert row(panel, 2)["ip_change_status"] == "POLLING"
    with closing(panel.db()) as conn:
        assert service.auto_hold(conn, 1)["value"] == "current"
        assert service.server_has_reserved_key(conn, 1)
        assert not service.legacy_review_pending(conn, 1)
        assert service._provider_busy(conn)


def test_review_current_attempt_releases_account_but_preserves_older_vps_hold(queue):
    panel, http = queue
    change(panel, 1, ip_change_status="ACCOUNT_BUSY", ip_change_idempotency_key="current",
           ip_change_last_error=service.ACCOUNT_BUSY_MESSAGE)
    with closing(panel.db()) as conn, conn:
        service._hold_auto(conn, row(panel, 1))
        conn.execute("INSERT INTO settings VALUES (?,?)", (service.LEGACY_REVIEW_PREFIX + "1:older", "older"))
    assert review(panel, 1, "finished")
    with closing(panel.db()) as conn:
        assert service.auto_hold(conn, 1)["value"] == "older"
        assert not service._provider_busy(conn)
    assert not service.start_change(panel, 1)[0]
    assert service.start_change(panel, 2)[0]
    http.side_effect = [reply("queued")]
    service._worker_cycle(panel)
    assert http.call_count == 1
    assert row(panel, 2)["ip_change_status"] == "POLLING"


@pytest.mark.parametrize("evidence", ["china_ok", "running", "other_attempt", "other_job", "legacy_conflict"])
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
        elif evidence == "other_job":
            service._insert_history(conn, server, "NEEDS_VERIFICATION",
                                    "Trạng thái lala.gg: completed.", now, "another-job")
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
    reply(status=404),
    reply(body={"ok": True}), reply(body={"ok": False, "job": {"status": "completed"}}),
    reply(body={"ok": True, "job_id": "other", "job": {"status": "success"}}),
    reply(body={"ok": True, "jobId": "other", "job": {"status": "completed"}}),
])
def test_uncertain_get_keeps_target_hold_and_retries_get_only(queue, bad):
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
    with closing(panel.db()) as conn:
        assert service.auto_hold(conn, 1)
    http.side_effect = [reply("completed"), reply("queued", job="two")]
    due(panel, 1)
    assert [c.args[0] for c in http.call_args_list] == ["POST", "GET", "GET", "POST"]
    assert row(panel, 2)["ip_change_status"] == "POLLING"
    with closing(panel.db()) as conn:
        assert not service.auto_hold(conn, 1)


@pytest.mark.parametrize("error,state", [
    (requests.ReadTimeout(), "PROVIDER_REVIEW"),
    (reply(body={"ok": True}), "PROVIDER_REVIEW"),
    (reply(status=409, body={"job_id": "unattributed"}), "PROVIDER_REVIEW"),
    (reply(status=409, body={"error": {"code": "change_in_progress"}, "job": "external"}, delay=720), "ACCOUNT_BUSY"),
    (reply(status=409, body={"error": "change_in_progress"}), "ACCOUNT_BUSY"),
    (reply(status=409, body={"code": 409, "error_code": "change_in_progress", "job_id": "external"}), "ACCOUNT_BUSY"),
])
def test_uncertain_post_keeps_target_held_and_account_busy_is_timed(queue, error, state):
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
    assert row(panel, 1)["ip_change_provider_job_id"] is None
    assert not service.start_change(panel, 1)[0]
    assert service.key_change_problem(row(panel, 1), datetime.now(timezone.utc))
    if getattr(error, "status_code", None) == 409:
        assert http.call_count == 1
        with closing(panel.db()) as conn, conn:
            deadline = conn.execute("SELECT value FROM settings WHERE key=?", (service.ACCOUNT_RETRY_AFTER,)).fetchone()
            minimum = int(error.headers.get("Retry-After", 300))
            assert (service._parse(deadline[0]) - datetime.now(timezone.utc)).total_seconds() >= minimum - 1
            conn.execute("UPDATE settings SET value='2000-01-01T00:00:00+00:00' WHERE key=?",
                         (service.ACCOUNT_RETRY_AFTER,))
            conn.execute("UPDATE ip_change_history SET created_at='2000-01-01T00:00:00+00:00' "
                         "WHERE server_id=1 AND status=?", (state,))
        change(panel, 1, ip_change_retry_after="2000-01-01T00:00:00+00:00")
    service._worker_cycle(panel)
    assert row(panel, 2)["ip_change_status"] == "POLLING"
    assert http.call_count == 2
    with closing(panel.db()) as conn:
        assert bool(service.auto_hold(conn, 1)) == (state != "ACCOUNT_BUSY")


@pytest.mark.parametrize("retry_seconds", [None, 720])
def test_v126_production_five_pending_resume_after_vps16_http409(queue, monkeypatch, retry_seconds):
    panel, http = queue
    start = datetime.now(timezone.utc)
    clock = start

    class WorkerClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.astimezone(tz)

    monkeypatch.setattr(service, "datetime", WorkerClock)
    monkeypatch.setattr(panel, "utcnow", lambda: clock.isoformat())
    pending = (9, 40, 61, 14, 60)
    conflict_at = start - timedelta(minutes=1)
    last_request = start - timedelta(minutes=6)
    deadline = conflict_at + timedelta(seconds=retry_seconds or 300)
    conflict = "Chưa rõ kết quả POST. [Chẩn đoán: conflict, HTTP 409]"
    cycle = row(panel, 1)["traffic_month_key"]
    with closing(panel.db()) as conn, conn:
        for sid in (16, *pending):
            conn.execute("""INSERT INTO servers (id,server_uuid,name,current_ip,status,last_seen,created_at,updated_at,
                group_name,dns_family,china_check_enabled,ip_change_provider,ip_change_token_enc,
                agent_token_hash,traffic_updated_at,traffic_last_raw_bytes,traffic_month_key)
                VALUES (?,?,?,?,'ONLINE',?,?,?,'Default','A',1,'lala.gg',?,'agent',?,0,?)""",
                         (sid, str(sid), str(sid), f"192.0.2.{sid}", start.isoformat(), start.isoformat(),
                          start.isoformat(), panel.encrypt_text(f"token-{sid}"), start.isoformat(), cycle))
        conn.execute("""UPDATE servers SET ip_change_status='PROVIDER_REVIEW',ip_change_last_error=?,
            ip_change_idempotency_key='uncertain-16',ip_change_last_request_at=?,ip_change_retry_after=?
            WHERE id=16""", (conflict, last_request.isoformat(), deadline.isoformat() if retry_seconds else None))
        server = conn.execute("SELECT * FROM servers WHERE id=16").fetchone()
        service._hold_auto(conn, server)
        service._insert_history(conn, server, "PROVIDER_REVIEW", conflict, conflict_at)
        for sid in pending:
            server = conn.execute("SELECT * FROM servers WHERE id=?", (sid,)).fetchone()
            assert service._queue(conn, server, "auto_dns", last_request)
        assert not service._queue(conn, row(panel, 1), "manual", start)
        assert not conn.execute("SELECT 1 FROM settings WHERE key GLOB ?", (service.LEGACY_REVIEW_PREFIX + "*",)).fetchone()

    assert row(panel, 16)["ip_change_provider_job_id"] is None
    for sid in pending:
        enable_auto(panel, sid)
    service._worker_cycle(panel)
    http.assert_not_called()
    clock = deadline - timedelta(seconds=1)
    service._worker_cycle(panel)
    http.assert_not_called()
    assert all(row(panel, sid)["ip_change_status"] == "PENDING" for sid in pending)

    clock = deadline
    for sid in pending:
        change(panel, sid, last_seen=clock.isoformat(), traffic_updated_at=clock.isoformat())
        enable_auto(panel, sid)
    # The actual China Check acceptance window can be shorter than the 409 delay.
    # Refresh eligibility through the same keyed data read by the Auto worker.
    http.side_effect = [response for sid in pending
                        for response in (reply("queued", job=f"job-{sid}"), reply("completed", job=f"job-{sid}"))]
    service._worker_cycle(panel)
    for sid in pending:
        assert row(panel, sid)["ip_change_status"] == "POLLING"
        due(panel, sid)
        assert row(panel, sid)["ip_change_status"] == "NEEDS_VERIFICATION"

    calls = http.call_args_list
    assert [call.args[0] for call in calls] == ["POST", "GET"] * 5
    assert [call.kwargs["headers"]["Authorization"] for call in calls[::2]] == [
        f"Bearer token-{sid}" for sid in pending]
    assert len({call.kwargs["headers"]["Idempotency-Key"] for call in calls[::2]}) == 5
    assert row(panel, 16)["ip_change_status"] == "PROVIDER_REVIEW"
    assert row(panel, 16)["ip_change_idempotency_key"] == "uncertain-16"
    assert not service.start_change(panel, 16)[0]
    with closing(panel.db()) as conn:
        assert not service._provider_busy(conn)
        assert service.auto_hold(conn, 16)
        assert {r[0] for r in conn.execute("SELECT server_id FROM ip_change_attempts")} == set(pending)


def test_recovered_get_running_blocks_new_posts_until_terminal(queue):
    panel, http = queue
    assert service.start_change(panel, 1)[0]
    http.side_effect = [reply("queued"), requests.ReadTimeout(), reply("running")]
    service._worker_cycle(panel)
    due(panel, 1)
    assert row(panel, 1)["ip_change_status"] == "POLLING"
    with closing(panel.db()) as conn:
        assert service._provider_busy(conn)
    assert service.start_change(panel, 2)[0]
    due(panel, 1)
    assert row(panel, 2)["ip_change_status"] == "PENDING"
    with closing(panel.db()) as conn:
        assert service._provider_busy(conn)
    http.side_effect = [reply("completed"), reply("queued", job="two")]
    due(panel, 1)
    assert [call.args[0] for call in http.call_args_list] == ["POST", "GET", "GET", "GET", "POST"]


def test_old_conflict_recovery_requires_exact_provider_code(queue):
    panel, http = queue
    old = datetime.now(timezone.utc) - timedelta(minutes=10)
    for sid, diagnostic in ((1, "provider_code=change_in_progress, JSON $=object"),
                            (2, "provider_code=redacted")):
        message = f"Provider từ chối. [Chẩn đoán: conflict, HTTP 409, {diagnostic}]"
        change(panel, sid, ip_change_status="PROVIDER_REVIEW", ip_change_mode="auto_dns",
               ip_change_last_error=message, ip_change_idempotency_key=f"legacy-{sid}",
               ip_change_blocked_ip=row(panel, sid)["current_ip"], ip_change_last_request_at=old.isoformat())
        with closing(panel.db()) as conn, conn:
            service._hold_auto(conn, row(panel, sid))
            service._insert_history(conn, row(panel, sid), "PROVIDER_REVIEW", message, old)
            conn.execute("INSERT INTO settings VALUES (?,?)",
                         (f"{service.LEGACY_REVIEW_PREFIX}{sid}:legacy-{sid}", f"legacy-{sid}"))
        enable_auto(panel, sid)
    # A different ambiguous attempt on the recovered VPS must survive.
    with closing(panel.db()) as conn, conn:
        service._hold_auto(conn, dict(row(panel, 1), ip_change_idempotency_key="older-unknown"))
    service._worker_cycle(panel)
    http.assert_not_called()
    assert row(panel, 1)["ip_change_status"] == "RETRY_WAIT"
    assert row(panel, 2)["ip_change_status"] == "PROVIDER_REVIEW"
    with closing(panel.db()) as conn:
        assert not service.legacy_review_pending(conn, 1)
        assert service.auto_hold(conn, 1)["value"] == "older-unknown"
        assert service.legacy_review_pending(conn, 2)
        assert service.auto_hold(conn, 2)["value"] == "legacy-2"


def test_latest_409_does_not_clear_an_earlier_uncertain_send_on_the_same_key(queue):
    panel, http = queue
    now = datetime.now(timezone.utc)
    old = now - timedelta(minutes=10)
    conflict = "Provider bận. [Chẩn đoán: conflict, HTTP 409, provider_code=change_in_progress, JSON $=object]"
    change(panel, 1, ip_change_status="ACCOUNT_BUSY", ip_change_idempotency_key="same-key",
           ip_change_last_error=conflict, ip_change_last_request_at=old.isoformat())
    enable_auto(panel, 1)
    with closing(panel.db()) as conn, conn:
        server = row(panel, 1)
        service._insert_history(conn, server, "SUBMITTING", "Gửi POST.", old - timedelta(minutes=6))
        service._insert_history(conn, server, "PROVIDER_REVIEW", "Phản hồi không rõ.", old - timedelta(minutes=6))
        service._insert_history(conn, server, "SUBMITTING", "Gửi lại với cùng mã.", old)
        service._insert_history(conn, server, "ACCOUNT_BUSY", conflict, old)
        service._hold_auto(conn, server)
    service._worker_cycle(panel)
    http.assert_not_called()
    with closing(panel.db()) as conn:
        assert service.auto_hold(conn, 1)["value"] == "same-key"
        assert not service._provider_busy(conn)


def test_manual_409_retries_once_with_new_key_after_retry_after(queue, monkeypatch):
    panel, http = queue
    started = clock = datetime.now(timezone.utc)

    class WorkerClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.astimezone(tz)

    monkeypatch.setattr(service, "datetime", WorkerClock)
    assert service.start_change(panel, 1)[0]
    http.side_effect = [reply(status=409, body={"error": "change_in_progress"}, delay=720),
                        reply("queued", job="accepted")]
    service._worker_cycle(panel)
    clock = started + timedelta(seconds=719)
    service._worker_cycle(panel)
    assert http.call_count == 1
    assert row(panel, 1)["ip_change_status"] == "ACCOUNT_BUSY"
    clock += timedelta(seconds=1)
    service._worker_cycle(panel)
    assert row(panel, 1)["ip_change_status"] == "POLLING"
    posts = http.call_args_list
    assert [post.args[0] for post in posts] == ["POST", "POST"]
    assert len({post.kwargs["headers"]["Idempotency-Key"] for post in posts}) == 2


def test_provider_serializes_33_blocked_vps_until_each_job_is_terminal(queue, monkeypatch):
    panel, http = queue
    clock = datetime.now(timezone.utc)
    approved_at = clock - timedelta(minutes=1)

    class WorkerClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.astimezone(tz)

    monkeypatch.setattr(service, "datetime", WorkerClock)
    monkeypatch.setattr(panel, "utcnow", lambda: clock.isoformat())
    cfg = panel.load_settings()
    states = (["VERIFIED"] * 16 + ["RECOVERY_APPROVED"] * 8 + ["PENDING"] * 4
              + ["NEW_IP_BLOCKED"] * 3 + ["INVALID_TOKEN", "PROVIDER_REVIEW"])
    blocked = tuple(range(4, 37))
    eligible = set(blocked[:-2])
    with closing(panel.db()) as conn, conn:
        for sid, state in zip(blocked, states):
            ip = f"192.0.2.{sid}"
            conn.execute("""INSERT INTO servers (id,server_uuid,name,current_ip,status,last_seen,created_at,updated_at,
                group_name,dns_family,china_check_enabled,ip_change_provider,ip_change_token_enc,
                agent_token_hash,ip_change_status,ip_change_mode,ip_change_idempotency_key,ip_change_blocked_ip,
                ip_change_auto_enabled,ip_change_token_rejected)
                VALUES (?,?,?,?,'ONLINE',?,?,?,'Default','A',1,'lala.gg',?,'agent',?,'auto_dns',?,?,1,?)""",
                         (sid, str(sid), str(sid), ip, clock.isoformat(), clock.isoformat(),
                          clock.isoformat(), panel.encrypt_text(f"token-{sid}"), state, f"prior-{sid}", ip,
                          int(state == "INVALID_TOKEN")))
            server = conn.execute("SELECT * FROM servers WHERE id=?", (sid,)).fetchone()
            if state == "RECOVERY_APPROVED":
                service._insert_history(conn, server, state, "Đã đối chiếu bằng chứng kết thúc của đúng lượt đổi IPv4.", approved_at)
            elif state == "PENDING":
                service._insert_history(conn, server, state, "Đã xếp hàng.", approved_at)
            elif state == "PROVIDER_REVIEW":
                service._hold_auto(conn, server)
        conn.execute("""UPDATE servers SET ip_change_status='POLLING',ip_change_provider_job_id='preexisting',
            ip_change_idempotency_key='preexisting-key',ip_change_mode='manual',
            ip_change_token_verified_at=?,china_outbound_status='OK' WHERE id=1""", (approved_at.isoformat(),))

    # The fake provider enforces one accepted Job for the whole account.
    active = ("preexisting", 1)
    polled = 0
    conflicts = []
    accepted = []
    sent_keys = set()
    outcomes = ("completed", "unchanged", "blocked", "cancelled")

    def provider(method, url, **kwargs):
        nonlocal active, polled
        sid = int(kwargs["headers"]["Authorization"].split("-")[-1])
        if method == "POST":
            key = kwargs["headers"]["Idempotency-Key"]
            assert key not in sent_keys
            sent_keys.add(key)
            assert active is None, "POST overlapped an accepted Job"
            if len(conflicts) < 2:
                conflicts.append((sid, key))
                return reply(status=409, body={"error": {"code": "change_in_progress"}, "job_id": "external"})
            assert sid in eligible and sid not in accepted
            accepted.append(sid)
            job = f"job-{sid}"
            active = (job, sid)
            polled = 0
            # Even when POST includes a terminal-looking label, verify by GET.
            return reply("completed", job=job, status=202 if sid % 2 else 200)
        assert active and active[1] == sid and url.endswith("?id=" + active[0])
        job = active[0]
        polled += 1
        if polled == 1:
            return reply("running", job=job)
        active = None
        return reply(outcomes[sid % len(outcomes)], job=job)

    http.side_effect = provider

    def tick():
        with closing(panel.db()) as conn, conn:
            conn.execute("""UPDATE servers SET last_seen=?,ip_change_ipv4_confirmed_at=?,traffic_updated_at=?,
                traffic_last_raw_bytes=0,traffic_month_key=?,china_outbound_status='BLOCKED',
                china_outbound_last_check=?,ip_change_outbound_ip=current_ip WHERE id BETWEEN 4 AND 36""",
                         (clock.isoformat(), clock.isoformat(), clock.isoformat(),
                          panel._traffic_cycle_info(cfg, clock)[0], clock.isoformat()))
            conn.execute("UPDATE servers SET ip_change_poll_after=? WHERE ip_change_status='POLLING'",
                         (clock.isoformat(),))
        service._worker_cycle(panel)
        with closing(panel.db()) as conn:
            assert sum(task[0] in service.QUEUE_STATES for task in conn.execute(
                "SELECT ip_change_status FROM servers")) <= 5

    tick()
    assert [call.args[0] for call in http.call_args_list] == ["GET"]
    tick()
    assert len(conflicts) == 1 and not accepted
    first_deadline = clock + service.COOLDOWN
    clock = first_deadline - timedelta(seconds=1)
    tick()
    assert len(conflicts) == 1
    clock = first_deadline
    tick()
    assert len(conflicts) == 2 and not accepted
    clock += service.COOLDOWN
    for _ in range(100):
        tick()
        if len(accepted) == len(eligible) and active is None:
            break
        clock += timedelta(seconds=1)

    assert set(accepted) == eligible and active is None
    assert {sid for sid, _ in conflicts}.issubset(accepted)
    assert len(sent_keys) == len(eligible) + len(conflicts)
    expected_status = {"completed": "NEEDS_VERIFICATION", "unchanged": "FAILED",
                       "blocked": "NEW_IP_BLOCKED", "cancelled": "FAILED"}
    for sid in eligible:
        assert row(panel, sid)["ip_change_status"] == expected_status[outcomes[sid % len(outcomes)]]
    with closing(panel.db()) as conn:
        assert service.auto_hold(conn, blocked[-1])
        assert all(not service.auto_hold(conn, sid) for sid in eligible)
        for sid in eligible:
            assert service._auto_used(conn, sid, clock) == 1 + sum(owner == sid for owner, _ in conflicts)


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
    assert row(panel, 3)["ip_change_status"] == "PENDING"
    due(panel, 2)
    panel.ensure_schema()
    assert row(panel, 3)["ip_change_status"] == "POLLING"
    with closing(panel.db()) as conn:
        assert service.auto_hold(conn, 1)["value"] == "older"
    assert review(panel, 1, "finished")
    assert row(panel, 1)["ip_change_status"] == "NEEDS_VERIFICATION"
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


def test_legacy_conflict_job_is_never_polled_as_the_submitted_job(queue, monkeypatch):
    panel, http = queue
    start = datetime.now(timezone.utc)
    clock = start

    class WorkerClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.astimezone(tz)

    monkeypatch.setattr(service, "datetime", WorkerClock)
    change(panel, 1, ip_change_status="POLLING", ip_change_provider_job_id="other-job",
           ip_change_token_verified_at=panel.utcnow(), ip_change_idempotency_key="old")
    with closing(panel.db()) as conn, conn:
        conn.execute("DELETE FROM settings WHERE key='ip_change_lala_queue_v119'")
        service._insert_history(conn, row(panel, 1), "POLLING", "[Chẩn đoán: conflict, HTTP 409, provider_code=redacted]",
                                start - timedelta(days=1), job_id="other-job")
    panel.ensure_schema()
    assert service.start_change(panel, 2)[0]
    http.side_effect = [reply("queued", job="unrelated")]
    service._worker_cycle(panel)
    assert row(panel, 1)["ip_change_status"] == "ACCOUNT_BUSY"
    assert not review(panel, 1, "not_accepted")
    http.assert_not_called()
    assert row(panel, 2)["ip_change_status"] == "PENDING"

    clock = start + service.COOLDOWN - timedelta(seconds=1)
    service._worker_cycle(panel)
    http.assert_not_called()
    assert row(panel, 2)["ip_change_status"] == "PENDING"

    clock = start + service.COOLDOWN
    service._worker_cycle(panel)
    assert [call.args[0] for call in http.call_args_list] == ["POST"]
    assert row(panel, 2)["ip_change_provider_job_id"] == "unrelated"
    assert http.call_args.kwargs["headers"]["Authorization"] == "Bearer token-2"
    assert row(panel, 1)["ip_change_status"] == "ACCOUNT_BUSY"


def test_sixth_auto_grant_and_account_retry_after(queue):
    panel, http = queue
    enable_auto(panel, 1)
    now = datetime.now(timezone.utc)
    with closing(panel.db()) as conn, conn:
        for grant in range(5):
            conn.execute("INSERT INTO ip_change_attempts VALUES(?,?,?,?)",
                         (1, str(grant), "auto", (now - timedelta(hours=1)).isoformat()))
    http.side_effect = [reply("completed", delay=720), reply("completed"), reply("queued", job="two")]
    service._worker_cycle(panel)
    first = row(panel, 1)
    assert first["ip_change_status"] == "POLLING"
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
    change(panel, 1, ip_change_retry_after=now.isoformat())
    due(panel, 1)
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
