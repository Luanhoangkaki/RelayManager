"""DNS Pool switch history (read-only).

Reads dns_pools, dns_pool_handoffs and servers through a read-only SQLite
connection (mode=ro + PRAGMA query_only). There is no writable fallback: if
the database cannot be opened or read read-only, the routes answer 503.

A switch counts as completed when phase='DONE' and new_server_id is set; its
completion time is updated_at. The monitor loop only revisits
ADDING/CONFIRMED/REMOVING/ERROR rows, so DONE rows are not rewritten later.

Pool ids come from AUTOINCREMENT and are not reused, but handoffs survive a
pool delete. A handoff is excluded as stale only when both its created_at and
the pool's created_at parse and the handoff was created first; rows with a
missing or unparseable timestamp are kept.

Limits: handoffs store no IPs, so historical IPs are not available; an
IPV4_BLOCKED/IPV6_BLOCKED reason means the old VPS IP failed China Check, not
that the DNS hostname itself was blocked.
"""
import calendar
import csv
import io
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

VN_TZ = timezone(timedelta(hours=7))
CATEGORIES = ("block", "exhausted", "offline", "paused", "other")
CATEGORY_LABELS = {
    "block": "Bị chặn (China Check)", "exhausted": "Hết lưu lượng",
    "offline": "VPS offline", "paused": "Tạm dừng / thủ công", "other": "Khác",
}
PHASE_LABELS = {
    "CONFIRMED": "Đã xác nhận", "ADDING": "Đang thêm", "REMOVING": "Đang gỡ",
    "DONE": "Hoàn tất", "CANCELLED": "Đã hủy", "ERROR": "Lỗi",
}
TERMINAL = ("DONE", "CANCELLED", "ERROR")
UNAVAILABLE_MESSAGE = ("Không đọc được lịch sử chuyển đổi: cơ sở dữ liệu chỉ đọc "
                       "tạm thời không khả dụng. Vui lòng thử lại sau.")
FLOW_LIMIT_MESSAGE = ("Dữ liệu lịch sử vượt giới hạn xử lý chi tiết luồng cho ngày này. "
                      "Vui lòng xem Nhật ký chuyển đổi bên dưới.")
MAX_FLOW_ROWS = 2000
FLOW_SCAN_BUDGET = 2_000_000
SQLITE_MAX_ID = 2**63 - 1


class HistoryUnavailable(Exception):
    """The database could not be opened or read in read-only mode."""


class FlowLimitExceeded(Exception):
    """The day or the scan required to read it exceeds the flow route budget."""


def open_readonly(db_path, timeout=10):
    """Open db_path read-only (mode=ro + query_only). Never falls back to a writable handle.

    The URI is built from the resolved path (handles Windows drive letters,
    spaces, '?' and '#').
    """
    path = Path(db_path).resolve()
    if not path.is_file():
        raise HistoryUnavailable("database file not found")
    try:
        conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=timeout)
    except sqlite3.Error as e:
        raise HistoryUnavailable(str(e)) from e
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA busy_timeout=%d" % int(timeout * 1000))
        conn.execute("SELECT 1 FROM dns_pools LIMIT 1").fetchone()
    except sqlite3.Error as e:
        conn.close()
        raise HistoryUnavailable(str(e)) from e
    return conn


def classify(reason):
    r = (reason or "").upper()
    if not r:
        return "other"
    if "BLOCK" in r or "CHINA" in r:
        return "block"
    if "EXHAUST" in r or "QUOTA" in r or "TRAFFIC" in r:
        return "exhausted"
    if "OFFLINE" in r:
        return "offline"
    if "PAUSE" in r or "MANUAL" in r or "DISABLE" in r:
        return "paused"
    return "other"


def reason_label(reason):
    return CATEGORY_LABELS[classify(reason)] if reason else "Không ghi nhận lý do"


def parse_ts(value):
    if not value:
        return None
    s = str(value).strip().replace("Z", "+00:00").replace(" ", "T", 1)
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def vn_now():
    return datetime.now(VN_TZ)


