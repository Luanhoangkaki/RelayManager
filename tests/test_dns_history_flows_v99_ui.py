"""v8.9.9.99: Chromium desktop test of the DNS History flow detail (real JS/CSS/routes, temp db).

Skipped automatically when playwright / flask / an installed Chrome is not available.
Set RM_V99_SHOTS=<dir> to also save desktop preview screenshots there.
"""
import os
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app import dns_history as dh

flask = pytest.importorskip("flask")
fl = pytest.importorskip("flask_login")
sync_api = pytest.importorskip("playwright.sync_api")

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 12, 9, 18, 0, tzinfo=dh.VN_TZ)
SCHEMA = """
CREATE TABLE dns_pools(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, source_group TEXT, dns_family TEXT, created_at TEXT);
CREATE TABLE servers(id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE dns_pool_locals(pool_id INTEGER, local_code TEXT, active_slots INTEGER DEFAULT 1, PRIMARY KEY(pool_id, local_code));
CREATE TABLE dns_pool_handoffs(id INTEGER PRIMARY KEY AUTOINCREMENT, pool_id INTEGER, local_code TEXT, family TEXT,
  old_server_id INTEGER, new_server_id INTEGER, phase TEXT, trigger_reason TEXT, created_at TEXT, updated_at TEXT);
"""


def _t(day, hms):
    h, m, s = (int(x) for x in hms.split(":"))
    return datetime(2026, 12, day, h, m, s, tzinfo=dh.VN_TZ).astimezone(timezone.utc).isoformat()


def _ev(local, fam, old, new, day, hms, reason="IPV4_BLOCKED", phase="DONE"):
    return (1, local, fam, old, new, phase, reason, _t(day, hms), _t(day, hms))


ROWS = [
    # 09/12: one switch each in JP/A, SG/A, JP/AAAA and six unverified in HK/A.
    _ev("JP", "A", 1, 2, 9, "00:30:15"), _ev("HK", "A", 2, 4, 9, "06:10:00", "TRAFFIC_EXHAUSTED"),
    _ev("HK", "A", 4, 1, 9, "13:45:59", "OFFLINE"),
    _ev("SG", "A", 5, 6, 9, "08:00:00"), _ev("HK", "A", 6, 7, 9, "09:00:00", "MANUAL"),
    _ev("JP", "AAAA", 10, 11, 9, "10:00:00", "IPV6_BLOCKED"), _ev("HK", "A", 11, 14, 9, "11:00:00"),
    _ev("HK", "A", 8, 9, 9, "12:00:00"), _ev("HK", "A", 12, 13, 9, "15:00:00"),
    _ev("JP", "A", 4, 1, 9, "16:00:00", "OFFLINE", "ERROR"),
    # 08/12 and 05/12
    _ev("JP", "A", 3, 1, 8, "10:00:00"), _ev("JP", "A", 1, 2, 8, "12:00:00"),
    _ev("SG", "A", 5, 6, 5, "10:00:00"),
]


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    db = tmp_path_factory.mktemp("v99ui") / "relay.db"
    with closing(sqlite3.connect(db)) as c:
        c.executescript(SCHEMA)
        c.execute("INSERT INTO dns_pools(name,source_group,dns_family,created_at) VALUES(?,?,?,?)",
                  ("intd1.example.com", "Default", "A", "2026-01-01T00:00:00+00:00"))
        c.executemany("INSERT INTO servers(id,name) VALUES(?,?)", [(i, f"vps-{i:02d}") for i in range(1, 15)])
        c.executemany("INSERT INTO dns_pool_locals(pool_id,local_code) VALUES(1,?)", [("JP",), ("SG",), ("HK",)])
        c.executemany("""INSERT INTO dns_pool_handoffs(pool_id,local_code,family,old_server_id,new_server_id,
                         phase,trigger_reason,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)""", ROWS)
        c.commit()
    clock = pytest.MonkeyPatch()
    clock.setattr(dh, "vn_now", lambda: NOW)
    app = flask.Flask(__name__, static_folder=str(ROOT / "static"), static_url_path="/static")
    app.secret_key = "t"
    lm = fl.LoginManager(app)

    class User(fl.UserMixin):
        id = "admin"

    lm.user_loader(lambda _i: None)
    lm.request_loader(lambda _r: User())
    dh.register_routes(app, lambda: str(db))
    calls = []
    delays = {"9": 0.0}

    @app.before_request
    def _track():
        if flask.request.path.endswith("history-flows.json"):
            calls.append(flask.request.args.get("day"))
            time.sleep(delays.get(flask.request.args.get("day"), 0))

    @app.get("/")
    def index():
        css = "".join(f'<link rel="stylesheet" href="/static/{n}">' for n in ("v8.css", "v898.css", "theme-v89.css", "dns-history.css"))
        return (f"<!doctype html><html><head><meta charset=utf-8>{css}</head><body>"
                '<div class="dns-ui-page"><div class="domain-cell"><button class="dns-hist-open" data-pool-id="1" '
                'data-pool-name="intd1.example.com"><b>intd1.example.com</b></button></div></div>'
                '<script src="/static/dns-history.js"></script></body></html>')

    from werkzeug.serving import make_server
    srv = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield dict(url=f"http://127.0.0.1:{srv.server_port}/", calls=calls, delays=delays)
    finally:
        srv.shutdown()
        clock.undo()


