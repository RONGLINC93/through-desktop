#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""直通桌面 HTTP service: web admin + on-screen menu + CDP navigation.

Listens on the fnOS gateway Unix socket (no TCP port of its own).
The on-screen menu runs inside a chromium kiosk driven by weston DRM; this
service talks to chromium over the DevTools Protocol to switch what is shown.
"""
import base64
import json
import mimetypes
import re
import os
import socketserver
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
import wsclient  # noqa: E402

STATIC = os.path.join(BASE, "static")
PREFIX = "/app/through-desktop"
ETC = os.environ.get("FKH_ETC") or os.path.join(os.path.dirname(BASE), "etc")
VAR = os.environ.get("FKH_VAR") or os.path.join(os.path.dirname(BASE), "var")
TARGET = os.environ.get("FKH_TARGET") or os.path.dirname(BASE)
CFG_PATH = os.path.join(ETC, "config.json")
CDP_PORT = 9222
MENU_URL = "http://127.0.0.1:8899/menu"
MAX_BODY = 4 * 1024 * 1024

# MJPEG live stream: one capture loop feeds every preview client.
STREAM_FPS = 8
STREAM_FRAME = None
STREAM_GEN = 0
STREAM_CLIENTS = 0
STREAM_COND = threading.Condition()

# Fresh installs start with an empty list; the user adds programs in the UI.
DEFAULT_PROGRAMS = []

DEFAULT_CFG = {
    "version": 1,
    "programs": DEFAULT_PROGRAMS,
    "drm_card": "card1",
    "cdp_port": CDP_PORT,
    "autostart": False,
    "current": None,
    "audio_card": "",
    "audio_profile": "",
    "audio_sink": "",
}


def log(msg):
    try:
        os.makedirs(VAR, exist_ok=True)
        with open(os.path.join(VAR, "server.log"), "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


def load_cfg():
    cfg = dict(DEFAULT_CFG)
    try:
        with open(CFG_PATH, encoding="utf-8") as f:
            user = json.load(f) or {}
        cfg.update(user)
    except Exception:
        pass
    if not isinstance(cfg.get("programs"), list):
        cfg["programs"] = [dict(x) for x in DEFAULT_PROGRAMS]
    return cfg


def save_cfg(cfg):
    os.makedirs(ETC, exist_ok=True)
    tmp = CFG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CFG_PATH)


def sudo(action, *args):
    """Call the whitelisted privileged helper."""
    helper = os.path.join(BASE, "privhelper.py")
    cmd = ["sudo", "-n", "/usr/bin/python3", helper, action] + list(args)
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        return {"ok": p.returncode == 0,
                "out": (p.stdout or "").strip(),
                "err": (p.stderr or "").strip()}
    except Exception as e:
        return {"ok": False, "err": str(e)}


def service_active():
    try:
        p = subprocess.run(["systemctl", "is-active", "through-desktop.service"],
                           capture_output=True, text=True, timeout=5)
        return (p.stdout or "").strip()
    except Exception:
        return "unknown"


def api_status():
    cfg = load_cfg()
    active = service_active()
    cdp_ready = False
    tabs = []
    try:
        tabs = wsclient.cdp_targets(cfg.get("cdp_port", CDP_PORT))
        cdp_ready = True
    except Exception:
        pass
    # Programs live as embedded windows inside the desktop/menu page. Prefer
    # the menu page's own window list; fall back to standalone CDP windows for
    # native/legacy programs that don't use the embedded desktop.
    windows = []
    try:
        windows = wsclient.menu_windows(cfg.get("cdp_port", CDP_PORT))
    except Exception:
        pass
    if not windows:
        windows = [{"id": t.get("id"), "title": t.get("title", ""), "url": t.get("url", "")}
                   for t in tabs
                   if t.get("type") == "page" and not wsclient.is_ui_window(t.get("url", ""))]
    return {
        "ok": True,
        "display": {"service": active, "cdp_ready": cdp_ready},
        "programs": cfg.get("programs", []),
        "current": cfg.get("current"),
        "windows": windows,
        "config": cfg,
        "version": _version(),
    }


def _version():
    try:
        return open(os.path.join(BASE, "version.txt")).read().strip()
    except Exception:
        return "1.0.0"


def api_apps():
    """Scan installed fnOS apps via the privileged helper for quick-add."""
    r = sudo("list-apps")
    if not r.get("ok"):
        return {"ok": False, "error": r.get("err") or r.get("out") or "scan failed"}
    try:
        data = json.loads((r.get("out") or "").strip().splitlines()[-1])
        return data
    except Exception:
        return {"ok": False, "error": "invalid scan output", "raw": (r.get("out") or "")[:500]}


def api_programs_set(payload):
    cfg = load_cfg()
    progs = payload.get("programs")
    if not isinstance(progs, list):
        return {"ok": False, "error": "programs must be a list"}
    clean = []
    for p in progs:
        if not isinstance(p, dict):
            continue
        pid = str(p.get("id") or "").strip()
        name = str(p.get("name") or "").strip()
        typ = p.get("type") if p.get("type") in ("web", "native") else "web"
        target = str(p.get("target") or "").strip()
        if not pid or not name or not target:
            continue
        clean.append({"id": pid, "name": name, "type": typ,
                      "target": target,
                      "icon": str(p.get("icon") or "▣")[:4],
                      "enabled": bool(p.get("enabled", True))})
    cfg["programs"] = clean
    if payload.get("drm_card"):
        cfg["drm_card"] = str(payload["drm_card"])[:16]
    if "autostart" in payload:
        cfg["autostart"] = bool(payload["autostart"])
    save_cfg(cfg)
    sudo("write-unit")
    return {"ok": True, "programs": clean}


def find_program(pid):
    for p in load_cfg().get("programs", []):
        if p.get("id") == pid:
            return p
    return None


def api_launch(payload):
    """Launch a program onto the display."""
    pid = payload.get("id")
    prog = find_program(pid)
    if not prog:
        return {"ok": False, "error": "unknown program"}
    cfg = load_cfg()
    if prog["type"] == "web":
        if service_active() != "active":
            r = sudo("display-on")
            if not r.get("ok"):
                return r
            time.sleep(4)
        try:
            # Open the program as an embedded window inside the Windows-style
            # desktop (same as clicking it on the menu), so the preview shows
            # a real app window on the desktop instead of a standalone browser.
            wsclient.menu_open_prog(prog, cfg.get("cdp_port", CDP_PORT))
        except Exception as e:
            return {"ok": False, "error": "desktop open window failed: %s" % e}
    else:
        # native: kodi uses its own GBM unit; others are launched in the weston session
        target = prog["target"]
        if target == "kodi":
            r = sudo("kodi-on")
        else:
            r = sudo("display-on")
            if r.get("ok"):
                time.sleep(2)
                # best-effort: run command inside the display session via systemd-run
                subprocess.run(["sudo", "-n", "systemd-run", "--user", "--scope",
                                "--property=Environment=WAYLAND_DISPLAY=wayland-1",
                                "/bin/sh", "-c", target],
                               capture_output=True, timeout=10)
        if not r.get("ok"):
            return r
    cfg["current"] = pid
    save_cfg(cfg)
    return {"ok": True, "launched": prog["name"]}


def _close_all_program_windows(port):
    """Close every program window: embedded desktop windows + standalone ones."""
    total = 0
    try:
        n = len(wsclient.menu_windows(port))
        if n:
            wsclient.menu_close_all(port)
            total += n
    except Exception:
        pass
    try:
        total += len(wsclient.cdp_close_windows(port))
    except Exception:
        pass
    return total


def api_home():
    """Return to the desktop: close all program windows, keep the menu window."""
    cfg = load_cfg()
    try:
        closed = _close_all_program_windows(cfg.get("cdp_port", CDP_PORT))
        cfg["current"] = None
        save_cfg(cfg)
        return {"ok": True, "closed": closed}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def api_close_windows():
    """Close all program windows (keep the desktop/menu window intact)."""
    return api_home()


def api_close_window(payload):
    """Close a single program window identified by its id or target url."""
    cfg = load_cfg()
    pid = str(payload.get("id") or "").strip()
    url = str(payload.get("url") or "").strip()
    match = pid or url
    port = cfg.get("cdp_port", CDP_PORT)
    closed = False
    try:
        if match:
            closed = wsclient.menu_close_window(match, port)
    except Exception:
        pass
    if not closed and url:
        try:
            closed = wsclient.cdp_close_window(url, port)
        except Exception:
            pass
    if not closed:
        return {"ok": False, "error": "window not found"}
    try:
        if not wsclient.menu_windows(port) and not wsclient.cdp_program_windows(port):
            cfg["current"] = None
            save_cfg(cfg)
    except Exception:
        pass
    return {"ok": True}


def api_window(payload):
    """Control the current program window: maximize / restore / minimize.

    'minimize' on this kiosk stack means closing the program window and
    returning to the desktop (system windowState=minimized is unreliable here
    and breaks the preview capture).
    """
    cfg = load_cfg()
    action = str(payload.get("action") or "")
    port = cfg.get("cdp_port", CDP_PORT)
    if action not in ("maximize", "restore", "minimize"):
        return {"ok": False, "error": "unknown window action"}
    # Prefer the embedded desktop window manager; fall back to standalone CDP
    # windows for native/legacy programs.
    try:
        if wsclient.menu_windows(port):
            wsclient.menu_window_state(action, port)
            return {"ok": True, "action": action, "desktop": True}
    except Exception:
        pass
    try:
        if action == "minimize":
            closed = wsclient.cdp_close_windows(port)
            cfg["current"] = None
            save_cfg(cfg)
            return {"ok": True, "action": "minimize", "closed": len(closed)}
        r = wsclient.cdp_window_state(action, port)
        return {"ok": True, "action": action, "bounds": r.get("bounds")}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def api_open_url(payload):
    """Open an arbitrary http(s) URL in a new window (desktop browser shortcut)."""
    cfg = load_cfg()
    url = str(payload.get("url") or "").strip()
    try:
        parts = urllib.parse.urlparse(url)
    except Exception:
        parts = None
    if not parts or parts.scheme not in ("http", "https") or not parts.netloc:
        return {"ok": False, "error": "请输入有效的 http/https 网址"}
    if service_active() != "active":
        r = sudo("display-on")
        if not r.get("ok"):
            return r
        time.sleep(4)
    try:
        wsclient.cdp_open_window(url, cfg.get("cdp_port", CDP_PORT))
        return {"ok": True, "url": url}
    except Exception as e:
        return {"ok": False, "error": "打开失败: %s" % e}


def api_screenshot():
    """JPEG (base64) of what the big screen is currently showing.

    Uses the CDP target screenshot: a program window when one is open,
    otherwise the Windows-style desktop. Good enough for a live preview
    without touching Weston privileges.
    """
    cfg = load_cfg()
    try:
        data, is_program, url, vw, vh = wsclient.cdp_capture(cfg.get("cdp_port", CDP_PORT))
        return {"ok": True, "image": data, "program": is_program,
                "url": url, "vw": vw, "vh": vh}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def api_input(payload):
    """Forward preview mouse/keyboard to the target currently being shown."""
    cfg = load_cfg()
    try:
        wsclient.cdp_input(payload, cfg.get("cdp_port", CDP_PORT))
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def api_audio(payload=None):
    """List or change audio output through the privileged helper."""
    if not payload:
        r = sudo("audio-list")
        if not r.get("ok"):
            return r
        try:
            info = json.loads(r.get("out") or "{}")
        except Exception:
            return {"ok": False, "error": "audio-list response invalid"}
        if not info.get("ok"):
            return info
        cfg = load_cfg()
        info["selected"] = {"card": cfg.get("audio_card", ""),
                            "profile": cfg.get("audio_profile", ""),
                            "sink": cfg.get("audio_sink", "")}
        info["ok"] = True
        return info

    action = payload.get("action")
    if action == "profile":
        args = [payload.get("card", ""), payload.get("profile", "")]
    elif action == "sink":
        args = [payload.get("sink", "")]
    elif action == "volume":
        args = [payload.get("sink", ""), str(payload.get("volume", ""))]
    elif action == "mute":
        args = [payload.get("sink", ""), "1" if payload.get("mute") else "0"]
    else:
        return {"ok": False, "error": "unknown audio action"}
    if not all(args):
        return {"ok": False, "error": "missing parameter"}
    r = sudo("audio-" + action, *args)
    if not r.get("ok"):
        return r
    cfg = load_cfg()
    if action == "profile":
        cfg["audio_card"], cfg["audio_profile"] = args[0], args[1]
    elif action == "sink":
        cfg["audio_sink"] = args[0]
    save_cfg(cfg)
    return {"ok": True}


GPU_NAMES = {
    "0x8086:0x5912": "Intel HD Graphics 630",
    "0x10de:0x1380": "NVIDIA GeForce GTX 750 Ti",
    "0x10de:0x0fbc": "NVIDIA GM107 HDMI Audio",
}


def api_drm():
    """List DRM cards with connector status from sysfs."""
    try:
        names = os.listdir("/sys/class/drm")
    except Exception as e:
        return {"ok": False, "error": str(e)}
    cards = []
    for name in sorted(names):
        if not re.fullmatch(r"card\d+", name):
            continue
        base = "/sys/class/drm/%s/device" % name
        label = name
        try:
            vendor = open(base + "/vendor").read().strip()
            device = open(base + "/device").read().strip()
            label = GPU_NAMES.get(vendor + ":" + device,
                                  "%s / %s" % (vendor, device))
        except Exception:
            pass
        ports = []
        for port in sorted(names):
            if not port.startswith(name + "-"):
                continue
            try:
                status = open("/sys/class/drm/%s/status" % port).read().strip()
            except Exception:
                continue
            ports.append({"name": port[len(name) + 1:], "status": status})
        cards.append({"name": name, "label": label, "ports": ports,
                      "connected": any(p["status"] == "connected" for p in ports)})
    return {"ok": True, "cards": cards}


def stream_capture_loop():
    """Push screencast frames while a preview client is connected."""
    global STREAM_FRAME, STREAM_GEN
    ws = None
    url = None
    check_at = 0.0
    while True:
        if STREAM_CLIENTS <= 0:
            if ws:
                ws.close()
                ws = None
                url = None
            time.sleep(0.4)
            continue
        try:
            now = time.time()
            if ws is None or now >= check_at:
                cfg = load_cfg()
                target, _ = wsclient.pick_target(cfg.get("cdp_port", CDP_PORT))
                check_at = now + 2
                current = target.get("url") if target else None
                if not current:
                    time.sleep(0.5)
                    continue
                if current != url:
                    if ws:
                        ws.close()
                    ws = wsclient.WS(target["webSocketDebuggerUrl"], timeout=2).connect()
                    ws.command("Page.startScreencast",
                               {"format": "jpeg", "quality": 60, "everyNthFrame": 1},
                               timeout=3)
                    url = current
            msg = ws.recv()
            if msg.get("method") == "Page.screencastFrame":
                p = msg.get("params") or {}
                data = p.get("data")
                if data:
                    with STREAM_COND:
                        STREAM_FRAME = base64.b64decode(data)
                        STREAM_GEN += 1
                        STREAM_COND.notify_all()
                if p.get("sessionId"):
                    ws.command("Page.screencastFrameAck",
                               {"sessionId": p["sessionId"]}, msg_id=2, timeout=1)
                time.sleep(1.0 / STREAM_FPS)
        except Exception as e:
            log("stream capture failed: %s" % e)
            if ws:
                ws.close()
                ws = None
            url = None
            time.sleep(0.5)


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "ThroughDesktop/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        log("%s %s" % (self.command, self.path))

    def address_string(self):
        return "local"

    def _path(self):
        p = urllib.parse.urlparse(self.path)
        path = p.path or "/"
        if path.startswith(PREFIX):
            path = path[len(PREFIX):] or "/"
        return path, urllib.parse.parse_qs(p.query)

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _stream(self):
        global STREAM_CLIENTS
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        with STREAM_COND:
            STREAM_CLIENTS += 1
        last_gen = -1
        try:
            while True:
                with STREAM_COND:
                    STREAM_COND.wait_for(
                        lambda: STREAM_GEN != last_gen or STREAM_CLIENTS <= 0, timeout=10)
                    gen, frame = STREAM_GEN, STREAM_FRAME
                if STREAM_CLIENTS <= 0:
                    break
                if frame and gen != last_gen:
                    chunk = (b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                             + str(len(frame)).encode("ascii") + b"\r\n\r\n"
                             + frame + b"\r\n")
                    self.wfile.write(chunk)
                    self.wfile.flush()
                    last_gen = gen
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with STREAM_COND:
                STREAM_CLIENTS = max(0, STREAM_CLIENTS - 1)
                STREAM_COND.notify_all()
            self.close_connection = True

    def _static(self, path):
        rel = path.lstrip("/")
        if rel in ("", "/"):
            rel = "index.html"
        if rel == "menu":
            rel = "menu.html"
        full = os.path.normpath(os.path.join(STATIC, rel))
        if not full.startswith(STATIC + os.sep) or not os.path.isfile(full):
            return self._send(404, {"ok": False, "error": "not found"})
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        with open(full, "rb") as f:
            data = f.read()
        self._send(200, data, ctype)

    def do_GET(self):
        path, q = self._path()
        try:
            if path == "/api/audio":
                return self._send(200, api_audio())
            if path == "/api/drm":
                return self._send(200, api_drm())
            if path == "/api/stream":
                return self._stream()
            if path == "/api/status":
                return self._send(200, api_status())
            if path == "/api/screenshot":
                return self._send(200, api_screenshot())
            if path == "/api/config":
                return self._send(200, {"ok": True, "config": load_cfg()})
            if path == "/api/apps":
                return self._send(200, api_apps())
            if path == "/api/version":
                return self._send(200, {"ok": True, "version": _version()})
            if path.startswith("/api/"):
                return self._send(404, {"ok": False, "error": "unknown api"})
            return self._static(path)
        except Exception as e:
            log("GET %s failed: %s" % (path, traceback.format_exc()))
            self._send(500, {"ok": False, "error": str(e)})

    def do_POST(self):
        path, q = self._path()
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length < 0 or length > MAX_BODY:
                self.close_connection = True
                return self._send(413, {"ok": False, "error": "too large"})
            raw = self.rfile.read(length) if length else b"{}"
            try:
                payload = json.loads(raw.decode("utf-8")) if raw else {}
            except Exception:
                payload = {}
            if path == "/api/programs":
                return self._send(200, api_programs_set(payload))
            if path == "/api/launch":
                return self._send(200, api_launch(payload))
            if path == "/api/home":
                return self._send(200, api_home())
            if path == "/api/close-windows":
                return self._send(200, api_close_windows())
            if path == "/api/close-window":
                return self._send(200, api_close_window(payload))
            if path == "/api/window":
                return self._send(200, api_window(payload))
            if path == "/api/open-url":
                return self._send(200, api_open_url(payload))
            if path == "/api/display/on":
                return self._send(200, sudo("display-on"))
            if path == "/api/display/off":
                cfg = load_cfg()
                cfg["current"] = None
                save_cfg(cfg)
                return self._send(200, sudo("display-off"))
            if path == "/api/input":
                return self._send(200, api_input(payload))
            if path == "/api/audio":
                return self._send(200, api_audio(payload))
            if path == "/api/install-deps":
                return self._send(200, sudo("install-deps"))
            return self._send(404, {"ok": False, "error": "unknown api"})
        except Exception as e:
            log("POST %s failed: %s" % (path, traceback.format_exc()))
            self._send(500, {"ok": False, "error": str(e)})


class UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def get_request(self):
        conn, _ = super().get_request()
        return conn, ("local", 0)

    def handle_error(self, request, client_address):
        log("handler error: %s" % traceback.format_exc())


class TcpServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def handle_error(self, request, client_address):
        log("handler error: %s" % traceback.format_exc())


MENU_PORT = 8899  # loopback-only HTTP for the on-screen kiosk menu


def main():
    sock = os.path.join(TARGET, "app.sock")
    try:
        if os.path.exists(sock):
            os.unlink(sock)
    except Exception:
        pass
    os.makedirs(os.path.dirname(sock), exist_ok=True)
    srv = UnixServer(sock, Handler)
    try:
        os.chmod(sock, 0o666)
    except Exception:
        pass
    log("listening on %s (version %s)" % (sock, _version()))
    threading.Thread(target=stream_capture_loop, daemon=True).start()

    # The kiosk chromium loads http://127.0.0.1:8899/menu and calls /api/*
    # on that origin. Bind loopback-only so it is not exposed on the LAN.
    # Retry in the background so a transient port conflict (e.g. an old app
    # instance still shutting down at startup) self-heals without a restart.
    def bind_menu():
        while True:
            try:
                tcp = TcpServer(("127.0.0.1", MENU_PORT), Handler)
                tcp.serve_forever()
                return
            except OSError as e:
                log("menu port %d busy (%s), retry in 2s" % (MENU_PORT, e))
                time.sleep(2)

    threading.Thread(target=bind_menu, daemon=True).start()

    srv.serve_forever()


if __name__ == "__main__":
    main()