def month_bounds(year, month):
    start = datetime(year, month, 1, tzinfo=VN_TZ)
    days = calendar.monthrange(year, month)[1]
    return start.astimezone(timezone.utc), (start + timedelta(days=days)).astimezone(timezone.utc)


def day_bounds(year, month, day):
    start = datetime(year, month, day, tzinfo=VN_TZ)
    return start.astimezone(timezone.utc), (start + timedelta(days=1)).astimezone(timezone.utc)


def max_day(year, month, now=None):
    """Last selectable day of the month (today for the current month)."""
    now = now or vn_now()
    if (year, month) == (now.year, now.month):
        return now.day
    return calendar.monthrange(year, month)[1]


def _event_time(row):
    if row["phase"] in TERMINAL:
        # Prefer the completion/update timestamp. If a legacy terminal row is
        # missing it, retain the history using its creation time rather than
        # silently dropping the event.
        return parse_ts(row["updated_at"]) or parse_ts(row["created_at"])
    return parse_ts(row["created_at"])


def _completed(row):
    return row["phase"] == "DONE" and row["new_server_id"] is not None


def _rows(conn, pool_ids, since_utc=None):
    """Read all handoffs for the requested pools; time filtering happens after parsing.

    Do not use lexical SQLite timestamp bounds here. Production rows may have
    NULL, legacy or otherwise unparseable timestamps; an early SQL cutoff could
    silently hide a valid event whose other timestamp is usable.
    """
    out = []
    ids = [int(i) for i in pool_ids]
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        sql = "SELECT * FROM dns_pool_handoffs WHERE pool_id IN (%s)" % ",".join("?" * len(chunk))
        out.extend(conn.execute(sql + " ORDER BY id", chunk).fetchall())
    return out


def _pool_created(pool):
    try:
        return parse_ts(pool["created_at"])
    except (KeyError, IndexError, TypeError):
        return None


def _is_stale(row, pool_created):
    """True only when both timestamps parse and the handoff predates the pool."""
    if pool_created is None:
        return False
    started = parse_ts(row["created_at"])
    return started is not None and started < pool_created


def _empty_counts():
    return dict(today_total=0, today_block=0, month_total=0, month_block=0, stale=0)


def pool_counts(conn, pools):
    """{pool_id: counts} of completed switches today / this month (VN time)."""
    now = vn_now()
    t0, t1 = day_bounds(now.year, now.month, now.day)
    m0, m1 = month_bounds(now.year, now.month)
    created = {int(p["id"]): _pool_created(p) for p in pools}
    res = {pid: _empty_counts() for pid in created}
    for r in _rows(conn, created.keys(), m0):
        c = res.get(r["pool_id"])
        ts = _event_time(r)
        if c is None or not ts or not (m0 <= ts < m1):
            continue
        if _is_stale(r, created[r["pool_id"]]):
            c["stale"] += 1
            continue
        if not _completed(r):
            continue
        block = int(classify(r["trigger_reason"]) == "block")
        c["month_total"] += 1
        c["month_block"] += block
        if t0 <= ts < t1:
            c["today_total"] += 1
            c["today_block"] += block
    return res


def pool_counts_readonly(db_path, pools):
    """pool_counts on its own read-only connection; None when unavailable."""
    try:
        with closing(open_readonly(db_path)) as conn:
            return pool_counts(conn, pools)
    except (HistoryUnavailable, sqlite3.Error):
        return None


def _server_names(conn, ids):
    ids = [int(i) for i in ids if i is not None]
    names = {}
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        q = "SELECT id,name FROM servers WHERE id IN (%s)" % ",".join("?" * len(chunk))
        for r in conn.execute(q, chunk):
            names[r["id"]] = r["name"] or f"VPS #{r['id']}"
    return names


def _pool_locals(conn, pool_id):
    """Return configured Local codes when the production table is available."""
    try:
        return [r["local_code"] for r in conn.execute(
            "SELECT local_code FROM dns_pool_locals WHERE pool_id=? ORDER BY local_code",
            (pool_id,)).fetchall()]
    except sqlite3.Error:
        # Small isolated fixtures from older releases may not include this
        # optional table; absence must not hide the handoff history itself.
        return []


