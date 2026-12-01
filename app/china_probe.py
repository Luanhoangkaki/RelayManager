"""Source of the existing relay-china-probe installed by the Panel."""

import ipaddress
import json
import socket
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from threading import Thread

AUTO_CONFIG = Path("/opt/relay-china-probe/ip-change-auto.json")
AUTO_TARGETS = "/api/v1/ip-change/mainland-targets"
AUTO_REPORT = "/api/v1/ip-change/mainland-report"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, file, code, message, headers, url):
        return None


auto_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())


def api(manager_url, token, path, payload=None, *, auto=False):
    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(manager_url + path, data=data, headers=headers)
    open_request = auto_opener.open if auto else urllib.request.urlopen
    with open_request(req, timeout=15) as response:
        return json.loads(response.read().decode())


def tcp_check(ip, port, timeout=4):
    start = time.time()
    try:
        with socket.create_connection((ip, int(port)), timeout=timeout):
            return True, int((time.time() - start) * 1000), "tcp_ok"
    except Exception as e:
        return False, None, str(e)[:160]


def check_target(target):
    ip = target["ip"]
    ports = target.get("ports") or []
    mode = target.get("mode", "auto")
    notes = []
    for port in ports:
        ok, latency, note = tcp_check(ip, port)
        if ok:
            return {
                "server_uuid": target["server_uuid"],
                "reachable": True,
                "latency_ms": latency,
                "selected_port": int(port),
                "no_port_confirmed": False,
                "note": f"{mode} port {port} ok",
            }
        notes.append(f"{port}:{note}")
    return {
        "server_uuid": target["server_uuid"],
        "reachable": False,
        "latency_ms": None,
        "selected_port": None,
        "no_port_confirmed": True if mode == "auto" else False,
        "note": ("; ".join(notes))[:280],
    }


def legacy_cycle(manager_url, token):
    result = api(manager_url, token, "/api/v1/probe/targets")
    if result.get("enabled"):
        targets = result.get("targets", [])
        with ThreadPoolExecutor(max_workers=min(20, max(1, len(targets)))) as pool:
            futures = [pool.submit(check_target, target) for target in targets]
            for future in as_completed(futures):
                try:
                    api(manager_url, token, "/api/v1/probe/report", future.result())
                except Exception:
                    pass


def valid_port(port):
    return type(port) is int and 1 <= port <= 65535


def public_ipv4(value):
    address = ipaddress.IPv4Address(value)
    if not isinstance(value, str) or not address.is_global or address.is_multicast:
        raise ValueError("public IPv4 required")
    return str(address)


def auto_config(legacy_token):
    try:
        data = json.loads(AUTO_CONFIG.read_text(encoding="utf-8"))
        token = data["token"]
        control = public_ipv4(data["mainland_control_ipv4"])
        control_port = data["mainland_control_port"]
        reference = data["reference_socks5_port"]
        if (not isinstance(token, str) or not token.strip() or token == legacy_token
                or not valid_port(control_port) or not valid_port(reference)):
            return None
        return token, (control, control_port), reference
    except (OSError, KeyError, TypeError, ValueError):
        return None


def tcp_ipv4(ip, port):
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as conn:
            conn.settimeout(4)
            conn.connect((ip, port))
        return "OK"
    except TimeoutError:
        return "TIMEOUT"
    except OSError:
        return "ERROR"


def _receive(conn, size):
    data = bytearray()
    while len(data) < size:
        part = conn.recv(size - len(data))
        if not part:
            raise OSError("truncated SOCKS5 reply")
        data.extend(part)
    return bytes(data)


def reference_ipv4(ip, port, socks_port):
    """Use the operator's loopback SOCKS5 route to the outside vantage point."""
    try:
        with socket.create_connection(("127.0.0.1", socks_port), timeout=4) as conn:
            conn.sendall(b"\x05\x01\x00")
            if _receive(conn, 2) != b"\x05\x00":
                return False
            conn.sendall(b"\x05\x01\x00\x01" + socket.inet_aton(ip) + port.to_bytes(2, "big"))
            reply = _receive(conn, 4)
            if reply[:3] != b"\x05\x00\x00":
                return False
            lengths = {1: 4, 4: 16}
            if reply[3] == 3:
                length = _receive(conn, 1)[0]
            elif reply[3] in lengths:
                length = lengths[reply[3]]
            else:
                return False
            _receive(conn, length + 2)
            return True
    except OSError:
        return False


def check_auto_target(target, control, socks_port, healthy):
    ip = public_ipv4(target["ipv4"])
    ports = [port for port in target["ports"] if valid_port(port)]
    if not ports:
        raise ValueError("missing target port")
    report = dict(
        server_uuid=target["server_uuid"], ipv4=ip, port=ports[0], result="UNKNOWN",
        observed_at=datetime.now(timezone.utc).isoformat(), method="tcp_ipv4",
        mainland_control_ok=healthy and control[0] != ip, reference_ipv4_ok=False,
    )
    if not report["mainland_control_ok"]:
        return report

    for port in ports:
        report.update(port=port, reference_ipv4_ok=False)
        direct = tcp_ipv4(ip, port)
        if direct == "OK":
            report.update(result="OK", reference_ipv4_ok=reference_ipv4(ip, port, socks_port))
            break
        if direct == "TIMEOUT" and reference_ipv4(ip, port, socks_port):
            repeated = tcp_ipv4(ip, port)
            report["reference_ipv4_ok"] = True
            if repeated == "OK":
                report["result"] = "OK"
                break
            if repeated == "TIMEOUT":
                report["result"] = "BLOCKED"
                break

    # Controls must remain reachable through the mainland route after the check.
    report["mainland_control_ok"] = tcp_ipv4(*control) == "OK"
    if not report["mainland_control_ok"]:
        report["result"] = "UNKNOWN"
    return report


def auto_cycle(manager_url, legacy_token):
    settings = auto_config(legacy_token)
    if not settings or urllib.parse.urlsplit(manager_url).scheme != "https":
        return
    token, control, reference = settings
    targets = api(manager_url, token, AUTO_TARGETS, auto=True).get("targets", [])
    healthy = bool(targets) and tcp_ipv4(*control) == "OK"
    with ThreadPoolExecutor(max_workers=min(4, max(1, len(targets)))) as pool:
        futures = [pool.submit(check_auto_target, target, control, reference, healthy) for target in targets]
        for future in as_completed(futures):
            try:
                api(manager_url, token, AUTO_REPORT, future.result(), auto=True)
            except (OSError, ValueError, TypeError, KeyError):
                pass


def run_loop(cycle, manager_url, token):
    while True:
        started = time.monotonic()
        try:
            cycle(manager_url, token)
        except Exception:
            # Both channels keep their cadence after transient failures.
            pass
        time.sleep(max(5, 30 - (time.monotonic() - started)))


if __name__ == "__main__":
    Thread(target=run_loop, args=(auto_cycle, MANAGER_URL, TOKEN), name="ip-change-probe", daemon=True).start()
    run_loop(legacy_cycle, MANAGER_URL, TOKEN)
