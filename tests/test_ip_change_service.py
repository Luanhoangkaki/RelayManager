from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import ast
import hashlib
import re
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tarfile
from threading import Event

import pytest
import requests

from staging_runtime import ROOT, load_panel, mock_response, prepare_runtime, seed_server
from app import ip_change_service as service
from app.ip_change_providers import LALA_API_URL
from updater import deploy


class Scenario:
    def __init__(self, panel, password):
        self.panel = panel
        self.password = password
        self.id, self.uuid, self.agent_token = seed_server(panel)
        self.token = secrets.token_urlsafe(32)
        self.client = panel.app.test_client()
        self.client.post("/login", data={"username": "admin", "password": password})
        assert self.client.get("/ip-change").status_code == 200
        with self.client.session_transaction() as session:
            self.csrf = session["ip_change_csrf"]
        self.path = f"/servers/{self.id}/ip-change"
        self.calls = []
        self.responses = []

    def http(self, _session, method, url, **kwargs):
        assert url == LALA_API_URL or url.startswith(LALA_API_URL + "?id=")
        self.calls.append((method, url, kwargs))
        result = self.responses.pop(0)
        if isinstance(result, Exception):
            raise result
        if callable(result):
            return result()
        return result

    def configure(self, *, provider="lala.gg", token=None, auto=False):
        data = {"csrf_token": self.csrf, "ip_change_provider": provider, "ip_change_token": token or ""}
        if auto:
            data["ip_change_auto_enabled"] = "on"
        return self.client.post(self.path + "/settings", data=data)

    def request(self, confirm=True):
        return self.client.post(self.path + "/request", data={
            "csrf_token": self.csrf, "confirm_downtime": "yes" if confirm else "",
        })

    def row(self):
        with closing(self.panel.db()) as conn:
            return conn.execute("SELECT * FROM servers WHERE id=?", (self.id,)).fetchone()

    def update(self, sql, *args):
        with closing(self.panel.db()) as conn, conn:
            conn.execute(f"UPDATE servers SET {sql} WHERE id=?", (*args, self.id))

    def run(self):
        service._worker_cycle(self.panel)
        return self.row()["ip_change_status"]

    def poll_due(self):
        with closing(self.panel.db()) as conn, conn:
            conn.execute("UPDATE settings SET value=? WHERE key=?", (self.panel.utcnow(), service.ACCOUNT_RETRY_AFTER))
        self.update("ip_change_poll_after=?,ip_change_retry_after=?", self.panel.utcnow(), self.panel.utcnow())
        return self.run()

    def approve(self, outcome="finished"):
        with closing(self.panel.db()) as conn:
            hold = service.auto_hold(conn, self.id)
            reference = service.recovery_reference(self.panel, self.row(), hold)
        return service.approve_recovery(self.panel, self.id, reference, outcome)[0]

    def probe_recovery(self):
        with closing(self.panel.db()) as conn:
            row = self.row()
            reference = service.recovery_probe_reference(self.panel, row)
        return service.start_recovery_probe(self.panel, self.id, reference)

    def history(self):
        return self.client.get(self.path + "/history").json["history"]

    def heartbeat(self, ip="203.0.113.12", *, remote=None, **extra):
        payload = dict(server_uuid=self.uuid, ip=ip, ipv6="2001:db8:1::12", local_hint="JP", **extra)
        return self.client.post("/api/v1/heartbeat", json=payload,
                                headers={"Authorization": "Bearer " + self.agent_token},
                                environ_overrides={"REMOTE_ADDR": remote} if remote else None)

    def probe(self, reachable):
        return self.client.post("/api/v1/probe/report", json={
            "server_uuid": self.uuid, "reachable": reachable, "selected_port": 443,
        }, headers={"Authorization": "Bearer " + self.panel.load_probe_token()})


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "wake_worker", lambda *args, **kwargs: None)
    password = prepare_runtime(tmp_path, checks=True)
    panel = load_panel(tmp_path)
    case = Scenario(panel, password)
    monkeypatch.setattr(requests.sessions.Session, "request",
                        lambda session, method, url, **kw: case.http(session, method, url, **kw))
    return case


@pytest.mark.parametrize("actual_identity", [None, "reused-pid"], ids=["dead-owner", "reused-pid"])
def test_recovery_probe_crash_releases_lock_after_quarantine_without_repost(scenario, actual_identity):
    s = scenario
    s.configure(token=s.token)
    s.request()
    s.responses.append(mock_response(status=409, body={"error": {"code": "change_in_progress"}}))
    assert s.run() == "ACCOUNT_BUSY"
    s.update("ip_change_retry_after=NULL,ip_change_last_request_at=?",
             (datetime.now(timezone.utc) - timedelta(minutes=6)).isoformat())
    with closing(s.panel.db()) as conn, conn:
        conn.execute("UPDATE settings SET value=? WHERE key=?",
                     ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), service.ACCOUNT_RETRY_AFTER))
        conn.execute("UPDATE ip_change_history SET created_at=? WHERE server_id=? AND status='ACCOUNT_BUSY'",
                     ((datetime.now(timezone.utc) - timedelta(minutes=6)).isoformat(), s.id))

    entered, finish = Event(), Event()
    def delayed_reply():
        entered.set()
        assert finish.wait(5)
        return mock_response(body={"ok": True, "job": {"id": "late-job", "status": "queued"}})
    s.responses.append(delayed_reply)
    pool = ThreadPoolExecutor(max_workers=1)
    future = pool.submit(s.probe_recovery)
    assert entered.wait(5)
    with closing(s.panel.db()) as conn, conn:
        lock = conn.execute("SELECT value FROM settings WHERE key=?", (service.RECOVERY_PROBE_LOCK,)).fetchone()
        assert lock
        fields = lock[0].split("|", 3)
        assert len(fields) == 4
        expired = (datetime.now(timezone.utc) - service.RECOVERY_PROBE_MAX_AGE - timedelta(seconds=1)).isoformat()
        # Simulate a missing owner or a PID that now belongs to another process.
        conn.execute("UPDATE settings SET value=? WHERE key=?",
                     (f"2147483647|{s.id}|dead-process|{expired}", service.RECOVERY_PROBE_LOCK))
        from unittest.mock import patch
        with patch.object(service, "_process_identity", return_value=actual_identity) as inspect_owner:
            service._expire_recovery_probe_lock(conn, datetime.now(timezone.utc))
        inspect_owner.assert_called_once_with(2147483647)
    # Simulate the worker starting after the route process died. It quarantines
    # the account and returns the task to review without issuing another POST.
    s.run()
    row = s.row()
    assert row["ip_change_status"] == "PROVIDER_REVIEW"
    assert row["ip_change_provider_job_id"] is None
    assert service._account_retry_pending(s.panel.db())
    with closing(s.panel.db()) as conn:
        failed = conn.execute("SELECT ip_change_status FROM servers WHERE id=?", (s.id,)).fetchone()
        assert failed["ip_change_status"] == "PROVIDER_REVIEW"
        assert not conn.execute("SELECT 1 FROM ip_change_attempts WHERE server_id=? AND mode='auto'", (s.id,)).fetchone()
        assert not conn.execute("SELECT 1 FROM settings WHERE key=?", (service.RECOVERY_PROBE_LOCK,)).fetchone()
    assert len([call for call in s.calls if call[0] == "POST"]) == 2
    finish.set()
    future.result(timeout=5)
    pool.shutdown(wait=True)
    assert s.row()["ip_change_status"] == "PROVIDER_REVIEW"
    assert len([call for call in s.calls if call[0] == "POST"]) == 2


