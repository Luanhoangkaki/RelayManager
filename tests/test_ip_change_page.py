from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from test_china_display import panel  # isolated panel fixture


@pytest.mark.parametrize("task, result, family, hold, label, failed", [
    ("NEW_IP_BLOCKED", "OK", "A", False, "Lượt đổi trước đã kết thúc", False),
    ("NEW_IP_BLOCKED", "OK", "A", True, "Cần đối soát Auto", False),
    ("NEW_IP_BLOCKED", "BLOCKED", "A", False, "IPv4 mới bị chặn", True),
    ("NEW_IP_BLOCKED", "UNKNOWN", "A", False, "IPv4 mới bị chặn", True),
    ("NEW_IP_BLOCKED", "OK", "AAAA", False, "IPv4 mới bị chặn", True),
    ("NEEDS_VERIFICATION", "OK", "A", True, "Chờ xác minh IPv4", True),
])
def test_task_column_uses_current_ipv4_without_changing_task(panel, task, result, family, hold, label, failed):
    now = panel.utcnow()
    message = "Kiểm tra xác nhận IPv4 mới vẫn bị chặn." if task == "NEW_IP_BLOCKED" else "Chờ xác minh."
    with closing(panel.db()) as conn, conn:
        conn.execute("""UPDATE servers SET ip_change_status=?, ip_change_last_error=?, dns_family=?,
                     china_outbound_status=?, china_outbound_last_check=?, ip_change_outbound_ip=current_ip,
                     china_outbound_status_v6='OK', china_outbound_last_check_v6=?,
                     ip_change_idempotency_key='test-attempt' WHERE id=1""", (task, message, family, result, now, now))
        conn.execute("""INSERT INTO ip_change_history(server_id,mode,status,message,created_at)
                        VALUES (1,'manual',?,?,?)""", (task, message, now))
        if hold:
            row = conn.execute("SELECT * FROM servers WHERE id=1").fetchone()
            panel.ip_change_service._hold_auto(conn, row)

    page = panel.app.test_client().get("/ip-change")
    assert page.status_code == 200
    cell = page.text.split('<td data-label="Tác vụ">', 1)[1].split('</td>', 1)[0]
    assert f">{label}</span>" in cell
    assert (message in cell) == failed
    facets = page.text.split('data-facets="', 1)[1].split('"', 1)[0].split()
    assert ("failed" in facets) == failed
    assert f'data-kpi="failed">{int(failed)}</b>' in page.text
    with closing(panel.db()) as conn:
        assert tuple(conn.execute("SELECT ip_change_status, ip_change_last_error FROM servers WHERE id=1").fetchone()) == (task, message)
        assert [tuple(r) for r in conn.execute("SELECT status, message FROM ip_change_history")] == [(task, message)]
        assert bool(panel.ip_change_service.auto_hold(conn, 1)) == hold


