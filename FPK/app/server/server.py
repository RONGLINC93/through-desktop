#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""直通桌面 HTTP service: web admin + on-screen menu + CDP navigation.

Listens on the fnOS gateway Unix socket (no TCP port of its own).
The on-screen menu runs inside a chromium kiosk driven by weston DRM; this
service talks to chromium over the DevTools Protocol to switch what is shown.
"""
import base64
import collections
import json
import mimetypes
import re
import os
import platform
import shutil
import socket
import socketserver
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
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
FNOS_WEB_URL = "http://127.0.0.1:5666/"
SCREEN_MODES = {"desktop": MENU_URL, "fnos": FNOS_WEB_URL}
MAX_BODY = 4 * 1024 * 1024

# Taskbar weather widget: Open-Meteo (no API key), cached for 10 minutes.
# Change these constants if the device is moved to another city.
WEATHER_LAT = 23.1317
WEATHER_LON = 113.266
WEATHER_CITY = "广州"
WEATHER_TTL = 600
WEATHER_CACHE = {"ts": 0.0, "data": None}
WEATHER_LOCK = threading.Lock()

# Fallback city list for the location picker when geocoding is unavailable.
COMMON_PLACES = {
    "广州": ("Guangzhou", 23.1317, 113.266, "广东"),
    "北京": ("Beijing", 39.9075, 116.39723, "北京"),
    "上海": ("Shanghai", 31.22222, 121.45806, "上海"),
    "深圳": ("Shenzhen", 22.54554, 114.0683, "广东"),
    "杭州": ("Hangzhou", 30.27415, 120.15507, "浙江"),
    "成都": ("Chengdu", 30.57227, 104.0668, "四川"),
    "重庆": ("Chongqing", 29.56301, 106.55156, "重庆"),
    "武汉": ("Wuhan", 30.59276, 114.30525, "湖北"),
    "南京": ("Nanjing", 32.06025, 118.79687, "江苏"),
    "西安": ("Xian", 34.34127, 108.9398, "陕西"),
    "天津": ("Tianjin", 39.34336, 117.36155, "天津"),
    "苏州": ("Suzhou", 31.29889, 120.58531, "江苏"),
    "长沙": ("Changsha", 28.22841, 112.93881, "湖南"),
    "郑州": ("Zhengzhou", 34.7466, 113.62537, "河南"),
    "青岛": ("Qingdao", 36.06709, 120.38263, "山东"),
    "厦门": ("Xiamen", 24.47984, 118.08948, "福建"),
    "昆明": ("Kunming", 25.03889, 102.71828, "云南"),
    "香港": ("Hong Kong", 22.3193, 114.1694, "中国香港"),
    "台北": ("Taipei", 25.033, 121.5654, "中国台湾"),
}

# MJPEG live stream: one capture loop feeds every preview client.
STREAM_FPS = 8
STREAM_FRAME = None
STREAM_GEN = 0
STREAM_CLIENTS = 0
STREAM_COND = threading.Condition()

# Notification centre: in-memory, newest first, capped at 50 entries.
NOTIFICATIONS = collections.deque(maxlen=50)
NOTIFY_SEQ = 0
NOTIFY_UNREAD = 0
NOTIFY_LOCK = threading.Lock()

# Fresh installs start with an empty list; the user adds programs in the UI.
DEFAULT_PROGRAMS = []

DEFAULT_CFG = {
    "version": 1,
    "programs": DEFAULT_PROGRAMS,
    "desktop_icons": [],
    "drm_card": "card2",
    "cdp_port": CDP_PORT,
    "autostart": False,
    "screen_mode": "desktop",
    "current": None,
    "audio_card": "alsa_card.pci-0000_01_00.1",
    "audio_profile": "output:hdmi-stereo",
    "audio_sink": "alsa_output.pci-0000_01_00.1.hdmi-stereo",
    "weather": {"lat": WEATHER_LAT, "lon": WEATHER_LON, "city": WEATHER_CITY},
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


def notify(title, body, level='info'):
    """Append a real event to the notification centre (never breaks callers)."""
    global NOTIFY_SEQ, NOTIFY_UNREAD
    try:
        with NOTIFY_LOCK:
            NOTIFY_SEQ += 1
            NOTIFICATIONS.appendleft({
                "id": NOTIFY_SEQ,
                "ts": time.time(),
                "title": str(title),
                "body": str(body),
                "level": level,
                "read": False,
            })
            NOTIFY_UNREAD += 1
    except Exception:
        pass


def api_notifications_get():
    """List notifications, newest first, with the unread count."""
    try:
        with NOTIFY_LOCK:
            items = [dict(x) for x in NOTIFICATIONS]
            return {"ok": True, "items": items, "unread": NOTIFY_UNREAD}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def api_notifications_post(payload):
    """Mark notifications read (all or one id) or clear the whole centre."""
    global NOTIFY_UNREAD
    try:
        action = payload.get("action")
        with NOTIFY_LOCK:
            if action == "read":
                rid = payload.get("id")
                if rid is not None:
                    try:
                        rid = int(rid)
                    except Exception:
                        pass
                for item in NOTIFICATIONS:
                    if rid is None or item.get("id") == rid:
                        item["read"] = True
                NOTIFY_UNREAD = sum(1 for x in NOTIFICATIONS if not x.get("read"))
            elif action == "clear":
                NOTIFICATIONS.clear()
                NOTIFY_UNREAD = 0
            else:
                return {"ok": False, "error": "unknown notification action"}
            items = [dict(x) for x in NOTIFICATIONS]
            return {"ok": True, "items": items, "unread": NOTIFY_UNREAD}
    except Exception as e:
        return {"ok": False, "error": str(e)}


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
    # Four built-in desktop icons (此电脑/应用/浏览器/飞牛web) are also
    # controllable from the management page's program-control grid.
    desktop_icons = []
    try:
        desktop_icons = wsclient.menu_desktop_icons(cfg.get("cdp_port", CDP_PORT))
    except Exception:
        pass
    if not desktop_icons:
        # Fallback when the desktop page hasn't reloaded the new static file yet.
        desktop_icons = [
            {"kind": k, "name": n, "glyph": g,
             "id": "@sys:" + k, "type": "sys", "target": "", "run": False}
            for k, n, g in (
                ("computer", "此电脑", "icons/computer.svg"),
                ("apps", "应用", "icons/apps.svg"),
                ("browser", "浏览器", "icons/browser.svg"),
                ("fnos", "飞牛web", "icons/fnos.png"),
                ("trash", "回收站",
                 "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='%23e2e8f0' stroke-width='1.8'%3E%3Cpath d='M4%207h16M9%207V4h6v3M6%207l1%2013h10l1-13M10%2011v6M14%2011v6'/%3E%3C/svg%3E"),
            )
        ]
    return {
        "ok": True,
        "display": {"service": active, "cdp_ready": cdp_ready},
        "programs": cfg.get("programs", []),
        "desktop_icons": desktop_icons,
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
    old_card = cfg.get("drm_card", "")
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
                      "icon": str(p.get("icon") or "▣").strip()[:256],
                      "enabled": bool(p.get("enabled", True))})
    cfg["programs"] = clean
    # Desktop shortcuts are snapshots of a program, independent of the
    # program list, so removing a program does not silently drop its icon.
    if "desktop_icons" in payload:
        icons = payload.get("desktop_icons")
        if isinstance(icons, list):
            clean_icons = []
            for d in icons:
                if not isinstance(d, dict):
                    continue
                did = str(d.get("id") or "").strip()
                dname = str(d.get("name") or "").strip()
                dtarget = str(d.get("target") or "").strip()
                if not did or not dname or not dtarget:
                    continue
                clean_icons.append({"id": did, "name": dname,
                                    "type": d.get("type") if d.get("type") in ("web", "native") else "web",
                                    "target": dtarget,
                                    "icon": str(d.get("icon") or "▣").strip()[:256]})
            cfg["desktop_icons"] = clean_icons
    if payload.get("drm_card"):
        cfg["drm_card"] = str(payload["drm_card"])[:16]
    if "autostart" in payload:
        cfg["autostart"] = bool(payload["autostart"])
    save_cfg(cfg)
    sudo("write-unit")
    card_changed = bool(payload.get("drm_card")) and cfg.get("drm_card") != old_card
    if card_changed:
        sudo("display-off")
        sudo("display-on")
        notify("显示输出", "已切换到 %s" % cfg["drm_card"])
    else:
        notify("程序管理", "程序列表已保存")
    return {"ok": True, "programs": clean, "desktop_icons": cfg.get("desktop_icons", [])}


def find_program(pid):
    for p in load_cfg().get("programs", []):
        if p.get("id") == pid:
            return p
    return None


def _record_recent(prog):
    """Remember a launched program: dedupe by id, newest first, max 10."""
    try:
        cfg = load_cfg()
        raw = cfg.get("recent")
        recent = list(raw) if isinstance(raw, list) else []
        pid = str(prog.get("id") or "")
        recent = [r for r in recent
                  if not (isinstance(r, dict) and str(r.get("id") or "") == pid)]
        recent.insert(0, {
            "id": prog.get("id"),
            "name": prog.get("name"),
            "type": prog.get("type"),
            "target": prog.get("target"),
            "icon": prog.get("icon"),
        })
        cfg["recent"] = recent[:10]
        save_cfg(cfg)
    except Exception:
        pass


def api_launch(payload):
    """Launch a program onto the display."""
    pid = payload.get("id")
    # Built-in desktop icon (id prefixed "@sys:") — open via the menu page.
    if isinstance(pid, str) and pid.startswith("@sys:"):
        kind = pid.split(":", 1)[1]
        cfg = load_cfg()
        if service_active() != "active":
            r = sudo("display-on")
            if not r.get("ok"):
                return r
            time.sleep(4)
        try:
            wsclient.menu_open_sys(kind, cfg.get("cdp_port", CDP_PORT))
            notify("程序启动", "已启动 %s" % kind)
            return {"ok": True, "launched": kind}
        except Exception as e:
            return {"ok": False, "error": "desktop icon open failed: %s" % e}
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
    _record_recent(prog)
    notify("程序启动", "已启动 %s" % prog["name"])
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


def _apply_screen_mode(mode, cfg=None):
    """Persist and immediately apply the fullscreen display mode."""
    if mode not in SCREEN_MODES:
        return {"ok": False, "error": "unknown screen mode"}
    cfg = cfg if cfg is not None else load_cfg()
    url = SCREEN_MODES[mode]
    cfg["screen_mode"] = mode
    cfg["menu_url"] = url
    save_cfg(cfg)
    # Keep DH_MENU in the systemd unit in sync so the mode survives a restart.
    sudo("write-unit")
    live = False
    try:
        wsclient.kiosk_navigate(url, cfg.get("cdp_port", CDP_PORT))
        live = True
    except Exception as e:
        log("screen mode navigate failed: %s" % e)
    return {"ok": True, "mode": mode, "url": url, "live": live}


def api_screen_mode(payload):
    mode = str(payload.get("mode") or "").strip()
    r = _apply_screen_mode(mode)
    if r.get("ok"):
        notify("显示模式", "已切换到%s" % ("飞牛web" if mode == "fnos" else "直通桌面"))
    return r


def api_exit_fullscreen():
    """Force a fnOS app window out of fullscreen.

    In --kiosk the Fullscreen API exit is swallowed, so a video player's exit
    button cannot leave fullscreen. The injected page hijack beacons here when
    exitFullscreen() is called; we restore the window via CDP, which also
    clears document.fullscreenElement.
    """
    cfg = load_cfg()
    try:
        restored = wsclient.cdp_normalize_fullscreen(
            cfg.get("cdp_port", CDP_PORT), keep_url=SCREEN_MODES["fnos"])
        return {"ok": True, "restored": restored}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def api_home():
    """Return home for the current mode.

    Desktop mode: close program windows and keep the menu. fnOS mode: return
    to the fnOS main page, closing any app windows opened inside fnOS (do NOT
    switch back to through-desktop).
    """
    cfg = load_cfg()
    if cfg.get("screen_mode") == "fnos":
        try:
            closed = wsclient.fnos_home(FNOS_WEB_URL,
                                        cfg.get("cdp_port", CDP_PORT))
            return {"ok": True, "closed": closed, "mode": "fnos"}
        except Exception as e:
            log("fnos home failed: %s" % e)
            return {"ok": False, "error": str(e)}
    try:
        closed = _close_all_program_windows(cfg.get("cdp_port", CDP_PORT))
        cfg["current"] = None
        save_cfg(cfg)
        return {"ok": True, "closed": closed}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def api_close_windows():
    """Close all program windows (keep the desktop/menu window intact)."""
    r = api_home()
    if r.get("ok"):
        notify("窗口关闭", "已关闭所有窗口")
    return r


def _window_display_name(payload):
    """Best-effort label for a closed window, from payload or current config."""
    name = str(payload.get("name") or "").strip()
    if name:
        return name
    pid = str(payload.get("id") or "").strip()
    if pid.startswith("@sys:"):
        return pid.split(":", 1)[1]
    if pid:
        prog = find_program(pid)
        if prog and prog.get("name"):
            return str(prog["name"])
        cfg = load_cfg()
        try:
            for w in wsclient.menu_windows(cfg.get("cdp_port", CDP_PORT)):
                if str(w.get("id") or "") == pid:
                    return str(w.get("title") or w.get("name") or pid)
        except Exception:
            pass
        return pid
    url = str(payload.get("url") or "").strip()
    if url:
        return url
    return "窗口"


def api_close_window(payload):
    """Close a single program window identified by its id or target url."""
    cfg = load_cfg()
    pid = str(payload.get("id") or "").strip()
    # Built-in desktop icon (id prefixed "@sys:") — close via the menu page.
    if pid.startswith("@sys:"):
        kind = pid.split(":", 1)[1]
        try:
            wsclient.menu_close_sys(kind, cfg.get("cdp_port", CDP_PORT))
            notify("窗口关闭", "已关闭 %s" % _window_display_name(payload))
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": "desktop icon close failed: %s" % e}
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
    notify("窗口关闭", "已关闭 %s" % _window_display_name(payload))
    return {"ok": True}


def api_display_on():
    r = sudo("display-on")
    if r.get("ok"):
        notify("大屏控制", "大屏已打开")
    return r


def api_display_off():
    cfg = load_cfg()
    cfg["current"] = None
    save_cfg(cfg)
    r = sudo("display-off")
    if r.get("ok"):
        notify("大屏控制", "大屏已关闭")
    return r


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
    # 切换声卡 profile 会重建 sink，旧默认设备/静音状态可能失效；
    # 配置落盘后再统一应用一次，避免下次播放仍是哑的。
    if action == "profile":
        applied = sudo("audio-apply")
        if not applied.get("ok"):
            return {"ok": False,
                    "error": "profile set but audio reapply failed: " +
                    (applied.get("err") or applied.get("out") or "")}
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


def _diag_item(iid, label, ok, detail, fix=None, fix_label="修复"):
    return {"id": iid, "label": label, "ok": bool(ok), "detail": str(detail),
            "fix": fix, "fix_label": fix_label}


def api_diagnostics():
    """Read-only health scan for runtime dependencies and services."""
    cfg = load_cfg()
    items = []
    missing = []
    for name in ("chromium", "weston"):
        if not (shutil.which(name) or os.path.exists("/usr/bin/" + name)):
            missing.append(name)
    items.append(_diag_item("deps", "浏览器与合成器", not missing,
                            "已安装 chromium、weston" if not missing else "缺少：" + "、".join(missing),
                            "install_deps" if missing else None, "安装依赖"))

    active = service_active()
    items.append(_diag_item("service", "管理服务", active == "active",
                            "through-desktop.service：" + active, None))

    try:
        tabs = wsclient.cdp_targets(cfg.get("cdp_port", CDP_PORT))
        cdp_ok, cdp_detail = True, "CDP 就绪（%d 个页面）" % len(tabs)
    except Exception as e:
        cdp_ok, cdp_detail = False, str(e)
    items.append(_diag_item("cdp", "大屏调试通道", cdp_ok, cdp_detail,
                            "display_on" if not cdp_ok else None, "重启大屏"))

    r = sudo("audio-list")
    try:
        audio = json.loads((r.get("out") or "").strip().splitlines()[-1])
        audio_ok = bool(r.get("ok")) and bool(audio.get("ok"))
        audio_detail = ("发现 %d 个输出设备" % len(audio.get("sinks") or [])
                        if audio_ok else (audio.get("error") or "读取失败"))
    except Exception as e:
        audio_ok = False
        audio_detail = str(e) or (r.get("err") or "读取失败")
    items.append(_diag_item("audio", "音频设备", audio_ok, audio_detail,
                            "audio_apply" if not audio_ok else None, "重新应用声音"))

    d = api_drm()
    card_name = cfg.get("drm_card", "")
    card = next((c for c in (d.get("cards") or []) if c.get("name") == card_name), None)
    if not d.get("ok"):
        drm_ok, drm_detail = False, d.get("error") or "读取显卡失败"
    elif not card:
        drm_ok, drm_detail = False, "未找到当前配置 %s" % card_name
    elif not card.get("connected"):
        drm_ok, drm_detail = False, "%s 无已连接接口" % card_name
    else:
        ports = [p["name"] for p in card.get("ports", []) if p.get("status") == "connected"]
        drm_ok, drm_detail = True, "%s 已连接：%s" % (card_name, "、".join(ports))
    items.append(_diag_item("drm", "显示输出", drm_ok, drm_detail, None))

    want = bool(cfg.get("autostart"))
    try:
        p = subprocess.run(["systemctl", "is-enabled", "through-desktop.service"],
                           capture_output=True, text=True, timeout=5)
        actual = str(p.stdout or "").strip().startswith("enabled")
        auto_detail = "期望=%s，实际=%s" % ("开启" if want else "关闭", "开启" if actual else "关闭")
    except Exception as e:
        actual, auto_detail = False, str(e)
    auto_ok = want == actual
    items.append(_diag_item("autostart", "开机自启", auto_ok, auto_detail,
                            "write_unit" if not auto_ok else None, "重建服务单元"))

    failed = sum(1 for it in items if not it["ok"])
    return {"ok": True, "items": items,
            "summary": {"total": len(items), "failed": failed,
                        "time": time.strftime("%Y-%m-%d %H:%M:%S")}}


def api_diagnostics_fix(payload):
    action = str(payload.get("action") or "")
    if action == "install_deps":
        r, label = sudo("install-deps"), "依赖安装"
    elif action == "write_unit":
        r, label = sudo("write-unit"), "服务单元重建"
    elif action == "display_on":
        r, label = sudo("display-on"), "大屏重启"
    elif action == "audio_apply":
        r, label = sudo("audio-apply"), "声音设置重新应用"
    else:
        return {"ok": False, "error": "未知修复动作"}
    if r.get("ok"):
        notify("诊断修复", label + "完成")
    result = dict(r)
    result["action"] = action
    return result


def api_network():
    """List network interfaces with IPv4/IPv6 addresses for the taskbar popup."""
    ip_bin = "/usr/bin/ip" if os.path.exists("/usr/bin/ip") else "ip"
    try:
        r = subprocess.run([ip_bin, "-j", "addr", "show"],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=5, text=True)
        items = json.loads(r.stdout or "[]")
    except Exception as e:
        return {"ok": False, "error": str(e)}
    links = []
    for it in items:
        name = it.get("ifname") or ""
        addr_info = it.get("addr_info") or []
        ipv4 = []
        for a in addr_info:
            if a.get("family") != "inet" or not a.get("local"):
                continue
            prefix = max(0, min(32, int(a.get("prefixlen") or 24)))
            bits = (0xffffffff << (32 - prefix)) & 0xffffffff
            mask = ".".join(str((bits >> shift) & 0xff) for shift in (24, 16, 8, 0))
            ipv4.append({"address": a["local"], "prefix": prefix, "mask": mask})
        ipv6 = [a.get("local", "") for a in addr_info
                if a.get("family") == "inet6" and a.get("local")]
        try:
            state = open("/sys/class/net/%s/operstate" % name).read().strip()
        except Exception:
            state = it.get("operstate") or ""
        links.append({"name": name, "state": state,
                      "mac": it.get("address") or "",
                      "ipv4": ipv4, "ipv6": ipv6})
    gateway = ""
    try:
        for line in open("/proc/net/route"):
            f = line.split()
            if len(f) > 2 and f[1] == "00000000" and f[2] != "00000000":
                gateway = ".".join(str(int(f[2][i:i + 2], 16)) for i in (6, 4, 2, 0))
                break
    except Exception:
        pass
    dns = []
    try:
        for line in open("/etc/resolv.conf"):
            f = line.split()
            if len(f) >= 2 and f[0] == "nameserver" and f[1] not in dns:
                dns.append(f[1])
    except Exception:
        pass
    return {"ok": True, "links": links, "gateway": gateway, "dns": dns}


def api_system():
    """Live system information from /proc, platform and os helpers.

    Every field is always present; unreadable sources fall back to safe zeros.
    """
    result = {
        "ok": True,
        "hostname": "unknown",
        "os": "",
        "kernel": "",
        "uptime": 0.0,
        "cpu": {"model": "", "cores": 1, "usage": 0.0},
        "memory": {"total": 0, "used": 0, "percent": 0.0},
        "disks": [{"mount": "/", "total": 0, "used": 0, "percent": 0.0},
                  {"mount": "/vol1", "total": 0, "used": 0, "percent": 0.0}],
        "load": [0.0, 0.0, 0.0],
    }
    try:
        result["hostname"] = socket.gethostname()
    except Exception:
        pass
    try:
        result["os"] = platform.platform()
    except Exception:
        pass
    try:
        result["kernel"] = platform.release()
    except Exception:
        pass
    # CPU model (first "model name" line) and logical core count.
    try:
        result["cpu"]["cores"] = int(os.cpu_count() or 1)
    except Exception:
        pass
    try:
        with open("/proc/cpuinfo", encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.strip().lower().startswith("model name"):
                    result["cpu"]["model"] = line.split(":", 1)[1].strip()
                    break
    except Exception:
        pass
    # CPU usage: two /proc/stat samples ~0.25s apart.
    try:
        def _stat_sample():
            with open("/proc/stat", encoding="utf-8") as f:
                fields = f.readline().split()[1:]
            vals = [int(x) for x in fields]
            idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
            return idle, sum(vals)
        idle1, total1 = _stat_sample()
        time.sleep(0.25)
        idle2, total2 = _stat_sample()
        delta_total, delta_idle = total2 - total1, idle2 - idle1
        if delta_total > 0:
            usage = (1.0 - delta_idle / float(delta_total)) * 100.0
            result["cpu"]["usage"] = round(max(0.0, min(100.0, usage)), 1)
    except Exception:
        pass
    # Memory: MemTotal - MemAvailable is the real used amount on modern kernels.
    try:
        mem = {}
        with open("/proc/meminfo", encoding="utf-8") as f:
            for line in f:
                key, _, rest = line.partition(":")
                parts = rest.strip().split()
                if parts:
                    mem[key.strip()] = int(parts[0]) * 1024
        total = mem.get("MemTotal", 0)
        available = mem.get("MemAvailable")
        if available is None:
            available = mem.get("MemFree", 0) + mem.get("Buffers", 0) + mem.get("Cached", 0)
        used = max(0, total - available)
        result["memory"] = {
            "total": total,
            "used": used,
            "percent": round(used * 100.0 / total, 1) if total else 0.0,
        }
    except Exception:
        pass
    # Uptime in seconds.
    try:
        with open("/proc/uptime", encoding="utf-8") as f:
            result["uptime"] = float(f.read().split()[0])
    except Exception:
        pass
    # Disk usage for root and the NAS data volume.
    disks = []
    for mount in ("/", "/vol1"):
        try:
            st = os.statvfs(mount)
            total = st.f_blocks * st.f_frsize
            used = (st.f_blocks - st.f_bfree) * st.f_frsize
            disks.append({"mount": mount, "total": total, "used": used,
                          "percent": round(used * 100.0 / total, 1) if total else 0.0})
        except Exception:
            disks.append({"mount": mount, "total": 0, "used": 0, "percent": 0.0})
    result["disks"] = disks
    try:
        result["load"] = [round(float(x), 2) for x in os.getloadavg()]
    except Exception:
        pass
    return result


def weather_location():
    """Return configured weather location, falling back to the compiled default."""
    cfg = load_cfg()
    w = cfg.get("weather") or {}
    try:
        lat = float(w.get("lat"))
        lon = float(w.get("lon"))
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError("out of range")
    except Exception:
        lat, lon = WEATHER_LAT, WEATHER_LON
    city = str(w.get("city") or "").strip() or WEATHER_CITY
    return lat, lon, city


def api_weather_search(q):
    """Search place names via Open-Meteo geocoding, with a local fallback list."""
    q = (q or "").strip()
    if not q:
        return {"ok": True, "results": []}
    results = []
    try:
        url = ("https://geocoding-api.open-meteo.com/v1/search"
               "?name=%s&count=8&language=zh&format=json" % urllib.parse.quote(q))
        req = urllib.request.Request(url, headers={"User-Agent": "ThroughDesktop/1.0"})
        with urllib.request.urlopen(req, timeout=6) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        for r in payload.get("results") or []:
            results.append({
                "name": r.get("name") or "",
                "lat": r.get("latitude"),
                "lon": r.get("longitude"),
                "region": " ".join(x for x in (r.get("admin1"), r.get("country")) if x),
            })
    except Exception:
        pass
    if not results:
        low = q.lower()
        for name, (en, lat, lon, region) in COMMON_PLACES.items():
            if low in name.lower() or low in en.lower() or name.lower() in low or en.lower() in low:
                results.append({"name": name, "lat": lat, "lon": lon, "region": region})
    return {"ok": True, "results": results[:8]}


def api_weather_location_set(payload):
    """Persist the selected weather location and invalidate the weather cache."""
    global WEATHER_CACHE
    try:
        lat = float(payload.get("lat"))
        lon = float(payload.get("lon"))
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError("坐标超出范围")
    except Exception:
        return {"ok": False, "error": "经纬度无效"}
    city = str(payload.get("city") or "").strip()
    if not city:
        city = "%.4f, %.4f" % (lat, lon)
    cfg = load_cfg()
    cfg["weather"] = {"lat": lat, "lon": lon, "city": city}
    save_cfg(cfg)
    # No manual cache clear: api_weather() keys its cache by lat/lon/city,
    # so switching back to a recent location still works if the network is down.
    notify("天气设置", "天气地点已更新")
    return {"ok": True, "location": cfg["weather"]}


def api_weather():
    """Current weather for the taskbar widget, cached to avoid rate limits."""
    global WEATHER_CACHE
    now = time.time()
    lat, lon, city = weather_location()
    with WEATHER_LOCK:
        cached = WEATHER_CACHE["data"]
        if (cached and cached.get("v") == 2
                and cached.get("lat") == lat and cached.get("lon") == lon
                and cached.get("city") == city
                and now - WEATHER_CACHE["ts"] < WEATHER_TTL):
            return cached
    try:
        url = ("https://api.open-meteo.com/v1/forecast"
               "?latitude=%s&longitude=%s"
               "&current=temperature_2m,relative_humidity_2m,apparent_temperature,"
               "is_day,precipitation,weather_code,wind_speed_10m,wind_direction_10m"
               "&daily=weather_code,temperature_2m_max,temperature_2m_min,sunrise,sunset,"
               "precipitation_probability_max,wind_speed_10m_max"
               "&forecast_days=4&timezone=auto"
               % (lat, lon))
        req = urllib.request.Request(url, headers={"User-Agent": "ThroughDesktop/1.0"})
        raw = None
        last_error = None
        for _ in range(3):
            try:
                with urllib.request.urlopen(req, timeout=6) as resp:
                    raw = json.loads(resp.read().decode("utf-8"))
                break
            except Exception as e:
                last_error = e
        if raw is None:
            raise last_error
        cur = raw.get("current") or {}
        daily = raw.get("daily") or {}
        days = []
        for i, date in enumerate(daily.get("time") or []):
            def at(key):
                arr = daily.get(key) or []
                return arr[i] if i < len(arr) else None
            days.append({
                "date": date,
                "code": at("weather_code"),
                "max": at("temperature_2m_max"),
                "min": at("temperature_2m_min"),
                "sunrise": at("sunrise"),
                "sunset": at("sunset"),
                "pop": at("precipitation_probability_max"),
                "wind": at("wind_speed_10m_max"),
            })
        data = {
            "v": 2,
            "ok": True,
            "city": city,
            "lat": lat,
            "lon": lon,
            "temperature": cur.get("temperature_2m"),
            "code": cur.get("weather_code"),
            "time": cur.get("time") or "",
            "current": {
                "temperature": cur.get("temperature_2m"),
                "apparent": cur.get("apparent_temperature"),
                "humidity": cur.get("relative_humidity_2m"),
                "precipitation": cur.get("precipitation"),
                "code": cur.get("weather_code"),
                "is_day": cur.get("is_day"),
                "wind_speed": cur.get("wind_speed_10m"),
                "wind_dir": cur.get("wind_direction_10m"),
                "time": cur.get("time") or "",
            },
            "daily": days,
            "updated": int(now),
        }
        with WEATHER_LOCK:
            WEATHER_CACHE = {"ts": now, "data": data}
        return data
    except Exception as e:
        with WEATHER_LOCK:
            stale = WEATHER_CACHE["data"]
        if stale:
            return stale
        return {"ok": False, "error": str(e)}


def api_trash_get():
    """List persisted trash entries."""
    try:
        cfg = load_cfg()
        items = cfg.get("trash")
        return {"ok": True, "items": list(items) if isinstance(items, list) else []}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def api_trash_post(payload):
    """Add / restore / clear trash entries, keeping the source lists in sync."""
    try:
        cfg = load_cfg()
        raw = cfg.get("trash")
        trash = list(raw) if isinstance(raw, list) else []
        action = payload.get("action")
        if action == "add":
            item = payload.get("item")
            if not isinstance(item, dict):
                return {"ok": False, "error": "item must be an object"}
            orig_id = str(item.get("id") or "")
            origin = item.get("origin") or "program"
            entry = {
                "id": "t%d" % time.time_ns(),
                "orig_id": orig_id,
                "name": str(item.get("name") or ""),
                "type": item.get("type") or "web",
                "target": str(item.get("target") or ""),
                "icon": item.get("icon") or "▣",
                "origin": origin,
                "deleted_at": time.time(),
            }
            trash.append(entry)
            if origin == "program":
                progs = cfg.get("programs")
                if isinstance(progs, list):
                    cfg["programs"] = [p for p in progs
                                       if not (isinstance(p, dict)
                                               and str(p.get("id") or "") == orig_id)]
            elif origin == "desktop":
                icons = cfg.get("desktop_icons")
                if isinstance(icons, list):
                    cfg["desktop_icons"] = [d for d in icons
                                            if not (isinstance(d, dict)
                                                    and str(d.get("id") or "") == orig_id)]
            cfg["trash"] = trash
            save_cfg(cfg)
            return {"ok": True, "items": trash}
        if action == "restore":
            rid = str(payload.get("id") or "")
            entry = None
            for it in trash:
                if str(it.get("id") or "") == rid:
                    entry = it
                    break
            if entry is None:
                return {"ok": False, "error": "trash item not found"}
            orig_id = str(entry.get("orig_id") or entry.get("id") or "")
            origin = entry.get("origin")
            restored = {"id": orig_id, "name": entry.get("name"),
                        "type": entry.get("type"), "target": entry.get("target"),
                        "icon": entry.get("icon")}
            if origin == "program":
                progs = cfg.get("programs")
                progs = list(progs) if isinstance(progs, list) else []
                if not any(isinstance(p, dict) and str(p.get("id") or "") == orig_id
                           for p in progs):
                    restored["enabled"] = True
                    progs.append(restored)
                cfg["programs"] = progs
            elif origin == "desktop":
                icons = cfg.get("desktop_icons")
                icons = list(icons) if isinstance(icons, list) else []
                if not any(isinstance(d, dict) and str(d.get("id") or "") == orig_id
                           for d in icons):
                    icons.append(restored)
                cfg["desktop_icons"] = icons
            cfg["trash"] = [it for it in trash if str(it.get("id") or "") != rid]
            save_cfg(cfg)
            return {"ok": True, "items": cfg["trash"]}
        if action == "clear":
            cfg["trash"] = []
            save_cfg(cfg)
            return {"ok": True, "items": []}
        return {"ok": False, "error": "unknown trash action"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def api_recent_get():
    """List recently launched programs, newest first (max 10)."""
    try:
        cfg = load_cfg()
        items = cfg.get("recent")
        return {"ok": True, "items": list(items)[:10] if isinstance(items, list) else []}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def api_recent_post(payload):
    """Add a local launch to history, or clear the recent-launch history."""
    try:
        action = payload.get("action")
        if action == "clear":
            cfg = load_cfg()
            cfg["recent"] = []
            save_cfg(cfg)
            return {"ok": True, "items": []}
        if action == "add":
            item = payload.get("item")
            if not isinstance(item, dict):
                return {"ok": False, "error": "item must be an object"}
            _record_recent(item)
            return api_recent_get()
        return {"ok": False, "error": "unknown recent action"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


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
            if path == "/api/network":
                return self._send(200, api_network())
            if path == "/api/weather":
                return self._send(200, api_weather())
            if path == "/api/weather/search":
                return self._send(200, api_weather_search((q.get("q") or [""])[0]))
            if path.startswith("/api/weather/"):
                return self._send(404, {"ok": False, "error": "unknown api"})
            if path == "/api/stream":
                return self._stream()
            if path == "/api/status":
                return self._send(200, api_status())
            if path == "/api/diagnostics":
                return self._send(200, api_diagnostics())
            if path == "/api/screenshot":
                return self._send(200, api_screenshot())
            if path == "/api/config":
                return self._send(200, {"ok": True, "config": load_cfg()})
            if path == "/api/apps":
                return self._send(200, api_apps())
            if path == "/api/version":
                return self._send(200, {"ok": True, "version": _version()})
            if path == "/api/exit-fullscreen":
                return self._send(200, api_exit_fullscreen())
            if path == "/api/notifications":
                return self._send(200, api_notifications_get())
            if path == "/api/system":
                return self._send(200, api_system())
            if path == "/api/trash":
                return self._send(200, api_trash_get())
            if path == "/api/recent":
                return self._send(200, api_recent_get())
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
            if path == "/api/weather/location":
                return self._send(200, api_weather_location_set(payload))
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
                return self._send(200, api_display_on())
            if path == "/api/display/off":
                return self._send(200, api_display_off())
            if path == "/api/screen-mode":
                return self._send(200, api_screen_mode(payload))
            if path == "/api/input":
                return self._send(200, api_input(payload))
            if path == "/api/audio":
                return self._send(200, api_audio(payload))
            if path == "/api/install-deps":
                r = sudo("install-deps")
                if r.get("ok"):
                    notify("系统维护", "依赖安装完成")
                return self._send(200, r)
            if path == "/api/diagnostics/fix":
                return self._send(200, api_diagnostics_fix(payload))
            if path == "/api/notifications":
                return self._send(200, api_notifications_post(payload))
            if path == "/api/trash":
                return self._send(200, api_trash_post(payload))
            if path == "/api/recent":
                return self._send(200, api_recent_post(payload))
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

    # Keep the fnOS window.open hijack in place while that mode is active, so
    # apps launched from the fullscreen fnOS page open as small windows instead
    # of covering the home page. Idempotent; also covers startup and any target
    # recreation after a reload/restart.
    def fnos_popup_loop():
        while True:
            try:
                if load_cfg().get("screen_mode") == "fnos":
                    wsclient.fnos_small_popups(load_cfg().get("cdp_port", CDP_PORT))
            except Exception:
                pass
            time.sleep(2)

    threading.Thread(target=fnos_popup_loop, daemon=True).start()

    srv.serve_forever()


if __name__ == "__main__":
    main()