@pytest.mark.parametrize("separate_worker", [False, True], ids=["same-process", "cross-process"])
def test_recovery_probe_inflight_is_not_reconciled_as_orphan(scenario, tmp_path, separate_worker):
    s = scenario
    s.configure(token=s.token)
    s.request()
    s.responses.append(mock_response(status=409, body={"error": {"code": "change_in_progress"}}))
    assert s.run() == "ACCOUNT_BUSY"
    s.update("ip_change_retry_after=NULL,ip_change_last_request_at=?",
             (datetime.now(timezone.utc) - timedelta(minutes=6)).isoformat())
    with closing(s.panel.db()) as conn, conn:
        conn.execute("UPDATE settings SET value=? WHERE key=?",
                     ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), service.ACCOUNT_RETRY_AFTER))
        conn.execute("UPDATE ip_change_history SET created_at=? WHERE server_id=? AND status='ACCOUNT_BUSY'",
                     ((datetime.now(timezone.utc) - timedelta(minutes=6)).isoformat(), s.id))
    entered, finish = Event(), Event()
    def delayed_reply():
        entered.set()
        assert finish.wait(35)
        return mock_response(body={"ok": True, "job": {"id": "recovery-job", "status": "queued"}})
    s.responses.append(delayed_reply)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(s.probe_recovery)
        assert entered.wait(5)
        assert s.row()["ip_change_status"] == "SUBMITTING"
        try:
            if separate_worker:
                with closing(s.panel.db()) as conn:
                    lock = conn.execute("SELECT value FROM settings WHERE key=?",
                                        (service.RECOVERY_PROBE_LOCK,)).fetchone()
                owner_pid, _, owner_identity, _ = lock[0].split("|", 3)
                subprocess.run([sys.executable, "-c", """
import os
import sys
from pathlib import Path
from unittest.mock import patch
from staging_runtime import load_panel
from app import ip_change_service

owner_pid = int(sys.argv[2])
assert owner_pid != os.getpid()
owner_identity = ip_change_service._process_identity(owner_pid)
assert owner_identity is not None and owner_identity == sys.argv[3]

with patch('requests.sessions.Session.request', side_effect=AssertionError('unexpected HTTP')) as http:
    ip_change_service._worker_cycle(load_panel(Path(sys.argv[1])))
    http.assert_not_called()
""", str(tmp_path), owner_pid, owner_identity], cwd=ROOT / "tests", check=True, timeout=30)
            else:
                s.run()
            assert s.row()["ip_change_status"] == "SUBMITTING"
        finally:
            finish.set()
        assert future.result(timeout=5)[0]
    assert s.row()["ip_change_status"] == "POLLING"
    assert s.row()["ip_change_provider_job_id"] == "recovery-job"
    assert not any("Tác vụ bị gián đoạn" in event["message"] for event in s.history())
    assert len([call for call in s.calls if call[0] == "POST"]) == 2


def test_admin_recovery_probe_409_holds_without_retry(scenario):
    s = scenario
    s.configure(token=s.token)
    s.request()
    s.responses.append(mock_response(status=409, body={"error": {"code": "change_in_progress"}},
                                     headers={"Retry-After": "720"}))
    assert s.run() == "ACCOUNT_BUSY"
    before = s.row()
    reference = service.recovery_probe_reference(s.panel, before)
    assert reference
    assert not service.start_recovery_probe(s.panel, s.id, reference)[0]
    assert len(s.calls) == 1
    assert service._parse(s.row()["ip_change_retry_after"]) > datetime.now(timezone.utc)


