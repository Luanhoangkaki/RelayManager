"""Persistent orchestration for provider IPv4 changes.

Only the panel's elected worker performs HTTP. SQLite transactions reserve work
and update its history, and are closed before any provider call.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import hmac
from ipaddress import IPv4Address
import os
from pathlib import Path
from threading import Event, Lock, Thread
from time import monotonic

if __package__:
    from .ip_change_providers import LalaLightsailProvider, ProviderError, explicit_scalar_job_id, new_idempotency_key
else:
    from ip_change_providers import LalaLightsailProvider, ProviderError, explicit_scalar_job_id, new_idempotency_key

AUTO_INTERVAL = timedelta(hours=24)
AUTO_LIMIT = 6
QUEUE_LIMIT = 5
QUEUE_FULL_MESSAGE = f"Hàng đợi đổi IPv4 đã đủ {QUEUE_LIMIT} tác vụ. Hãy thử lại khi có chỗ."
COOLDOWN = timedelta(minutes=5)
POLL_INTERVAL = timedelta(seconds=30)
PROBE_MAX_AGE = timedelta(seconds=120)
VERIFICATION_MAX_AGE = timedelta(minutes=10)
IPV4_CONFIRM_MAX_AGE = timedelta(seconds=90)
VN_TZ = timezone(timedelta(hours=7), name="Asia/Ho_Chi_Minh")
ACTIVE_STATES = (
    "PENDING", "SUBMITTING", "SUBMITTED", "POLLING", "REBOOTING",
    "NEEDS_VERIFICATION", "RECOVERY_APPROVED", "VERIFIED_PENDING_DNS", "POST_RETRY_WAIT", "PROVIDER_REVIEW", "ACCOUNT_BUSY",
)
OBSERVABLE_STATES = ACTIVE_STATES[1:]
REVIEW_STATES = ("PROVIDER_REVIEW", "ACCOUNT_BUSY")
IN_FLIGHT_STATES = ("SUBMITTING", "SUBMITTED", "POLLING", "REBOOTING", "POST_RETRY_WAIT")
QUEUE_STATES = ("PENDING", *IN_FLIGHT_STATES)
PROVIDER_STATES = (*IN_FLIGHT_STATES, *REVIEW_STATES)
# Waiting for heartbeat/connectivity evidence is not an in-flight provider call.
VERIFICATION_STATES = ("NEEDS_VERIFICATION", "RECOVERY_APPROVED", "VERIFIED_PENDING_DNS")
RUNNING_STATES = tuple(state for state in ACTIVE_STATES if state not in VERIFICATION_STATES)
PROVIDERS = ("lala.gg", "lala", "lala_lightsail")
FAILED_JOB_LABELS = ("unchanged", "failed", "cancelled", "canceled")
TERMINAL_JOB_LABELS = ("completed", "blocked", "succeeded", "success", *FAILED_JOB_LABELS)
JOB_TERMINAL_STATES = {
    "completed": "NEEDS_VERIFICATION",
    "succeeded": "NEEDS_VERIFICATION",
    "success": "NEEDS_VERIFICATION",
    "blocked": "NEW_IP_BLOCKED",
    **dict.fromkeys(FAILED_JOB_LABELS, "FAILED"),
}
TERMINAL_JOB_HISTORY = {
    (status, f"Trạng thái lala.gg: {label}.") for label, status in JOB_TERMINAL_STATES.items()
} | {("POLLING", f"Đã nhận Job ID. Chờ kiểm tra và heartbeat. Trạng thái lala.gg: {label}.")
     for label in TERMINAL_JOB_LABELS}
KEY_RESERVATION_PREFIX = "ip_change_key_v102:"
AUTO_HOLD_PREFIX = "ip_change_auto_hold_v105:"
AUTO_HOLD_MIGRATION = "ip_change_auto_holds_v105"
LEGACY_REVIEW_PREFIX = "ip_change_lala_legacy_review_v119:"
ACCOUNT_RETRY_AFTER = "ip_change_lala_retry_after_v119"
RECOVERY_PROBE_LOCK = "ip_change_lala_recovery_probe_v121"
RECOVERY_PROBE_MAX_AGE = timedelta(minutes=5)
RECOVERY_PROBE_QUARANTINE = timedelta(minutes=5)
POST_STARTED_SUFFIX = ":post"
UNSENT_PREFIX = "Chưa gửi được yêu cầu tới provider (không kết nối được)."
LEGACY_REVIEW_MESSAGE = "VPS còn lượt đổi IPv4 cũ chưa đối soát."
ACCOUNT_BUSY_MESSAGE = "lala.gg báo tài khoản đang đổi IP. Chờ đối soát tác vụ đó trước khi xử lý hàng đợi."
BUSY_REJECTED_MESSAGE = "lala.gg đã từ chối lượt trước trước khi đổi IP (409 change_in_progress)."
RECOVERY_OUTCOMES = {
    "finished": "Admin xác nhận provider đã kết thúc lượt cũ.",
    "not_accepted": "Admin xác nhận provider chưa tiếp nhận lượt cũ.",
}

_worker_guard = Lock()
_wakeup = Event()
_worker_thread = None
_next_election = 0.0


def _parse(value):
    try:
        result = datetime.fromisoformat(str(value))
        return result.replace(tzinfo=timezone.utc) if result.tzinfo is None else result
    except (TypeError, ValueError):
        return None


def _is_ipv4(ip):
    try:
        IPv4Address(ip or "")
        return True
    except ValueError:
        return False


def token_expiry(row):
    # Explicit issue dates and local save-time estimates are both persisted.
    return _parse(row["ip_change_token_expires_at"]) if row["ip_change_token_expires_at"] else None


def vietnam_day_bounds(day):
    start = datetime.combine(day, datetime.min.time(), VN_TZ).astimezone(timezone.utc)
    return start, start + timedelta(days=1)


def migrate_attempts(conn):
    marker = "ip_change_attempts_v92"
    if conn.execute("SELECT 1 FROM settings WHERE key=?", (marker,)).fetchone():
        return
    rows = conn.execute("""SELECT server_id,idempotency_key,mode,created_at FROM ip_change_history
        WHERE status='SUBMITTING' AND mode IN ('auto','manual') AND idempotency_key<>'' ORDER BY id""").fetchall()
    for row in rows:
        granted_at = _parse(row["created_at"])
        if granted_at:
            conn.execute("INSERT OR IGNORE INTO ip_change_attempts VALUES (?,?,?,?)",
                         (row["server_id"], row["idempotency_key"], row["mode"],
                          granted_at.astimezone(timezone.utc).isoformat()))
    conn.execute("INSERT OR IGNORE INTO settings(key,value) VALUES (?,'1')", (marker,))


def auto_usage(conn, now):
    """Return daily counts and expiry of each grant still in the rolling window."""
    start, end = vietnam_day_bounds(now.astimezone(VN_TZ).date())
    cutoff = now - AUTO_INTERVAL
    daily, recent = {}, {}
    for row in conn.execute("""SELECT server_id,granted_at FROM ip_change_attempts
                                WHERE mode IN ('auto','auto_dns') AND granted_at>=? ORDER BY granted_at""",
                            (min(start, cutoff).isoformat(),)):
        stamp, sid = _parse(row["granted_at"]), row["server_id"]
        if start <= stamp < end:
            daily[sid] = daily.get(sid, 0) + 1
        if cutoff < stamp <= now:
            recent.setdefault(sid, []).append((stamp + AUTO_INTERVAL).isoformat())
    return daily, recent


def _insert_history(conn, row, status, message, now, job_id=None):
    old_ip, new_ip = row["ip_change_blocked_ip"], row["ip_change_seen_ip"]
    conn.execute("""INSERT INTO ip_change_history
        (server_id,mode,status,message,provider_job_id,idempotency_key,created_at,old_ipv4,new_ipv4)
        VALUES (?,?,?,?,?,?,?,?,?)""",
        (row["id"], row["ip_change_mode"] or "auto", status, message,
         job_id, row["ip_change_idempotency_key"], now.isoformat(),
         old_ip if _is_ipv4(old_ip) else None, new_ip if _is_ipv4(new_ip) and new_ip != old_ip else None))


def _key_owner(row):
    return f"{row['id']}:{row['ip_change_idempotency_key'] or ''}"


def _key_reservation(main, token):
    digest = hmac.digest(main.SESSION_SECRET.encode(), b"ip-change:lala.gg:v1\0" + token.encode(), "sha256")
    return KEY_RESERVATION_PREFIX + digest.hex()


def key_reserved_by_other(main, conn, server_id, token):
    reservation = conn.execute("SELECT value FROM settings WHERE key=?", (_key_reservation(main, token),)).fetchone()
    return bool(reservation and not reservation[0].startswith(f"{server_id}:"))


def _reserve_key(main, conn, row, token):
    conn.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)",
                 (_key_reservation(main, token), _key_owner(row)))


def protect_previous_key(main, conn, row):
    """Preserve the key of a pre-upgrade POST before changing its credentials."""
    owner = _key_owner(row)
    if conn.execute("SELECT 1 FROM settings WHERE key GLOB ? AND value IN (?,?)",
                    (KEY_RESERVATION_PREFIX + "*", owner, owner + POST_STARTED_SUFFIX)).fetchone():
        return
    token = main.decrypt_text(row["ip_change_token_enc"])
    if row["ip_change_provider"] in PROVIDERS and token:
        _reserve_key(main, conn, row, token)


def server_has_reserved_key(conn, server_id):
    if legacy_review_pending(conn, server_id):
        return True
    return conn.execute("SELECT 1 FROM settings WHERE key GLOB ? AND value GLOB ?",
                        (KEY_RESERVATION_PREFIX + "*", f"{server_id}:*")).fetchone() is not None


def _release_key(conn, row):
    owner = _key_owner(row)
    if conn.execute("SELECT 1 FROM settings WHERE key=?", (LEGACY_REVIEW_PREFIX + owner,)).fetchone():
        return
    conn.execute("DELETE FROM settings WHERE key GLOB ? AND value IN (?,?)",
                 (KEY_RESERVATION_PREFIX + "*", owner, owner + POST_STARTED_SUFFIX))


def _hold_auto(conn, row):
    conn.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)",
                 (AUTO_HOLD_PREFIX + _key_owner(row), row["ip_change_idempotency_key"]))


def auto_hold(conn, server_id):
    return next((hold for _, hold in _auto_hold_rows(conn, f"{server_id}:*")), None)


def auto_holds(conn):
    holds = {}
    for server_id, hold in _auto_hold_rows(conn, "*"):
        holds.setdefault(server_id, hold)
    return holds


def _auto_hold_rows(conn, pattern):
    # A marker may outlive the old auto hold. Keep that attempt reviewable on
    # the VPS even when only the legacy marker survived.
    for hold in conn.execute("""SELECT key,value FROM settings WHERE key GLOB ? OR key GLOB ?
                                ORDER BY key GLOB ?, rowid""",
                             (AUTO_HOLD_PREFIX + pattern, LEGACY_REVIEW_PREFIX + pattern,
                              LEGACY_REVIEW_PREFIX + "*")):
        prefix, _, suffix = hold["key"].partition(":")
        server, _, attempt = suffix.partition(":")
        if server.isascii() and server.isdecimal():
            if prefix + ":" == LEGACY_REVIEW_PREFIX:
                hold = {"key": f"{AUTO_HOLD_PREFIX}{server}:{attempt}", "value": attempt or None}
            yield int(server), hold


def legacy_review_pending(conn, server_id):
    return conn.execute("SELECT 1 FROM settings WHERE key GLOB ? LIMIT 1",
                        (f"{LEGACY_REVIEW_PREFIX}{server_id}:*",)).fetchone() is not None


def migrate_auto_holds(conn):
    if conn.execute("SELECT 1 FROM settings WHERE key=?", (AUTO_HOLD_MIGRATION,)).fetchone():
        return
    for row in conn.execute("""SELECT * FROM servers s
            WHERE (s.ip_change_status='NEEDS_VERIFICATION' AND COALESCE(s.ip_change_provider_job_id,'')='')
               OR (s.ip_change_status IN ('POLLING','NEEDS_VERIFICATION','VERIFIED_PENDING_DNS') AND EXISTS (
                   SELECT 1 FROM ip_change_history h
                   WHERE h.server_id=s.id AND h.idempotency_key IS s.ip_change_idempotency_key
                     AND (h.message LIKE 'Chưa đọc được kết quả GET.%'
                          OR h.message LIKE 'Provider chưa xác nhận truy vấn Job.%'
                          OR h.message LIKE 'Provider từ chối truy vấn Job.%'
                          OR h.message LIKE 'Provider từ chối API Token. Chờ heartbeat.%')))"""):
        _hold_auto(conn, row)
    conn.execute("INSERT OR IGNORE INTO settings(key,value) VALUES (?,'1')", (AUTO_HOLD_MIGRATION,))


def resume_legacy_job_polls(conn):
    migration = "ip_change_job_polls_v106"
    if conn.execute("SELECT 1 FROM settings WHERE key=?", (migration,)).fetchone():
        return
    conn.execute("""UPDATE servers AS s SET ip_change_poll_after=ip_change_token_verified_at
        WHERE ip_change_status='NEEDS_VERIFICATION' AND ip_change_provider_job_id<>''
          AND ip_change_token_verified_at IS NOT NULL AND ip_change_token_rejected=0
          AND (ip_change_last_error IS NULL OR ip_change_last_error=?)
          AND EXISTS (SELECT 1 FROM ip_change_history h WHERE h.server_id=s.id
              AND h.idempotency_key IS s.ip_change_idempotency_key
              AND h.message='Đã nhận kết quả GET. Chờ heartbeat và kiểm tra kết nối IPv4.')""",
                 (SUSPECT_KEY_MESSAGE,))
    conn.execute("INSERT OR IGNORE INTO settings(key,value) VALUES (?,'1')", (migration,))


def protect_legacy_retry(main, conn, row, now):
    if (row["ip_change_status"] != "RETRY_WAIT"
            or (row["ip_change_provider"] and row["ip_change_provider"] not in PROVIDERS)
            or row["ip_change_last_error"] == BUSY_REJECTED_MESSAGE
            or str(row["ip_change_last_error"] or "").startswith(UNSENT_PREFIX)):
        return row
    _hold_auto(conn, row)
    protect_previous_key(main, conn, row)
    _transition(conn, row, "PROVIDER_REVIEW",
                "Yêu cầu trước đang chờ thử lại nhưng chưa xác minh được kết quả POST. Cần đối soát.",
                now, job_id=row["ip_change_provider_job_id"], error=True)
    return conn.execute("SELECT * FROM servers WHERE id=?", (row["id"],)).fetchone()


def protect_legacy_retries(main, conn):
    now = datetime.now(timezone.utc)
    for row in conn.execute("SELECT * FROM servers WHERE ip_change_status='RETRY_WAIT'").fetchall():
        protect_legacy_retry(main, conn, row, now)


def migrate_lala_queue(conn):
    marker = "ip_change_lala_queue_v119"
    if conn.execute("SELECT 1 FROM settings WHERE key=?", (marker,)).fetchone():
        return
    # A v118 hold can outlive its server's current attempt. Keep its identity
    # so the account gate can check the original attempt's provider history.
    conn.execute("""INSERT OR IGNORE INTO settings(key,value)
        SELECT ? || substr(key, ?), value FROM settings WHERE key GLOB ?""",
                 (LEGACY_REVIEW_PREFIX, len(AUTO_HOLD_PREFIX) + 1, AUTO_HOLD_PREFIX + "*"))
    now = datetime.now(timezone.utc)
    deadline = conn.execute("""SELECT MAX(ip_change_retry_after) FROM servers
        WHERE COALESCE(ip_change_provider,'') IN ('',?,?,?) AND ip_change_retry_after>?""",
                            (*PROVIDERS, now.isoformat())).fetchone()[0]
    deadline = _parse(deadline)
    if deadline:
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)",
                     (ACCOUNT_RETRY_AFTER, deadline.astimezone(timezone.utc).isoformat()))
    for row in conn.execute("""SELECT * FROM servers WHERE ip_change_status IN
            ('POLLING','NEEDS_VERIFICATION','VERIFIED_PENDING_DNS','POST_RETRY_WAIT')""").fetchall():
        if row["ip_change_provider"] and row["ip_change_provider"] not in PROVIDERS:
            continue
        job_id = row["ip_change_provider_job_id"]
        # v118 redacted change_in_progress and could attach a conflict's job
        # to this VPS. Such a job can belong to a different request.
        conflict = conn.execute("""SELECT 1 FROM ip_change_history WHERE server_id=?
            AND idempotency_key IS ? AND message LIKE '%[Chẩn đoán: conflict, HTTP 409%' LIMIT 1""",
                                (row["id"], row["ip_change_idempotency_key"])).fetchone()
        if conflict:
            _transition(conn, row, "ACCOUNT_BUSY", "Lượt cũ gặp HTTP 409. Cần đối soát tác vụ trên tài khoản.",
                        now, job_id=job_id, error=True)
            continue
        if row["ip_change_status"] == "POLLING":
            continue
        if not job_id and row["ip_change_status"] in VERIFICATION_STATES and legacy_review_pending(conn, row["id"]):
            continue
        can_poll = (job_id and row["ip_change_provider"] in PROVIDERS and row["ip_change_token_verified_at"]
                    and not row["ip_change_token_rejected"] and row["ip_change_last_error"] != KEY_REPLACED_MESSAGE
                    and row["ip_change_status"] != "POST_RETRY_WAIT")
        _transition(conn, row, "POLLING" if can_poll else "PROVIDER_REVIEW",
                    "Tiếp tục kiểm tra Job cũ." if can_poll else "Chưa rõ kết quả tác vụ cũ. Cần đối soát với provider.",
                    now, job_id=job_id, poll_at=row["ip_change_poll_after"] if can_poll else None, error=not can_poll)
    conn.execute("INSERT INTO settings(key,value) VALUES (?,'1')", (marker,))


def _transition(conn, row, status, message, now, *, job_id=None, retry_at=None, poll_at=None, error=False):
    # A later response may impose a shorter delay than the one already stored.
    retry_at = max(filter(None, (_parse(retry_at), _parse(row["ip_change_retry_after"]))), default=None)
    conn.execute("""UPDATE servers SET ip_change_status=?,ip_change_provider_job_id=?,
                    ip_change_retry_after=?,ip_change_poll_after=?,ip_change_last_error=? WHERE id=?""",
                 (status, job_id, retry_at.isoformat() if retry_at else None, poll_at,
                  message if error else None, row["id"]))
    if status != row["ip_change_status"] or not poll_at or (error and message != row["ip_change_last_error"]):
        _insert_history(conn, row, status, message, now, job_id)
    if status not in ACTIVE_STATES and row["ip_change_status"] in ACTIVE_STATES:
        _release_key(conn, row)


def request_wait_until(row):
    last_request = _parse(row["ip_change_last_request_at"])
    retry_at = _parse(row["ip_change_retry_after"])
    return max(filter(None, (last_request + COOLDOWN if last_request else None, retry_at)), default=None)


def request_problem(row, now, *, manual=False):
    """Manual can supersede local IPv4 verification only after the provider phase."""
    status = row["ip_change_status"]
    if status in (RUNNING_STATES if manual else ACTIVE_STATES):
        return "VPS đang có tác vụ đổi IPv4 cần xử lý."
    if status == "NEEDS_VERIFICATION":
        if row["ip_change_provider_job_id"] and row["ip_change_poll_after"] and not row["ip_change_seen_ip"]:
            return "Job cũ chưa được xác minh. Hãy đối soát với provider trước khi đổi IPv4 thủ công."
        # Preserve the local verification window after provider completion.
        started = _parse(row["ip_change_last_request_at"])
        seen = _parse(row["last_seen"])
        if (not started or not seen or now - started < VERIFICATION_MAX_AGE
                or row["status"] != "ONLINE" or seen <= started
                or not timedelta(0) <= now - seen <= IPV4_CONFIRM_MAX_AGE):
            return "Đang chờ xác minh kết quả lần đổi IPv4 trước (tối đa 10 phút, cần heartbeat mới)."
    if row["ip_change_provider"] not in PROVIDERS:
        return "Chưa cấu hình provider đổi IPv4."
    if not _is_ipv4(row["current_ip"]):
        return "VPS chưa báo IPv4 hiện tại."
    if row["ip_change_status"] == "INVALID_TOKEN" or row["ip_change_token_rejected"]:
        return "Provider từ chối API Token. Hãy nhập Token mới."
    if row["ip_change_status"] == "TOKEN_UNAVAILABLE":
        return "API Token không sử dụng được. Hãy nhập Token mới."
    if not row["ip_change_token_enc"]:
        return "Chưa lưu API Token."
    expires = token_expiry(row)
    if expires and now >= expires:
        return "API Token đã quá hạn dự kiến. Hãy kiểm tra ngày tạo hoặc thay Token."
    wait_until = request_wait_until(row)
    if wait_until and now < wait_until:
        return "VPS đang trong thời gian chờ giữa hai yêu cầu đổi IPv4."
    return ""


def _queue(conn, row, mode, now, message="Đã xếp hàng yêu cầu đổi IPv4."):
    marks = ",".join("?" for _ in QUEUE_STATES)
    count = conn.execute(f"""SELECT COUNT(*) FROM servers WHERE COALESCE(ip_change_provider,'') IN ('',?,?,?)
        AND (ip_change_status IN ({marks}) OR (ip_change_status='PROVIDER_REVIEW'
             AND COALESCE(ip_change_provider_job_id,'')<>''))""", (*PROVIDERS, *QUEUE_STATES)).fetchone()[0]
    if count >= QUEUE_LIMIT:
        return None
    key = new_idempotency_key()
    conn.execute("""UPDATE servers SET ip_change_status='PENDING',ip_change_mode=?,
                    ip_change_idempotency_key=?,ip_change_blocked_ip=?,
                    ip_change_provider_job_id=NULL,ip_change_seen_ip=NULL,
                    ip_change_last_error=NULL,ip_change_retry_after=NULL,ip_change_poll_after=NULL WHERE id=?""",
                 (mode, key, row["current_ip"], row["id"]))
    _insert_history(conn, dict(row, ip_change_mode=mode, ip_change_idempotency_key=key,
                               ip_change_blocked_ip=row["current_ip"], ip_change_seen_ip=None),
                    "PENDING", message, now)
    return key


def start_change(main, server_id):
    """Reserve a manual request without waiting for HTTP."""
    with closing(main.db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM servers WHERE id=?", (server_id,)).fetchone()
        if row is None:
            return False, "VPS không tồn tại."
        now = datetime.now(timezone.utc)
        row = protect_legacy_retry(main, conn, row, now)
        if auto_hold(conn, server_id):
            return False, LEGACY_REVIEW_MESSAGE
        # BEGIN IMMEDIATE + re-read: two manual clicks, or a manual click racing
        # the worker, can never queue two changes for the same VPS.
        problem = request_problem(row, now, manual=True)
        if problem:
            return False, problem
        superseded = row["ip_change_status"] in VERIFICATION_STATES
        if not _queue(conn, row, "manual", now,
                      "Đã xếp hàng đổi IPv4 thủ công; ngừng chờ xác minh tác vụ trước." if superseded
                      else "Đã xếp hàng yêu cầu đổi IPv4."):
            return False, QUEUE_FULL_MESSAGE
        if superseded:
            _release_key(conn, row)
    return True, "Đã xếp hàng yêu cầu đổi IPv4."


def recovery_reference(main, row, hold):
    status = row["ip_change_status"]
    if not hold and status not in REVIEW_STATES and (not _is_ipv4(row["current_ip"])
            or row["ip_change_provider"] not in PROVIDERS or not row["ip_change_token_enc"]):
        return ""
    if hold:
        if (hold["value"] == row["ip_change_idempotency_key"] and status in ACTIVE_STATES
                and status not in (*REVIEW_STATES, "NEEDS_VERIFICATION", "POLLING", "VERIFIED_PENDING_DNS")):
            return ""
    elif status not in REVIEW_STATES and (status != "NEEDS_VERIFICATION" or not row["ip_change_idempotency_key"]
          or not row["ip_change_last_request_at"] or row["current_ip"] != row["ip_change_blocked_ip"]
          or row["ip_change_seen_ip"]):
        return ""
    fields = (hold["key"] if hold else "", status, _key_owner(row), row["ip_change_last_request_at"] or "",
              row["current_ip"] or "",
              row["ip_change_provider_job_id"] or "",
              row["ip_change_provider"] or "", row["ip_change_token_enc"] or "")
    payload = "\0".join(fields).encode()
    return hmac.digest(main.SESSION_SECRET.encode(), b"ip-change-recovery:v1\0" + payload, "sha256").hex()


def approve_recovery(main, server_id, reference, outcome):
    if outcome not in RECOVERY_OUTCOMES:
        return False, "Cần xác nhận kết quả đối soát với provider."
    with closing(main.db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM servers WHERE id=?", (server_id,)).fetchone()
        hold = auto_hold(conn, server_id)
        expected = recovery_reference(main, row, hold) if row is not None else ""
        if not expected or not hmac.compare_digest(expected.encode(), (reference or "").encode()):
            return False, "Tác vụ đã thay đổi hoặc không đủ điều kiện đối soát. Hãy tải lại trang."
        if row["ip_change_status"] == "ACCOUNT_BUSY" and outcome != "finished":
            return False, "Cần xác nhận với lala.gg rằng tác vụ đang chạy trên tài khoản đã kết thúc."
        return True, _record_recovery(conn, row, hold, RECOVERY_OUTCOMES[outcome], datetime.now(timezone.utc))


def _record_recovery(conn, row, hold, message, now):
    remaining = None
    if hold:
        conn.execute("DELETE FROM settings WHERE key IN (?,?)",
                     (hold["key"], LEGACY_REVIEW_PREFIX + hold["key"][len(AUTO_HOLD_PREFIX):]))
        remaining = auto_hold(conn, row["id"])
        if (hold["value"] or "") != (row["ip_change_idempotency_key"] or ""):
            reviewed = dict(row, ip_change_idempotency_key=hold["value"],
                            ip_change_blocked_ip=None, ip_change_seen_ip=None)
            _insert_history(conn, reviewed, "RECOVERY_REVIEWED", message, now)
            _release_key(conn, reviewed)
            if remaining:
                return "Đã đối soát một lượt. Auto vẫn bị khóa vì còn lượt lỗi chưa đối soát."
            return "Đã đối soát lượt cũ. Trạng thái lượt hiện tại được giữ nguyên."
    if hold or row["ip_change_status"] in REVIEW_STATES:
        conn.execute("UPDATE servers SET ip_change_blocked_ip=current_ip,ip_change_seen_ip=NULL WHERE id=?", (row["id"],))
        row = dict(row, ip_change_blocked_ip=row["current_ip"], ip_change_seen_ip=None)
    _transition(conn, row, "RECOVERY_APPROVED", message, now, job_id=row["ip_change_provider_job_id"])
    _release_key(conn, row)
    if remaining:
        return "Đã đối soát một lượt. Auto vẫn bị khóa vì còn lượt lỗi chưa đối soát."
    return "Đã ghi nhận đối soát. Có thể đổi thủ công khi hết thời gian chờ. Auto cần heartbeat và China Check mới."


def outbound_quarantine(main, cfg):
    """Seconds after an IPv4 change during which a legacy outbound report is ignored.

    A legacy Agent measures first (every target, up to two tries of ``timeout``
    each) and only then POSTs the result, without saying which address it used
    or when. A report started before the address changed can therefore reach the
    panel after the heartbeat that announced the new address; stamping it with
    the new address would let a result about the OLD address trigger, or verify,
    a change for the NEW one. Keep the v102 timing heuristic for Auto IP.
    The window cannot prove which IP a legacy outbound check actually used.
    """
    targets = [t for t in main.parse_china_target_pool(cfg.get("china_target_pool_v4") or "")
               if _is_ipv4(t["ip"])]
    timeout = max(1, min(10, int(cfg.get("china_target_timeout", 3) or 3)))
    interval = max(5, min(300, int(cfg.get("china_target_interval", 15) or 15)))
    # +interval: the Agent re-reads its configuration only every 60 s, so allow one cycle of drift.
    return min(300, max(30, len(targets) * 2 * timeout + 15 + interval))


def _china_states(main, row, cfg, now, *, after=None, validate_blocked=False):
    if not main.china_family_enabled_for_server(row, "ipv4", cfg):
        return []
    interval = max(5, min(300, int(cfg.get("china_target_interval", 15) or 15)))
    stale = max(60, min(600, int(cfg.get("china_target_stale_seconds", 120) or 120)))
    states = []
    for enabled, prefix, max_age in (
        (main.china_check_active(row, cfg), "china", 120),
        (main.china_outbound_active(row, cfg), "china_outbound", min(600, max(stale, interval * 2))),
    ):
        if not enabled:
            continue
        checked_ip = row["ip_change_probe_ip" if prefix == "china" else "ip_change_outbound_ip"]
        checked_at = _parse(row[f"{prefix}_last_check"])
        since = _parse(row["ip_change_ip_since"])
        if (prefix == "china_outbound" and checked_at and since
                and checked_at < since + timedelta(seconds=outbound_quarantine(main, cfg))):
            checked_at = None  # may describe the previous address: not evidence for this one
        if (checked_ip == row["current_ip"] and checked_at
                and (after is None or after < checked_at <= now)
                and now - checked_at <= timedelta(seconds=max_age)):
            state = row[f"{prefix}_status"]
            if validate_blocked and state == "BLOCKED":
                source = "probe" if prefix == "china" else "outbound"
                state = main._china_display_sample(row, "A", source, cfg, now)
            states.append(state)
        else:
            states.append("UNKNOWN")
    return states


def china_auto_enabled(row, cfg):
    return bool(row["china_check_enabled"] and (cfg.get("china_target_pool_enabled") or cfg.get("china_probe_enabled")))


def confirmed_ipv4(conn, row, now):
    """Bind the Agent's announced IPv4 to a recent authenticated transport peer."""
    confirmed_at = _parse(row["ip_change_ipv4_confirmed_at"])
    window = IPV4_CONFIRM_MAX_AGE
    if (row["status"] != "ONLINE" or not _is_ipv4(row["current_ip"]) or not confirmed_at
            or not timedelta(0) <= now - confirmed_at <= window):
        return False
    # A shared public egress cannot unambiguously identify an individual VPS.
    return conn.execute("""SELECT 1 FROM servers WHERE id<>? AND current_ip=?
        AND ip_change_ipv4_confirmed_at>=? AND ip_change_ipv4_confirmed_at<=? LIMIT 1""",
                        (row["id"], row["current_ip"], (now - window).isoformat(), now.isoformat())).fetchone() is None


