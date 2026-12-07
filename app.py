#!/usr/bin/env python3
"""VPS Panel : tableau de bord de monitoring (CPU, RAM, disque, réseau, services, Docker, ports)."""
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import psutil

HOST = os.environ.get("PANEL_HOST", "127.0.0.1")
PORT = int(os.environ.get("PANEL_PORT", "8080"))
SERVICES = [s.strip() for s in os.environ.get(
    "PANEL_SERVICES", "ssh,nginx,apache2,mysql,postgresql,docker,fail2ban,ufw,cron").split(",") if s.strip()]
HTML_FILE = Path(__file__).parent / "index.html"
SKIP_FS = {"tmpfs", "devtmpfs", "squashfs", "overlay", "proc", "sysfs", "cgroup", "cgroup2", "devpts",
           "securityfs", "pstore", "bpf", "tracefs", "debugfs", "mqueue", "hugetlbfs", "fusectl",
           "configfs", "nsfs", "ramfs", "autofs"}
UNITS = {"B": 1, "kB": 1e3, "KiB": 2**10, "MB": 1e6, "MiB": 2**20, "GB": 1e9, "GiB": 2**30, "TiB": 2**40}

_lock = threading.Lock()
_prev = {"t": time.time(), "nic": psutil.net_io_counters(pernic=True), "dio": psutil.disk_io_counters()}
_cache = {}


def to_float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def size_to_bytes(text):
    m = re.match(r"\s*([\d.]+)\s*([A-Za-z]+)", text or "")
    return float(m.group(1)) * UNITS.get(m.group(2), 1) if m else None


def cached(key, ttl, fn):
    """Garde le résultat d'une commande lourde quelques secondes, pour ne pas la relancer à chaque rafraîchissement."""
    if key not in _cache or time.time() - _cache[key][0] >= ttl:
        try:
            value = fn()
        except Exception:
            value = []
        _cache[key] = (time.time(), value)
    return _cache[key][1]


def read_cpu_model():
    try:
        for line in Path("/proc/cpuinfo").read_text(errors="ignore").splitlines():
            if line.startswith("model name"):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor() or platform.machine()


CPU_MODEL = read_cpu_model()


def traffic():
    """Débits réseau et disque, calculés entre deux rafraîchissements."""
    with _lock:
        now = time.time()
        dt = max(now - _prev["t"], 1e-6)
        nic, dio = psutil.net_io_counters(pernic=True), psutil.disk_io_counters()
        old_nic, old_dio = _prev["nic"], _prev["dio"]
        _prev.update(t=now, nic=nic, dio=dio)

    def speed(new, old, attr):
        return max(getattr(new, attr) - getattr(old, attr), 0) / dt

    ips = {n: a.address for n, addrs in psutil.net_if_addrs().items()
           for a in addrs if a.family == socket.AF_INET}
    ifaces = []
    for name, c in nic.items():
        if name == "lo":
            continue
        old = old_nic.get(name, c)
        ifaces.append({
            "name": name, "ip": ips.get(name),
            "rx_bps": speed(c, old, "bytes_recv"), "tx_bps": speed(c, old, "bytes_sent"),
            "rx_total": c.bytes_recv, "tx_total": c.bytes_sent,
        })
    diskio = None
    if dio and old_dio:
        diskio = {"read_bps": speed(dio, old_dio, "read_bytes"), "write_bps": speed(dio, old_dio, "write_bytes")}
    net = {
        "rx_bps": sum(i["rx_bps"] for i in ifaces), "tx_bps": sum(i["tx_bps"] for i in ifaces),
        "rx_total": sum(i["rx_total"] for i in ifaces), "tx_total": sum(i["tx_total"] for i in ifaces),
        "ifaces": ifaces,
    }
    return net, diskio, next((i["ip"] for i in ifaces if i["ip"]), None)


def get_temps():
    result = {}
    try:
        sensors = psutil.sensors_temperatures()
    except (AttributeError, OSError):
        return result  # non supporté sur la plupart des VPS (virtualisés)
    for chip, entries in sensors.items():
        for entry in entries:
            label = f"{chip} {entry.label}".strip() if entry.label else chip
            result[label] = round(entry.current, 1)
    return result


def get_gpus():
    if not shutil.which("nvidia-smi"):
        return []
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=3, check=True,
        ).stdout
    except (subprocess.SubprocessError, OSError):
        return []
    gpus = []
    for line in out.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) != 5:
            continue
        name, util, mem_used, mem_total, temp = parts
        gpus.append({"name": name, "util": to_float(util), "mem_used": to_float(mem_used),
                     "mem_total": to_float(mem_total), "temp": to_float(temp)})
    return gpus


def get_disks():
    out, seen = [], set()
    for p in psutil.disk_partitions(all=False):
        if p.fstype in SKIP_FS or p.device in seen or p.mountpoint.startswith(("/snap", "/sys", "/proc", "/dev", "/run")):
            continue
        seen.add(p.device)
        try:
            u = psutil.disk_usage(p.mountpoint)
        except OSError:
            continue
        out.append({"mount": p.mountpoint, "fs": p.fstype, "used": u.used, "total": u.total, "percent": u.percent})
    return out