def test_admin_recovery_probe_accepts_only_target_job_and_keeps_other_vps_locked(scenario):
    s = scenario
    s.configure(token=s.token)
    s.request()
    s.responses.append(mock_response(status=409, body={"error": {"code": "change_in_progress"}}))
    assert s.run() == "ACCOUNT_BUSY"
    s.update("ip_change_retry_after=NULL,ip_change_last_request_at=?",
             (datetime.now(timezone.utc) - timedelta(minutes=6)).isoformat())
    with closing(s.panel.db()) as conn, conn:
        conn.execute("UPDATE settings SET value=? WHERE key=?",
                     ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), service.ACCOUNT_RETRY_AFTER))
        conn.execute("UPDATE ip_change_history SET created_at=? WHERE server_id=? AND status='ACCOUNT_BUSY'",
                     ((datetime.now(timezone.utc) - timedelta(minutes=6)).isoformat(), s.id))
    # A Job-bearing provider task elsewhere must still block the probe.
    with closing(s.panel.db()) as conn, conn:
        other_id, _, other_token = seed_server(s.panel, name="other")
        conn.execute("UPDATE servers SET ip_change_provider='lala.gg',ip_change_token_enc=?,"
                     "ip_change_status='POLLING',ip_change_mode='auto_dns',"
                     "ip_change_provider_job_id='live-job',ip_change_idempotency_key='other-key',"
                     "ip_change_last_request_at=? WHERE id=?",
                     (s.panel.encrypt_text(other_token), s.panel.utcnow(), other_id))
    with closing(s.panel.db()) as conn:
        reference = service.recovery_probe_reference(s.panel, s.row())
    assert not service.start_recovery_probe(s.panel, s.id, reference)[0]
    assert len(s.calls) == 1


def test_admin_recovery_probe_missing_job_keeps_lock_and_cannot_repeat(scenario):
    s = scenario
    s.configure(token=s.token)
    s.request()
    s.responses.append(mock_response(status=409, body={"error": {"code": "change_in_progress"}}))
    assert s.run() == "ACCOUNT_BUSY"
    s.update("ip_change_retry_after=NULL,ip_change_last_request_at=?",
             (datetime.now(timezone.utc) - timedelta(minutes=6)).isoformat())
    with closing(s.panel.db()) as conn, conn:
        conn.execute("UPDATE settings SET value=? WHERE key=?",
                     ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), service.ACCOUNT_RETRY_AFTER))
        conn.execute("UPDATE ip_change_history SET created_at=? WHERE server_id=? AND status='ACCOUNT_BUSY'",
                     ((datetime.now(timezone.utc) - timedelta(minutes=6)).isoformat(), s.id))
    s.responses.append(mock_response(body={"ok": True}))  # No Job ID.
    assert s.probe_recovery()[0]
    assert s.row()["ip_change_status"] == "PROVIDER_REVIEW"
    assert len(s.calls) == 2
    assert not service.recovery_probe_reference(s.panel, s.row())
    assert not s.probe_recovery()[0]
    assert len(s.calls) == 2


def test_admin_recovery_probe_valid_job_tracks_only_that_attempt(scenario):
    s = scenario
    s.configure(token=s.token)
    s.request()
    s.responses.append(mock_response(status=409, body={"error": {"code": "change_in_progress"}}))
    assert s.run() == "ACCOUNT_BUSY"
    s.update("ip_change_retry_after=NULL,ip_change_last_request_at=?",
             (datetime.now(timezone.utc) - timedelta(minutes=6)).isoformat())
    with closing(s.panel.db()) as conn, conn:
        conn.execute("UPDATE settings SET value=? WHERE key=?",
                     ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), service.ACCOUNT_RETRY_AFTER))
        conn.execute("UPDATE ip_change_history SET created_at=? WHERE server_id=? AND status='ACCOUNT_BUSY'",
                     ((datetime.now(timezone.utc) - timedelta(minutes=6)).isoformat(), s.id))
    s.responses.append(mock_response(body={"ok": True, "job": {"id": "new-job", "status": "queued"}}))
    assert s.probe_recovery()[0]
    assert s.row()["ip_change_status"] == "POLLING"
    assert s.row()["ip_change_provider_job_id"] == "new-job"
    assert len(s.calls) == 2
    with closing(s.panel.db()) as conn:
        assert not conn.execute("SELECT 1 FROM settings WHERE key=?",
                                (service.RECOVERY_PROBE_LOCK,)).fetchone()


def test_fourteen_jobless_reviews_allow_exactly_one_probe(scenario):
    s = scenario
    s.configure(token=s.token)
    s.request()
    s.responses.append(mock_response(status=409, body={"error": {"code": "change_in_progress"}}))
    assert s.run() == "ACCOUNT_BUSY"
    with closing(s.panel.db()) as conn, conn:
        # 13 further Job-less review rows, mirroring the production incident.
        now = s.panel.utcnow()
        for index in range(2, 15):
            conn.execute("""INSERT INTO servers (id,server_uuid,name,current_ip,status,last_seen,
                         created_at,updated_at,group_name,dns_family,china_check_enabled,
                         ip_change_provider,ip_change_status,ip_change_mode,ip_change_idempotency_key,
                         ip_change_token_enc,ip_change_last_error)
                         VALUES (?,?,?,?,'ONLINE',?,?,?,'Default','A',1,
                         'lala.gg','ACCOUNT_BUSY','auto_dns','stale-key-?','locked','HTTP 409')""",
                         (index, str(index), f"blocked-{index}", f"192.0.2.{index}",
                          now, now, now))
    s.update("ip_change_retry_after=NULL,ip_change_last_request_at=?",
             (datetime.now(timezone.utc) - timedelta(minutes=6)).isoformat())
    with closing(s.panel.db()) as conn, conn:
        conn.execute("UPDATE settings SET value=? WHERE key=?",
                     ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), service.ACCOUNT_RETRY_AFTER))
        conn.execute("UPDATE ip_change_history SET created_at=? WHERE server_id=? AND status='ACCOUNT_BUSY'",
                     ((datetime.now(timezone.utc) - timedelta(minutes=6)).isoformat(), s.id))
    with closing(s.panel.db()) as conn:
        reference = service.recovery_probe_reference(s.panel, s.row())
    s.responses.append(mock_response(body={"ok": True, "job": {"id": "probe-job", "status": "queued"}}))
    assert service.start_recovery_probe(s.panel, s.id, reference)[0]
    posts = [call for call in s.calls if call[0] == "POST"]
    assert len(posts) == 2  # initial incident response + exactly one recovery probe
    assert posts[1][2]["headers"]["Idempotency-Key"] != posts[0][2]["headers"]["Idempotency-Key"]
    assert s.row()["ip_change_status"] == "POLLING"
    assert s.row()["ip_change_provider_job_id"] == "probe-job"
    for index in range(2, 15):
        with closing(s.panel.db()) as conn:
            other = conn.execute("SELECT ip_change_status FROM servers WHERE id=?", (index,)).fetchone()
        assert other["ip_change_status"] == "ACCOUNT_BUSY"
    # While the target task lives, the regular worker cannot claim anything else.
    with closing(s.panel.db()) as conn, conn:
        conn.execute("UPDATE settings SET value=? WHERE key=?", (s.panel.utcnow(), service.ACCOUNT_RETRY_AFTER))
    service._worker_cycle(s.panel)
    assert len([call for call in s.calls if call[0] == "POST"]) == 2


