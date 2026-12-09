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
AUTO_LIMIT = 6
AUTO_MAX_ACTIVE = 5
COOLDOWN = timedelta(minutes=5)
PROBE_MAX_AGE = timedelta(seconds=120)
VERIFICATION_MAX_AGE = timedelta(minutes=10)
IPV4_CONFIRM_MAX_AGE = timedelta(seconds=90)
VN_TZ = timezone(timedelta(hours=7), name="Asia/Ho_Chi_Minh")
ACTIVE_STATES = (
    "PENDING", "SUBMITTING", "SUBMITTED", "POLLING", "REBOOTING",
    "NEEDS_VERIFICATION", "VERIFIED_PENDING_DNS",
)
OBSERVABLE_STATES = ACTIVE_STATES[1:]
SLOT_STATES = ("SUBMITTING", "SUBMITTED", "POLLING", "REBOOTING", "VERIFIED_PENDING_DNS")
# Waiting for heartbeat/connectivity evidence is not an in-flight provider call.
VERIFICATION_STATES = ("NEEDS_VERIFICATION", "VERIFIED_PENDING_DNS")
RUNNING_STATES = tuple(state for state in ACTIVE_STATES if state not in VERIFICATION_STATES)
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


def _transition(conn, row, status, message, now, *, job_id=None, retry_at=None, error=False):
    # A later response may impose a shorter delay than the one already stored.
    retry_at = max(filter(None, (_parse(retry_at), _parse(row["ip_change_retry_after"]))), default=None)
    conn.execute("""UPDATE servers SET ip_change_status=?,ip_change_provider_job_id=?,
                    ip_change_retry_after=?,ip_change_last_error=? WHERE id=?""",
                 (status, job_id, retry_at.isoformat() if retry_at else None, message if error else None, row["id"]))
    _insert_history(conn, row, status, message, now, job_id)


def request_wait_until(row):
    last_request = _parse(row["ip_change_last_request_at"])
    retry_at = _parse(row["ip_change_retry_after"])
    return max(filter(None, (last_request + COOLDOWN if last_request else None, retry_at)), default=None)


def request_problem(row, now, *, manual=False):
    """Return why a new IPv4 change cannot start now (empty string = allowed).

    Auto keeps the strict rule: any unfinished task blocks it.  A manual
    request is blocked only by a task that may still be running.  An
    unconfirmed POST (NEEDS_VERIFICATION) keeps blocking manual until the
    verification window has elapsed, so the provider is never asked to
    reboot twice for one change; VERIFIED_PENDING_DNS already has its new
    IPv4.  The Auto 6/24h quota is never consulted here: it only gates Auto.
    """
    status = row["ip_change_status"]
    if status in (RUNNING_STATES if manual else ACTIVE_STATES):
        return "VPS đang có tác vụ đổi IPv4 cần xử lý."
    if status == "NEEDS_VERIFICATION":
        # The earlier POST may still be executing at the provider. Manual may
        # only take over once the window has passed AND the VPS is back online
        # with a heartbeat newer than that POST (still reporting the old IPv4,
        # otherwise reconciliation would already have moved it on).
        started = _parse(row["ip_change_last_request_at"])
        seen = _parse(row["last_seen"])
        if (not started or not seen or now - started < VERIFICATION_MAX_AGE
                or row["status"] != "ONLINE" or seen <= started):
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
    key = new_idempotency_key()
    conn.execute("""UPDATE servers SET ip_change_status='PENDING',ip_change_mode=?,
                    ip_change_idempotency_key=?,ip_change_blocked_ip=?,
                    ip_change_provider_job_id=NULL,ip_change_seen_ip=NULL,
                    ip_change_last_error=NULL,ip_change_retry_after=NULL WHERE id=?""",
                 (mode, key, row["current_ip"], row["id"]))
    _insert_history(conn, dict(row, ip_change_mode=mode, ip_change_idempotency_key=key,
                               ip_change_blocked_ip=row["current_ip"], ip_change_seen_ip=None),
                    "PENDING", message, now)