def test_management_page_filters_history_and_themes(panel):
    playwright = pytest.importorskip("playwright.sync_api")
    panel.app.static_folder = str(Path(__file__).resolve().parents[1] / "static")
    token = "fixture-private-token"
    now = panel.utcnow()
    with closing(panel.db()) as conn, conn:
        conn.execute("""UPDATE servers SET local_code='SG', ip_change_provider='lala.gg',
                     ip_change_token_enc=?, ip_change_token_issued_on=?, ip_change_token_expires_at=?, ip_change_auto_enabled=1,
                     china_outbound_status='BLOCKED', china_outbound_last_check=?, ip_change_outbound_ip=current_ip,
                     ip_change_status='NEEDS_VERIFICATION', ip_change_idempotency_key='fixture-attempt',
                     ip_change_last_request_at=?, ip_change_blocked_ip=current_ip,
                     ip_change_last_error='Provider báo xung đột. [Chẩn đoán: conflict, HTTP 409, provider_code=job_in_progress]'""",
                     (panel.encrypt_text(token), date.today().isoformat(),
                      (datetime.now(timezone.utc) + timedelta(days=90)).isoformat(), now, now))
        conn.execute("""INSERT INTO servers (server_uuid,name,created_at,updated_at,ip_change_status)
                     VALUES ('second','Second',?,?,'POLLING')""", (now, now))
    client = panel.app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = "admin"
    errors, calls = [], []

    def serve(route):
        url = urlsplit(route.request.url)
        if url.hostname != "fixture.test":
            return route.abort()
        assert route.request.method == "GET"
        calls.append(url.path)
        response = client.get(url.path + ("?" + url.query if url.query else ""))
        route.fulfill(status=response.status_code, content_type=response.content_type, body=response.data)

    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("TEST_CHROMIUM"))
        page = browser.new_page(viewport={"width": 1440, "height": 960})
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route("**/*", serve)
        page.goto("http://fixture.test/ip-change")
        row = page.locator("#ip-vps-1")
        visible = page.locator(".ip-api-row:visible")
        assert token not in page.content()
        assert page.locator(".ip-api-hero").bounding_box()["height"] == pytest.approx(97, abs=2)
        assert page.locator(".ip-api-table thead th").count() == 9
        assert row.locator(".ip-api-auto-count").inner_text() == "0/6"
        assert not page.locator(".ip-api-segments").count()
        assert row.locator(".ip-api-expiry [title]").inner_text().endswith(" ngày")
        assert row.locator(".ip-api-warning").inner_text() == "HTTP 409 · job_in_progress"

        before = len(calls)
        for key, expected in (("assigned", "Test"), ("auto", "Test"), ("changing", "Second"),
                              ("blocked", "Test"), ("failed", "Test")):
            page.locator(f'[data-filter-kpi="{key}"]').click()
            assert page.locator(f'[data-kpi="{key}"]').inner_text() == "1"
            assert visible.count() == 1 and visible.get_attribute("data-name") == expected
        page.locator("#ip-api-search").fill("Second")
        assert visible.count() == 0
        page.locator("#ip-api-search").fill("")
        page.locator('[data-filter-kpi="total"]').click()
        assert visible.count() == 2
        page.locator("#ip-api-local").select_option("SG")
        page.locator("#ip-api-pick-all").check()
        assert visible.count() == 1 and page.locator('[data-assign="selected"]').is_enabled()
        assert len(calls) == before

        row.locator("[data-configure]").click()
        password = page.locator('#ip-api-config input[name="ip_change_token"]')
        playwright.expect(password).to_have_value(token)
        assert password.get_attribute("type") == "password"
        page.evaluate("""Object.defineProperty(navigator, 'clipboard', {value: {
            writeText: async value => { window.copiedToken = value }
        }})""")
        page.locator('#ip-api-config [data-copy-input]').click()
        assert page.evaluate("window.copiedToken") == token
        page.keyboard.press("Escape")
        page.locator('[data-assign="bulk"]').click()
        entries = page.locator(".ip-api-assignment-row")
        assert entries.count() == 2
        for index, value in enumerate(("first-token", "second-token")):
            entries.nth(index).locator('input[type="password"]').fill(value)
            entries.nth(index).locator('[data-copy-input]').click()
            assert page.evaluate("window.copiedToken") == value
        page.keyboard.press("Escape")
        row.locator("[data-open-history]").click()
        history = page.locator("#ip-history-1")
        assert history.locator('form[action$="/recovery"]').is_visible()
        assert not row.locator('form[action$="/recovery"]').count()
        playwright.expect(history.locator(".ip-api-history-stats")).to_contain_text("Auto")
        assert calls.count("/servers/1/ip-change/history") == 1
        assert not errors
        for dark in (False, True):
            page.evaluate("dark => document.body.classList.toggle('dark', dark)", dark)
            assert row.locator("[data-china-status=BLOCKED]").is_visible()
            assert row.locator("[data-history]").is_visible()
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.locator(".ip-api-table-wrap").evaluate("el => el.clientWidth < el.scrollWidth")
        with closing(panel.db()) as conn, conn:
            conn.execute("UPDATE servers SET current_ip='192.0.2.25', previous_ip=current_ip WHERE id=1")
        assert page.locator('[data-kpi="blocked"]').inner_text() == "1"
        loads = calls.count("/ip-change")
        page.locator(".ip-api-button.refresh").click()
        playwright.expect(row.locator(".ip-api-address")).to_have_text("192.0.2.25")
        assert calls.count("/ip-change") == loads + 1
        assert row.locator("[data-china-status]").inner_text() == "UNKNOWN"
        assert page.locator('[data-kpi="blocked"]').inner_text() == "0"
        before = len(calls)
        page.locator('[data-filter-kpi="blocked"]').click()
        assert visible.count() == 0 and len(calls) == before
        browser.close()
