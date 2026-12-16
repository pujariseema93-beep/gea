#!/usr/bin/env python3
"""
gea_agent.py — the host half of Gea's Android subsystem.

The browser cannot run Waydroid: Waydroid is an LXC container sharing the host
kernel that draws Android windows onto the Wayland compositor. So the shell does
not *contain* Android apps — it asks this agent to launch them and to send back
what they look like.

    Gea shell (browser)  ──HTTP──▶  gea_agent.py  ──▶  waydroid (LXC)
                                     │
                                     └──▶ grim (Wayland capture)

Endpoints
    GET  /api/status          subsystem health: wayland? binder? waydroid? simulated?
    GET  /api/apps            installed Android packages
    POST /api/launch          { "package": "org.example.app" }
    POST /api/stop            stop the Android session
    GET  /api/frame           one PNG of the screen, for the surface window
    GET  /api/audit           what this agent has done

Honesty notes, because they matter more than the code:
  * /api/frame is a *periodic screenshot*, not video. grim captures the whole
    screen, so the "Android window" in the shell shows everything. Per-window
    streaming needs a compositor-specific protocol — that is what wayvnc, xpra
    and Webtop do, and it is the honest upgrade path.
  * If `waydroid` is not installed, this agent reports simulated=true and serves
    a synthetic app list and a generated frame. It never pretends to be real:
    the shell shows "SIMULATED" in the subsystem panel.

Stdlib only. Run:  python3 gea_agent.py --port 8790 [--ui Gea_OS.html]
"""

import argparse
import hmac
import json
import os
import secrets
import shutil
import struct
import subprocess
import sys
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# ---------------------------------------------------------------- state

AUDIT = []
START = time.time()

# ---------------------------------------------------------------- auth
# The agent holds real files and a real view of the machine. Loopback is not a
# boundary on a shared network, so every /api route requires a bearer token.
# The token lives in a 0600 file; pairing it to a device uses a short code that
# is printed at startup and closes after one use or ten minutes.
TOKEN_PATH = Path(os.environ.get("GEA_TOKEN_FILE",
                                 str(Path.home() / ".config" / "gea" / "token")))
PAIR_TTL = 600
PAIR_CODE = None
PAIR_DEADLINE = 0.0
PAIR_OPEN = True


def load_or_create_token():
    try:
        if TOKEN_PATH.exists():
            t = TOKEN_PATH.read_text().strip()
            if len(t) >= 32:
                return t
    except OSError:
        pass
    t = secrets.token_urlsafe(32)
    try:
        TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
        TOKEN_PATH.write_text(t + "\n")
        os.chmod(TOKEN_PATH, 0o600)
    except OSError as e:
        print(f"WARNING: could not persist token to {TOKEN_PATH}: {e}", file=sys.stderr)
    return t


TOKEN = load_or_create_token()


def new_pair_code():
    """Eight characters, no 0/O/1/I to make it readable off a screen."""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    raw = "".join(secrets.choice(alphabet) for _ in range(8))
    return raw[:4] + "-" + raw[4:]


def open_pairing():
    global PAIR_CODE, PAIR_DEADLINE, PAIR_OPEN
    PAIR_CODE = new_pair_code()
    PAIR_DEADLINE = time.time() + PAIR_TTL
    PAIR_OPEN = True
    return PAIR_CODE


def pairing_state():
    if PAIR_OPEN and time.time() > PAIR_DEADLINE:
        globals()["PAIR_OPEN"] = False
    return PAIR_OPEN


def check_token(header):
    if not header:
        return False
    parts = header.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return False
    return hmac.compare_digest(parts[1].strip(), TOKEN)

SIMULATED_APPS = [
    {"package": "com.android.settings", "name": "Settings", "version": "14"},
    {"package": "com.android.dialer",   "name": "Phone",    "version": "14"},
    {"package": "org.fdroid.fdroid",    "name": "F-Droid",  "version": "1.20"},
    {"package": "com.termux",           "name": "Termux",   "version": "0.118"},
    {"package": "org.wikipedia",        "name": "Wikipedia","version": "2.7"},
]