@pytest.fixture
def page(site):
    with sync_api.sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(channel="chrome", headless=True)
        except Exception as e:  # no installed Chrome
            pytest.skip(f"Chrome unavailable: {e}")
        ctx = browser.new_context(viewport={"width": 1366, "height": 900})
        pg = ctx.new_page()
        pg.clock.set_fixed_time(datetime(2026, 12, 9, 11, 0, tzinfo=timezone.utc))
        errors = []
        pg.on("pageerror", lambda e: errors.append(str(e)))
        site["calls"].clear()
        site["delays"].clear()
        pg.goto(site["url"])
        pg.click(".dns-hist-open")
        pg.wait_for_selector(".dnsh-bar")
        pg.wait_for_selector(".dnsh-body:not(.is-loading)")
        yield pg, site, errors
        assert errors == []
        browser.close()


def _shot(pg, name):
    d = os.environ.get("RM_V99_SHOTS")
    if d:
        Path(d).mkdir(parents=True, exist_ok=True)
        pg.evaluate("(document.querySelector('.dnsh-flows')||document.querySelector('.dnsh-chart')).scrollIntoView({block:'start'})")
        pg.screenshot(path=str(Path(d) / name))


def _bar(pg, day):
    return pg.locator(f'.dnsh-bar[data-day="{day}"]')


def test_no_flow_request_until_a_bar_is_clicked(page):
    pg, site, _ = page
    assert site["calls"] == [] and pg.locator("#dnsh-flows").inner_html() == ""
    pg.select_option('[data-f=day]', "9")  # day filter dropdown only filters the log
    pg.wait_for_selector(".dnsh-body:not(.is-loading)")
    pg.click('.dnsh-day-btn[data-day="8"]')  # daily table button too
    pg.wait_for_selector(".dnsh-body:not(.is-loading)")
    assert site["calls"] == [] and pg.locator(".dnsh-flows").count() == 0