def test_scalar_pending_until_heartbeat_and_connectivity(scenario):
    s = scenario
    s.configure(token=s.token)
    assert s.request().status_code == 302
    assert s.row()["ip_change_status"] == "PENDING"
    queued_key = s.row()["ip_change_idempotency_key"]
    s.responses.extend([
        mock_response(body={"ok": True, "job": "mock / job"}),
        mock_response(body={"ok": True, "job": {"status": "completed", "ip": "192.0.2.1"},
                            "status": "failed"}),
    ])
    assert s.run() == "POLLING"
    assert s.calls[0][2]["headers"]["Idempotency-Key"] == queued_key
    assert s.calls[0][2]["timeout"] == 8
    assert s.calls[0][2]["allow_redirects"] is False
    assert s.poll_due() == "NEEDS_VERIFICATION"
    assert s.calls[1][1].endswith("?id=mock%20%2F%20job")
    assert s.row()["current_ip"] == "203.0.113.11"
    assert s.request().status_code == 302
    assert s.heartbeat().json["ip_changed"]
    assert s.run() == "VERIFIED_PENDING_DNS"
    assert s.run() == "VERIFIED_PENDING_DNS"
    assert s.row()["china_status"] == "UNKNOWN"
    report = s.client.post("/api/v1/probe/report", headers={"Authorization": "Bearer " + s.panel.load_probe_token()},
                           json=dict(server_uuid=s.uuid, family="ipv4", tested_ip=s.row()["current_ip"],
                                     observed_at=s.panel.utcnow(), reachable=True, selected_port=443))
    assert report.json["china_status"] == "OK"
    assert s.run() == "VERIFIED"
    assert [r["status"] for r in s.history()] == [
        "VERIFIED", "VERIFIED_PENDING_DNS", "NEEDS_VERIFICATION", "POLLING", "SUBMITTING", "PENDING",
    ]
    assert [call[0] for call in s.calls] == ["POST", "GET"]


@pytest.mark.parametrize("reply", [
    {"ok": True, "job": {"id": "fixture / job", "status": "queued"}},
    {"ok": True, "job": "fixture / job"},
    {"ok": True, "job_id": "fixture / job"},
    {"ok": True, "jobId": "fixture / job"},
])
def test_202_saves_job_id_and_polls_by_get(scenario, reply):
    s = scenario
    s.configure(token=s.token)
    s.request()
    key = s.row()["ip_change_idempotency_key"]
    s.responses.extend([
        mock_response(202, reply),
        mock_response(body={"ok": True, "job": {"id": "fixture / job", "status": "completed"}}),
    ])
    assert s.run() == "POLLING"
    assert s.row()["ip_change_provider_job_id"] == "fixture / job"
    if isinstance(reply.get("job"), dict):
        assert "queued" in s.history()[0]["message"]
    assert s.poll_due() == "NEEDS_VERIFICATION"
    assert "completed" in s.history()[0]["message"]
    assert s.row()["ip_change_idempotency_key"] == key
    assert [(method, url) for method, url, _ in s.calls] == [
        ("POST", LALA_API_URL), ("GET", LALA_API_URL + "?id=fixture%20%2F%20job"),
    ]


@pytest.mark.parametrize("reply", [
    {"ok": True, "job": {"status": "completed"}},
    {"ok": True, "job": {"id": False, "status": "queued"}},
    {"ok": False, "job": {"id": "fixture", "status": "queued"}},
    {"ok": True, "job": {"id": "first"}, "job_id": "second"},
    {"ok": True}, {"ok": True, "job": None}, {"ok": True, "job": True},
    {"ok": "false", "job": "invalid-envelope"}, ["not-an-envelope"],
])
def test_ambiguous_post_stays_reserved(scenario, reply):
    s = scenario
    s.configure(token=s.token)
    s.request()
    s.responses.append(mock_response(body=reply))
    assert s.run() == "PROVIDER_REVIEW"
    key = s.row()["ip_change_idempotency_key"]
    s.request()  # Inside the verification window a manual click stays reserved.
    assert s.row()["ip_change_status"] == "PROVIDER_REVIEW"
    s.update("ip_change_last_request_at=?", "2000-01-01T00:00:00+00:00")
    s.configure(auto=True)
    s.probe(False)
    # Auto never re-posts an unconfirmed change, however old it is.
    assert s.run() == "PROVIDER_REVIEW"
    assert s.row()["ip_change_provider_job_id"] is None
    assert s.row()["ip_change_idempotency_key"] == key
    assert len(s.calls) == 1


def _pending_messages(s):
    with closing(s.panel.db()) as conn:
        return [r["message"] for r in conn.execute(
            "SELECT message FROM ip_change_history WHERE server_id=? AND status='PENDING' ORDER BY id", (s.id,))]