def _mainland_result(conn, row, probe, now, *, after=None, ports=None):
    if not probe or not confirmed_ipv4(conn, row, now):
        return "UNKNOWN"
    since = _parse(row["ip_change_ip_since"])
    evidence = conn.execute("""SELECT * FROM ip_change_mainland_evidence
        WHERE server_id=? AND tested_ip=? AND source_id=? AND tested_port BETWEEN 1 AND 65535""",
                            (row["id"], row["current_ip"], probe[2])).fetchone()
    observed_at = _parse(evidence["observed_at"]) if evidence else None
    if (since and observed_at and (ports is None or evidence["tested_port"] in ports) and since <= observed_at <= now
            and now - observed_at <= PROBE_MAX_AGE and (after is None or observed_at > after)):
        return evidence["result"]
    return "UNKNOWN"


def _auto_used(conn, server_id, now):
    return conn.execute("""SELECT COUNT(*) FROM ip_change_attempts
        WHERE server_id=? AND mode IN ('auto','auto_dns')
          AND granted_at>? AND granted_at<=?""",
        (server_id, (now - AUTO_INTERVAL).isoformat(), now.isoformat())).fetchone()[0]


def _auto_dns_blocked(main, conn, row, cfg, now, *, after=None):
    snapshot = conn.execute(main._CHINA_DISPLAY_SELECT + " WHERE servers.id=?", (row["id"],)).fetchone()
    return snapshot is not None and "BLOCKED" in _china_states(
        main, snapshot, cfg, now, after=after, validate_blocked=True)


