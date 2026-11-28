"""Read-only VPS Web Panel resource snapshots.

The collector is request-driven: it starts no worker and never persists data.
A short process-local cache coalesces simultaneous dashboard requests.
"""
from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

CACHE_TTL = 2.0
SERVICES = {
    "panel": ("Panel", "relay-manager.service"),
    "monitor": ("Monitor", "relay-monitor.service"),
    "worker": ("Worker", "relay-remote-worker.service"),
    "updater": ("Update Daemon", "relay-updater.service"),
}
_lock = threading.Lock()
_cache = {"at": 0.0, "value": None}
_previous = {"cpu": None, "net": None, "services": {}}


def _na():
    return None


def _read_meminfo():
    values = {}
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            key, value = line.split(":", 1)
            parts = value.strip().split()
            if parts:
                values[key] = int(parts[0]) * (1024 if len(parts) > 1 and parts[1] == "kB" else 1)
    except (OSError, ValueError):
        return {}
    return values


def _cpu_sample():
    try:
        fields = Path("/proc/stat").read_text(encoding="utf-8").splitlines()[0].split()
        if fields[0] != "cpu":
            return None
        nums = [int(x) for x in fields[1:]]
        return sum(nums), nums[3] + (nums[4] if len(nums) > 4 else 0)
    except (OSError, ValueError, IndexError):
        return None


def _network_sample():
    rx = tx = 0
    seen = False
    try:
        for line in Path("/proc/net/dev").read_text(encoding="utf-8").splitlines():
            if ":" not in line:
                continue
            name, raw = line.split(":", 1)
            if name.strip() == "lo":
                continue
            fields = raw.split()
            if len(fields) >= 9:
                rx += int(fields[0]); tx += int(fields[8]); seen = True
    except (OSError, ValueError):
        return None
    return (rx, tx) if seen else None