def test_manual_requires_provider_review_even_after_fresh_heartbeat(scenario):
    s = scenario
    s.configure(token=s.token)
    s.request()
    s.responses.append(mock_response(body={"ok": True}))
    assert s.run() == "PROVIDER_REVIEW"
    first_key = s.row()["ip_change_idempotency_key"]
    s.update("ip_change_last_request_at=?,status='ONLINE',last_seen=?", "2000-01-01T00:00:00+00:00", s.panel.utcnow())
    s.request()
    assert s.row()["ip_change_idempotency_key"] == first_key
    assert s.heartbeat().json["ip_changed"]
    assert s.run() == "PROVIDER_REVIEW"
    assert s.approve()
    s.request()
    assert s.row()["ip_change_status"] == "PENDING"
    assert s.row()["ip_change_idempotency_key"] != first_key
    assert "ngừng chờ xác minh" in _pending_messages(s)[-1]


def test_manual_allowed_when_auto_quota_full_and_auto_on(scenario):
    s = scenario
    s.configure(token=s.token, auto=True)
    now = datetime.now(timezone.utc)
    lock = (now + timedelta(hours=20)).isoformat()
    with closing(s.panel.db()) as conn, conn:
        for i in range(service.AUTO_LIMIT):
            conn.execute("INSERT INTO ip_change_attempts VALUES (?,?,?,?)",
                         (s.id, f"auto-{i}", "auto", (now - timedelta(hours=1, minutes=i)).isoformat()))
    # The sixth Auto change ended unconfirmed, then the VPS came back on the old IPv4.
    s.update("ip_change_auto_enabled=1,ip_change_auto_locked_until=?,ip_change_status='NEEDS_VERIFICATION',"
             "ip_change_mode='auto',ip_change_idempotency_key='auto-5',ip_change_last_request_at=?,last_seen=?",
             lock, (now - timedelta(minutes=30)).isoformat(), now.isoformat())
    row = s.row()
    with closing(s.panel.db()) as conn:
        assert service._auto_used(conn, s.id, now) == service.AUTO_LIMIT
    assert service.request_problem(row, now)  # Auto path stays strict.
    assert not service.request_problem(row, now, manual=True)
    page = s.client.get("/ip-change").text
    assert re.search(r'data-change title="Đổi IPv4 thủ công"\s+aria-label="Đổi IPv4 thủ công Relay SG 01"\s*>', page)
    s.request()
    row = s.row()
    assert row["ip_change_status"] == "PENDING" and row["ip_change_mode"] == "manual"
    assert row["ip_change_auto_enabled"] == 1  # Auto does not have to be switched off.
    s.responses.append(mock_response(body={"ok": True, "job": "manual-full"}))
    assert s.run() == "POLLING"
    row = s.row()
    assert row["ip_change_auto_locked_until"] == lock  # Manual never resets or extends the Auto lock.
    with closing(s.panel.db()) as conn:
        assert service._auto_used(conn, s.id, datetime.now(timezone.utc)) == service.AUTO_LIMIT
        modes = [r["mode"] for r in conn.execute(
            "SELECT mode FROM ip_change_attempts WHERE server_id=?", (s.id,))]
    assert modes.count("manual") == 1 and modes.count("auto") == service.AUTO_LIMIT
    assert [r["status"] for r in s.history()][:3] == ["POLLING", "SUBMITTING", "PENDING"]
    assert len(s.calls) == 1


@pytest.mark.parametrize("state", service.RUNNING_STATES)
def test_manual_blocked_while_change_really_running(scenario, state):
    s = scenario
    s.configure(token=s.token)
    s.update("ip_change_status=?,ip_change_mode='auto',ip_change_idempotency_key='busy',"
             "ip_change_last_request_at='2000-01-01T00:00:00+00:00'", state)
    s.request()
    row = s.row()
    assert row["ip_change_status"] == state and row["ip_change_idempotency_key"] == "busy"
    assert s.calls == []


def test_manual_needs_verification_missing_or_invalid_timestamp_fails_closed(scenario):
    s = scenario
    s.configure(token=s.token)
    now = datetime.now(timezone.utc)
    for last_request, last_seen in ((None, now.isoformat()),
                                    ("not-a-date", now.isoformat()),
                                    ("2000-01-01T00:00:00+00:00", None),
                                    ("2000-01-01T00:00:00+00:00", "not-a-date")):
        s.update("ip_change_status='NEEDS_VERIFICATION',status='ONLINE',"
                 "ip_change_last_request_at=?,last_seen=?",
                 last_request, last_seen)
        assert service.request_problem(s.row(), now, manual=True)
        response = s.request()
        assert response.status_code == 302
        assert s.row()["ip_change_status"] == "NEEDS_VERIFICATION"
    assert s.calls == []


def test_manual_after_verified_pending_dns_respects_cooldown(scenario):
    s = scenario
    s.configure(token=s.token)
    now = datetime.now(timezone.utc)
    s.update("ip_change_status='VERIFIED_PENDING_DNS',ip_change_mode='auto',ip_change_last_request_at=?",
             (now - timedelta(minutes=2)).isoformat())
    s.request()  # Five-minute cooldown between two requests still applies.
    assert s.row()["ip_change_status"] == "VERIFIED_PENDING_DNS"
    s.update("ip_change_last_request_at=?", (now - timedelta(minutes=6)).isoformat())
    s.request()
    assert s.row()["ip_change_status"] == "PENDING" and s.row()["ip_change_mode"] == "manual"
    assert s.calls == []


@pytest.mark.parametrize("result", [
    requests.Timeout(), requests.ConnectionError(), mock_response(500), mock_response(307), mock_response(408),
])
def test_ambiguous_transport_is_never_reposted(scenario, result):
    s = scenario
    s.configure(token=s.token)
    s.request()
    s.responses.append(result)
    assert s.run() == "PROVIDER_REVIEW"
    s.request()
    assert s.run() == "PROVIDER_REVIEW"
    assert len(s.calls) == 1