def _auto_mode(main, conn, row, cfg, probe, now, *, after=None):
    """Return the eligible Auto source without changing DNS state.

    ``auto`` is the existing dedicated Mainland Verification path.  ``auto_dns``
    is an opt-in Auto trigger from the existing, current-IP-bound China checks.
    The latter never pretends to be Mainland evidence and is reconciled through
    the same legacy check after the replacement IP is reported.
    """
    mainland_after = max(filter(None, (after, _parse(row["ip_change_auto_locked_until"]),
                                       _parse(row["ip_change_last_request_at"]))), default=None)
    if (probe and _mainland_result(
            conn, row, probe, now, after=mainland_after,
            ports=main._ip_change_probe_ports(row, cfg)) == "BLOCKED"):
        return "auto"
    if _auto_dns_blocked(main, conn, row, cfg, now, after=after):
        return "auto_dns"
    return None


def _eligible_auto_mode(main, conn, row, cfg, probe, now, *, after=None, granted=False):
    last_seen = _parse(row["last_seen"])
    locked_until = _parse(row["ip_change_auto_locked_until"])
    if (not row["ip_change_auto_enabled"] or row["status"] != "ONLINE"
            or not row["agent_token_hash"] or last_seen is None
            or not timedelta(0) <= now - last_seen <= timedelta(seconds=main.OFFLINE_AFTER_SECONDS)
            or not china_auto_enabled(row, cfg)
            or row["dns_status"] in ("ERROR", "MISMATCH") or request_problem(row, now)
            or (not granted and locked_until and now < locked_until)):
        return None
    if not main.china_family_enabled_for_server(row, "ipv4", cfg):
        return None
    if auto_hold(conn, row["id"]):
        return None

    # Same single source as DNS and the UI: the VPS Group limit. An invalid Group
    # configuration fails closed here (no automatic IP change on guesswork).
    group_limit = main.group_traffic_limit(row["group_name"], conn)
    if group_limit.error:
        return None
    limit = group_limit.gb
    traffic_at = _parse(row["traffic_updated_at"])
    if limit > 0 and (not cfg.get("traffic_data_check_enabled") or traffic_at is None
                      or not timedelta(0) <= now - traffic_at <= timedelta(seconds=main.OFFLINE_AFTER_SECONDS)
                      or row["traffic_month_key"] != main._traffic_cycle_info(cfg, now)[0]
                      or row["traffic_last_raw_bytes"] is None
                      or main._bytes_to_gib(row["traffic_month_bytes"]) >= limit):
        return None
    if not granted and _auto_used(conn, row["id"], now) >= AUTO_LIMIT:
        return None
    return _auto_mode(main, conn, row, cfg, probe, now, after=after)


def _token(main, row, now):
    expires = token_expiry(row)
    if (row["ip_change_provider"] in PROVIDERS and not row["ip_change_token_rejected"]
            and not (expires and now >= expires)):
        return main.decrypt_text(row["ip_change_token_enc"])
    return ""


def _token_conflict(main, conn, row, token):
    """True when another VPS of the same provider stores exactly this API Token.

    Used right before a grant and again right before the POST, so legacy or
    racing data can never make two VPS spend one provider account's key.  The
    token is only compared in memory; it is never logged or stored.
    """
    if key_reserved_by_other(main, conn, row["id"], token):
        return True
    marks = ",".join("?" for _ in PROVIDERS)
    for other in conn.execute(f"""SELECT ip_change_token_enc FROM servers
            WHERE id<>? AND ip_change_token_enc<>'' AND ip_change_provider IN ({marks})""",
                              (row["id"], *PROVIDERS)):
        if main.decrypt_text(other["ip_change_token_enc"]) == token:
            return True
    return False


DUPLICATE_TOKEN_MESSAGE = ("API Token đang trùng với VPS khác cùng provider nên đã chặn gửi yêu cầu. "
                           "Hãy nhập Token riêng cho từng VPS.")


