"""Run the installed Agent's measurement code against mocked network checks."""
import ast
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
import errno
import hashlib
import ipaddress
import json
from pathlib import Path
import socket
import subprocess
import sys
from threading import Event
import time
from types import SimpleNamespace

import pytest

from staging_runtime import mock_response
from test_china_display import panel, update
from test_dns_autolock import add_server, assign, make_pool, read_auto_lock, records
from test_ip_change_service import scenario


TARGETS = [{"ip": "198.51.100.10", "port": 443}, {"ip": "198.51.100.11", "port": 80}]
DIRECT_IP = "44.80.1.1"
AUTH = {"Authorization": "Bearer agent"}


@pytest.fixture
def agent_code():
    main = (Path(__file__).resolve().parents[1] / "app/main.py").read_text(encoding="utf-8")
    source = main.split("cat > /opt/relay-agent/agent.py <<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    tree = ast.parse(source)
    keep = {"direct_source", "icmp_route_source", "icmp_check", "tcp_check", "check_one_target", "china_outbound_round"}
    tree.body = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in keep]
    env = dict(datetime=datetime, timezone=timezone, errno=errno, ipaddress=ipaddress, json=json,
               socket=socket, subprocess=subprocess, time=time)
    exec(compile(tree, "<relay-agent measurements>", "exec"), env)
    return env


@pytest.mark.parametrize("mode,expected", [("tcp", ["tcp"] * 2), ("icmp", ["icmp"] * 2),
                                          ("auto", ["icmp", "tcp"] * 2)])
def test_same_network_attempts_and_destination_with_or_without_metadata(agent_code, mode, expected):
    attempts = []
    source = DIRECT_IP

    class FakeSocket:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def settimeout(self, timeout): assert timeout == 3
        def getsockname(self): return source, 30000
        def connect(self, dest):
            attempts.append(("tcp", *dest))
            raise TimeoutError("timed out")

    def create_connection(dest, timeout):
        assert timeout == 3
        return FakeSocket().connect(dest)

    def run(args, **kwargs):
        if args[0] == "ip":
            return SimpleNamespace(stdout=json.dumps([{"prefsrc": source}]))
        assert args[:7] == ["ping", "-4", "-n", "-c", "1", "-W", "3"]
        if "-I" in args:
            assert args[7:-1] == ["-I", DIRECT_IP]
        attempts.append(("icmp", args[-1]))
        return SimpleNamespace(returncode=1)

    agent_code["socket"] = SimpleNamespace(
        create_connection=create_connection, socket=lambda *args: FakeSocket(),
        SOCK_STREAM=socket.SOCK_STREAM, AI_NUMERICHOST=socket.AI_NUMERICHOST,
        getaddrinfo=lambda ip, port, *args: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))])
    agent_code["subprocess"] = SimpleNamespace(run=run, DEVNULL=subprocess.DEVNULL,
                                               SubprocessError=subprocess.SubprocessError)
    round_check = agent_code["china_outbound_round"]
    legacy, _ = round_check(TARGETS, "", 3, mode, None)
    old_attempts = attempts.copy()
    attempts.clear()
    modern, _ = round_check(TARGETS, "", 3, mode, {"ip": DIRECT_IP, "epoch": "current-generation"})
    assert attempts == old_attempts
    assert [a[0] for a in attempts] == expected
    assert all(modern[key] == value for key, value in legacy.items())
    assert not modern["reachable"]
    assert modern["tested_ip"] == DIRECT_IP and modern["address_epoch"] == "current-generation"
    assert datetime.fromisoformat(modern["started_at"]) <= datetime.fromisoformat(modern["observed_at"])

    # A private source or a path using another address remains a legacy status observation.
    source = "10.0.0.5"
    fallback, _ = round_check(TARGETS, "", 3, mode, {"ip": DIRECT_IP, "epoch": "current-generation"})
    assert fallback == legacy


def test_payload_omits_metadata_for_mixed_sources_or_clock_jump(agent_code):
    def mixed(ip, port, timeout, mode, expected):
        return (False, None, "timeout", DIRECT_IP if port == 443 else "44.80.1.2"), "tcp"

    agent_code["check_one_target"] = mixed
    run = agent_code["china_outbound_round"]
    binding = {"ip": DIRECT_IP, "epoch": ""}
    assert "tested_ip" not in run(TARGETS, "", 3, "tcp", binding)[0]
    times = iter((100.0, 110.0))
    monotonic = iter((5.0, 5.1))
    agent_code["time"] = SimpleNamespace(time=lambda: next(times), monotonic=lambda: next(monotonic))
    assert "tested_ip" not in run(TARGETS[:1], "", 3, "tcp", binding)[0]


def post_round(panel, uuid, metadata, headers=AUTH, family="ipv4"):
    return panel.app.test_client().post("/api/v1/china-target/report", headers=headers,
        json=dict(metadata, server_uuid=uuid, family=family))