@pytest.mark.parametrize("header, minimum", [
    (None, 300), ("15", 300), ("600", 600),
    ("http-date", 1799),
])
def test_rate_limit_and_cooldown(scenario, header, minimum):
    s = scenario
    s.configure(token=s.token)
    s.request()
    if header == "http-date":
        header = format_datetime(datetime.now(timezone.utc) + timedelta(minutes=30), usegmt=True)
    s.responses.append(mock_response(429, headers={"Retry-After": header} if header else None))
    assert s.run() == "POST_RETRY_WAIT"
    retry = datetime.fromisoformat(s.row()["ip_change_retry_after"])
    assert (retry - datetime.now(timezone.utc)).total_seconds() >= minimum - 1
    s.update("ip_change_last_request_at=?", "2000-01-01T00:00:00+00:00")
    s.request()
    assert s.run() == "POST_RETRY_WAIT"
    key = s.row()["ip_change_idempotency_key"]
    with closing(s.panel.db()) as conn, conn:
        conn.execute("UPDATE settings SET value=? WHERE key=?", (s.panel.utcnow(), service.ACCOUNT_RETRY_AFTER))
    s.update("ip_change_retry_after=?", "2000-01-01T00:00:00+00:00")
    s.responses.append(mock_response(body={"ok": True, "job": "accepted"}))
    assert s.run() == "POLLING"
    assert [call[2]["headers"]["Idempotency-Key"] for call in s.calls] == [key, key]
    assert [h["status"] for h in s.history()].count("PENDING") == 1


def test_atomic_pair_and_heartbeat_during_slow_http(scenario):
    s = scenario
    s.configure(token=s.token)
    entered = Event()
    unblock = Event()

    def slow_response():
        entered.set()
        assert unblock.wait(5)
        return mock_response(body={"ok": True, "job": "slow"})

    def request_from_other_client():
        client = s.panel.app.test_client()
        client.post("/login", data={"username": "admin", "password": s.password})
        with client.session_transaction() as session:
            session["ip_change_csrf"] = s.csrf
        return client.post(s.path + "/request", data={"csrf_token": s.csrf, "confirm_downtime": "yes"})

    s.responses.append(slow_response)
    with ThreadPoolExecutor(max_workers=2) as pool:
        requests_in_flight = [pool.submit(request_from_other_client) for _ in range(2)]
        assert all(future.result(5).status_code == 302 for future in requests_in_flight)
        worker = pool.submit(s.run)
        try:
            assert entered.wait(5)
            assert s.row()["ip_change_status"] == "SUBMITTING"
            assert s.heartbeat().status_code == 200
            assert s.row()["ip_change_seen_ip"] == "203.0.113.12"
            assert s.request().status_code == 302
        finally:
            unblock.set()
        assert worker.result(5) == "POLLING"
    assert s.run() == "POLLING"
    s.responses.append(mock_response(body={"ok": True, "job": {"status": "completed"}}))
    assert s.poll_due() == "NEEDS_VERIFICATION"
    assert s.run() == "VERIFIED_PENDING_DNS"
    assert [e["status"] for e in s.history()].count("SUBMITTING") == 1
    assert [e["status"] for e in s.history()].count("PENDING") == 1
    assert [call[0] for call in s.calls] == ["POST", "GET"]


def test_real_process_exit_after_claim(scenario):
    s = scenario
    s.configure(token=s.token)
    s.request()
    runtime = Path(s.panel.APP_DIR)
    script = """
import os
from pathlib import Path
import sys
import requests
from staging_runtime import load_panel, ip_change_service
panel = load_panel(Path(sys.argv[1]))
def stop_during_post(self, method, url, **kwargs):
    assert method == "POST"
    os._exit(23)
requests.sessions.Session.request = stop_during_post
ip_change_service._worker_cycle(panel)
"""
    process = subprocess.run([sys.executable, "-X", "utf8", "-c", script, str(runtime)],
                             cwd=ROOT / "tests", timeout=12)
    assert process.returncode == 23
    assert s.row()["ip_change_status"] == "SUBMITTING"
    assert s.run() == "PROVIDER_REVIEW"
    s.request()
    assert s.run() == "PROVIDER_REVIEW"
    assert len(s.calls) == 0


def test_resumes_persisted_pending_and_poll_retry(scenario):
    s = scenario
    s.configure(token=s.token)
    s.request()
    s.panel = load_panel(Path(s.panel.APP_DIR))
    s.responses.extend([mock_response(202, {"ok": True, "job": 98}, {"Retry-After": "30"}),
                        mock_response(429, headers={"Retry-After": "420"}),
                        mock_response(body={"ok": True, "job": {"status": "completed"}})])
    assert s.run() == "POLLING"
    assert s.run() == "POLLING"
    assert len(s.calls) == 1
    assert s.poll_due() == "POLLING"
    s.run()
    assert len(s.calls) == 2
    assert s.poll_due() == "NEEDS_VERIFICATION"
    assert [call[0] for call in s.calls] == ["POST", "GET", "GET"]


def test_worker_election_and_failover_from_panel_health(scenario):
    runtime = scenario.panel.APP_DIR
    script = """
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
from staging_runtime import load_panel, ip_change_service
panel = load_panel(Path(sys.argv[1]))
with ThreadPoolExecutor(max_workers=2) as pool:
    results = list(pool.map(lambda _: panel.app.test_client().get('/api/version').status_code, range(2)))
assert results == [200, 200]
from threading import enumerate
print(sum(thread.name == 'ip-change' for thread in enumerate()), flush=True)
sys.stdin.readline()
"""
    args = [sys.executable, "-X", "utf8", "-c", script, runtime]
    with subprocess.Popen(args, cwd=ROOT / "tests", stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, text=True, encoding="utf-8") as owner:
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                ready = pool.submit(owner.stdout.readline)
                try:
                    assert ready.result(timeout=12).strip() == "1"
                except BaseException:
                    owner.kill()
                    raise
            follower = subprocess.run(args, cwd=ROOT / "tests", input="\n",
                                      capture_output=True, encoding="utf-8", timeout=12, check=True)
            assert follower.stdout.strip() == "0"
        finally:
            if owner.poll() is None:
                owner.stdin.write("\n")
                owner.stdin.flush()
                owner.wait(timeout=12)
    assert owner.returncode == 0
    resumed = subprocess.run(args, cwd=ROOT / "tests", input="\n",
                             capture_output=True, encoding="utf-8", timeout=12, check=True)
    assert resumed.stdout.strip() == "1"