def _process_identity(pid):
    """Return an OS process-incarnation token to protect against PID reuse."""
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes
            handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))
            if not handle:
                return None
            creation, exit_time, kernel, user = (wintypes.FILETIME(), wintypes.FILETIME(),
                                                  wintypes.FILETIME(), wintypes.FILETIME())
            try:
                ok = ctypes.windll.kernel32.GetProcessTimes(
                    handle, ctypes.byref(creation), ctypes.byref(exit_time),
                    ctypes.byref(kernel), ctypes.byref(user))
                if not ok:
                    return None
                return f"{creation.dwHighDateTime:08x}{creation.dwLowDateTime:08x}"
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
        except (AttributeError, OSError, ValueError):
            return None
    try:
        with open(f"/proc/{int(pid)}/stat", "r", encoding="ascii") as stream:
            fields = stream.read().rsplit(")", 1)[1].split()
        with open("/proc/sys/kernel/random/boot_id", "r", encoding="ascii") as stream:
            boot = stream.read().strip()
        return boot + ":" + fields[19]  # proc field 22 (starttime), after pid/comm.
    except (OSError, ValueError, IndexError):
        return None


def _process_alive(pid):
    if pid <= 0:
        return True
    if os.name == "nt":
        # os.kill(pid, 0) on Windows can terminate the process.
        import ctypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = ctypes.c_void_p
        kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
        handle = kernel.OpenProcess(0x1000, False, pid)
        if handle:
            kernel.CloseHandle(handle)
            return True
        return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER: PID does not exist.
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True


def _recovery_probe_owner(server_id):
    pid = os.getpid()
    return f"{pid}|{server_id}|{_process_identity(pid) or 'unknown'}|{datetime.now(timezone.utc).isoformat()}"


def _expire_recovery_probe_lock(conn, now):
    row = conn.execute("SELECT value FROM settings WHERE key=?", (RECOVERY_PROBE_LOCK,)).fetchone()
    if not row:
        return False
    try:
        pid_text, server_text, identity, created = row[0].split("|", 3)
        pid, server_id = int(pid_text), int(server_text)
        started = _parse(created)
    except (AttributeError, TypeError, ValueError):
        return False
    actual = _process_identity(pid)
    if actual == identity or (identity == "unknown" and actual is not None):
        return False
    if actual is None:
        # Failure to read process identity can mean access was denied.
        if started is None or now - started < RECOVERY_PROBE_MAX_AGE or _process_alive(pid):
            return False
    deadline = (now + RECOVERY_PROBE_QUARANTINE).isoformat()
    conn.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=MAX(value,excluded.value)",
                 (ACCOUNT_RETRY_AFTER, deadline))
    if server_id is not None:
        fresh = conn.execute("SELECT * FROM servers WHERE id=? AND ip_change_status IN ('PENDING','SUBMITTING')",
                             (server_id,)).fetchone()
        if fresh is not None:
            _hold_auto(conn, fresh)
            _transition(conn, fresh, "PROVIDER_REVIEW",
                        "Recovery probe bị gián đoạn; trạng thái POST chưa xác minh. Giữ khóa, không tự gửi lại.",
                        now, job_id=None, error=True)
    conn.execute("DELETE FROM settings WHERE key=?", (RECOVERY_PROBE_LOCK,))
    return True


def _account_retry_pending(conn):
    now = datetime.now(timezone.utc)
    stored = conn.execute("SELECT value FROM settings WHERE key=?", (ACCOUNT_RETRY_AFTER,)).fetchone()
    deadline = _parse(stored[0]) if stored else None
    if deadline is not None and now < deadline:
        return True
    # Tagged v126 stored some 409s as PROVIDER_REVIEW without an account deadline.
    # Use the response timestamp for that attempt, falling back to the POST time.
    rows = conn.execute("""SELECT s.ip_change_retry_after,s.ip_change_last_request_at,
        (SELECT h.created_at FROM ip_change_history h
         WHERE h.server_id=s.id AND h.idempotency_key IS s.ip_change_idempotency_key
           AND h.status IN ('PROVIDER_REVIEW','ACCOUNT_BUSY') AND h.message LIKE '%HTTP 409%'
         ORDER BY h.id DESC LIMIT 1) AS conflict_at
        FROM servers s WHERE COALESCE(s.ip_change_provider,'') IN ('',?,?,?)
        AND (s.ip_change_status='ACCOUNT_BUSY' OR (s.ip_change_status='PROVIDER_REVIEW'
             AND s.ip_change_last_error LIKE '%HTTP 409%'))""", PROVIDERS)
    for row in rows:
        retry_after = _parse(row["ip_change_retry_after"])
        conflict_at = _parse(row["conflict_at"]) or _parse(row["ip_change_last_request_at"])
        if (retry_after and now < retry_after) or (conflict_at and now < conflict_at + COOLDOWN):
            return True
    return False


def _local_review_error(row):
    """A deterministic credential/request rejection is local to this VPS."""
    status = row["ip_change_status"]
    error = str(row["ip_change_last_error"] or "")
    if status in ("INVALID_TOKEN", "TOKEN_UNAVAILABLE", "CANCELLED"):
        return True
    if status == "PROVIDER_REVIEW" and not row["ip_change_provider_job_id"]:
        return any(code in error for code in ("HTTP 400", "HTTP 401", "HTTP 403"))
    return False


def _legacy_attempt_finished(history, job_id):
    # v118 could poll a conflict's Job ID, which may belong to another VPS.
    legacy_conflict = any("[Chẩn đoán: conflict, HTTP 409" in (event["message"] or "") for event in history)
    if legacy_conflict:
        return False
    for event in history:
        if event["provider_job_id"] != job_id:
            continue
        for label in TERMINAL_JOB_LABELS:
            terminal = f"Trạng thái lala.gg: {label}."
            if event["status"] in ("NEEDS_VERIFICATION", "FAILED") and event["message"] == terminal:
                return True
            if event["status"] in ("POLLING", "NEEDS_VERIFICATION") and event["message"] in (
                f"Đã nhận kết quả GET. Chờ heartbeat và kiểm tra kết nối IPv4. {terminal}",
                f"Đã nhận Job ID. Chờ kiểm tra và heartbeat. {terminal}",
            ):
                return True
    return False


def _legacy_no_job_rows(conn):
    rows = conn.execute("""SELECT s.*, m.key AS legacy_key FROM settings m JOIN servers s
        ON s.id=CAST(substr(m.key, ?) AS INTEGER)
        WHERE m.key GLOB ? AND COALESCE(s.ip_change_provider,'') IN ('',?,?,?)
        ORDER BY s.name COLLATE NOCASE, s.id, m.rowid""",
                        (len(LEGACY_REVIEW_PREFIX) + 1, LEGACY_REVIEW_PREFIX + "*", *PROVIDERS))
    for row in rows:
        prefix = f"{LEGACY_REVIEW_PREFIX}{row['id']}:"
        if not row["legacy_key"].startswith(prefix):
            continue
        attempt = row["legacy_key"][len(prefix):]
        current = attempt == (row["ip_change_idempotency_key"] or "")
        if current and (row["ip_change_provider_job_id"] or "").strip():
            continue
        hold = {"key": AUTO_HOLD_PREFIX + row["legacy_key"][len(LEGACY_REVIEW_PREFIX):], "value": attempt or None}
        history = conn.execute("""SELECT status,message,provider_job_id,created_at FROM ip_change_history
            WHERE server_id=? AND idempotency_key IS ? ORDER BY id DESC""", (row["id"], hold["value"])).fetchall()
        yield row, hold, current, history


def _legacy_recovery_proven(row, hold, current, history):
    if not hold["value"] or (current and row["ip_change_status"] in (*QUEUE_STATES, "ACCOUNT_BUSY")):
        return False
    jobs = {event["provider_job_id"] for event in history if event["provider_job_id"]}
    ambiguous_job = len(jobs) != 1 or any(
        "[Chẩn đoán: conflict, HTTP 409" in (event["message"] or "") for event in history)
    for event in history:
        if (event["status"] in ("RECOVERY_APPROVED", "RECOVERY_REVIEWED")
                and event["message"] in RECOVERY_OUTCOMES.values()):
            return True
        if (not ambiguous_job and event["provider_job_id"]
                and (event["status"], event["message"]) in TERMINAL_JOB_HISTORY):
            return True
        # Older generic GET history did not always validate the returned Job ID.
        if event["status"] in (*QUEUE_STATES, *REVIEW_STATES):
            # A later submit, conflict or running Job supersedes an older terminal event.
            break
    return False


def legacy_recovery_items(main, conn):
    items = []
    for row, hold, current, history in _legacy_no_job_rows(conn):
        proven = _legacy_recovery_proven(row, hold, current, history)
        activity = _parse(history[0]["created_at"]) if history else None
        items.append(dict(server_id=row["id"], name=row["name"], ip=row["current_ip"],
                          current=current, status=row["ip_change_status"],
                          activity_at=activity.astimezone(timezone.utc).isoformat() if activity else "",
                          proven=proven, reference=recovery_reference(main, row, hold)))
    return items


def recover_proven_legacy(main):
    with closing(main.db()) as conn, conn:
        if not any(_legacy_recovery_proven(*entry) for entry in _legacy_no_job_rows(conn)):
            return 0
        conn.execute("BEGIN IMMEDIATE")
        proven = [(row["id"], hold) for row, hold, current, history in _legacy_no_job_rows(conn)
                  if _legacy_recovery_proven(row, hold, current, history)]
        now = datetime.now(timezone.utc)
        for server_id, hold in proven:
            row = conn.execute("SELECT * FROM servers WHERE id=?", (server_id,)).fetchone()
            _record_recovery(conn, row, hold, "Đã đối chiếu bằng chứng kết thúc của đúng lượt đổi IPv4.", now)
        return len(proven)


