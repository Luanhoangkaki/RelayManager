"""Persistent orchestration for provider IPv4 changes.

Only the panel's elected worker performs HTTP. SQLite transactions reserve work
and update its history, and are closed before any provider call.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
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
COOLDOWN = timedelta(minutes=5)
ACTIVE_STATES = (
    "PENDING", "SUBMITTING", "SUBMITTED", "POLLING", "REBOOTING",
    "NEEDS_VERIFICATION", "VERIFIED_PENDING_DNS",
)
OBSERVABLE_STATES = ACTIVE_STATES[1:]
PROVIDERS = ("lala.gg", "lala", "lala_lightsail")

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
    # v90 dates were derived from the time the credential was saved.
    return _parse(row["ip_change_token_expires_at"]) if row["ip_change_token_issued_on"] else None


def _insert_history(conn, row, status, message, now, job_id=None):
    conn.execute("""INSERT INTO ip_change_history
        (server_id,mode,status,message,provider_job_id,idempotency_key,created_at)
        VALUES (?,?,?,?,?,?,?)""",
        (row["id"], row["ip_change_mode"] or "auto", status, message,
         job_id, row["ip_change_idempotency_key"], now.isoformat()))


def _transition(conn, row, status, message, now, *, job_id=None, retry_at=None, error=False):
    conn.execute("""UPDATE servers SET ip_change_status=?,ip_change_provider_job_id=?,
                    ip_change_retry_after=COALESCE(?,ip_change_retry_after),ip_change_last_error=? WHERE id=?""",
                 (status, job_id, retry_at, message if error else None, row["id"]))
    _insert_history(conn, row, status, message, now, job_id)


def request_problem(row, now):
    if row["ip_change_status"] in ACTIVE_STATES:
        return "VPS đang có tác vụ đổi IPv4 cần xử lý."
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
    last_request = _parse(row["ip_change_last_request_at"])
    retry_at = _parse(row["ip_change_retry_after"])
    if (last_request and now - last_request < COOLDOWN) or (retry_at and now < retry_at):
        return "VPS đang trong thời gian chờ giữa hai yêu cầu đổi IPv4."
    return ""


def _queue(conn, row, mode, now):
    key = new_idempotency_key()
    conn.execute("""UPDATE servers SET ip_change_status='PENDING',ip_change_mode=?,
                    ip_change_idempotency_key=?,ip_change_blocked_ip=?,
                    ip_change_provider_job_id=NULL,ip_change_seen_ip=NULL,
                    ip_change_last_error=NULL,ip_change_retry_after=NULL WHERE id=?""",
                 (mode, key, row["current_ip"], row["id"]))
    _insert_history(conn, dict(row, ip_change_mode=mode, ip_change_idempotency_key=key),
                    "PENDING", "Đã xếp hàng yêu cầu đổi IPv4.", now)


def start_change(main, server_id):
    """Reserve a manual request without waiting for HTTP."""
    with closing(main.db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM servers WHERE id=?", (server_id,)).fetchone()
        if row is None:
            return False, "VPS không tồn tại."
        now = datetime.now(timezone.utc)
        problem = request_problem(row, now)
        if problem:
            return False, problem
        _queue(conn, row, "manual", now)
    return True, "Đã xếp hàng yêu cầu đổi IPv4."


def _china_states(main, row, cfg, now):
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
        if checked_ip == row["current_ip"] and checked_at and now - checked_at <= timedelta(seconds=max_age):
            states.append(row[f"{prefix}_status"])
        else:
            states.append("UNKNOWN")
    return states


def _auto_allowed(main, row, cfg, now):
    last_auto = _parse(row["ip_change_last_auto_at"])
    last_seen = _parse(row["last_seen"])
    return (
        row["ip_change_auto_enabled"] and row["status"] == "ONLINE"
        and last_seen and now - last_seen <= timedelta(seconds=main.OFFLINE_AFTER_SECONDS)
        and not request_problem(row, now)
        and (not last_auto or now - last_auto >= AUTO_INTERVAL)
        and "BLOCKED" in _china_states(main, row, cfg, now)
    )


def _token(main, row, now):
    expires = token_expiry(row)
    if (row["ip_change_provider"] in PROVIDERS and not row["ip_change_token_rejected"]
            and not (expires and now >= expires)):
        return main.decrypt_text(row["ip_change_token_enc"])
    return ""


def _claim(main, server_id, cfg):
    with closing(main.db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM servers WHERE id=?", (server_id,)).fetchone()
        if row is None:
            return None
        now = datetime.now(timezone.utc)
        if row["ip_change_status"] != "PENDING":
            if not _auto_allowed(main, row, cfg, now):
                return None
            _queue(conn, row, "auto", now)
            row = conn.execute("SELECT * FROM servers WHERE id=?", (server_id,)).fetchone()
        elif not row["ip_change_mode"]:
            # The original implementation queued only auto requests. Recheck
            # eligibility before sending anything from an older queued row.
            if not _auto_allowed(main, dict(row, ip_change_status="IDLE"), cfg, now):
                _transition(conn, row, "CANCELLED", "Điều kiện tự động đổi IPv4 chưa đạt.", now)
                return None
            _queue(conn, row, "auto", now)
            row = conn.execute("SELECT * FROM servers WHERE id=?", (server_id,)).fetchone()

        token = _token(main, row, now)
        if not token:
            _transition(conn, row, "TOKEN_UNAVAILABLE", "API Token đã hết hạn hoặc không sử dụng được.", now, error=True)
            return None
        if row["current_ip"] != row["ip_change_blocked_ip"]:
            _transition(conn, row, "CANCELLED", "IPv4 đã thay đổi trước khi gửi yêu cầu.", now)
            return None

        conn.execute("""UPDATE servers SET ip_change_last_request_at=?,
                        ip_change_last_auto_at=CASE WHEN ip_change_mode='auto' THEN ? ELSE ip_change_last_auto_at END
                        WHERE id=?""", (now.isoformat(), now.isoformat(), server_id))
        _transition(conn, row, "SUBMITTING", "Đang gửi yêu cầu tới provider.", now)
        return row, token


def _finish(main, row, expected, status, message, *, token_rejected=False, token_verified=False, **fields):
    now = datetime.now(timezone.utc)
    with closing(main.db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        fresh = conn.execute("""SELECT * FROM servers WHERE id=? AND ip_change_status=?
                               AND ip_change_idempotency_key IS ?""",
                             (row["id"], expected, row["ip_change_idempotency_key"])).fetchone()
        if fresh is not None:
            if ((token_rejected or token_verified)
                    and fresh["ip_change_token_enc"] == row["ip_change_token_enc"]
                    and fresh["ip_change_provider"] == row["ip_change_provider"]):
                conn.execute("""UPDATE servers SET ip_change_token_rejected=?,ip_change_token_verified_at=?
                                WHERE id=?""",
                             (int(token_rejected), now.isoformat() if token_verified else None, row["id"]))
            _transition(conn, fresh, status, message, now, **fields)


def _retry_at(seconds):
    return (datetime.now(timezone.utc) + max(COOLDOWN, timedelta(seconds=seconds or 0))).isoformat()


def _submit(main, row, token):
    try:
        response = LalaLightsailProvider().request_change(token, row["ip_change_idempotency_key"])
    except ProviderError as exc:
        status = {"invalid_token": "INVALID_TOKEN", "rate_limited": "RETRY_WAIT"}.get(
            exc.kind, "NEEDS_VERIFICATION")
        message = {
            "INVALID_TOKEN": "Provider từ chối API Token. Hãy nhập Token mới.",
            "RETRY_WAIT": "Provider giới hạn tần suất. Chờ hết thời gian thử lại.",
        }.get(status, "Chưa rõ kết quả POST. Chờ heartbeat xác minh IPv4.")
        _finish(main, row, "SUBMITTING", status, message, error=True,
                token_rejected=exc.kind == "invalid_token",
                retry_at=_retry_at(exc.retry_after) if exc.kind == "rate_limited" or exc.retry_after else None)
        return

    job_id = explicit_scalar_job_id(response.body) if response.ok else None
    if job_id and token not in job_id:
        poll_after = None
        if response.retry_after:
            poll_after = (datetime.now(timezone.utc) + timedelta(seconds=response.retry_after)).isoformat()
        _finish(main, row, "SUBMITTING", "POLLING", "Đã nhận Job ID. Chờ kiểm tra và heartbeat.",
                job_id=job_id, retry_at=poll_after, token_verified=True)
    else:
        _finish(main, row, "SUBMITTING", "NEEDS_VERIFICATION",
                "POST phản hồi chưa đủ để xác định Job ID. Chờ heartbeat xác minh IPv4.", error=True)


def _poll_one(main, row, now):
    job_id = row["ip_change_provider_job_id"]
    token = _token(main, row, now)
    if not token:
        _finish(main, row, "POLLING", "NEEDS_VERIFICATION",
                "API Token đã hết hạn hoặc không sử dụng được. Chờ heartbeat.", job_id=job_id, error=True)
        return
    try:
        response = LalaLightsailProvider().get_job(token, job_id)
    except ProviderError as exc:
        if exc.kind in ("timeout", "network", "rate_limited", "temporary"):
            _finish(main, row, "POLLING", "POLLING", "Chưa đọc được kết quả GET. Sẽ kiểm tra lại.",
                    job_id=job_id, retry_at=_retry_at(exc.retry_after), error=True)
            return
        message = ("Provider từ chối API Token. Chờ heartbeat." if exc.kind == "invalid_token"
                   else "Provider từ chối truy vấn Job. Chờ heartbeat.")
        _finish(main, row, "POLLING", "NEEDS_VERIFICATION", message, job_id=job_id, error=True,
                token_rejected=exc.kind == "invalid_token")
    else:
        if not response.ok:
            _finish(main, row, "POLLING", "POLLING", "Provider chưa xác nhận truy vấn Job.",
                    job_id=job_id, retry_at=_retry_at(response.retry_after), error=True)
            return
        _finish(main, row, "POLLING", "NEEDS_VERIFICATION",
                "Đã nhận kết quả GET. Chờ heartbeat và kiểm tra kết nối IPv4.",
                job_id=job_id, token_verified=True)


def _reconcile(main, row, cfg, now):
    status = row["ip_change_status"]
    job_id = row["ip_change_provider_job_id"]
    if status in ("SUBMITTING", "SUBMITTED", "REBOOTING") or (status == "POLLING" and not job_id):
        # Only the elected worker can get here, with no POST in flight.
        _finish(main, row, status, "NEEDS_VERIFICATION",
                "Tác vụ bị gián đoạn. Chờ heartbeat xác minh IPv4.", job_id=job_id, error=True)
        return True
    if status != "VERIFIED_PENDING_DNS" and not row["ip_change_seen_ip"]:
        return False
    if status == "VERIFIED_PENDING_DNS" and row["ip_change_seen_ip"] == row["current_ip"]:
        states = _china_states(main, row, cfg, now)
        if "BLOCKED" not in states and not (states and all(state == "OK" for state in states)):
            return True
    with closing(main.db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        fresh = conn.execute("SELECT * FROM servers WHERE id=?", (row["id"],)).fetchone()
        if fresh is None:
            return True
        observed = fresh["ip_change_seen_ip"]
        if not observed or observed != fresh["current_ip"]:
            if status != "VERIFIED_PENDING_DNS":
                return False
            _transition(conn, fresh, "NEEDS_VERIFICATION",
                        "Heartbeat chưa ghi nhận IPv4 thay thế còn hiệu lực.", now, job_id=job_id, error=True)
        elif status != "VERIFIED_PENDING_DNS":
            _transition(conn, fresh, "VERIFIED_PENDING_DNS",
                        "Heartbeat đã báo IPv4 mới. Chờ kiểm tra kết nối.", now, job_id=job_id)
        else:
            states = _china_states(main, fresh, cfg, now)
            if "BLOCKED" in states:
                _transition(conn, fresh, "NEW_IP_BLOCKED", "Kiểm tra xác nhận IPv4 mới vẫn bị chặn.",
                            now, job_id=job_id, error=True)
            elif states and all(state == "OK" for state in states):
                _transition(conn, fresh, "VERIFIED", "Đã xác minh kết nối IPv4 mới.", now, job_id=job_id)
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
    now = datetime.now(timezone.utc)
    with closing(main.db()) as conn:
        rows = conn.execute("""SELECT * FROM servers
            WHERE ip_change_status IN ('PENDING','SUBMITTING','SUBMITTED','POLLING',
                                      'REBOOTING','NEEDS_VERIFICATION','VERIFIED_PENDING_DNS')
               OR (ip_change_auto_enabled=1 AND ip_change_provider<>''
                   AND status='ONLINE' AND (china_status='BLOCKED' OR china_outbound_status='BLOCKED'))
            ORDER BY CASE ip_change_status WHEN 'PENDING' THEN 0 WHEN 'POLLING' THEN 1 ELSE 2 END,
                     ip_change_last_request_at, id""").fetchall()
    if not rows:
        return
    cfg = main.load_settings()
    for row in rows:
        status = row["ip_change_status"]
        if status in OBSERVABLE_STATES and _reconcile(main, row, cfg, now):
            continue
        if status == "POLLING":
            retry_at = _parse(row["ip_change_retry_after"])
            if not retry_at or now >= retry_at:
                _poll_one(main, row, now)
                return
        elif status == "PENDING" or _auto_allowed(main, row, cfg, now):
            claimed = _claim(main, row["id"], cfg)
            if claimed:
                _submit(main, *claimed)
                return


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