def get_services():
    out = []
    for name in SERVICES:
        try:
            r = subprocess.run(["systemctl", "show", name, "--property=LoadState,ActiveState"],
                               capture_output=True, text=True, timeout=3)
        except (subprocess.SubprocessError, OSError):
            return out
        props = dict(l.split("=", 1) for l in r.stdout.splitlines() if "=" in l)
        if props.get("LoadState", "not-found") == "not-found":
            continue  # service absent de ce serveur : on ne l'affiche pas
        out.append({"name": name, "active": props.get("ActiveState") == "active"})
    return out


def get_docker():
    if not shutil.which("docker"):
        return []

    def run(*args):
        try:
            r = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=10)
        except (subprocess.SubprocessError, OSError):
            return []
        return [l for l in r.stdout.strip().splitlines() if l]

    stats = {}
    for line in run("stats", "--no-stream", "--format", "{{.Name}}|{{.CPUPerc}}|{{.MemUsage}}"):
        name, cpu, mem = (line.split("|") + ["", "", ""])[:3]
        stats[name] = (to_float(cpu.rstrip("%"), None), size_to_bytes(mem.split("/")[0]))
    out = []
    for line in run("ps", "--format", "{{.Names}}|{{.Status}}"):
        name, _, status = line.partition("|")
        cpu, mem = stats.get(name, (None, None))
        out.append({"name": name, "status": status, "cpu": cpu, "mem": mem})
    return out


def get_ports():
    try:
        conns = psutil.net_connections(kind="tcp")
    except psutil.Error:
        return []
    seen, out = set(), []
    for c in conns:
        if c.status != psutil.CONN_LISTEN or not c.laddr or c.laddr.port in seen:
            continue
        seen.add(c.laddr.port)
        try:
            name = psutil.Process(c.pid).name() if c.pid else "?"
        except psutil.Error:
            name = "?"
        out.append({"port": c.laddr.port, "proto": "tcp", "process": name})
    return sorted(out, key=lambda p: p["port"])


def get_users():
    return [{"name": u.name, "host": u.host or "local", "since": datetime.fromtimestamp(u.started).strftime("%H:%M")}
            for u in psutil.users()]


def get_top_processes(n=30):
    procs = []
    for p in psutil.process_iter(["pid", "name", "username", "memory_percent", "cpu_percent"]):
        i = p.info
        if i.get("memory_percent"):
            procs.append({"pid": i["pid"], "name": i["name"] or "?", "user": i.get("username") or "",
                          "mem": round(i["memory_percent"], 2), "cpu": round(i.get("cpu_percent") or 0, 1)})
    procs.sort(key=lambda i: i["mem"], reverse=True)
    return procs[:n]


def collect():
    mem, swap, disk = psutil.virtual_memory(), psutil.swap_memory(), psutil.disk_usage("/")
    net, diskio, ip = traffic()
    try:
        freq = psutil.cpu_freq()
        freq = freq.current if freq else None
    except (NotImplementedError, OSError):
        freq = None
    return {
        "hostname": platform.node(),
        "os": platform.platform(),
        "kernel": platform.release(),
        "ip": ip,
        "uptime_s": time.time() - psutil.boot_time(),
        "proc_count": len(psutil.pids()),
        "cpu": {
            "percent": psutil.cpu_percent(interval=None),
            "per_core": psutil.cpu_percent(percpu=True),
            "count": psutil.cpu_count(),
            "model": CPU_MODEL,
            "freq": freq,
            "load": list(os.getloadavg()),
        },
        "ram": {"percent": mem.percent, "used": mem.used, "total": mem.total,
                "available": mem.available, "cached": getattr(mem, "cached", None)},
        "swap": {"percent": swap.percent, "used": swap.used, "total": swap.total},
        "disk": {"percent": disk.percent, "used": disk.used, "total": disk.total},
        "disks": get_disks(),
        "diskio": diskio,
        "net": net,
        "temps": get_temps(),
        "gpus": get_gpus(),
        "processes": get_top_processes(),
        "services": cached("services", 10, get_services),
        "docker": cached("docker", 30, get_docker),
        "ports": cached("ports", 15, get_ports),
        "users": get_users(),
    }


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/api/metrics":
            self._send(200, "application/json", json.dumps(collect()).encode("utf-8"))
        elif path in ("/", "/index.html"):
            self._send(200, "text/html; charset=utf-8", HTML_FILE.read_bytes())
        else:
            self._send(404, "text/plain; charset=utf-8", b"Not found")

    def _send(self, code, content_type, body):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass  # on évite de polluer les logs à chaque rafraîchissement


if __name__ == "__main__":
    psutil.cpu_percent(interval=None)  # amorce les mesures (les suivantes seront exactes)
    psutil.cpu_percent(percpu=True)
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"VPS Panel lancé sur http://{HOST}:{PORT}", flush=True)
    server.serve_forever()