def approve_legacy_batch(main, references, outcome):
    if outcome not in RECOVERY_OUTCOMES or not references or len(references) != len(set(references)):
        return 0, "Chọn các lượt cần đối soát và kết quả đã xác minh với provider."
    with closing(main.db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        selected = set(references)
        matched = []
        for row, hold, current, _ in _legacy_no_job_rows(conn):
            reference = recovery_reference(main, row, hold)
            if not reference or reference not in selected:
                continue
            if current and row["ip_change_status"] == "ACCOUNT_BUSY" and outcome != "finished":
                return 0, "Lượt báo tài khoản bận cần xác nhận tác vụ đã kết thúc."
            matched.append((row["id"], hold))
        if len(matched) != len(selected):
            return 0, "Danh sách đã thay đổi. Hãy tải lại và chọn các lượt cần đối soát."
        now = datetime.now(timezone.utc)
        for server_id, hold in matched:
            row = conn.execute("SELECT * FROM servers WHERE id=?", (server_id,)).fetchone()
            _record_recovery(conn, row, hold, RECOVERY_OUTCOMES[outcome], now)
        return len(matched), f"Đã đối soát {len(matched)} lượt đổi IPv4 được chọn."


def _legacy_job_needs_review(conn, *, except_id=None):
    # Only a Job ID still attached to the current attempt can act as an
    # account barrier here. Job-less markers and superseded attempts remain
    # VPS holds. They do not tell us whether the provider accepted a POST.
    rows = conn.execute("""SELECT s.* FROM servers s JOIN settings m
        ON m.key=? || s.id || ':' || COALESCE(s.ip_change_idempotency_key,'')
        WHERE COALESCE(s.ip_change_provider,'') IN ('',?,?,?) AND s.id IS NOT ?
          AND COALESCE(TRIM(s.ip_change_provider_job_id),'')<>''""",
                        (LEGACY_REVIEW_PREFIX, *PROVIDERS, except_id))
    for row in rows:
        history = conn.execute("""SELECT status,message,provider_job_id FROM ip_change_history
            WHERE server_id=? AND idempotency_key IS ? ORDER BY id DESC""",
                               (row["id"], row["ip_change_idempotency_key"])).fetchall()
        reviewed = any(event["status"] in ("RECOVERY_APPROVED", "RECOVERY_REVIEWED") for event in history)
        if reviewed or _local_review_error(row) or _legacy_attempt_finished(history, row["ip_change_provider_job_id"]):
            continue
        return True
    return False


def _provider_busy(conn, *, except_id=None, recovery_probe=False):
    probe_lock = conn.execute("SELECT value FROM settings WHERE key=?", (RECOVERY_PROBE_LOCK,)).fetchone()
    if probe_lock and not recovery_probe:
        return True
    if probe_lock and recovery_probe:
        try:
            lock_pid, lock_server, lock_identity, _created = probe_lock[0].split("|", 3)
        except ValueError:
            return True
        if (lock_pid != str(os.getpid()) or lock_server != str(except_id)
                or lock_identity != (_process_identity(os.getpid()) or "unknown")):
            return True
    if _account_retry_pending(conn):
        return True
    states = IN_FLIGHT_STATES if not recovery_probe else QUEUE_STATES
    marks = ",".join("?" for _ in states)
    live = conn.execute(f"""SELECT 1 FROM servers WHERE COALESCE(ip_change_provider,'') IN ('',?,?,?)
        AND id IS NOT ? AND ip_change_status IN ({marks}) LIMIT 1""", (*PROVIDERS, except_id, *states)).fetchone()
    if live or _legacy_job_needs_review(conn, except_id=except_id):
        return True
    if not recovery_probe:
        # A Job-less review keeps its VPS hold. Provider-enforced admission
        # rejects any overlap while a Job whose ID was lost is still running.
        return conn.execute("""SELECT 1 FROM servers WHERE COALESCE(ip_change_provider,'') IN ('',?,?,?)
            AND id IS NOT ? AND ip_change_status='PROVIDER_REVIEW'
            AND COALESCE(ip_change_provider_job_id,'')<>'' LIMIT 1""", (*PROVIDERS, except_id)).fetchone() is not None
    # A recovery probe may pass old review rows that have no Job ID. It may not
    # pass an actual provider call, retry state, or any Job-bearing task.
    return conn.execute("""SELECT 1 FROM servers
        WHERE COALESCE(ip_change_provider,'') IN ('',?,?,?)
          AND id IS NOT ?
          AND ip_change_status IN ('PROVIDER_REVIEW','ACCOUNT_BUSY') AND ip_change_provider_job_id IS NOT NULL
        LIMIT 1""", (*PROVIDERS, except_id)).fetchone() is not None


def _held_attempts(conn):
    seen = set()
    for server_id, hold in _auto_hold_rows(conn, "*"):
        if hold["key"] in seen:
            continue
        seen.add(hold["key"])
        row = conn.execute("SELECT * FROM servers WHERE id=?", (server_id,)).fetchone()
        if row is None or (row["ip_change_provider"] and row["ip_change_provider"] not in PROVIDERS):
            continue
        current = (hold["value"] or "") == (row["ip_change_idempotency_key"] or "")
        history = conn.execute("""SELECT status,message,provider_job_id,created_at FROM ip_change_history
            WHERE server_id=? AND idempotency_key IS ? ORDER BY id DESC""", (row["id"], hold["value"])).fetchall()
        yield row, hold, current, history


def _confirmed_busy_rejection(message):
    diagnostic = (message or "").partition("[Chẩn đoán: conflict, HTTP 409, ")[2]
    return diagnostic.startswith(("provider_code=change_in_progress,", "change_in_progress]"))


def _only_rejected_posts(history):
    unresolved = False
    for event in reversed(history):
        status = event["status"]
        message = event["message"] or ""
        if status == "SUBMITTING":
            if unresolved:
                return False
            unresolved = True
        elif _confirmed_busy_rejection(message) or (
                status == "POST_RETRY_WAIT" and "[Chẩn đoán: rate_limited, HTTP 429" in message):
            unresolved = False
        elif status in REVIEW_STATES:
            return False
    return not unresolved


def _rejected_conflict_attempts(conn, now):
    for row, hold, current, history in _held_attempts(conn):
        if not hold["value"] or (current and (row["ip_change_status"] not in REVIEW_STATES
                                             or row["ip_change_provider_job_id"])):
            continue
        event = next((item for item in history if item["status"] != "CONNECTIVITY_RECOVERED"), None)
        if not event or event["status"] not in REVIEW_STATES or any(item["provider_job_id"] for item in history):
            continue
        # Only a recorded machine-readable provider rejection is proof. The
        # generic/redacted v118 migration message cannot identify its cause.
        # A final 409 rejects that POST only. Every earlier send on the same
        # key also needs proof of rejection before we allow a new key.
        if not _confirmed_busy_rejection(event["message"]) or not _only_rejected_posts(history):
            continue
        rejected_at = _parse(event["created_at"])
        if not rejected_at or now < rejected_at + COOLDOWN:
            continue
        if current:
            wait_until = request_wait_until(row)
            if row["ip_change_last_error"] != event["message"] or (wait_until and now < wait_until):
                continue
        yield row, hold, current


def recover_rejected_conflicts(main):
    with closing(main.db()) as conn, conn:
        if _provider_busy(conn) or next(_rejected_conflict_attempts(conn, datetime.now(timezone.utc)), None) is None:
            return
        conn.execute("BEGIN IMMEDIATE")
        if _provider_busy(conn):
            return
        now = datetime.now(timezone.utc)
        for row, hold, current in list(_rejected_conflict_attempts(conn, now)):
            conn.execute("DELETE FROM settings WHERE key IN (?,?)",
                         (hold["key"], LEGACY_REVIEW_PREFIX + hold["key"][len(AUTO_HOLD_PREFIX):]))
            rejected = dict(row, ip_change_idempotency_key=hold["value"])
            _release_key(conn, rejected)
            if current:
                _transition(conn, row, "RETRY_WAIT", BUSY_REJECTED_MESSAGE, now, error=True)
            else:
                _insert_history(conn, rejected, "RECOVERY_REVIEWED", BUSY_REJECTED_MESSAGE, now)


def _recovery_approval_for_claim(conn, row, now):
    approved = conn.execute("""SELECT created_at FROM ip_change_history
        WHERE server_id=? AND idempotency_key IS ? AND status='RECOVERY_APPROVED'
        ORDER BY id DESC LIMIT 1""", (row["id"], row["ip_change_idempotency_key"])).fetchone()
    approved_at = _parse(approved[0]) if approved else None
    confirmed_at = _parse(row["ip_change_ipv4_confirmed_at"])
    if (not approved_at or not confirmed_at or confirmed_at <= approved_at
            or row["ip_change_seen_ip"] or row["current_ip"] != row["ip_change_blocked_ip"]
            or not confirmed_ipv4(conn, row, now)):
        return None
    return approved_at


def _last_recovery_approval(conn, server_id):
    approved = conn.execute("""SELECT created_at FROM ip_change_history
        WHERE server_id=? AND status='RECOVERY_APPROVED' ORDER BY id DESC LIMIT 1""", (server_id,)).fetchone()
    return _parse(approved[0]) if approved else None


def _enqueue_auto(main, server_id):
    with closing(main.db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM servers WHERE id=?", (server_id,)).fetchone()
        if row is None:
            return
        now = datetime.now(timezone.utc)
        row = protect_legacy_retry(main, conn, row, now)
        if row["ip_change_status"] == "RETRY_WAIT" and row["ip_change_last_error"] == BUSY_REJECTED_MESSAGE:
            if row["current_ip"] != row["ip_change_blocked_ip"]:
                _transition(conn, row, "CANCELLED", "IPv4 đã thay đổi trong thời gian chờ.", now)
                return
            if row["ip_change_mode"] == "manual":
                recent = conn.execute("""SELECT COUNT(*) FROM ip_change_attempts
                    WHERE server_id=? AND granted_at>? AND granted_at<=?""",
                                      (server_id, (now - AUTO_INTERVAL).isoformat(), now.isoformat())).fetchone()[0]
                if recent < AUTO_LIMIT and not auto_hold(conn, server_id) and not request_problem(row, now, manual=True):
                    _queue(conn, row, "manual", now)
                return
        recovering = row["ip_change_status"] == "RECOVERY_APPROVED"
        after = _recovery_approval_for_claim(conn, row, now) if recovering else None
        if recovering and after is None:
            return
        candidate = dict(row, ip_change_status="IDLE") if recovering else row
        cfg = main.load_settings()
        probe = main.ip_change_mainland_probe()
        mode = _eligible_auto_mode(main, conn, candidate, cfg, probe, now, after=after)
        if mode is None:
            return
        if recovering:
            token = _token(main, row, now)
            if not token or _token_conflict(main, conn, row, token):
                return
            reservation = conn.execute("SELECT value FROM settings WHERE key=?",
                                       (_key_reservation(main, token),)).fetchone()
            owner = _key_owner(row)
            if reservation and reservation[0] not in (owner, owner + POST_STARTED_SUFFIX):
                return
            _release_key(conn, row)  # This attempt was explicitly reconciled.
        _queue(conn, row, mode, now)


def recovery_probe_reference(main, row):
    """Bind an admin-confirmed recovery POST to the current review state."""
    if (row is None or row["ip_change_status"] != "ACCOUNT_BUSY"
            or row["ip_change_provider_job_id"] or row["ip_change_provider"] not in PROVIDERS
            or not (row["ip_change_last_error"] or "").startswith(ACCOUNT_BUSY_MESSAGE)):
        return ""
    fields = (str(row["id"]), row["ip_change_status"], _key_owner(row),
              row["ip_change_last_request_at"] or "", row["current_ip"] or "",
              row["ip_change_provider"] or "", row["ip_change_token_enc"] or "",
              row["ip_change_last_error"] or "", row["ip_change_retry_after"] or "")
    payload = "\0".join(fields).encode()
    return hmac.digest(main.SESSION_SECRET.encode(), b"ip-change-recovery-probe:v1\0" + payload,
                       "sha256").hex()


def start_recovery_probe(main, server_id, reference):
    """Queue one admin-confirmed manual POST after a definite account-busy rejection."""
    with closing(main.db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        now = datetime.now(timezone.utc)
        _expire_recovery_probe_lock(conn, now)
        row = conn.execute("SELECT * FROM servers WHERE id=?", (server_id,)).fetchone()
        expected = recovery_probe_reference(main, row)
        if not expected or not hmac.compare_digest(expected.encode(), (reference or "").encode()):
            return False, "Tác vụ đã thay đổi hoặc không còn đủ điều kiện thử đối soát."
        history = conn.execute("""SELECT status,message,provider_job_id FROM ip_change_history
            WHERE server_id=? AND idempotency_key IS ? ORDER BY id DESC""",
                               (server_id, row["ip_change_idempotency_key"])).fetchall()
        if (not _confirmed_busy_rejection(row["ip_change_last_error"]) or not history
                or history[0]["message"] != row["ip_change_last_error"]
                or any(event["provider_job_id"] for event in history) or not _only_rejected_posts(history)):
            return False, LEGACY_REVIEW_MESSAGE
        if legacy_review_pending(conn, server_id):
            return False, LEGACY_REVIEW_MESSAGE
        if conn.execute("SELECT 1 FROM settings WHERE key GLOB ? AND key<>? LIMIT 1",
                        (f"{AUTO_HOLD_PREFIX}{server_id}:*", AUTO_HOLD_PREFIX + _key_owner(row))).fetchone():
            return False, LEGACY_REVIEW_MESSAGE
        wait_until = request_wait_until(row)
        # A 409 Retry-After is an account-level barrier stored on settings. Once
        # it has elapsed, the explicit admin probe may proceed; never retry on
        # the 409 response itself.
        if (wait_until and now < wait_until) or _account_retry_pending(conn):
            return False, "Tác vụ vẫn đang trong cooldown hoặc Retry-After của provider."
        token = _token(main, row, now)
        if not token:
            return False, "API Token không còn sử dụng được; tiếp tục giữ khóa."
        if _token_conflict(main, conn, row, token):
            return False, DUPLICATE_TOKEN_MESSAGE
        if row["current_ip"] != row["ip_change_blocked_ip"]:
            return False, "IPv4 hiện tại đã thay đổi; không gửi thử đối soát."
        if _provider_busy(conn, except_id=server_id, recovery_probe=True):
            return False, "Tài khoản lala.gg còn tác vụ đang chạy hoặc đang trong Retry-After."
        attempt = _queue(conn, row, "manual", now,
                         "Admin xác nhận thử một lượt mới sau khi provider từ chối lượt trước.")
        if not attempt:
            return False, QUEUE_FULL_MESSAGE
        owner = _recovery_probe_owner(server_id)
        conn.execute("INSERT INTO settings(key,value) VALUES(?,?)", (RECOVERY_PROBE_LOCK, owner))
        _release_key(conn, row)
        conn.execute("DELETE FROM settings WHERE key=?", (AUTO_HOLD_PREFIX + _key_owner(row),))
    try:
        item = _claim(main, server_id, recovery_probe=True)
        if not item:
            return False, "Không thể giữ lượt thử đối soát; không gửi POST."
        if not _submit(main, *item):
            return False, "Điều kiện đã thay đổi; không gửi lượt thử đối soát."
        return True, "Đã xử lý một lượt thử đối soát. Kết quả không chắc chắn vẫn giữ khóa."
    finally:
        with closing(main.db()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            released = conn.execute("DELETE FROM settings WHERE key=? AND value=?", (RECOVERY_PROBE_LOCK, owner))
            if released.rowcount:
                fresh = conn.execute("""SELECT * FROM servers WHERE id=? AND ip_change_status='PENDING'
                                        AND ip_change_idempotency_key=?""", (server_id, attempt)).fetchone()
                if fresh is not None:
                    _hold_auto(conn, fresh)
                    _transition(conn, fresh, "ACCOUNT_BUSY", ACCOUNT_BUSY_MESSAGE,
                                datetime.now(timezone.utc), error=True)


def _claim(main, server_id, recovery_probe=False):
    if not recovery_probe and not main._autolock_before_auto(server_id):
        return None
    with closing(main.db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM servers WHERE id=?", (server_id,)).fetchone()
        if row is None or row["ip_change_status"] != "PENDING" or _provider_busy(
                conn, recovery_probe=recovery_probe, except_id=server_id if recovery_probe else None):
            return None
        now = datetime.now(timezone.utc)
        if auto_hold(conn, server_id):
            _transition(conn, row, "CANCELLED", LEGACY_REVIEW_MESSAGE, now)
            return None
        if recovery_probe and row["ip_change_mode"] != "manual":
            return None
        if not row["ip_change_idempotency_key"]:
            _transition(conn, row, "PROVIDER_REVIEW", "Lượt cũ thiếu Idempotency-Key. Cần đối soát.", now, error=True)
            return None
        auto = row["ip_change_mode"] != "manual"
        candidate = dict(row, ip_change_status="IDLE")
        if auto:
            cfg = main.load_settings()
            if main._autolock_auto_pending(conn, server_id, cfg):
                return None
            probe = main.ip_change_mainland_probe()
            mode = _eligible_auto_mode(main, conn, candidate, cfg, probe, now,
                                       after=_last_recovery_approval(conn, server_id))
            if mode is None or mode != row["ip_change_mode"]:
                _transition(conn, row, "CANCELLED", "Điều kiện tự động đổi IPv4 chưa đạt.", now)
                return None
        elif recovery_probe:
            # The probe was already eligibility-checked against the review row;
            # normal manual rules must not silently cancel an explicit action.
            pass
        elif request_problem(candidate, now, manual=True):
            _transition(conn, row, "CANCELLED", "Điều kiện đổi IPv4 thủ công chưa đạt.", now)
            return None

        token = _token(main, row, now)
        if not token:
            _transition(conn, row, "TOKEN_UNAVAILABLE", "API Token đã hết hạn hoặc không sử dụng được.", now, error=True)
            return None
        if _token_conflict(main, conn, row, token):
            _transition(conn, row, "TOKEN_UNAVAILABLE", DUPLICATE_TOKEN_MESSAGE, now, error=True)
            return None
        if row["current_ip"] != row["ip_change_blocked_ip"]:
            _transition(conn, row, "CANCELLED", "IPv4 đã thay đổi trước khi gửi yêu cầu.", now)
            return None

        sixth = auto and _auto_used(conn, server_id, now) == AUTO_LIMIT - 1
        grant = conn.execute("""INSERT INTO ip_change_attempts VALUES (?,?,?,?)
                                ON CONFLICT(server_id,idempotency_key) DO NOTHING""",
                             (server_id, row["ip_change_idempotency_key"],
                              row["ip_change_mode"] if auto else "manual", now.isoformat()))
        if grant.rowcount != 1:
            _hold_auto(conn, row)
            _transition(conn, row, "PROVIDER_REVIEW", "Tác vụ đã được cấp quyền gửi trước đó. Cần đối soát.", now, error=True)
            return None
        _reserve_key(main, conn, row, token)
        conn.execute("""UPDATE servers SET ip_change_last_request_at=?,
                        ip_change_last_auto_at=COALESCE(?,ip_change_last_auto_at),
                        ip_change_auto_locked_until=COALESCE(?,ip_change_auto_locked_until) WHERE id=?""",
                     (now.isoformat(), now.isoformat() if auto else None,
                      (now + AUTO_INTERVAL).isoformat() if sixth else None, server_id))
        _transition(conn, row, "SUBMITTING", "Đang gửi yêu cầu tới provider.", now)
        return dict(row, grant_at=now.isoformat()), token


def _claim_post_retry(main, server_id, cfg, probe):
    if not main._autolock_before_auto(server_id, cfg):
        return None
    with closing(main.db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM servers WHERE id=?", (server_id,)).fetchone()
        if row is None or row["ip_change_status"] != "POST_RETRY_WAIT":
            return None
        now = datetime.now(timezone.utc)
        wait_until = request_wait_until(row)
        if wait_until and now < wait_until:
            return None
        auto = row["ip_change_mode"] in ("auto", "auto_dns")
        if auto and main._autolock_auto_pending(conn, server_id, cfg):
            return None
        candidate = dict(row, ip_change_status="IDLE")
        token = _token(main, row, now)
        owner = _key_owner(row)
        reservation_key = _key_reservation(main, token) if token else None
        reservation = conn.execute("SELECT value FROM settings WHERE key=?", (reservation_key,)).fetchone()
        if (not reservation or reservation[0] != owner + POST_STARTED_SUFFIX
                or not wait_until
                or auto_hold(conn, server_id)
                or row["ip_change_seen_ip"] or row["current_ip"] != row["ip_change_blocked_ip"]
                or _token_conflict(main, conn, row, token)
                or request_problem(candidate, now, manual=True)
                 or (auto and _eligible_auto_mode(main, conn, candidate, cfg, probe, now,
                                                 after=_last_recovery_approval(conn, server_id),
                                                 granted=True) != row["ip_change_mode"])):
            _hold_auto(conn, row)
            _transition(conn, row, "PROVIDER_REVIEW",
                        "Điều kiện gửi lại chưa đạt. Chờ xác minh kết quả POST trước.", now, error=True)
            return None
        if _provider_busy(conn, except_id=server_id):
            return None
        # Reuse the grant and token reservation. The worker consumes the
        # reservation again immediately before issuing this same-key POST.
        conn.execute("UPDATE settings SET value=? WHERE key=?", (owner, reservation_key))
        conn.execute("UPDATE servers SET ip_change_last_request_at=? WHERE id=?",
                     (now.isoformat(), server_id))
        _transition(conn, row, "SUBMITTING", "Đang gửi lại với cùng mã yêu cầu.", now)
        return dict(row, grant_at=now.isoformat()), token


def _finish(main, row, expected, status, message, *, token_rejected=False, token_verified=False,
            hold_auto=False, clear_auto_hold=False, provider_retry_after=None, **fields):
    now = datetime.now(timezone.utc)
    with closing(main.db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if provider_retry_after is not None:
            deadline = (now + timedelta(seconds=provider_retry_after)).isoformat()
            conn.execute("""INSERT INTO settings(key,value) VALUES(?,?)
                ON CONFLICT(key) DO UPDATE SET value=MAX(value,excluded.value)""", (ACCOUNT_RETRY_AFTER, deadline))
        fresh = conn.execute("""SELECT * FROM servers WHERE id=? AND ip_change_status=?
                               AND ip_change_idempotency_key IS ?""",
                             (row["id"], expected, row["ip_change_idempotency_key"])).fetchone()
        if (fresh is not None and expected in ("POLLING", "PROVIDER_REVIEW", "NEEDS_VERIFICATION")
                and (fresh["ip_change_token_enc"] != row["ip_change_token_enc"]
                     or fresh["ip_change_provider"] != row["ip_change_provider"]
                     or fresh["ip_change_poll_after"] != row["ip_change_poll_after"])):
            fresh = None
        if fresh is None and hold_auto:
            # A credential change or manual takeover can supersede the state
            # while HTTP is in flight. Keep the error tied to the old attempt.
            if (conn.execute("SELECT 1 FROM servers WHERE id=?", (row["id"],)).fetchone()
                    and not conn.execute("""SELECT 1 FROM ip_change_history
                        WHERE server_id=? AND idempotency_key IS ?
                          AND status IN ('RECOVERY_APPROVED','RECOVERY_REVIEWED') LIMIT 1""",
                        (row["id"], row["ip_change_idempotency_key"])).fetchone()):
                _hold_auto(conn, row)
        if fresh is not None:
            if hold_auto:
                _hold_auto(conn, fresh)
            if clear_auto_hold:
                owner = _key_owner(fresh)
                conn.execute("DELETE FROM settings WHERE key IN (?,?)",
                             (AUTO_HOLD_PREFIX + owner, LEGACY_REVIEW_PREFIX + owner))
            if ((token_rejected or token_verified)
                    and fresh["ip_change_token_enc"] == row["ip_change_token_enc"]
                    and fresh["ip_change_provider"] == row["ip_change_provider"]):
                conn.execute("""UPDATE servers SET ip_change_token_rejected=?,ip_change_token_verified_at=?
                                WHERE id=?""",
                             (int(token_rejected), now.isoformat() if token_verified else None, row["id"]))
            _transition(conn, fresh, status, message, now, **fields)


def _retry_at(seconds):
    return (datetime.now(timezone.utc) + max(COOLDOWN, timedelta(seconds=seconds or 0))).isoformat()


def _post_guard(main, row, token):
    """Re-validate the claim immediately before the POST.

    Returns ``(None, None)`` when the POST may go ahead, otherwise
    ``(status, message)`` for a task that provably was not sent (or ``("", "")``
    when it is no longer ours and must be silently dropped).
    """
    claimed_token = main.decrypt_text(row["ip_change_token_enc"])
    if not claimed_token or token != claimed_token:
        return "", ""
    reservation_key = _key_reservation(main, claimed_token)
    owner = _key_owner(row)
    with closing(main.db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        fresh = conn.execute("SELECT * FROM servers WHERE id=?", (row["id"],)).fetchone()
        if (fresh is None or fresh["ip_change_status"] != "SUBMITTING"
                or fresh["ip_change_idempotency_key"] != row["ip_change_idempotency_key"]
                or fresh["ip_change_last_request_at"] != row["grant_at"]):
            return "", ""
        reservation = conn.execute("SELECT value FROM settings WHERE key=?", (reservation_key,)).fetchone()
        if not reservation or reservation[0] != owner:
            return "", ""
        if auto_hold(conn, row["id"]):
            return "CANCELLED", LEGACY_REVIEW_MESSAGE
        if (fresh["ip_change_token_enc"] != row["ip_change_token_enc"]
                or fresh["ip_change_provider"] != row["ip_change_provider"]
                or fresh["ip_change_token_rejected"]):
            return "CANCELLED", "API Token hoặc provider đã thay đổi sau khi cấp quyền. Không gửi yêu cầu."
        if fresh["current_ip"] != fresh["ip_change_blocked_ip"]:
            return "CANCELLED", "IPv4 đã thay đổi trước khi gửi yêu cầu."
        if fresh["ip_change_mode"] in ("auto", "auto_dns"):
            cfg = main.load_settings()
            if main._autolock_auto_pending(conn, row["id"], cfg):
                return "CANCELLED", "DNS Auto Lock đang xác minh kết quả China BLOCKED."
            # The committed grant already charged quota and started cooldown.
            # Check live eligibility using the boundaries from before that grant.
            candidate = dict(fresh, ip_change_status="IDLE",
                             ip_change_last_request_at=row["ip_change_last_request_at"],
                             ip_change_auto_locked_until=row["ip_change_auto_locked_until"])
            mode = _eligible_auto_mode(main, conn, candidate, cfg, main.ip_change_mainland_probe(),
                                       datetime.now(timezone.utc), after=_last_recovery_approval(conn, row["id"]),
                                       granted=True)
            if mode != fresh["ip_change_mode"]:
                return "CANCELLED", "Điều kiện Auto đã thay đổi sau khi cấp quyền. Không gửi yêu cầu."
        if _token_conflict(main, conn, fresh, token):
            return "TOKEN_UNAVAILABLE", DUPLICATE_TOKEN_MESSAGE
        # Consume this claim before HTTP starts. If the worker dies here, the
        # existing SUBMITTING recovery treats the result as unresolved.
        conn.execute("UPDATE settings SET value=? WHERE key=?",
                     (owner + POST_STARTED_SUFFIX, reservation_key))
    return None, None


def _submit(main, row, token):
    replay = row["ip_change_status"] == "POST_RETRY_WAIT"
    if row["ip_change_mode"] in ("auto", "auto_dns"):
        # Pick up a report committed after the grant while the provider has
        # yet to receive the POST. The writer guard checks for a newer report.
        main._autolock_before_auto(row["id"])
    blocked, why = _post_guard(main, row, token)
    if blocked is not None:
        if blocked:
            _finish(main, row, "SUBMITTING", "PROVIDER_REVIEW" if replay else blocked,
                    why, error=replay or blocked != "CANCELLED", hold_auto=replay)
        return False
    try:
        response = LalaLightsailProvider().request_change(token, row["ip_change_idempotency_key"])
    except ProviderError as exc:
        status = "PROVIDER_REVIEW"
        if exc.detail == "change_in_progress":
            status = "ACCOUNT_BUSY"
        elif exc.kind == "invalid_token":
            status = "INVALID_TOKEN"
        elif not replay:
            if exc.kind == "rate_limited":
                status = "POST_RETRY_WAIT"
            elif exc.not_sent and exc.kind != "timeout":
                status = "RETRY_WAIT"
        base = {
            "INVALID_TOKEN": "Provider từ chối API Token. Hãy nhập Token mới.",
            "RETRY_WAIT": UNSENT_PREFIX + " Sẽ thử lại sau thời gian chờ.",
            "POST_RETRY_WAIT": "Sẽ gửi lại một lần với cùng Idempotency-Key sau thời gian chờ.",
        }.get(status, "Chưa rõ kết quả POST. Chờ đối soát với provider.")
        if exc.kind == "conflict":
            base = ("Chưa rõ kết quả POST. Provider báo xung đột với mã lỗi nhận diện được."
                    if exc.detail else "Chưa rõ kết quả POST. Provider chưa nêu nguyên nhân xung đột.")
        if status == "ACCOUNT_BUSY":
            base = ACCOUNT_BUSY_MESSAGE
        message = f"{base} [Chẩn đoán: {exc.diagnostic()}]"
        account_delay = exc.retry_after
        if exc.kind == "conflict":
            account_delay = max(exc.retry_after or 0, int(COOLDOWN.total_seconds()))
        _finish(main, row, "SUBMITTING", status, message, error=True,
                provider_retry_after=account_delay,
                hold_auto=status in REVIEW_STATES or (replay and status == "INVALID_TOKEN"),
                token_rejected=exc.kind == "invalid_token",
                retry_at=(_retry_at(exc.retry_after) if status in ("POST_RETRY_WAIT", "RETRY_WAIT")
                          or exc.kind in ("conflict", "rate_limited") or exc.retry_after is not None else None))
        return True
    except Exception:
        _finish(main, row, "SUBMITTING", "PROVIDER_REVIEW",
                "Lỗi ngoài dự kiến khi gọi POST. Cần đối soát.", error=True, hold_auto=True)
        return True

    job_id = explicit_scalar_job_id(response.body) if response.ok else None
    poll_after = None
    if response.retry_after:
        poll_after = (datetime.now(timezone.utc) + timedelta(seconds=response.retry_after)).isoformat()
    if job_id and token not in job_id:
        message = "Đã nhận Job ID. Chờ kiểm tra và heartbeat."
        if response.job_status:
            message += f" Trạng thái lala.gg: {response.job_status}."
        _finish(main, row, "SUBMITTING", "POLLING", message,
                provider_retry_after=response.retry_after,
                job_id=job_id, retry_at=poll_after, token_verified=True,
                poll_at=(datetime.now(timezone.utc) + POLL_INTERVAL).isoformat())
    else:
        _finish(main, row, "SUBMITTING", "PROVIDER_REVIEW",
                "POST phản hồi chưa đủ để xác định Job ID. Chờ đối soát với provider. "
                f"[Chẩn đoán: HTTP {response.status_code}, {response.response_summary}]",
                retry_at=poll_after, provider_retry_after=response.retry_after, error=True, hold_auto=True)
    return True


def _finish_terminal(main, row, expected, job_id, response):
    label = response.status_for_job(job_id)
    if label not in TERMINAL_JOB_LABELS:
        return False
    status = JOB_TERMINAL_STATES[label]
    _finish(main, row, expected, status,
            f"Trạng thái lala.gg: {label}.", job_id=job_id, token_verified=True, error=status != "NEEDS_VERIFICATION",
            clear_auto_hold=True,
            provider_retry_after=response.retry_after,
            retry_at=(datetime.now(timezone.utc) + timedelta(seconds=response.retry_after)).isoformat()
            if response.retry_after is not None else None)
    return True


def _poll_one(main, row):
    with closing(main.db()) as conn:
        if _account_retry_pending(conn):
            return
    job_id = row["ip_change_provider_job_id"]
    expected = row["ip_change_status"]
    token = _token(main, row, datetime.now(timezone.utc))
    if not token:
        _finish(main, row, expected, "PROVIDER_REVIEW",
                "API Token không sử dụng được để đọc Job cũ.", job_id=job_id, error=True, hold_auto=True)
        return
    if not row["ip_change_token_verified_at"]:
        # Replacing the Token clears this marker. Normally the key lock in
        # main.py prevents that mid-task; if it ever happens, the Job belongs
        # to the old key. Never query it with another key, and never let a
        # reply to that query pass or fail the new key (the provider gives no
        # identifier tying a key to a VPS or job).
        _finish(main, row, expected, "PROVIDER_REVIEW",
                "API Token không khớp với lượt cũ.", job_id=job_id, error=True, hold_auto=True)
        return
    try:
        response = LalaLightsailProvider().get_job(token, job_id)
    except ProviderError as exc:
        if exc.kind in ("timeout", "network", "rate_limited", "temporary", "conflict") or exc.status_code == 404:
            account_delay = exc.retry_after
            if exc.kind in ("conflict", "rate_limited"):
                account_delay = max(exc.retry_after or 0, int(COOLDOWN.total_seconds()))
            _finish_poll(main, row, "Chưa đọc được kết quả GET. Sẽ kiểm tra lại.",
                         retry_after=account_delay, error=True)
            return
        message = ("Provider từ chối API Token của Job cũ." if exc.kind == "invalid_token"
                   else "Provider từ chối truy vấn Job cũ.")
        _finish(main, row, expected, "PROVIDER_REVIEW", message, job_id=job_id, error=True,
                provider_retry_after=exc.retry_after,
                token_rejected=exc.kind == "invalid_token", hold_auto=True,
                retry_at=_retry_at(exc.retry_after) if exc.retry_after is not None else None)
    except Exception:
        _finish_poll(main, row, "Lỗi ngoài dự kiến khi gọi GET. Sẽ kiểm tra lại.", error=True)
    else:
        if _finish_terminal(main, row, expected, job_id, response):
            return
        label = response.status_for_job(job_id)
        message = f"Trạng thái lala.gg: {label}." if label else "Provider chưa xác nhận trạng thái Job đang hỏi."
        _finish_poll(main, row, message, retry_after=response.retry_after, error=not label)


def _finish_poll(main, row, message, *, retry_after=None, error=False):
    now = datetime.now(timezone.utc)
    delay = COOLDOWN if error else POLL_INTERVAL
    # A failed lookup does not end the accepted Job or release its account gate.
    expected = row["ip_change_status"]
    _finish(main, row, expected, expected, message,
            provider_retry_after=retry_after,
            job_id=row["ip_change_provider_job_id"], token_verified=not error,
            poll_at=(now + delay).isoformat(),
            retry_at=(now + timedelta(seconds=retry_after)).isoformat() if retry_after is not None else None,
            error=error, hold_auto=error)


def _verification_states(main, conn, row, cfg, probe, now):
    if row["ip_change_mode"] in ("manual", "auto_dns"):
        return _china_states(main, row, cfg, now)
    if not china_auto_enabled(row, cfg) or not main.china_family_enabled_for_server(row, "ipv4", cfg):
        return []
    return [_mainland_result(conn, row, probe, now, after=_parse(row["ip_change_last_request_at"]),
                             ports=main._ip_change_probe_ports(row, cfg))]


def _verification_started(conn, row):
    """Start of the verification window of the observed IPv4.

    The first VERIFIED_PENDING_DNS row recorded for this task is a stable
    anchor: heartbeat gaps rewrite ``ip_change_ip_since`` and must never
    restart the window. Before that row exists the IP sighting time is used.
    """
    first = conn.execute("""SELECT MIN(created_at) FROM ip_change_history
        WHERE server_id=? AND idempotency_key=? AND status='VERIFIED_PENDING_DNS'
          AND message IS NOT ?""",
                         (row["id"], row["ip_change_idempotency_key"], KEY_REPLACED_MESSAGE)).fetchone()[0]
    return _parse(first) or max(
        filter(None, (_parse(row["ip_change_last_request_at"]), _parse(row["ip_change_ip_since"]))), default=None)


UNVERIFIED_MESSAGE = ("Chưa xác minh được kết quả đổi IP: heartbeat mới vẫn báo IPv4 cũ sau thời hạn xác minh. "
                      "Không tự gửi lại yêu cầu.")
SUSPECT_KEY_MESSAGE = ("IP không thay đổi – nghi ngờ nhầm API Key hoặc lỗi đổi IP. "
                       "Provider đã nhận yêu cầu nhưng heartbeat mới vẫn báo IPv4 cũ. "
                       "Đã tắt Auto của VPS này; không tự gửi lại yêu cầu.")
KEY_REPLACED_MESSAGE = ("Đã thay API Token/provider khi kết quả tác vụ cũ chưa rõ. Không tự gửi lại yêu cầu; "
                        "chờ heartbeat hoặc tiếp quản thủ công sau thời hạn xác minh.")


def _warn_ip_unchanged(main, row, now):
    """Warn once if trusted heartbeats still show the old IPv4 after provider completion."""
    confirmed_job = row["ip_change_provider_job_id"] and (
        not row["ip_change_poll_after"] or row["ip_change_last_error"] in (None, SUSPECT_KEY_MESSAGE))
    message = SUSPECT_KEY_MESSAGE if confirmed_job else UNVERIFIED_MESSAGE
    started, seen = _parse(row["ip_change_last_request_at"]), _parse(row["last_seen"])
    if (row["ip_change_last_error"] in (message, KEY_REPLACED_MESSAGE) or row["ip_change_token_rejected"]
            or row["ip_change_seen_ip"]
            or not _is_ipv4(row["current_ip"]) or row["current_ip"] != row["ip_change_blocked_ip"]
            or not started or not seen or seen <= started + VERIFICATION_MAX_AGE
            or now - started <= VERIFICATION_MAX_AGE
            or not timedelta(0) <= now - seen <= timedelta(seconds=main.OFFLINE_AFTER_SECONDS)):
        return False
    with closing(main.db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        fresh = conn.execute("""SELECT * FROM servers WHERE id=? AND ip_change_status='NEEDS_VERIFICATION'
                                AND ip_change_idempotency_key IS ? AND ip_change_seen_ip IS NULL
                                AND current_ip=ip_change_blocked_ip""",
                             (row["id"], row["ip_change_idempotency_key"])).fetchone()
        if (fresh is None or fresh["ip_change_last_error"] in (message, KEY_REPLACED_MESSAGE)
                or not confirmed_ipv4(conn, fresh, now)):
            return False
        if message == SUSPECT_KEY_MESSAGE:
            conn.execute("UPDATE servers SET ip_change_auto_enabled=0 WHERE id=?", (row["id"],))
        _transition(conn, fresh, "NEEDS_VERIFICATION", message, now,
                    job_id=fresh["ip_change_provider_job_id"], poll_at=fresh["ip_change_poll_after"], error=True)
    return True


KEY_LOCK_MESSAGE = "Tác vụ đổi IPv4 chưa kết thúc. Cần chờ provider hoặc đối soát trước khi thay API Token/provider."


def key_change_problem(row, now):
    status = row["ip_change_status"]
    if status not in ACTIVE_STATES:
        return ""
    if status in VERIFICATION_STATES:
        started = _parse(row["ip_change_last_request_at"])
        if started and now - started >= VERIFICATION_MAX_AGE:
            return ""
    return KEY_LOCK_MESSAGE


def release_stale_task(conn, row, now):
    """Record a credential change during local verification after the provider phase."""
    status = row["ip_change_status"]
    if status not in VERIFICATION_STATES:
        return ""
    job_id = row["ip_change_provider_job_id"]
    if status == "RECOVERY_APPROVED":
        _hold_auto(conn, row)
        _transition(conn, row, "NEEDS_VERIFICATION", KEY_REPLACED_MESSAGE, now, job_id=job_id, error=True)
        return "NEEDS_VERIFICATION"
    if row["ip_change_last_error"] != KEY_REPLACED_MESSAGE:
        _insert_history(conn, row, status, KEY_REPLACED_MESSAGE, now, job_id)
    conn.execute("UPDATE servers SET ip_change_last_error=?,ip_change_poll_after=NULL WHERE id=?",
                 (KEY_REPLACED_MESSAGE, row["id"]))
    return status


def task_warning(row):
    """(kind, short text) for the management page, or None. Never contains a key."""
    error = row["ip_change_last_error"] or ""
    status = row["ip_change_status"]
    if not row["ip_change_token_enc"]:
        return None
    if error == DUPLICATE_TOKEN_MESSAGE:
        return "duplicate", "API Key bị trùng với VPS khác."
    if row["ip_change_token_rejected"] or status == "INVALID_TOKEN":
        return "invalid", "API Key không hợp lệ: provider đã từ chối."
    if status == "NEEDS_VERIFICATION" and error == SUSPECT_KEY_MESSAGE:
        return "unchanged", "IP không thay đổi – nghi ngờ lỗi hoặc nhầm API Key."
    if status == "NEEDS_VERIFICATION" and error:
        return "unverified", "Chưa xác minh được kết quả đổi IP."
    return None


def _reconcile(main, row, cfg, probe, now):
    status = row["ip_change_status"]
    job_id = row["ip_change_provider_job_id"]
    if status in ("SUBMITTED", "REBOOTING") and job_id:
        _finish(main, row, status, "POLLING", "Tiếp tục kiểm tra Job ID bằng GET.", job_id=job_id)
        return True
    if status in ("SUBMITTING", "SUBMITTED", "REBOOTING") or (status == "POLLING" and not job_id):
        # Claiming a recovery probe and checking for stale work are serialized
        # under SQLite's writer lock. A recovery POST in any process remains SUBMITTING
        # until its response is committed; the worker must not call it orphaned.
        with closing(main.db()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            if _expire_recovery_probe_lock(conn, now):
                return True
            fresh = conn.execute("SELECT * FROM servers WHERE id=? AND ip_change_status=? "
                                 "AND ip_change_idempotency_key IS ?",
                                 (row["id"], status, row["ip_change_idempotency_key"])).fetchone()
            if fresh is None:
                return True
            # The expiry check uses the recorded owner's PID and process identity.
            # Honor the surviving lock, including when the owner cannot be inspected.
            recovery_lock = conn.execute("SELECT value FROM settings WHERE key=?",
                                         (RECOVERY_PROBE_LOCK,)).fetchone()
            if recovery_lock:
                try:
                    _, lock_server, _, _ = recovery_lock[0].split("|", 3)
                    lock_server_id = int(lock_server)
                except (AttributeError, TypeError, ValueError):
                    return True
                if lock_server_id == row["id"]:
                    return True
            _transition(conn, fresh, "PROVIDER_REVIEW",
                        "Tác vụ bị gián đoạn. Chờ đối soát với provider.", now,
                        job_id=fresh["ip_change_provider_job_id"], error=True)
        return True
    if status in PROVIDER_STATES:
        # Only a provider result or an explicit review can end this phase.
        return False
    if status == "NEEDS_VERIFICATION" and _warn_ip_unchanged(main, row, now):
        return True
    if status != "VERIFIED_PENDING_DNS" and not row["ip_change_seen_ip"]:
        return False
    with closing(main.db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        fresh = conn.execute("""SELECT * FROM servers WHERE id=? AND ip_change_status=?
                                AND ip_change_idempotency_key IS ?""",
                             (row["id"], status, row["ip_change_idempotency_key"])).fetchone()
        if fresh is None:
            return True
        observed = fresh["ip_change_seen_ip"]
        if not observed or observed != fresh["current_ip"]:
            if status != "VERIFIED_PENDING_DNS":
                return False
            _transition(conn, fresh, "NEEDS_VERIFICATION",
                        "Heartbeat chưa ghi nhận IPv4 thay thế còn hiệu lực.", now, job_id=job_id, error=True)
            return True
        states = _verification_states(main, conn, fresh, cfg, probe, now)
        started = _verification_started(conn, fresh)
        expired = bool(started and now - started > VERIFICATION_MAX_AGE)
        if "BLOCKED" in states:
            _transition(conn, fresh, "NEW_IP_BLOCKED", "Kiểm tra xác nhận IPv4 mới vẫn bị chặn.",
                        now, job_id=job_id, error=True)
        elif states and all(state == "OK" for state in states):
            _transition(conn, fresh, "VERIFIED", "Đã xác minh kết nối IPv4 mới.", now, job_id=job_id)
        elif status == "VERIFIED_PENDING_DNS" and expired:
            _transition(conn, fresh, "NEEDS_VERIFICATION",
                        "Không nhận được kết quả kiểm tra IPv4 mới trong thời hạn xác minh.",
                        now, job_id=job_id, error=True)
        elif status != "VERIFIED_PENDING_DNS" and not expired:
            _transition(conn, fresh, "VERIFIED_PENDING_DNS",
                        "Heartbeat đã báo IPv4 mới. Chờ kiểm tra kết nối.", now, job_id=job_id)
    return True


def record_heartbeat(conn, server_id, current_ip):
    if _is_ipv4(current_ip):
        placeholders = ",".join("?" for _ in OBSERVABLE_STATES)
        conn.execute(f"""UPDATE servers SET ip_change_seen_ip=
                         CASE WHEN ip_change_blocked_ip<>? THEN ? END
                         WHERE id=? AND ip_change_blocked_ip IS NOT NULL
                           AND ip_change_status IN ({placeholders})""",
                     (current_ip, current_ip, server_id, *OBSERVABLE_STATES))


def _worker_cycle(main):
    recover_proven_legacy(main)
    recover_rejected_conflicts(main)
    now = datetime.now(timezone.utc)
    cfg = main.load_settings()
    probe = main.ip_change_mainland_probe()
    china_max_age = max(
        PROBE_MAX_AGE,
        timedelta(seconds=max(60, min(600, int(cfg.get("china_target_stale_seconds", 120) or 120))))
    )
    cutoff = (now - china_max_age).isoformat()
    with closing(main.db()) as conn:
        rows = conn.execute("""SELECT * FROM servers
            WHERE ip_change_status IN ('SUBMITTING','SUBMITTED','POLLING',
                                      'REBOOTING','NEEDS_VERIFICATION','RECOVERY_APPROVED','VERIFIED_PENDING_DNS',
                                      'POST_RETRY_WAIT')
               OR (ip_change_status='RETRY_WAIT' AND ip_change_mode='manual' AND ip_change_last_error=?)
               OR (ip_change_status='PROVIDER_REVIEW' AND ip_change_provider_job_id<>'' AND ip_change_poll_after IS NOT NULL)
               OR (ip_change_auto_enabled=1 AND ip_change_provider<>'' AND status='ONLINE' AND EXISTS (
                   SELECT 1 FROM ip_change_mainland_evidence e WHERE e.server_id=servers.id
                     AND e.tested_ip=servers.current_ip AND e.result='BLOCKED'
                     AND e.source_id=? AND e.observed_at>=?))
               OR (ip_change_auto_enabled=1 AND ip_change_provider<>'' AND status='ONLINE'
                   AND china_check_enabled=1 AND (
                       (china_status='BLOCKED' AND ip_change_probe_ip=current_ip AND china_last_check>=?)
                       OR (china_outbound_status='BLOCKED' AND ip_change_outbound_ip=current_ip
                           AND china_outbound_last_check>=?)
                   ))
            ORDER BY ip_change_last_request_at, id""", (BUSY_REJECTED_MESSAGE, probe[2] if probe else None,
                                                      (now - PROBE_MAX_AGE).isoformat(),
                                                      cutoff,
                                                      cutoff)).fetchall()
    for row in rows:
        if row["ip_change_provider"] and row["ip_change_provider"] not in PROVIDERS:
            continue
        status = row["ip_change_status"]
        if status in OBSERVABLE_STATES and _reconcile(main, row, cfg, probe, now):
            continue
        if status == "POLLING" or (status == "PROVIDER_REVIEW" and row["ip_change_poll_after"]):
            deadlines = map(_parse, (row["ip_change_retry_after"], row["ip_change_poll_after"]))
            if all(not deadline or now >= deadline for deadline in deadlines):
                _poll_one(main, row)
        elif status == "POST_RETRY_WAIT":
            item = _claim_post_retry(main, row["id"], cfg, probe)
            if item:
                _submit(main, *item)
        elif status == "RECOVERY_APPROVED" or status not in ACTIVE_STATES:
            _enqueue_auto(main, row["id"])

    with closing(main.db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        _expire_recovery_probe_lock(conn, datetime.now(timezone.utc))
        if _provider_busy(conn):
            return
        pending = conn.execute("""SELECT s.id FROM servers s WHERE ip_change_status='PENDING'
            AND COALESCE(ip_change_provider,'') IN ('',?,?,?)
            ORDER BY (SELECT MAX(h.id) FROM ip_change_history h WHERE h.server_id=s.id
                AND h.idempotency_key=s.ip_change_idempotency_key AND h.status='PENDING'), s.id""", PROVIDERS).fetchall()
    for row in pending:
        item = _claim(main, row["id"])
        if item:
            _submit(main, *item)
            _wakeup.set()
            break


def _worker(main, lock_file):
    with lock_file:  # Closing the descriptor releases the OS lock on exit.
        while True:
            _wakeup.clear()
            try:
                _worker_cycle(main)
            except Exception:
                main.app.logger.error("IP Change worker cycle failed")
            _wakeup.wait(5)


def wake_worker(main, *, queued=False):
    """Elect one worker across panel processes. No DB or HTTP on this path."""
    global _worker_thread, _next_election
    with _worker_guard:
        if _worker_thread and _worker_thread.is_alive():
            if queued:
                _wakeup.set()
            return
        if not queued and monotonic() < _next_election:
            return
        _next_election = monotonic() + 5
        try:
            lock_file = Path(main.DB_PATH).with_suffix(".ip-change.lock").open("ab")
        except OSError:
            main.app.logger.error("Could not open IP Change worker lock")
            return
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            lock_file.close()
            return
        try:
            _worker_thread = Thread(target=_worker, args=(main, lock_file), name="ip-change", daemon=True)
            _worker_thread.start()
        except RuntimeError:
            lock_file.close()
            main.app.logger.error("Could not start IP Change worker")