def test_new_reports_keep_legacy_hysteresis_and_require_each_verified_round(panel, records):
    update(panel, current_ip=DIRECT_IP, agent_token_hash=hashlib.sha256(b"agent").hexdigest())
    panel.load_settings().update(china_target_fail_threshold=2, china_target_pool_v4="198.51.100.10")
    make_pool(panel)
    assign(panel, records(panel), 1)
    with closing(panel.db()) as conn, conn:
        panel._china_reset_address_evidence(conn, 1, "A", panel.utcnow())
    config = panel.app.test_client().get("/api/v1/china-target/config?server_uuid=test", headers=AUTH).json
    binding = config["outbound_evidence"]["ipv4"]
    assert binding["ip"] == DIRECT_IP and binding["epoch"]
    assert post_round(panel,"test", {"reachable":False}).json["status"] == "SUSPECT"
    assert post_round(panel,"test", {"reachable":False}).json["status"] == "BLOCKED"

    start = panel.utcnow()
    sample = dict(reachable=False, tested_ip=DIRECT_IP, address_epoch=binding["epoch"],
                  started_at=start, observed_at=panel.utcnow())
    assert post_round(panel, "test", dict(sample, address_epoch="old-generation")).status_code == 409
    obsolete = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
    assert post_round(panel, "test", dict(sample, started_at=obsolete)).status_code == 409
    assert post_round(panel, "test", sample).json["status"] == "BLOCKED"
    assert post_round(panel, "test", sample).json["reason"] == "measurement_already_processed"
    with closing(panel.db()) as conn:
        row = conn.execute(panel._CHINA_DISPLAY_SELECT + " WHERE servers.id=1").fetchone()
        now = datetime.now(timezone.utc)
        assert panel._china_display_sample(row, "A", "outbound", panel.load_settings(), now) == "UNKNOWN"
        assert panel._vps_china_display(row, panel.load_settings(), now)["china_blocked"]
    panel.dns_pool_controller_cycle(frozen=True)
    assert read_auto_lock(panel) == ([], None)
    second = dict(sample, started_at=panel.utcnow(), observed_at=panel.utcnow())
    assert post_round(panel, "test", second).json["status"] == "BLOCKED"
    panel.dns_pool_controller_cycle(frozen=True)
    assert [entry["ip"] for entry in read_auto_lock(panel)[0]] == [DIRECT_IP]


def test_ipv6_uses_its_own_generation_and_pool(panel, records):
    ip = "2606:4700:abcd::5"
    update(panel, dns_family="AAAA", current_ipv6=ip, agent_token_hash=hashlib.sha256(b"agent").hexdigest())
    panel.load_settings().update(china_target_fail_threshold=1, china_target_pool_v6="2001:db8::80")
    make_pool(panel, family="AAAA")
    assign(panel, records(panel), 1, family="AAAA")
    with closing(panel.db()) as conn, conn:
        panel._china_reset_address_evidence(conn, 1, "AAAA", panel.utcnow())
    config = panel.app.test_client().get("/api/v1/china-target/config?server_uuid=test", headers=AUTH).json
    binding = config["outbound_evidence"]["ipv6"]
    sample = dict(reachable=False, tested_ip=ip, address_epoch=binding["epoch"],
                  started_at=panel.utcnow(), observed_at=panel.utcnow())
    assert binding["ip"] == ip and "ipv4" not in config["outbound_evidence"]
    assert post_round(panel, "test", sample, family="ipv6").json["status"] == "BLOCKED"
    panel.dns_pool_controller_cycle(frozen=True)
    assert [(e["fam"], e["ip"]) for e in read_auto_lock(panel)[0]] == [("AAAA", ip)]