def test_legacy_probe_cannot_authorize_auto_even_after_ipv4_changes(scenario):
    s = scenario
    assert s.row()["ip_change_auto_enabled"] == 0
    s.configure(token=s.token)
    s.probe(False)
    assert s.run() == "IDLE"
    s.configure(auto=True)
    s.heartbeat()
    s.update("china_status='BLOCKED',china_last_check=?,ip_change_probe_ip=?", s.panel.utcnow(), "203.0.113.11")
    assert s.run() == "IDLE"
    s.update("ip_change_probe_ip=?,china_last_check=?", "203.0.113.12", "2000-01-01T00:00:00+00:00")
    assert s.run() == "IDLE"
    assert s.probe(False).json["reason"] == "legacy_result_without_family_or_target_reference"
    assert s.run() == "IDLE"
    assert s.row()["ip_change_last_auto_at"] is None
    assert not s.calls


def test_ipv6_and_legacy_block_cannot_verify_or_trigger_post(scenario):
    s = scenario
    s.configure(token=s.token, auto=True)
    s.update("china_status='BLOCKED',china_last_check=?,china_status_v6='BLOCKED'", s.panel.utcnow())
    assert s.run() == "IDLE"
    s.request()
    s.responses.append(mock_response(body={"ok": True}))
    assert s.run() == "PROVIDER_REVIEW"
    assert s.heartbeat("2001:db8:2::11").status_code == 200
    assert s.run() == "PROVIDER_REVIEW"
    assert s.row()["ip_change_seen_ip"] is None


def test_outbound_report_read_before_heartbeat_cannot_block_new_ipv4_for_auto(scenario, monkeypatch):
    s = scenario
    s.panel.save_settings({"china_probe_enabled": False, "china_target_pool_enabled": True,
                           "china_target_fail_threshold": 1})
    s.configure(token=s.token, auto=True)
    read_old_row = Event()
    resume_report = Event()
    authorize = s.panel.authorized_agent_row

    def delayed_authorize(server_uuid):
        row = authorize(server_uuid)
        read_old_row.set()
        assert resume_report.wait(5)
        return row

    def report():
        return s.panel.app.test_client().post("/api/v1/china-target/report", json={
            "server_uuid": s.uuid, "family": "ipv4", "reachable": False,
        }, headers={"Authorization": "Bearer " + s.agent_token})

    with monkeypatch.context() as patch:
        patch.setattr(s.panel, "authorized_agent_row", delayed_authorize)
        with ThreadPoolExecutor(max_workers=1) as pool:
            old_report = pool.submit(report)
            try:
                assert read_old_row.wait(5)
                assert s.heartbeat().json["ip_changed"]
            finally:
                resume_report.set()
            assert old_report.result(5).json["reason"] == "address_changed_during_report"
    assert not s.row()["ip_change_outbound_ip"]
    assert s.run() == "IDLE"
    assert report().json["status"] == "BLOCKED"
    assert s.row()["ip_change_outbound_ip"] == "203.0.113.12"
    assert s.run() == "IDLE"
    assert not s.calls


def test_auth_csrf_confirmation_and_token_lifecycle(scenario):
    s = scenario
    anonymous = s.panel.app.test_client()
    for action in ("settings", "request", "history"):
        method = anonymous.get if action == "history" else anonymous.post
        assert method(s.path + "/" + action).status_code == 302
    assert s.client.post(s.path + "/settings").status_code == 403
    assert s.client.post(s.path + "/request", data={"csrf_token": "é"}).status_code == 403
    assert s.configure(token=s.token).status_code == 302
    assert s.token not in s.row()["ip_change_token_enc"]
    html = s.client.get("/servers").text
    assert s.token not in html and s.row()["ip_change_token_enc"] not in html
    assert 'type="password" name="ip_change_token"' not in html
    management = s.client.get("/ip-change").text
    assert s.token not in management and s.row()["ip_change_token_enc"] not in management
    assert 'type="password" name="ip_change_token"' in management
    token_response = s.client.get(f"{s.path}/token")
    assert token_response.json["token"] == s.token
    assert token_response.headers["Cache-Control"] == "no-store"
    assert anonymous.get(f"{s.path}/token").status_code == 302
    assert s.request(confirm=False).status_code == 302
    assert s.history() == []
    s.update("ip_change_token_issued_on=?,ip_change_token_expires_at=?", "1999-10-03", "2000-01-01T00:00:00+00:00")
    s.request()
    assert s.run() == "IDLE"
    s.token = secrets.token_urlsafe(32)
    s.configure(token=s.token)
    s.request()
    s.responses.append(mock_response(401, {"secret": s.token}))
    assert s.run() == "INVALID_TOKEN"
    s.update("ip_change_last_request_at=?", "2000-01-01T00:00:00+00:00")
    s.configure(auto=True)
    s.probe(False)
    s.request()
    assert s.run() == "INVALID_TOKEN"
    assert len(s.calls) == 1
    s.configure(token=secrets.token_urlsafe(32))
    assert s.row()["ip_change_status"] == "IDLE"
    assert s.token not in str(s.history())
    assert "no-store" in s.client.get(s.path + "/history").headers["Cache-Control"]
    assert s.configure(provider="", auto=True).status_code == 302
    assert s.row()["ip_change_auto_enabled"] == 0


def test_echoed_token_never_becomes_job_id(scenario):
    s = scenario
    s.configure(token=s.token)
    s.request()
    s.responses.append(mock_response(body={"ok": True, "job": "echo " + s.token}))
    assert s.run() == "PROVIDER_REVIEW"
    assert s.token not in str(s.history())
    assert s.row()["ip_change_provider_job_id"] is None


