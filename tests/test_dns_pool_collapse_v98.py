"""v8.9.9.98 — DNS Pool "Thao tác": closed by default, closes after a successful save,
stays open after a failed save. Real app/main.py + templates on an isolated SQLite fixture."""
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit, parse_qs
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "preview/v90-codex"))
from staging_runtime import load_panel, prepare_runtime, seed_server  # noqa: E402
from app import ip_change_service as service  # noqa: E402

POOLS = ("intd1.example.com", "intd2.example.com")


def _form(name, note="", **extra):
    data = {"name": name, "source_group": "Default", "ttl": "60", "traffic_limit_gb": "2000",
            "dns_family": "A", "note": note, "locals": "SG", "slots_SG": "1", "cf_domain_id": ""}
    data.update(extra)
    return data


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "wake_worker", lambda *a, **k: None)
    password = prepare_runtime(tmp_path)
    panel = load_panel(tmp_path)
    seed_server(panel, "Relay SG 01", "203.0.113.11", local="SG")
    with closing(panel.db()) as conn, conn:
        conn.execute("INSERT OR IGNORE INTO vps_groups(name) VALUES('Default')")
    client = panel.app.test_client()
    client.post("/login", data={"username": "admin", "password": password})
    for name in POOLS:
        assert client.post("/dns-pools", data=_form(name)).status_code == 302
    with closing(panel.db()) as conn:
        ids = {r["name"]: r["id"] for r in conn.execute("SELECT id,name FROM dns_pools")}
    assert set(ids) == set(POOLS)
    return panel, client, ids


def _pool(panel, pid):
    with closing(panel.db()) as conn:
        row = dict(conn.execute("SELECT * FROM dns_pools WHERE id=?", (pid,)).fetchone())
        row["locals"] = sorted((r[0], r[1]) for r in conn.execute(
            "SELECT local_code,active_slots FROM dns_pool_locals WHERE pool_id=?", (pid,)))
    return row


def _flashes(client):
    with client.session_transaction() as session:
        return [message for _, message in session.get("_flashes", [])]


def _target(response):
    parts = urlsplit(response.headers["Location"])
    return parts.path, parse_qs(parts.query)


def test_default_collapsed_and_query_opens_only_once(env):
    _, client, ids = env
    a = ids[POOLS[0]]
    page = client.get("/dns-pools").text
    assert 'class="pool-detail-row"' not in page
    assert f'href="/dns-pools?pool={a}" aria-expanded="false"' in page
    opened = client.get(f"/dns-pools?pool={a}").text
    assert opened.count('class="pool-detail-row"') == 1 and f'data-detail-for="{a}"' in opened
    assert 'href="/dns-pools" aria-expanded="true"' in opened
    # The browser strips ?pool= right after opening, so F5 / Ctrl+F5 reload collapsed,
    # and a bfcache restore of an open page is replaced by a fresh, collapsed load.
    assert "u.searchParams.delete('pool')" in opened and "history.replaceState" in opened
    assert "e.persisted" in opened and "location.replace(location.pathname)" in opened
    assert 'class="pool-detail-row"' not in client.get("/dns-pools?pool=999999").text


def test_successful_save_redirects_collapsed(env):
    panel, client, ids = env
    a = ids[POOLS[0]]
    before = _pool(panel, a)
    response = client.post(f"/dns-pools/{a}/edit", data=_form(POOLS[0], note="saved-v98"))
    assert response.status_code == 302
    assert _target(response) == ("/dns-pools", {})
    after = _pool(panel, a)
    assert after["note"] == "saved-v98"
    for key in ("name", "control_enabled", "rotation_enabled", "dns_family", "source_group", "locals"):
        assert after[key] == before[key], key
    assert any("Đã cập nhật DNS Pool" in m for m in _flashes(client))
    page = client.get("/dns-pools").text
    assert 'class="pool-detail-row"' not in page


def test_failed_save_keeps_pool_open_without_writing(env):
    panel, client, ids = env
    a = ids[POOLS[0]]
    before = _pool(panel, a)
    response = client.post(f"/dns-pools/{a}/edit", data=_form(POOLS[1], note="draft-fail"))
    assert response.status_code == 302
    assert _target(response) == ("/dns-pools", {"pool": [str(a)]})
    assert _pool(panel, a) == before  # rolled back: name, note and Locals untouched
    assert "Hostname DNS Pool đã được Pool khác sử dụng." in _flashes(client)
    page = client.get(response.headers["Location"]).text
    assert f'data-detail-for="{a}"' in page


def test_controller_on_rejects_edit_and_keeps_pool_open(env):
    panel, client, ids = env
    a = ids[POOLS[0]]
    with closing(panel.db()) as conn, conn:
        conn.execute("UPDATE dns_pools SET control_enabled=1 WHERE id=?", (a,))
    before = _pool(panel, a)
    response = client.post(f"/dns-pools/{a}/edit", data=_form(POOLS[0], note="blocked"))
    assert _target(response) == ("/dns-pools", {"pool": [str(a)]})
    assert _pool(panel, a) == before and before["control_enabled"] == 1