def test_outbound_only_62_vps_24_blocked_with_heartbeat_dns_rotation_and_auto_ip(scenario, records, agent_code, monkeypatch):
    s = scenario
    p = s.panel
    settings = dict(china_probe_enabled=False, china_target_pool_enabled=True, china_target_mode="auto",
                    china_target_pool_v4="198.51.100.10\n198.51.100.11|80", china_target_fail_threshold=6)
    p.save_settings(settings)
    assert s.id == 1
    s.update("current_ip=?", DIRECT_IP)
    s.heartbeat(ip=DIRECT_IP, traffic_raw_bytes=100)
    s.update("ip_change_ip_since=?", (datetime.now(timezone.utc) - timedelta(minutes=8)).isoformat())
    s.configure(token=s.token, auto=True)
    if sys.platform == "win32":
        monkeypatch.setattr(p, "_proc_start_ticks", lambda pid: str(pid))
        monkeypatch.setattr(p, "_pid_alive", lambda pid: pid == p.os.getpid())
    dns = records(p)
    make_pool(p)
    make_pool(p, 2)
    for sid in range(2, 63):
        add_server(p,sid,f"44.80.1.{sid}")
    for sid in (1, 2, 3, 4, 25):
        assign(p,dns,sid)
    for sid in (5, 6, 7, 26):
        assign(p,dns,sid,2)
    with closing(p.db()) as conn, conn:
        conn.execute("UPDATE dns_pool_locals SET active_slots=CASE WHEN pool_id=1 THEN 5 ELSE 4 END")

    clients = {}
    for sid in range(1, 63):
        uuid, headers = (s.uuid, {"Authorization": "Bearer " + s.agent_token}) if sid == 1 else (f"test-{sid}",AUTH)
        cfg = p.app.test_client().get("/api/v1/china-target/config", query_string={"server_uuid":uuid},headers=headers).json
        clients[sid] = (uuid, headers, cfg["outbound_evidence"]["ipv4"])

    def send(sid):
        uuid, headers, binding = clients[sid]
        agent_code["check_one_target"] = lambda *_: ((sid > 24, None, "mock", binding["ip"]), "tcp")
        payload, _ = agent_code["china_outbound_round"](TARGETS, "", 3,"auto",binding)
        return post_round(p,uuid,payload,headers), payload

    for _ in range(5):
        for sid in range(1, 63):
            response,_ = send(sid)
            assert response.json["status"] == ("SUSPECT" if sid <= 24 else "OK")
    for sid in range(1, 63):
        if sid != 4:
            assert send(sid)[0].json["status"] == ("BLOCKED" if sid <= 24 else "OK")

    p.dns_pool_controller_cycle(frozen=True)
    assert [e["ip"] for e in read_auto_lock(p)[0]] == ["44.80.1.1","44.80.1.2","44.80.1.3"]
    assert len(read_auto_lock(p,2)[0]) == 3 and read_auto_lock(p,2)[1] is None

    with closing(p.db()) as conn, conn:
        conn.execute("""INSERT INTO dns_pool_handoffs(pool_id,local_code,family,old_server_id,new_server_id,phase)
            VALUES(1,'SG','A',1,25,'REMOVING')""")
    lookup_started, resume_lookup = Event(), Event()
    get = p.cloudflare_get_record_state

    def lookup(cfg,zone,rid):
        if rid == "record-1" and not lookup_started.is_set():
            lookup_started.set()
            assert resume_lookup.wait(12)
        return get(cfg,zone,rid)

    monkeypatch.setattr(p,"cloudflare_get_record_state",lookup)
    with ThreadPoolExecutor(max_workers=2) as executor:
        rotation = executor.submit(p.dns_pool_controller_cycle)
        try:
            assert lookup_started.wait(12)
            response,payload = send(4)
            assert response.json["status"] == "BLOCKED"
            assert post_round(p,"test-4",payload).json["reason"] == "measurement_already_processed"
            with closing(p.db()) as conn:
                assert conn.execute("SELECT COUNT(*) FROM servers WHERE china_outbound_status='BLOCKED'").fetchone()[0] == 24
            # Heartbeat changes the newly proven IP before the controller can
            # count it. The pending journal still identifies its old DNS record.
            changed = p.app.test_client().post("/api/v1/heartbeat", headers=AUTH,
                json=dict(server_uuid="test-4",ip="44.80.1.104"))
            assert changed.json["ip_changed"]
            assert post_round(p,"test-4",payload).status_code == 409
            assert executor.submit(s.run).result(12) == "PENDING"
            assert not s.calls and not s.row()["ip_change_last_request_at"]
        finally:
            resume_lookup.set()
        rotation.result(12)
    expected = ["44.80.1.1","44.80.1.2","44.80.1.3","44.80.1.4"]
    events, lock = read_auto_lock(p)
    assert [entry["ip"] for entry in events] == expected and lock["count"] == 4
    assert read_auto_lock(p,2)[1] is None and "record-1" in dns

    def provider():
        assert [entry["ip"] for entry in read_auto_lock(p)[0]] == expected
        return mock_response(202,{"ok":True,"job":"outbound-verified"})

    s.responses.append(provider)
    assert s.run() == "POLLING"
    assert [call[0] for call in s.calls] == ["POST"]
    with closing(p.db()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM servers WHERE china_status='UNKNOWN' AND china_last_check IS NULL").fetchone()[0] == 62
        assert conn.execute("SELECT COUNT(*) FROM servers WHERE china_outbound_status='BLOCKED'").fetchone()[0] == 23
        assert conn.execute("SELECT COUNT(*) FROM settings WHERE key LIKE 'china_check_v102:%:outbound'").fetchone()[0] == 61
        assert [r[0] for r in conn.execute("SELECT control_enabled FROM dns_pools ORDER BY id")] == [0,1]