def test_click_bar_shows_flows_totals_and_expand_collapse(page):
    pg, site, _ = page
    _bar(pg, 9).click()
    pg.wait_for_selector(".dnsh-flow-summary")
    assert site["calls"] == ["9"]
    summary = pg.locator(".dnsh-flow-summary").inner_text()
    assert "Tổng 9 lần chuyển đổi" in summary and "3 trong 3 luồng" in summary and "6 chưa xác định" in summary
    assert "Khớp biểu đồ" in summary and pg.locator(".dnsh-flow-warn").count() == 0
    heads = pg.locator(".dnsh-flow-head")
    assert heads.count() == 4
    names = [h.locator(".dnsh-flow-name").inner_text() for h in heads.all()]
    assert names == ["Luồng 01", "Luồng 02", "Luồng 03", "Chưa xác định"]
    # first flow open by default; the rest collapsed
    assert [h.get_attribute("aria-expanded") for h in heads.all()] == ["true", "false", "false", "false"]
    first = pg.locator(".dnsh-flow").nth(0)
    assert first.locator(".dnsh-flow-count").inner_text().startswith("1 lần")
    rows = first.locator("tbody tr")
    assert rows.count() == 1
    assert "2026-12-09 00:30:15" in rows.nth(0).inner_text() and "vps-01" in rows.nth(0).inner_text()
    assert "vps-02" in rows.nth(0).inner_text() and "Bị chặn (China Check)" in rows.nth(0).inner_text()
    # IPv4 / IPv6 flows are labelled separately
    heads.nth(1).click()
    heads.nth(2).click()
    assert "IPv4 (A)" in heads.nth(1).inner_text() and "IPv6 (AAAA)" in heads.nth(2).inner_text()
    heads.nth(3).click()
    un = pg.locator(".dnsh-flow.is-unknown")
    assert un.locator("tbody tr").count() == 6 and "Chưa đủ dữ liệu" in un.inner_text()
    _shot(pg, "v99-desktop-flows-open.png")
    heads.nth(0).click()
    assert heads.nth(0).get_attribute("aria-expanded") == "false" and first.locator("tbody").count() == 0
    pg.click('[data-flow-all="open"]')
    assert all(h.get_attribute("aria-expanded") == "true" for h in pg.locator(".dnsh-flow-head").all())
    pg.click('[data-flow-all="close"]')
    assert all(h.get_attribute("aria-expanded") == "false" for h in pg.locator(".dnsh-flow-head").all())
    _shot(pg, "v99-desktop-flows-collapsed.png")
    assert site["calls"] == ["9"]  # toggling never re-queries


def test_keyboard_flow_toggle_keeps_focus_and_escape_closes_dialog(page):
    pg, _, _ = page
    _bar(pg, 9).click()
    pg.wait_for_selector(".dnsh-flow-summary")
    head = pg.locator(".dnsh-flow-head").nth(1)
    head.focus()
    pg.keyboard.press("Enter")
    assert head.get_attribute("aria-expanded") == "true"
    assert head.evaluate("(button) => button === document.activeElement")
    pg.keyboard.press("Escape")
    pg.wait_for_selector(".dnsh-dialog", state="hidden")
    assert pg.locator(".dns-hist-open").evaluate("(button) => button === document.activeElement")


def test_flows_survive_log_filters_and_clear_on_deselect(page):
    pg, site, _ = page
    _bar(pg, 9).click()
    pg.wait_for_selector(".dnsh-flow-summary")
    pg.select_option('[data-f=reason]', "offline")
    pg.wait_for_selector(".dnsh-body:not(.is-loading)")
    assert pg.locator(".dnsh-flow-summary").count() == 1 and site["calls"] == ["9"]
    assert pg.locator("#dnsh-event-log tbody tr").count() == 2  # existing log filter still works
    assert "dns-pools/1/history.csv" in pg.locator(".dnsh-csv").get_attribute("href")
    _bar(pg, 9).click()  # deselect -> panel gone, log unfiltered by day
    pg.wait_for_selector(".dnsh-body:not(.is-loading)")
    assert pg.locator(".dnsh-flows").count() == 0