def audit(kind, what, extra=""):
    AUDIT.insert(0, {
        "t": time.strftime("%H:%M:%S"),
        "kind": kind,
        "what": what,
        "extra": extra,
    })
    del AUDIT[300:]
    print(f"[{kind}] {what} {extra}", file=sys.stderr)


def run(cmd, timeout=20):
    """Run a command, return (ok, stdout, stderr). Never raises."""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode == 0, p.stdout.strip(), p.stderr.strip()
    except FileNotFoundError:
        return False, "", f"{cmd[0]}: not found"
    except subprocess.TimeoutExpired:
        return False, "", f"{cmd[0]}: timed out after {timeout}s"
    except Exception as e:                                  # noqa: BLE001
        return False, "", str(e)


# ---------------------------------------------------------------- probes

def session_type():
    return os.environ.get("XDG_SESSION_TYPE", "unknown")


def binder_present():
    """Waydroid needs the binder filesystem. Fedora's stock kernel has it."""
    if Path("/dev/binderfs").exists():
        return True
    try:
        return "binder" in Path("/proc/filesystems").read_text()
    except OSError:
        return False


def waydroid_installed():
    return shutil.which("waydroid") is not None


def waydroid_running():
    ok, out, _ = run(["waydroid", "status"], timeout=8)
    if not ok:
        return False, out
    return "Container: RUNNING" in out or "Session: RUNNING" in out, out


def real_apps():
    """waydroid app list prints lines like:  com.example.app  Label"""
    ok, out, err = run(["waydroid", "app", "list"], timeout=15)
    if not ok:
        return None, err or out
    apps = []
    for line in out.splitlines():
        line = line.strip()
        if not line or line.lower().startswith(("name", "package")):
            continue
        parts = line.split(None, 1)
        pkg = parts[0]
        if "." not in pkg:
            continue
        label = parts[1].strip() if len(parts) > 1 else pkg.rsplit(".", 1)[-1].title()
        apps.append({"package": pkg, "name": label, "version": ""})
    return apps, ""


# ---------------------------------------------------------------- frames

def png_bytes(w, h, seed):
    """A tiny PNG in pure stdlib — used only in simulation mode.

    Real mode captures with grim; this exists so the surface window has
    something honest to show when Waydroid cannot run on this machine.
    """
    rows = []
    for y in range(h):
        row = bytearray([0])                      # filter type 0
        for x in range(w):
            # a moving diagonal band so it is visibly live, not a static image
            band = (x + y + seed) % 220
            r = 10 + band // 8
            g = 40 + (band // 3) % 120
            b = 60 + (band // 2) % 90
            row += bytes((r, g, b))
        rows.append(bytes(row))
    raw = b"".join(rows)

    def chunk(tag, data):
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw, 6))
            + chunk(b"IEND", b""))


def grab_frame():
    """Return (png_bytes, mode). Real capture via grim, else generated."""
    if shutil.which("grim") and session_type() == "wayland":
        out = "/tmp/gea-frame.png"
        ok, _, err = run(["grim", "-t", "png", out], timeout=12)
        if ok and Path(out).exists():
            try:
                return Path(out).read_bytes(), "grim"
            except OSError:
                pass
        audit("deny", "grim capture failed", err[:120])
    seed = int(time.time() * 2) % 220
    return png_bytes(480, 800, seed), "simulated"


# ---------------------------------------------------------------- system stats
# Read-only by construction: there is no endpoint that changes anything. A
# monitor that can kill is a different, riskier product — see the design note
# in Gea's README. Argus (the Windows app this is modelled on) makes the same
# choice for its AI interface.

_prev_cpu = {"total": 0, "idle": 0, "at": 0.0}