def _systemd_all(units):
    """One systemctl call for all four units (cheaper than one call per unit)."""
    if platform.system() != "Linux":
        return {}
    try:
        result = subprocess.run(
            ["systemctl", "show", "--property=Id,MainPID,ActiveState", *units],
            capture_output=True, text=True, timeout=1.2, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    info = {}
    block = {}

    def flush():
        unit = block.get("Id", "").strip()
        if not unit:
            return
        raw_pid = block.get("MainPID", "").strip()
        info[unit] = {
            "pid": int(raw_pid) if raw_pid.isdigit() and int(raw_pid) > 0 else None,
            "state": block.get("ActiveState", "").strip() or None,
        }

    for line in result.stdout.splitlines():
        if not line.strip():
            flush()
            block = {}
            continue
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        # systemctl normally emits Id first, but do not depend on property order.
        if key == "Id" and "Id" in block:
            flush()
            block = {}
        block[key] = value
    flush()
    return info


def _proc_stat(pid):
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        end = raw.rfind(")")
        fields = raw[end + 2:].split()
        # fields starts at field 3: state, ppid ... utime=field 14, rss=field 24.
        return int(fields[1]), int(fields[11]) + int(fields[12]), max(0, int(fields[21]))
    except (OSError, ValueError, IndexError):
        return None


def _all_children(root):
    pids = {root} if root else set()
    if not root:
        return pids
    changed = True
    while changed:
        changed = False
        try:
            candidates = (int(p.name) for p in Path("/proc").iterdir() if p.name.isdigit())
            for pid in candidates:
                stat = _proc_stat(pid)
                if stat and stat[0] in pids and pid not in pids:
                    pids.add(pid)
                    changed = True
        except OSError:
            break
    return pids


def _service_snapshot(now):
    result = {}
    current = {}
    hz = float(os.sysconf("SC_CLK_TCK")) if hasattr(os, "sysconf") else 100.0
    cores = max(1, os.cpu_count() or 1)
    units = _systemd_all([unit for _name, unit in SERVICES.values()])
    for key, (name, unit) in SERVICES.items():
        meta = units.get(unit) or {}
        main_pid, state = meta.get("pid"), meta.get("state")
        pids = _all_children(main_pid)
        cpu_ticks = 0
        rss_pages = 0
        for pid in pids:
            stat = _proc_stat(pid)
            if stat:
                cpu_ticks += stat[1]
                rss_pages += stat[2]
        current[key] = (cpu_ticks, rss_pages)
        old = _previous["services"].get(key)
        elapsed = now - old[2] if old else 0
        cpu = None
        if old and elapsed > 0 and cpu_ticks >= old[0]:
            cpu = round(min(100.0, max(0.0, (cpu_ticks - old[0]) / hz / elapsed / cores * 100)), 1)
        ram = rss_pages * int(os.sysconf("SC_PAGE_SIZE")) if rss_pages else None
        result[key] = {"name": name, "cpu_pct": cpu, "ram_bytes": ram, "status": state}
    _previous["services"] = {k: (*v, now) for k, v in current.items()}
    return result


def _collect():
    now = time.monotonic()
    mem = _read_meminfo()
    cpu_sample = _cpu_sample()
    net_sample = _network_sample()
    old_cpu, old_net = _previous["cpu"], _previous["net"]
    cpu_pct = None
    net_mbps = {"download": None, "upload": None}
    if cpu_sample and old_cpu:
        total_delta = cpu_sample[0] - old_cpu[0][0]
        idle_delta = cpu_sample[1] - old_cpu[0][1]
        if total_delta > 0 and idle_delta >= 0:
            cpu_pct = round(max(0.0, min(100.0, (total_delta - idle_delta) * 100 / total_delta)), 1)
    if isinstance(net_sample, tuple) and old_net and now > old_net[1]:
        rx_delta = max(0, net_sample[0] - old_net[0][0]) * 8 / (now - old_net[1]) / 1000000
        tx_delta = max(0, net_sample[1] - old_net[0][1]) * 8 / (now - old_net[1]) / 1000000
        net_mbps = {"download": round(rx_delta, 2), "upload": round(tx_delta, 2)}
    _previous["cpu"] = (cpu_sample, now) if cpu_sample else None
    _previous["net"] = (net_sample, now) if net_sample is not None else None
    total = mem.get("MemTotal")
    available = mem.get("MemAvailable")
    ram_used = total - available if total is not None and available is not None and 0 <= available <= total else None
    disk_used = disk_total = None
    try:
        usage = shutil.disk_usage("/")
        disk_used, disk_total = usage.used, usage.total
    except OSError:
        pass
    swap_total = mem.get("SwapTotal")
    swap_free = mem.get("SwapFree")
    swap_used = swap_total - swap_free if swap_total is not None and swap_free is not None and 0 <= swap_free <= swap_total else None
    uptime = None
    try:
        uptime = float(Path("/proc/uptime").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        pass
    return {
        "ok": True, "sample_interval": 2, "cpu_pct": cpu_pct,
        "cpu_count": os.cpu_count() or None, "ram_used": ram_used, "ram_total": total,
        "disk_used": disk_used, "disk_total": disk_total, "swap_used": swap_used,
        "swap_total": swap_total, "network": net_mbps, "uptime_seconds": uptime,
        "services": _service_snapshot(now), "collected_at": time.time(),
    }


def snapshot():
    """Return a cached snapshot; simultaneous callers share one collection."""
    now = time.monotonic()
    if _cache["value"] is not None and now - _cache["at"] < CACHE_TTL:
        return _cache["value"]
    with _lock:
        now = time.monotonic()
        if _cache["value"] is None or now - _cache["at"] >= CACHE_TTL:
            _cache["value"] = _collect()
            _cache["at"] = now
        return _cache["value"]


def clear_cache():
    with _lock:
        _cache["at"] = 0.0
        _cache["value"] = None
        _previous["cpu"] = _previous["net"] = None
        _previous["services"] = {}