def start_change(main, server_id):
    """Reserve a manual request without waiting for HTTP."""
    with closing(main.db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM servers WHERE id=?", (server_id,)).fetchone()
        if row is None:
            return False, "VPS không tồn tại."
        now = datetime.now(timezone.utc)
        # BEGIN IMMEDIATE + re-read: two manual clicks, or a manual click racing
        # the worker, can never queue two changes for the same VPS.
        problem = request_problem(row, now, manual=True)
        if problem:
            return False, problem
        superseded = row["ip_change_status"] in VERIFICATION_STATES
        _queue(conn, row, "manual", now,
               "Đã xếp hàng đổi IPv4 thủ công; ngừng chờ xác minh tác vụ trước." if superseded
               else "Đã xếp hàng yêu cầu đổi IPv4.")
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


def _auto_mode(main, conn, row, cfg, probe, now):
    """Return the eligible Auto source without changing DNS state.

    ``auto`` is the existing dedicated Mainland Verification path.  ``auto_dns``
    is an opt-in Auto trigger from the existing, current-IP-bound China checks.
    The latter never pretends to be Mainland evidence and is reconciled through
    the same legacy check after the replacement IP is reported.
    """
    after = max(filter(None, (_parse(row["ip_change_auto_locked_until"]),
                              _parse(row["ip_change_last_request_at"]))), default=None)
    if (probe and _mainland_result(
            conn, row, probe, now, after=after,
            ports=main._ip_change_probe_ports(row, cfg)) == "BLOCKED"):
        return "auto"
    if "BLOCKED" in _china_states(main, row, cfg, now):
        return "auto_dns"
    return None


def _auto_allowed(main, conn, row, cfg, probe, now):
    last_seen = _parse(row["last_seen"])
    locked_until = _parse(row["ip_change_auto_locked_until"])
    if (not row["ip_change_auto_enabled"] or row["status"] != "ONLINE"
            or not row["agent_token_hash"] or last_seen is None
            or not timedelta(0) <= now - last_seen <= timedelta(seconds=main.OFFLINE_AFTER_SECONDS)
            or not china_auto_enabled(row, cfg)
            or row["dns_status"] in ("ERROR", "MISMATCH") or request_problem(row, now)
            or (locked_until and now < locked_until)):
        return False
    if not main.china_family_enabled_for_server(row, "ipv4", cfg):
        return False
    if _auto_mode(main, conn, row, cfg, probe, now) is None:
        return False

    # Compare with the existing quota policy without changing how DNS uses it.
    limit, _ = main._server_effective_pool_limit_gb(conn, row)
    traffic_at = _parse(row["traffic_updated_at"])
    if limit > 0 and (not cfg.get("traffic_data_check_enabled") or traffic_at is None
                      or not timedelta(0) <= now - traffic_at <= timedelta(seconds=main.OFFLINE_AFTER_SECONDS)
                      or row["traffic_month_key"] != main._traffic_cycle_info(cfg, now)[0]
                      or row["traffic_last_raw_bytes"] is None
                      or main._bytes_to_gib(row["traffic_month_bytes"]) >= limit):
        return False
    return _auto_used(conn, row["id"], now) < AUTO_LIMIT


def _token(main, row, now):
    expires = token_expiry(row)
    if (row["ip_change_provider"] in PROVIDERS and not row["ip_change_token_rejected"]
            and not (expires and now >= expires)):
        return main.decrypt_text(row["ip_change_token_enc"])
    return ""


def _auto_active_count(conn):
    marks = ",".join("?" for _ in SLOT_STATES)
    return conn.execute(f"""SELECT COUNT(*) FROM servers
        WHERE ip_change_mode IN ('auto','auto_dns')
          AND ip_change_status IN ({marks})""", SLOT_STATES).fetchone()[0]


def _claim(main, server_id):
    with closing(main.db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM servers WHERE id=?", (server_id,)).fetchone()
        if row is None:
            return None
        now = datetime.now(timezone.utc)
        pending = row["ip_change_status"] == "PENDING"
        auto = not (pending and row["ip_change_mode"] == "manual")
        if auto:
            candidate = dict(row, ip_change_status="IDLE") if pending else row
            cfg = main.load_settings()
            probe = main.ip_change_mainland_probe()
            if not _auto_allowed(main, conn, candidate, cfg, probe, now):
                if pending:
                    _transition(conn, row, "CANCELLED", "Điều kiện tự động đổi IPv4 chưa đạt.", now)
                return None
            if not pending or not row["ip_change_mode"]:
                mode = _auto_mode(main, conn, candidate, cfg, probe, now)
                if mode is None:
                    if pending:
                        _transition(conn, row, "CANCELLED", "Điều kiện tự động đổi IPv4 chưa đạt.", now)
                    return None
                if _auto_active_count(conn) >= AUTO_MAX_ACTIVE:
                    return None
                _queue(conn, row, mode, now)
                row = conn.execute("SELECT * FROM servers WHERE id=?", (server_id,)).fetchone()

        token = _token(main, row, now)
        if not token:
            _transition(conn, row, "TOKEN_UNAVAILABLE", "API Token đã hết hạn hoặc không sử dụng được.", now, error=True)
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
            _transition(conn, row, "NEEDS_VERIFICATION", "Tác vụ đã được cấp quyền gửi trước đó.", now)
            return None
        conn.execute("""UPDATE servers SET ip_change_last_request_at=?,
                        ip_change_last_auto_at=COALESCE(?,ip_change_last_auto_at),
                        ip_change_auto_locked_until=COALESCE(?,ip_change_auto_locked_until) WHERE id=?""",
                     (now.isoformat(), now.isoformat() if auto else None,
                      (now + AUTO_INTERVAL).isoformat() if sixth else None, server_id))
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
    poll_after = None
    if response.retry_after:
        poll_after = (datetime.now(timezone.utc) + timedelta(seconds=response.retry_after)).isoformat()
    if job_id and token not in job_id:
        _finish(main, row, "SUBMITTING", "POLLING", "Đã nhận Job ID. Chờ kiểm tra và heartbeat.",
                job_id=job_id, retry_at=poll_after, token_verified=True)
    else:
        _finish(main, row, "SUBMITTING", "NEEDS_VERIFICATION",
                "POST phản hồi chưa đủ để xác định Job ID. Chờ heartbeat xác minh IPv4.",
                retry_at=poll_after, error=True)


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
                job_id=job_id, token_verified=True,
                retry_at=_retry_at(response.retry_after) if response.retry_after else None)


def _verification_states(main, conn, row, cfg, probe, now):
    if row["ip_change_mode"] in ("manual", "auto_dns"):
        return _china_states(main, row, cfg, now)
    if not china_auto_enabled(row, cfg) or not main.china_family_enabled_for_server(row, "ipv4", cfg):
        return []
    return [_mainland_result(conn, row, probe, now, after=_parse(row["ip_change_last_request_at"]),
                             ports=main._ip_change_probe_ports(row, cfg))]


def _reconcile(main, row, cfg, probe, now):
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
        started = _parse(row["ip_change_last_request_at"])
        if started and now - started > VERIFICATION_MAX_AGE:
            _finish(main, row, status, "NEEDS_VERIFICATION",
                    "Không nhận được kết quả kiểm tra IPv4 mới trong thời hạn xác minh.",
                    job_id=job_id, error=True)
            return True
        with closing(main.db()) as conn:
            states = _verification_states(main, conn, row, cfg, probe, now)
        if "BLOCKED" not in states and not (states and all(state == "OK" for state in states)):
            return True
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
        elif status != "VERIFIED_PENDING_DNS":
            _transition(conn, fresh, "VERIFIED_PENDING_DNS",
                        "Heartbeat đã báo IPv4 mới. Chờ kiểm tra kết nối.", now, job_id=job_id)
        else:
            states = _verification_states(main, conn, fresh, cfg, probe, now)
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
    cfg = main.load_settings()
    probe = main.ip_change_mainland_probe()
    china_max_age = max(
        PROBE_MAX_AGE,
        timedelta(seconds=max(60, min(600, int(cfg.get("china_target_stale_seconds", 120) or 120))))
    )
    cutoff = (now - china_max_age).isoformat()
    with closing(main.db()) as conn:
        rows = conn.execute("""SELECT * FROM servers
            WHERE ip_change_status IN ('PENDING','SUBMITTING','SUBMITTED','POLLING',
                                      'REBOOTING','NEEDS_VERIFICATION','VERIFIED_PENDING_DNS')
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
            ORDER BY CASE ip_change_status WHEN 'PENDING' THEN 0 WHEN 'POLLING' THEN 1 ELSE 2 END,
                     ip_change_last_request_at, id""", (probe[2] if probe else None,
                                                      (now - PROBE_MAX_AGE).isoformat(),
                                                      cutoff,
                                                      cutoff)).fetchall()
    if not rows:
        return
    claimed = []
    with closing(main.db()) as conn:
        active = _auto_active_count(conn)
    slots = max(0, AUTO_MAX_ACTIVE - active)
    for row in rows:
        status = row["ip_change_status"]
        if status in OBSERVABLE_STATES and _reconcile(main, row, cfg, probe, now):
            with closing(main.db()) as conn:
                slots = max(0, AUTO_MAX_ACTIVE - _auto_active_count(conn))
            continue
        if status == "POLLING":
            retry_at = _parse(row["ip_change_retry_after"])
            if not retry_at or now >= retry_at:
                _poll_one(main, row, now)
                with closing(main.db()) as conn:
                    slots = max(0, AUTO_MAX_ACTIVE - _auto_active_count(conn))
                continue
        elif (status == "PENDING" or status not in ACTIVE_STATES) and (status == "PENDING" or slots > 0):
            item = _claim(main, row["id"])
            if item:
                claimed.append(item)
                if item[0]["ip_change_mode"] in ("auto", "auto_dns"):
                    slots -= 1
                if slots <= 0:
                    break
    if claimed:
        # Reserve up to five lifecycle slots, but serialize provider POSTs until
        # lala.gg publishes a documented concurrency limit. Each reservation
        # remains independently idempotent and enters its own verification path.
        for item in claimed:
            _submit(main, *item)
        _wakeup.set()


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