def test_rapid_day_switching_keeps_only_the_last_day(page):
    pg, site, _ = page
    site["delays"]["9"] = 0.8
    _bar(pg, 9).click()
    _bar(pg, 8).click()
    pg.wait_for_selector(".dnsh-flow-summary")
    time.sleep(1.2)  # let the slow day-9 response arrive; it must be ignored
    assert "ngày 08/12/2026" in pg.locator(".dnsh-flows h4").inner_text()
    assert "Tổng 2 lần chuyển đổi" in pg.locator(".dnsh-flow-summary").inner_text()
    assert pg.locator(".dnsh-flow-name").all_inner_texts() == ["Chưa xác định"]
    # open / close / switch day repeatedly
    for _ in range(3):
        _bar(pg, 9).click()
        _bar(pg, 5).click()
        pg.click(".dnsh-close")
        pg.click(".dns-hist-open")
        pg.wait_for_selector(".dnsh-bar")
    assert pg.locator(".dnsh-flows").count() == 0
    _bar(pg, 5).click()
    pg.wait_for_selector(".dnsh-flow-summary")
    assert "Tổng 1 lần" in pg.locator(".dnsh-flow-summary").inner_text()


def test_loading_empty_and_error_states(page):
    pg, site, _ = page
    site["delays"]["8"] = 0.6
    _bar(pg, 8).click()
    pg.wait_for_selector(".dnsh-flows[aria-busy=true]")
    assert "Đang tải chi tiết luồng" in pg.locator(".dnsh-flows").inner_text()
    pg.wait_for_selector(".dnsh-flow-summary")
    _bar(pg, 3).click()  # day without data
    pg.wait_for_selector(".dnsh-flows .dnsh-empty-month")
    assert "Không có lần chuyển đổi VPS hoàn tất" in pg.locator(".dnsh-flows").inner_text()
    # server error stays inside the flow panel; the log keeps working; retry works
    state = {"fail": True}

    def handler(route):
        if state["fail"]:
            route.fulfill(status=500, content_type="application/json",
                          body='{"error":"flow_error","message":"Không phân tích được luồng chuyển đổi."}')
        else:
            route.continue_()

    pg.route("**/history-flows.json*", handler)
    _bar(pg, 9).click()
    pg.wait_for_selector(".dnsh-flows .dnsh-error")
    assert "Không phân tích được luồng" in pg.locator(".dnsh-flows .dnsh-error").inner_text()
    assert pg.locator(".dnsh-cards").count() == 1 and pg.locator("#dnsh-event-log tbody tr").count() >= 1
    state["fail"] = False
    pg.click('[data-act="flow-retry"]')
    pg.wait_for_selector(".dnsh-flow-summary")
    # network failure
    pg.unroute("**/history-flows.json*")
    pg.route("**/history-flows.json*", lambda r: r.abort())
    _bar(pg, 8).click()
    pg.wait_for_selector(".dnsh-flows .dnsh-error")
    assert "Mất kết nối" in pg.locator(".dnsh-flows .dnsh-error").inner_text()


def test_existing_ui_still_works(page):
    pg, site, _ = page
    assert pg.locator(".dnsh-cards .dnsh-card").count() == 4 and pg.locator(".dnsh-chart .dnsh-bar").count() == 31
    pg.select_option('[data-f=status]', "ERROR")
    pg.wait_for_selector(".dnsh-body:not(.is-loading)")
    assert pg.locator("#dnsh-event-log tbody tr").count() == 1
    pg.fill("[data-f=q]", "zzz-none")
    pg.wait_for_selector(".dnsh-empty, .ui-empty", timeout=3000)
    _shot(pg, "v99-desktop-month.png")


def test_limit_message_keeps_log_and_does_not_claim_chart_match(page, monkeypatch):
    pg, _, _ = page
    monkeypatch.setattr(dh, "MAX_FLOW_ROWS", 1)
    with pg.expect_response(lambda response: "history-flows.json" in response.url) as result:
        _bar(pg, 9).click()
    assert result.value.status == 422
    alert = pg.locator(".dnsh-flows [role=alert]")
    alert.wait_for()
    assert alert.inner_text() == dh.FLOW_LIMIT_MESSAGE
    assert pg.locator(".dnsh-flow-ok, .dnsh-flow-summary, [data-act=flow-retry]").count() == 0
    pg.wait_for_selector(".dnsh-body:not(.is-loading)")
    assert pg.locator("#dnsh-event-log tbody tr").count() == 10
    assert "day=9" in pg.locator(".dnsh-csv").get_attribute("href")