def _fmt(ts):
    return ts.astimezone(VN_TZ).strftime("%Y-%m-%d %H:%M:%S") if ts else ""


def history(conn, pool, year, month, day=None, reason="", status="", q="", page=1, per_page=25):
    pid = int(pool["id"])
    m0, m1 = month_bounds(year, month)
    d0, d1 = day_bounds(year, month, day) if day else (m0, m1)
    pc = _pool_created(pool)
    rows = _rows(conn, [pid], m0)
    names = _server_names(conn, {r["old_server_id"] for r in rows} | {r["new_server_id"] for r in rows})
    days = calendar.monthrange(year, month)[1]
    per_day = [dict(day=i + 1, total=0, **{c: 0 for c in CATEGORIES}) for i in range(days)]
    by_cat = {c: 0 for c in CATEGORIES}
    blocked_vps = set()
    events, stale = [], 0
    available_years = {year}
    for candidate in [pc, *(_event_time(r) for r in rows)]:
        if candidate is not None:
            available_years.add(candidate.astimezone(VN_TZ).year)
    now = vn_now()
    available_years.update(range(2000, now.year + 1))
    needle = (q or "").strip().lower()
    for r in rows:
        ts = _event_time(r)
        if not ts or not (m0 <= ts < m1):
            continue
        if _is_stale(r, pc):
            stale += 1
            continue
        cat = classify(r["trigger_reason"])
        if _completed(r):
            d = per_day[ts.astimezone(VN_TZ).day - 1]
            d["total"] += 1
            d[cat] += 1
            by_cat[cat] += 1
            if cat == "block" and r["old_server_id"] is not None:
                blocked_vps.add(r["old_server_id"])
        if not (d0 <= ts < d1):
            continue
        if reason and cat != reason:
            continue
        if status and r["phase"] != status:
            continue
        old_n = names.get(r["old_server_id"], f"VPS #{r['old_server_id']}")
        new_n = names.get(r["new_server_id"], f"VPS #{r['new_server_id']}") if r["new_server_id"] else ""
        if needle and needle not in " ".join([old_n, new_n, str(r["old_server_id"]), str(r["new_server_id"] or ""), r["local_code"] or ""]).lower():
            continue
        events.append(dict(
            id=r["id"], time=_fmt(ts), started=_fmt(parse_ts(r["created_at"])),
            local=r["local_code"], family="IPv6 (AAAA)" if r["family"] == "AAAA" else "IPv4 (A)",
            old_server=old_n, old_server_id=r["old_server_id"], new_server=new_n,
            new_server_id=r["new_server_id"], reason_code=r["trigger_reason"] or "",
            reason=reason_label(r["trigger_reason"]), category=cat,
            phase=r["phase"], phase_label=PHASE_LABELS.get(r["phase"], r["phase"]),
            _sort=ts))
    events.sort(key=lambda e: e["_sort"], reverse=True)
    for e in events:
        e.pop("_sort")
    total_done = sum(by_cat.values())
    counts = pool_counts(conn, [pool]).get(pid, _empty_counts())
    pool_locals = _pool_locals(conn, pid)
    pages = max(1, -(-len(events) // per_page))
    page = min(max(1, page), pages)
    start = (page - 1) * per_page
    keys = pool.keys()
    return dict(
        pool=dict(id=pid, domain=pool["name"] if "name" in keys else "",
                  group=pool["source_group"] if "source_group" in keys else "",
                  locals=pool_locals,
                  family=pool["dns_family"] if "dns_family" in keys else ""),
        year=year, month=month, day=day, today=now.strftime("%Y-%m-%d"),
        available_years=sorted(available_years),
        days_in_month=days, max_day=max_day(year, month, now),
        month_total=total_done, month_block=by_cat["block"],
        block_rate=round(by_cat["block"] * 100.0 / total_done, 1) if total_done else 0.0,
        blocked_vps=len(blocked_vps),
        today_total=counts["today_total"], today_block=counts["today_block"],
        current_month_total=counts["month_total"], current_month_block=counts["month_block"],
        by_category=by_cat, category_labels=CATEGORY_LABELS,
        per_day=per_day, stale_excluded=stale, total_events=len(events),
        page=page, pages=pages, per_page=per_page, events=events[start:start + per_page],
        all_events=events, ip_note="Lịch sử không lưu IP cũ.",
    )


# --- v8.9.9.99: per-day VPS switch flows (read-only, derived from handoffs) ---
#
UNVERIFIED_LABEL = "Chưa đủ dữ liệu xác minh các lần chuyển đổi thuộc cùng luồng hay khác luồng"

# Filter the UTC format written by utcnow() at exact whole-second day bounds.
# With another offset, a calendar-date prefix can differ from UTC by one day.
# Nonstandard formats and terminal timestamp fallback use the legacy parser.
_ISO_DATE = "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]"
_DATE_CANDIDATE = f"""(CASE
    WHEN {{col}} GLOB '{_ISO_DATE}T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]*+00:00'
    THEN substr({{col}}, 1, 19) >= :start AND substr({{col}}, 1, 19) < :end
    ELSE {{col}} NOT GLOB '{_ISO_DATE}*'
         OR substr({{col}}, 1, 10) BETWEEN :earliest_date AND :latest_date
END)"""
_DAY_ROWS = f"""
    SELECT id, local_code, family, old_server_id, new_server_id, trigger_reason,
           phase, created_at, updated_at
    FROM dns_pool_handoffs
    WHERE pool_id = :pool_id
      AND CASE WHEN {_DATE_CANDIDATE.format(col="created_at")}
                 OR (phase IN ('DONE', 'CANCELLED', 'ERROR')
                     AND {_DATE_CANDIDATE.format(col="updated_at")})
               THEN history_event_in_day(phase, created_at, updated_at)
               ELSE 0 END
    LIMIT :row_limit
"""


def _day_rows(conn, pool, d0, d1):
    """Return only an entire day of eligible rows, or stop with an explicit error."""
    pool_created = _pool_created(pool)

    def event_in_day(phase, created_at, updated_at):
        ts = _event_time(dict(phase=phase, created_at=created_at, updated_at=updated_at))
        if ts is None or not d0 <= ts < d1:
            return False
        started = parse_ts(created_at) if pool_created is not None else None
        return started is None or started >= pool_created

    # Completed handoffs lack a Pool/date index. Bound SQLite's scan even for
    # days with no matches. The sentinel row also bounds the response and UI.
    progress_interval = 1000
    remaining = FLOW_SCAN_BUDGET

    def stop_at_budget():
        nonlocal remaining
        remaining -= progress_interval
        return remaining <= 0

    conn.create_function("history_event_in_day", 3, event_in_day)
    conn.set_progress_handler(stop_at_budget, progress_interval)
    try:
        rows = conn.execute(_DAY_ROWS, dict(
            pool_id=int(pool["id"]),
            start=d0.strftime("%Y-%m-%dT%H:%M:%S"),
            end=d1.strftime("%Y-%m-%dT%H:%M:%S"),
            earliest_date=(d0.date() - timedelta(days=1)).isoformat(),
            latest_date=(d1.date() + timedelta(days=1)).isoformat(),
            row_limit=MAX_FLOW_ROWS + 1,
        )).fetchall()
    except sqlite3.OperationalError as e:
        if remaining <= 0:
            raise FlowLimitExceeded from e
        raise
    finally:
        conn.set_progress_handler(None, 0)
        conn.create_function("history_event_in_day", 3, None)
    if len(rows) > MAX_FLOW_ROWS:
        raise FlowLimitExceeded
    return rows


def split_flows(events):
    """Keep single observed switches separate and leave ambiguous scopes unidentified.

    A handoff records VPS IDs. An assignment can be removed and recreated
    between two handoffs with no corresponding history row. Matching IDs or
    timestamps cannot establish continuity, even in the same Local and family.
    """
    by_scope = {}
    for e in events:
        by_scope.setdefault((e["local"], e["family"]), []).append(e)
    flows, unidentified = [], []
    for scope, switches in by_scope.items():
        local, family = scope
        if local and family in ("A", "AAAA") and len(switches) == 1:
            flows.append(dict(scope=scope, events=switches))
        else:
            unidentified.extend(switches)
    flows.sort(key=lambda f: (f["events"][0]["ts"], f["events"][0]["id"]))
    unidentified.sort(key=lambda e: (e["ts"], e["id"]))
    return flows, unidentified


def flows_for_day(conn, pool, year, month, day):
    """Read-only detail of the switches completed on one VN day, split by flow."""
    d0, d1 = day_bounds(year, month, day)
    rows = _day_rows(conn, pool, d0, d1)
    completed = [dict(
        id=r["id"], ts=_event_time(r), local=r["local_code"] or "",
        family=r["family"], old=r["old_server_id"], new=r["new_server_id"],
        reason=r["trigger_reason"], phase=r["phase"],
    ) for r in rows if _completed(r)]
    flows, unidentified = split_flows(completed)
    ids = {x for e in completed for x in (e["old"], e["new"])}
    names = _server_names(conn, ids)

    def fmt_event(e, step=None):
        cat = classify(e["reason"])
        out = dict(
            id=e["id"], time=_fmt(e["ts"]), local=e["local"],
            family={"AAAA": "IPv6 (AAAA)", "A": "IPv4 (A)"}.get(e["family"], e["family"] or "-"),
            old_server=names.get(e["old"], f"VPS #{e['old']}"), old_server_id=e["old"],
            new_server=names.get(e["new"], f"VPS #{e['new']}"), new_server_id=e["new"],
            reason_code=e["reason"] or "", reason=reason_label(e["reason"]), category=cat,
            phase=e["phase"], phase_label=PHASE_LABELS.get(e["phase"], e["phase"]))
        if step is not None:
            out["step"] = step
        return out

    out_flows = []
    for n, f in enumerate(flows, 1):
        local, fam = f["scope"]
        evs = [fmt_event(e, i) for i, e in enumerate(f["events"], 1)]
        out_flows.append(dict(
            index=n, label=f"Luồng {n:02d}", local=local, family=fam,
            family_label="IPv6 (AAAA)" if fam == "AAAA" else "IPv4 (A)",
            total=len(evs), first_time=evs[0]["time"], last_time=evs[-1]["time"],
            events=evs))
    un_events = []
    for e in unidentified:
        item = fmt_event(e)
        item.update(why="unverified", why_label=UNVERIFIED_LABEL)
        un_events.append(item)
    total = sum(f["total"] for f in out_flows) + len(un_events)
    return dict(
        pool=dict(id=int(pool["id"])), year=year, month=month, day=day,
        date="%04d-%02d-%02d" % (year, month, day),
        total=total, flow_count=len(out_flows), flows=out_flows,
        unidentified=dict(total=len(un_events), events=un_events),
        incomplete=len(rows) - len(completed),
        note=("Luồng chỉ biểu thị lần chuyển đổi đơn lẻ đã ghi nhận theo ngày. "
              "Lịch sử không có dữ liệu xác minh các bước thuộc cùng slot."))


def to_csv(events):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Thời gian", "Bắt đầu", "Local", "Family", "VPS cũ", "VPS mới", "Lý do", "Mã lý do", "Trạng thái"])
    safe = lambda v: ("'" + v) if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r") else v
    for e in events:
        w.writerow([safe(x) for x in (e["time"], e["started"], e["local"], e["family"], e["old_server"],
                                      e["new_server"], e["reason"], e["reason_code"], e["phase_label"])])
    return "﻿" + buf.getvalue()


def parse_params(args):
    now = vn_now()
    def _int(k, d):
        try:
            return int(args.get(k, d))
        except (TypeError, ValueError):
            raise ValueError(k)
    year, month = _int("year", now.year), _int("month", now.month)
    if not (2000 <= year <= now.year) or not (1 <= month <= 12) or (year, month) > (now.year, now.month):
        raise ValueError("month")
    day = args.get("day") or None
    if day is not None:
        day = _int("day", 0)
        if not (1 <= day <= max_day(year, month, now)):
            raise ValueError("day")
    reason = args.get("reason", "") or ""
    status = args.get("status", "") or ""
    if reason and reason not in CATEGORIES:
        raise ValueError("reason")
    if status and status not in PHASE_LABELS:
        raise ValueError("status")
    return dict(year=year, month=month, day=day, reason=reason, status=status,
                q=(args.get("q", "") or "")[:80], page=max(1, _int("page", 1)),
                per_page=min(100, max(10, _int("per_page", 25))))


def register_routes(app, db_path_fn):
    from flask import jsonify, request, Response
    from flask_login import current_user

    def _fail(code, error, message):
        resp = jsonify(error=error, message=message)
        resp.status_code = code
        resp.headers["Cache-Control"] = "no-store"
        return resp

    def _load(pool_id):
        if not getattr(current_user, "is_authenticated", False):
            return None, _fail(401, "unauthorized", "Phiên đăng nhập đã hết hạn. Vui lòng đăng nhập lại.")
        try:
            p = parse_params(request.args)
        except ValueError as e:
            return None, _fail(400, f"invalid {e}", "Bộ lọc không hợp lệ.")
        try:
            with closing(open_readonly(db_path_fn())) as conn:
                pool = conn.execute("SELECT * FROM dns_pools WHERE id=?", (pool_id,)).fetchone()
                if not pool:
                    return None, _fail(404, "not found", "Không tìm thấy DNS Pool.")
                return history(conn, pool, **p), None
        except (HistoryUnavailable, sqlite3.Error) as e:
            app.logger.warning("DNS history unavailable for pool %s: %s", pool_id, e)
            return None, _fail(503, "unavailable", UNAVAILABLE_MESSAGE)

    @app.get("/dns-pools/<int:pool_id>/history.json")
    def dns_pool_history_json(pool_id):
        data, err = _load(pool_id)
        if err is not None:
            return err
        data.pop("all_events")
        resp = jsonify(data)
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.get("/dns-pools/<pool_id>/history-flows.json")
    def dns_pool_history_flows_json(pool_id):
        # Loaded only when the user clicks a chart bar; failures stay inside this route.
        if not getattr(current_user, "is_authenticated", False):
            return _fail(401, "unauthorized", "Phiên đăng nhập đã hết hạn. Vui lòng đăng nhập lại.")
        pool_id = int(pool_id) if len(pool_id) <= 19 and pool_id.isascii() and pool_id.isdecimal() else 0
        if not 1 <= pool_id <= SQLITE_MAX_ID:
            return _fail(400, "invalid pool_id", "Mã DNS Pool không hợp lệ.")
        try:
            p = parse_params(request.args)
            if not p["day"]:
                raise ValueError("day")
        except ValueError as e:
            return _fail(400, f"invalid {e}", "Bộ lọc không hợp lệ.")
        try:
            with closing(open_readonly(db_path_fn())) as conn:
                pool = conn.execute("SELECT * FROM dns_pools WHERE id=?", (pool_id,)).fetchone()
                if not pool:
                    return _fail(404, "not found", "Không tìm thấy DNS Pool.")
                data = flows_for_day(conn, pool, p["year"], p["month"], p["day"])
        except FlowLimitExceeded:
            return _fail(422, "flow_limit", FLOW_LIMIT_MESSAGE)
        except (HistoryUnavailable, sqlite3.Error) as e:
            app.logger.warning("DNS history flows unavailable for pool %s: %s", pool_id, e)
            return _fail(503, "unavailable", UNAVAILABLE_MESSAGE)
        except Exception:
            app.logger.exception("DNS history flows failed for pool %s", pool_id)
            return _fail(500, "flow_error", "Không phân tích được luồng chuyển đổi. Nhật ký bên dưới vẫn dùng được.")
        resp = jsonify(data)
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.get("/dns-pools/<int:pool_id>/history.csv")
    def dns_pool_history_csv(pool_id):
        data, err = _load(pool_id)
        if err is not None:
            return err
        name = f"dns-pool-{pool_id}-{data['year']}-{data['month']:02d}.csv"
        return Response(to_csv(data["all_events"]), mimetype="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f"attachment; filename={name}",
                                 "Cache-Control": "no-store"})