def test_rejected_get_token_stays_locked_through_ipv4_change(scenario):
    s = scenario
    s.configure(token=s.token)
    s.request()
    s.responses.extend([mock_response(body={"ok": True, "job": "job-a"}), mock_response(403)])
    assert s.run() == "POLLING"
    assert s.poll_due() == "PROVIDER_REVIEW"
    assert s.heartbeat().status_code == 200
    s.probe(True)
    s.update("ip_change_last_request_at=?", "2000-01-01T00:00:00+00:00")
    s.request()
    assert s.run() == "PROVIDER_REVIEW"
    s.configure(token=secrets.token_urlsafe(32))
    assert s.row()["ip_change_token_rejected"]
    assert s.approve()
    s.configure(token=secrets.token_urlsafe(32))
    s.request()
    assert s.row()["ip_change_status"] == "PENDING"


def test_v89_heartbeat_contract_traffic_quota_dns_and_local(scenario, monkeypatch):
    s = scenario
    assert s.client.get("/api/v1/china-target/config", query_string={"server_uuid": s.uuid},
                        headers={"Authorization": "Bearer " + s.agent_token}).json["ok"]
    terms = ["current_ipv6", "dns_family", "traffic_limit_override_gb", "group_name", "local_code"]
    before = {key: s.row()[key] for key in terms}
    dns_calls = []
    monkeypatch.setattr(s.panel, "cloudflare_ready", lambda: True)
    monkeypatch.setattr(s.panel, "sync_dns_for_server", lambda sid: dns_calls.append(sid))
    assert s.heartbeat("203.0.113.11", traffic_raw_bytes=100).json["ipv6_changed"]
    assert s.heartbeat(traffic_raw_bytes=2100).status_code == 200
    assert s.row()["traffic_month_bytes"] == 2000
    assert s.row()["actual_location_code"] == "JP"
    assert s.row()["previous_ipv6"] == before.pop("current_ipv6")
    assert {key: s.row()[key] for key in before} == before
    assert dns_calls == [s.id, s.id]
    assert s.history() == []


def test_package_migration_and_updater_rollback(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "wake_worker", lambda *a, **kw: None)
    old = tmp_path / "installed"
    production = ("VERSION", "app", "updater", "templates", "static", "requirements.txt")
    baseline_version = "v8.9.9.118"
    candidate_version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    baseline_archive = tmp_path / "baseline.tar"
    subprocess.run(["git", "archive", "-o", str(baseline_archive), baseline_version, *production],
                   cwd=ROOT, check=True)
    with tarfile.open(baseline_archive) as tar:
        tar.extractall(old, filter="data")
    baseline_service = (old / "app/ip_change_service.py").read_bytes()

    def monitor_definition(path):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        return ast.dump(next(node for node in tree.body
                             if isinstance(node, ast.FunctionDef) and node.name == "monitor_cycle"))

    assert monitor_definition(old / "app/main.py") == monitor_definition(ROOT / "app/main.py")
    prepare = tmp_path / "fixture"
    prepare_runtime(prepare, old)
    baseline = load_panel(prepare, old)
    sid, _, _ = seed_server(baseline, family="AAAA", local="HK")
    with closing(baseline.db()) as conn:
        before = dict(conn.execute("SELECT * FROM servers WHERE id=?", (sid,)).fetchone())

    staging = tmp_path / "source"
    shutil.copytree(old, staging)
    changed = ("VERSION", "app/main.py", "app/ip_change_providers.py", "app/ip_change_service.py",
               "templates/ip_change.html")
    for name in changed:
        (staging / name).write_bytes((ROOT / name).read_bytes().replace(b"\r\n", b"\n"))
    archive = tmp_path / "candidate.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(staging, arcname="relay-manager")
    unpack = tmp_path / "unpacked"
    deploy.safe_extract_tarball(archive, unpack)
    candidate = deploy.resolve_package_root(unpack)
    files = deploy.list_package_files(candidate)
    assert set(changed) <= set(files)
    assert not any(name.startswith(("config/", "data/", "tests/", "preview/")) for name in files)
    assert deploy.verify_package(candidate, candidate_version, baseline_version) == candidate_version
    assert deploy.check_compatibility(old, candidate)[0]
    with pytest.raises(deploy.DeploymentError):
        deploy.verify_package(candidate, candidate_version, candidate_version)

    shutil.copytree(prepare / "config", old / "config")
    shutil.copytree(prepare / "data", old / "data")
    backup, manifest = deploy.create_backup(old, tmp_path / "backup", baseline_version,
                                            candidate_version, files, hashlib.sha256(archive.read_bytes()).hexdigest())
    deploy.deploy_package_files(candidate, files, old)
    migrated = load_panel(old, old)
    migrated.ensure_schema()
    with closing(migrated.db()) as conn, conn:
        row = dict(conn.execute("SELECT * FROM servers WHERE id=?", (sid,)).fetchone())
        assert row["ip_change_auto_enabled"] == 0
        assert {key: row[key] for key in before} == before
        conn.execute("UPDATE servers SET ip_change_token_enc=? WHERE id=?",
                     (migrated.encrypt_text(secrets.token_urlsafe(24)), sid))
    db_bytes = Path(migrated.DB_PATH).read_bytes()
    callbacks = []
    rolled_back, message = deploy._rollback(
        old, backup, manifest, lambda cmd: callbacks.append(cmd), "mock-restart",
        lambda version: version == baseline_version, lambda *_: None)
    assert rolled_back, message
    assert callbacks == ["mock-restart"]
    assert Path(migrated.DB_PATH).read_bytes() == db_bytes
    assert (old / "app/ip_change_service.py").read_bytes() == baseline_service
    restored = load_panel(old, old)
    assert restored.app.test_client().get("/health").json["ok"]
    with closing(restored.db()) as conn:
        assert conn.execute("SELECT ip_change_auto_enabled FROM servers WHERE id=?", (sid,)).fetchone()[0] == 0