def cpu_times():
    with open("/proc/stat") as f:
        parts = f.readline().split()[1:]
    vals = [int(x) for x in parts]
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
    return sum(vals), idle


def cpu_percent():
    """Percent busy since the previous call. First call returns 0."""
    total, idle = cpu_times()
    now = time.time()
    p = _prev_cpu
    pct = 0.0
    if p["total"] and now - p["at"] > 0:
        dt, di = total - p["total"], idle - p["idle"]
        if dt > 0:
            pct = max(0.0, min(100.0, 100.0 * (dt - di) / dt))
    _prev_cpu.update({"total": total, "idle": idle, "at": now})
    return round(pct, 1)


def meminfo():
    info = {}
    try:
        for line in open("/proc/meminfo"):
            k, v = line.split(":", 1)
            info[k.strip()] = int(v.strip().split()[0])   # kB
    except OSError:
        return None
    total = info.get("MemTotal", 0)
    avail = info.get("MemAvailable", info.get("MemFree", 0))
    used = total - avail
    swap_total = info.get("SwapTotal", 0)
    swap_free = info.get("SwapFree", 0)
    return {
        "total_kb": total, "used_kb": used, "avail_kb": avail,
        "pct": round(100.0 * used / total, 1) if total else 0,
        "swap_total_kb": swap_total, "swap_used_kb": swap_total - swap_free,
    }


def temperatures():
    """CPU/board temps, if the kernel exposes any. Absent on most VMs."""
    out = []
    for base in ("/sys/class/thermal", "/sys/class/hwmon"):
        try:
            entries = sorted(Path(base).iterdir())
        except OSError:
            continue
        for d in entries:
            try:
                if base.endswith("thermal"):
                    t = (d / "temp").read_text().strip()
                    label = (d / "type").read_text().strip()
                    val = int(t) / 1000.0
                else:
                    label = (d / "name").read_text().strip()
                    f = next(d.glob("temp*_input"), None)
                    if not f:
                        continue
                    val = int(f.read_text().strip()) / 1000.0
                if -20 < val < 150:
                    out.append({"label": label, "c": round(val, 1)})
            except (OSError, ValueError):
                continue
    # dedupe by label, keep the first
    seen, uniq = set(), []
    for t in out:
        if t["label"] in seen:
            continue
        seen.add(t["label"])
        uniq.append(t)
    return uniq[:6]


