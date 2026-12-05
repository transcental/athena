#!/usr/bin/env python3
"""Read-only "software factory" stats for the athena frame.

Serves GET /v1/factory (and /healthz) on 127.0.0.1:8787 with a small JSON summary of:
  - Paseo agents: running / waiting for you / idle, read straight from ~/.paseo
  - Claude usage windows, from `paseo usage --json` (every 5 minutes)
  - system health of this machine

Expose it on the tailnet with Tailscale Serve (`tailscale serve --bg --http=8787 8787`).
Nothing here is secret by design: no account names, emails, paths, prompts or (by default)
agent titles. Python 3 standard library only.
"""
import glob
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOME = os.path.expanduser("~")
PASEO = os.path.join(HOME, ".paseo")
LISTEN = (os.environ.get("STATS_HOST", "127.0.0.1"), int(os.environ.get("STATS_PORT", "8787")))
SHOW_TITLES = os.environ.get("SHOW_TITLES", "") == "true"
TOOL_PATH = ":".join(os.path.join(HOME, p) for p in (".local/share/fnm/aliases/default/bin", ".bun/bin", ".local/bin")) + ":/usr/local/bin:/usr/bin:/bin"

lock = threading.Lock()
snapshot = {"agents": None, "usage": None, "system": None}


def parse_ts(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def seconds_since(value, now):
    ts = parse_ts(value)
    return max(0, int((now - ts).total_seconds())) if ts else 0


def project_names():
    try:
        projects = json.load(open(os.path.join(PASEO, "projects", "projects.json")))
    except (OSError, ValueError):
        return []
    return sorted(((p.get("rootPath") or "", p.get("name") or "") for p in projects if not p.get("archivedAt")),
                  key=lambda x: -len(x[0]))


def project_for(cwd, names):
    for root, name in names:
        if root and (cwd == root or cwd.startswith(root.rstrip("/") + "/")):
            return name or os.path.basename(root)
    return os.path.basename(cwd.rstrip("/")) or "?"


def collect_agents():
    now = datetime.now(timezone.utc)
    names = project_names()
    agents = []
    for path in glob.glob(os.path.join(PASEO, "agents", "*", "*.json")):
        try:
            a = json.load(open(path))
        except (OSError, ValueError):
            continue
        if a.get("internal") or a.get("archivedAt") or a.get("lastStatus") == "closed":
            continue
        agents.append(a)

    items, working, waiting, idle, errored = [], 0, 0, 0, 0
    for a in agents:
        status = a.get("lastStatus") or "idle"
        if status in ("running", "initializing"):
            working += 1
            state, since = "running", seconds_since(a.get("lastUserMessageAt") or a.get("createdAt"), now)
        elif status == "error":
            errored += 1
            state, since = "error", seconds_since(a.get("lastActivityAt"), now)
        elif a.get("requiresAttention"):
            waiting += 1
            state, since = "waiting", seconds_since(a.get("attentionTimestamp") or a.get("lastActivityAt"), now)
        else:
            idle += 1
            continue
        item = {"project": project_for(a.get("cwd") or "", names), "status": state,
                "provider": a.get("provider") or "", "sinceS": since}
        item["title"] = (a.get("title") or None) if SHOW_TITLES else None
        items.append(item)
    order = {"running": 0, "waiting": 1, "error": 2}
    items.sort(key=lambda i: (order.get(i["status"], 3), i["sinceS"]))
    return {"working": working, "needsInput": waiting, "idle": idle, "error": errored, "items": items[:12]}


def collect_usage():
    out = subprocess.run(["paseo", "usage", "--json"], capture_output=True, text=True, timeout=90, cwd=HOME,
                         env={**os.environ, "PATH": TOOL_PATH}).stdout
    for report in json.loads(out):
        rep = report.get("report") or {}
        if report.get("sourceLabel") != "Claude" or rep.get("status") != "available":
            continue
        labels = {"five_hour": "5h", "weekly": "week"}
        windows = [{"id": w.get("id"), "label": labels.get(w.get("id")) or w.get("shortLabel") or w.get("label") or "",
                    "usedPct": w.get("usedPct"), "resetsAt": w.get("resetsAt")}
                   for w in rep.get("windows") or [] if w.get("summary") and w.get("usedPct") is not None]
        return {"source": "paseo", "plan": rep.get("planLabel") or "", "windows": windows}
    return {"source": "paseo", "plan": "", "windows": []}


class Cpu:
    def __init__(self):
        self.prev = self._read()

    @staticmethod
    def _read():
        fields = [int(x) for x in open("/proc/stat").readline().split()[1:]]
        idle = fields[3] + (fields[4] if len(fields) > 4 else 0)
        return sum(fields), idle

    def percent(self):
        total, idle = self._read()
        dt, di = total - self.prev[0], idle - self.prev[1]
        self.prev = (total, idle)
        return round(100 * (1 - di / dt), 1) if dt > 0 else 0.0


def collect_system(cpu):
    mem = {}
    for line in open("/proc/meminfo"):
        key, value = line.split(":", 1)
        mem[key] = int(value.split()[0])
    used_pct = round(100 * (1 - mem["MemAvailable"] / mem["MemTotal"]))
    try:
        temp = int(open("/sys/class/thermal/thermal_zone0/temp").read()) / 1000
    except OSError:
        temp = None
    du = shutil.disk_usage("/")
    throttled = {"now": False, "undervoltageSinceBoot": False, "raw": ""}
    try:
        raw = subprocess.run(["vcgencmd", "get_throttled"], capture_output=True, text=True, timeout=3).stdout.strip().split("=")[1]
        bits = int(raw, 16)
        throttled = {"now": bits & 0x7 != 0, "undervoltageSinceBoot": bits & 0x10000 != 0, "raw": raw}
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        pass
    return {"cpuPct": cpu.percent(), "load": [round(x, 2) for x in os.getloadavg()], "cores": os.cpu_count(),
            "memUsedPct": used_pct, "memAvailMiB": mem["MemAvailable"] // 1024,
            "tempC": round(temp, 1) if temp is not None else None,
            "diskUsedPct": round(du.used / du.total * 100), "uptimeS": int(float(open("/proc/uptime").read().split()[0])),
            "throttled": throttled}


def loop(name, interval, fn):
    while True:
        try:
            value = fn()
            with lock:
                snapshot[name] = (time.time(), value)
        except Exception as exc:  # keep the last good value; report the failure in the log
            print(f"{name} failed: {exc!r}", file=sys.stderr, flush=True)
        time.sleep(interval)


def body():
    now = time.time()
    with lock:
        snap = dict(snapshot)
    out = {"schema": 1, "generatedAt": datetime.now(timezone.utc).isoformat(), "host": os.uname().nodename}
    for name, entry in snap.items():
        if entry is None:
            out[name] = None
        else:
            at, value = entry
            out[name] = {"ageS": int(now - at), **value}
    return out


class Handler(BaseHTTPRequestHandler):
    server_version = "stats"
    sys_version = ""

    def do_GET(self):
        if self.path == "/v1/factory":
            self._send(200, body())
        elif self.path == "/healthz":
            self._send(200, {"ok": True})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        self._send(405, {"error": "read only"})

    do_PUT = do_DELETE = do_PATCH = do_POST

    def _send(self, code, payload):
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):
        pass


def main():
    cpu = Cpu()
    for name, interval, fn in (("system", 10, lambda: collect_system(cpu)),
                               ("agents", 15, collect_agents),
                               ("usage", 300, collect_usage)):
        threading.Thread(target=loop, args=(name, interval, fn), daemon=True).start()
    ThreadingHTTPServer(LISTEN, Handler).serve_forever()


if __name__ == "__main__":
    main()