def processes(limit=12):
    """Top processes by resident memory. CPU time is a lifetime total, labelled
    as such — a per-process CPU delta would need to sample twice per request."""
    ticks = os.sysconf("SC_CLK_TCK") or 100
    rows = []
    for d in Path("/proc").iterdir():
        if not d.name.isdigit():
            continue
        try:
            stat = (d / "stat").read_text()
            rp = stat.rindex(")")
            comm = stat[stat.index("(") + 1:rp]
            rest = stat[rp + 2:].split()
            state = rest[0]
            utime, stime = int(rest[11]), int(rest[12])
            rss_pages = int(rest[21])
            rows.append({
                "pid": int(d.name),
                "name": comm,
                "state": state,
                "cpu_s": round((utime + stime) / ticks, 1),
                "rss_kb": rss_pages * (os.sysconf("SC_PAGE_SIZE") // 1024),
            })
        except (OSError, ValueError, IndexError):
            continue
    rows.sort(key=lambda r: r["rss_kb"], reverse=True)
    return rows[:limit]


def sys_snapshot():
    try:
        du = shutil.disk_usage("/")
        disk = {"total": du.total, "used": du.used, "pct": round(100.0 * du.used / du.total, 1)}
    except OSError:
        disk = None
    try:
        load = [round(x, 2) for x in os.getloadavg()]
    except OSError:
        load = None
    try:
        up = float(Path("/proc/uptime").read_text().split()[0])
    except (OSError, ValueError):
        up = 0
    try:
        cores = os.cpu_count()
    except Exception:                                    # noqa: BLE001
        cores = None
    return {
        "readonly": True,
        "host": os.uname().nodename,
        "kernel": os.uname().release,
        "cores": cores,
        "load": load,
        "uptime_s": int(up),
        "cpu_pct": cpu_percent(),
        "memory": meminfo(),
        "disk": disk,
        "temps": temperatures(),
        "processes": processes(),
    }


# ---------------------------------------------------------------- server

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):          # quieter than the default
        pass

    # -- helpers
    def _authorized(self):
        return check_token(self.headers.get("Authorization"))

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _png(self, data):
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _static(self, root, rel):
        """Serve the mobile build (or any static folder) with the MIME types a
        PWA needs — a service worker served as text/plain will not register."""
        import mimetypes
        root_p = Path(root).resolve()
        target = (root_p / rel.lstrip("/")).resolve()
        if not str(target).startswith(str(root_p)) or not target.is_file():
            return self.send_error(404, "not found")
        ctype = {".html": "text/html; charset=utf-8",
                 ".js":   "application/javascript",
                 ".webmanifest": "application/manifest+json",
                 ".png":  "image/png", ".svg": "image/svg+xml",
                 ".json": "application/json"}.get(target.suffix) \
                or mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Service-Worker-Allowed", "/")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def _file(self, path, ctype):
        try:
            data = Path(path).read_bytes()
        except OSError:
            self.send_error(404, "not found")
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(data)

    # -- routes
    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        # Authorization MUST be listed, or the browser blocks the real request
        # at the preflight stage and the token never gets sent at all.
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.end_headers()

    def do_GET(self):
        path = self.path.split("?")[0]

        # Pairing is the one endpoint reachable without a token: it is how a
        # device gets one. Everything else under /api is refused.
        if path == "/api/pair":
            if self.command == "GET":
                return self._json({"pairing_open": pairing_state(),
                                   "hint": "POST {code} to this endpoint"})
            return

        if path.startswith("/api/") and not self._authorized():
            return self._json({"error": "unauthorized",
                               "pair": "POST /api/pair with the code shown on the host"}, 401)

        ui = getattr(self.server, "ui_path", None)

        # --ui may be a single HTML file (desktop shell) or a directory (the
        # mobile PWA build, which needs its manifest, worker and icons too).
        # NOTE: this must come after every /api/ route below, or serving a
        # directory makes /api/* 404 — the static handler would swallow them.
        # (It did, until a test caught it.)
        serve_static = bool(ui) and Path(ui).is_dir() and not path.startswith("/api/")

        # single-file UI only; a directory is handled at the end of this method
        if path in ("/", "/index.html") and not serve_static:
            if ui and Path(ui).is_file():
                return self._file(ui, "text/html; charset=utf-8")
            return self._json({"agent": "gea", "error": "no --ui given"}, 200)

        if path == "/api/status":
            running, detail = (False, "waydroid not installed")
            if waydroid_installed():
                running, detail = waydroid_running()
            return self._json({
                "agent": "gea-android",
                "uptime": int(time.time() - START),
                "session": session_type(),
                "wayland": session_type() == "wayland",
                "binder": binder_present(),
                "waydroid_installed": waydroid_installed(),
                "waydroid_running": running,
                "simulated": not (waydroid_installed() and running),
                "capture": "grim" if shutil.which("grim") else "none",
                "detail": detail[:400],
            })

        if path == "/api/apps":
            if not waydroid_installed():
                audit("info", "apps: simulated", "waydroid not installed")
                return self._json({"simulated": True, "apps": SIMULATED_APPS,
                                   "reason": "waydroid is not installed on this machine"})
            apps, err = real_apps()
            if apps is None:
                audit("deny", "app list failed", err[:120])
                return self._json({"simulated": True, "apps": SIMULATED_APPS,
                                   "reason": err[:200]})
            audit("ok", "apps listed", f"{len(apps)} packages")
            return self._json({"simulated": False, "apps": apps})

        if path == "/api/sys/snapshot":
            snap = sys_snapshot()
            audit("ok", "sys.read snapshot",
                  f"{len(snap['processes'])} processes")
            return self._json(snap)

        if path == "/api/frame":
            data, mode = grab_frame()
            return self._png(data)

        if path == "/api/audit":
            return self._json({"events": AUDIT})

        if serve_static:
            rel = "/index.html" if path in ("/", "") else path
            return self._static(ui, rel)

        self.send_error(404, "no such endpoint")

    def do_POST(self):
        global PAIR_OPEN
        path = self.path.split("?")[0]
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return self._json({"error": "invalid JSON"}, 400)

        if path == "/api/pair":
            if not pairing_state():
                return self._json({"error": "pairing is closed — restart the agent "
                                            "for a new code"}, 410)
            code = str(body.get("code", "")).strip().upper()
            if not code or not hmac.compare_digest(code, PAIR_CODE or ""):
                audit("deny", "pairing failed", "wrong code")
                return self._json({"error": "wrong code"}, 403)
            PAIR_OPEN = False
            audit("ok", "paired a device", "pairing closed")
            return self._json({"token": TOKEN, "note": "store this; pairing is now closed"})

        if path.startswith("/api/") and not self._authorized():
            audit("deny", f"unauthorized {path}", self.client_address[0])
            return self._json({"error": "unauthorized"}, 401)

        if path == "/api/launch":
            pkg = str(body.get("package", "")).strip()
            if not pkg or "." not in pkg:
                return self._json({"error": "package name required"}, 400)
            if not waydroid_installed():
                audit("deny", f"launch {pkg}", "waydroid not installed — simulated")
                return self._json({"ok": True, "simulated": True, "package": pkg,
                                   "note": "simulated: waydroid is not installed"})
            ok, out, err = run(["waydroid", "app", "launch", pkg], timeout=30)
            if ok:
                audit("ok", f"launched {pkg}")
                return self._json({"ok": True, "simulated": False, "package": pkg})
            audit("deny", f"launch {pkg} failed", (err or out)[:160])
            return self._json({"ok": False, "error": (err or out)[:300]}, 502)

        if path == "/api/stop":
            if not waydroid_installed():
                return self._json({"ok": True, "simulated": True})
            ok, out, err = run(["waydroid", "session", "stop"], timeout=20)
            audit("info", "session stop", (err or out)[:120])
            return self._json({"ok": ok})

        self.send_error(404, "no such endpoint")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8790)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--ui", default=None,
                    help="Gea_OS.html, or a directory (e.g. gea-android) served at /")
    args = ap.parse_args()

    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    srv.ui_path = args.ui
    srv.daemon_threads = True

    st = {
        "session": session_type(),
        "binder": binder_present(),
        "waydroid": waydroid_installed(),
    }
    code = open_pairing()
    print(f"gea agent on http://{args.host}:{args.port}", file=sys.stderr)
    print(f"  PAIRING CODE: {code}   (one use, expires in {PAIR_TTL // 60} minutes)",
          file=sys.stderr)
    print(f"  token file:   {TOKEN_PATH}", file=sys.stderr)
    print(f"  session={st['session']}  binder={st['binder']}  waydroid={st['waydroid']}",
          file=sys.stderr)
    if args.ui:
        kind = "directory (PWA)" if Path(args.ui).is_dir() else "single page"
        print(f"  serving {args.ui} as {kind}", file=sys.stderr)
    if not st["waydroid"]:
        print("  waydroid not installed → SIMULATED mode; the shell will say so",
              file=sys.stderr)
    if st["session"] != "wayland":
        print("  WARNING: Waydroid needs a Wayland session; this is "
              f"{st['session']}", file=sys.stderr)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped", file=sys.stderr)


if __name__ == "__main__":
    main()
