"""Minimal WebSocket client for Chrome DevTools Protocol (stdlib only).

Implements just enough of RFC6455 to send a CDP command and read its reply.
No third-party dependency (the NAS has no websocket-client installed).
"""
import base64
import hashlib
import json
import os
import socket
import struct
import urllib.request
from urllib.parse import urlparse

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class WsError(Exception):
    pass


def http_json(url, timeout=5):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


# --- Desktop (menu page) window control -----------------------------------
# Programs run as embedded iframe windows inside the persistent /menu desktop,
# not as standalone Chromium windows. These helpers drive the menu page's own
# window manager (openProg/closeWin/toggleMaxWin/...) over CDP Runtime.evaluate,
# so every control surface (menu + preview + admin) shares one window set.

def _menu_ws(port=9222, timeout=10):
    """Connect to the persistent desktop/menu page target."""
    for t in cdp_targets(port):
        if t.get("type") == "page" and MENU_MARK in t.get("url", ""):
            return WS(t["webSocketDebuggerUrl"], timeout=timeout).connect()
    raise WsError("menu page not found")


def menu_eval(expression, port=9222, timeout=10):
    """Evaluate JS in the menu page and return its by-value result."""
    ws = _menu_ws(port, timeout)
    try:
        r = ws.command("Runtime.evaluate",
                       {"expression": expression, "returnByValue": True},
                       timeout=timeout)
        res = (r.get("result") or {})
        exc = res.get("exceptionDetails")
        if exc:
            raise WsError("menu eval error: %s" %
                          (exc.get("text") or exc.get("exception", {}).get("description", "")))
        return (res.get("result") or {}).get("value")
    finally:
        ws.close()


def menu_windows(port=9222):
    """Return the menu page's open program windows as a normalized list."""
    v = menu_eval(
        "JSON.stringify((typeof wins!=='undefined'?wins:[]).map("
        "w=>({id:w.id,name:w.name,url:w.target,min:!!w.min,max:!!w.max,embedded:true})))", port)
    return json.loads(v) if v else []


def menu_open_prog(prog, port=9222):
    """Open a program as a desktop window via the menu page's openProg()."""
    expr = "openProg(%s); 'ok'" % json.dumps(prog, ensure_ascii=False)
    return menu_eval(expr, port)


def menu_desktop_icons(port=9222):
    """Return the four built-in desktop icons with their running state."""
    v = menu_eval("typeof desktopSysIcons!=='undefined'?desktopSysIcons():'[]'", port)
    return json.loads(v) if v else []


def menu_open_sys(kind, port=9222):
    """Open a built-in desktop icon by kind via the menu page."""
    return menu_eval("openSysIcon(%s); 'ok'" % json.dumps(kind), port)


def menu_close_sys(kind, port=9222):
    """Close a built-in desktop icon by kind via the menu page."""
    return menu_eval("closeSysIcon(%s); 'ok'" % json.dumps(kind), port)


def menu_close_all(port=9222):
    menu_eval("closeAll(); 'ok'", port)
    return True


def menu_close_window(match, port=9222):
    """Close the desktop window whose id or url contains *match*."""
    expr = ("(()=>{var m=%s;var ws=(typeof wins!=='undefined'?wins:[]);"
            "var w=ws.find(function(x){return x.id&&x.id===m});"
            "if(!w)w=ws.find(function(x){return x.target&&x.target===m});"
            "if(!w)w=ws.find(function(x){return x.target&&x.target.indexOf(m)>=0});"
            "if(!w)return false;closeWin(w);return true})()") % json.dumps(str(match))
    return bool(menu_eval(expr, port))


def menu_window_state(action, port=9222):
    """maximize/restore/minimize the topmost open desktop program window."""
    action = str(action or "")
    if action not in ("maximize", "restore", "minimize"):
        raise WsError("unsupported window action: %s" % action)
    if action == "maximize":
        body = "if(w.min)restoreWin(w);if(!w.max)toggleMaxWin(w);"
    elif action == "restore":
        body = "if(w.min)restoreWin(w);if(w.max)toggleMaxWin(w);"
    else:  # minimize -> hide into the taskbar (menu page keeps the window)
        body = "if(!w.min)minimizeWin(w);"
    expr = (
        "(()=>{var ws=(typeof wins!=='undefined'?wins:[]).filter(function(w){return !w.min});"
        "var w=ws[ws.length-1]||(typeof wins!=='undefined'?wins[wins.length-1]:null);"
        "if(!w)return false;%s return true})()"
    ) % body
    return bool(menu_eval(expr, port))


class WS:
    def __init__(self, url, timeout=5):
        u = urlparse(url)
        self.host = u.hostname
        self.port = u.port or 80
        self.path = u.path or "/"
        self.timeout = timeout
        self.sock = None
        self._buf = b""

    def connect(self):
        s = socket.create_connection((self.host, self.port), self.timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (
            "GET %s HTTP/1.1\r\n"
            "Host: %s:%d\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            "Sec-WebSocket-Key: %s\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        ) % (self.path, self.host, self.port, key)
        s.sendall(req.encode())
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = s.recv(4096)
            if not chunk:
                raise WsError("handshake closed")
            data += chunk
        head, _, rest = data.partition(b"\r\n\r\n")
        if b"101" not in head.split(b"\r\n")[0]:
            raise WsError("handshake failed: %s" % head[:120].decode("latin1"))
        accept = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
        if accept.encode() not in head:
            raise WsError("handshake accept mismatch")
        self.sock = s
        self._buf = rest
        return self

    def _recv_exact(self, n):
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise WsError("connection closed")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def send(self, obj):
        payload = json.dumps(obj).encode()
        n = len(payload)
        mask = os.urandom(4)
        header = bytearray([0x81])
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += struct.pack("!H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack("!Q", n)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + mask + masked)

    def recv(self):
        while True:
            b1, b2 = self._recv_exact(2)
            opcode = b1 & 0x0F
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            if b2 & 0x80:
                mask = self._recv_exact(4)
                data = bytes(c ^ mask[i % 4] for i, c in enumerate(self._recv_exact(length)))
            else:
                data = self._recv_exact(length)
            if opcode == 0x9:  # ping -> pong
                self.sock.sendall(b"\x8a\x80" + os.urandom(4))
                continue
            if opcode == 0x8:
                raise WsError("closed by peer")
            if opcode in (0x1, 0x2):
                return json.loads(data.decode("utf-8"))

    def command(self, method, params=None, msg_id=1, timeout=5):
        self.sock.settimeout(timeout)
        self.send({"id": msg_id, "method": method, "params": params or {}})
        while True:
            msg = self.recv()
            if msg.get("id") == msg_id:
                return msg

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None


def cdp_targets(port=9222):
    return http_json("http://127.0.0.1:%d/json" % port)


def cdp_navigate(port, url, match=None):
    """Navigate the first page target (or a target whose url matches) to url."""
    targets = [t for t in cdp_targets(port) if t.get("type") == "page"]
    if not targets:
        raise WsError("no page target")
    target = targets[0]
    if match:
        for t in targets:
            if match in t.get("url", ""):
                target = t
                break
    ws = WS(target["webSocketDebuggerUrl"]).connect()
    try:
        return ws.command("Page.navigate", {"url": url})
    finally:
        ws.close()


def kiosk_target(port=9222):
    """The full-screen kiosk page: the menu, or the fnOS web when switched.

    Prefer an exact home/menu URL. A plain FNOS_MARK substring match would also
    hit app pages such as /v or /v/video/... and pick the wrong window.
    """
    targets = [t for t in cdp_targets(port) if t.get("type") == "page"]
    if not targets:
        raise WsError("no page target")
    # Exact menu page first.
    for t in targets:
        u = t.get("url", "")
        if MENU_MARK in u and "/preview" not in u:
            return t
    # Exact fnOS home (bare host, no app path).
    for t in targets:
        if t.get("url", "").rstrip("/").endswith(":5666"):
            return t
    # Fallback: any fnOS page, then the first page.
    for t in targets:
        if FNOS_MARK in t.get("url", ""):
            return t
    return targets[0]


def kiosk_navigate(url, port=9222):
    """Switch the kiosk page between the desktop menu and a fullscreen site."""
    t = kiosk_target(port)
    ws = WS(t["webSocketDebuggerUrl"]).connect()
    try:
        return ws.command("Page.navigate", {"url": url})
    finally:
        ws.close()


def fnos_home(url, port=9222):
    """Return to the fnOS main page: close app windows opened from fnOS and
    reload the kiosk page at *url* (the fnOS home). Returns closed URLs."""
    main = kiosk_target(port)
    main_id = main.get("id")
    closed = []
    bw = cdp_browser(port, timeout=10)
    try:
        targets = [t for t in cdp_targets(port) if t.get("type") == "page"]
        for i, t in enumerate(targets, start=1):
            if t.get("id") == main_id or not t.get("id"):
                continue
            try:
                bw.command("Target.closeTarget",
                           {"targetId": t["id"]}, msg_id=i, timeout=8)
                closed.append(t.get("url", ""))
            except Exception:
                pass
    finally:
        bw.close()
    ws = WS(main["webSocketDebuggerUrl"]).connect()
    try:
        ws.command("Page.navigate", {"url": url})
    finally:
        ws.close()
    # The home window may have been left in a normal/maximized state by an app
    # exiting fullscreen. Re-discover the home target after the other windows
    # are gone (window ids can change), let the navigation settle, then force
    # it back to a true kiosk fullscreen window.
    import time as _t
    _t.sleep(0.8)
    try:
        home = kiosk_target(port)
        set_window_fullscreen(home.get("id"), port)
    except Exception:
        pass
    # Page.navigate replaced the home document, so the window.open hijack that
    # Runtime.evaluate installed on the old document is gone. Re-inject it with
    # force=True (the target id is unchanged and would otherwise be skipped by
    # the dedupe), or the next app launched from home opens fullscreen again.
    try:
        home = kiosk_target(port)
        if FNOS_MARK in home.get("url", ""):
            _inject_fnos_hijack(home, port, force=True)
    except Exception:
        pass
    return closed


def set_window_fullscreen(target_id, port=9222, timeout=8):
    """Force the window owning *target_id* to fullscreen (kiosk home)."""
    bw = cdp_browser(port, timeout=timeout)
    try:
        w = bw.command("Browser.getWindowForTarget",
                       {"targetId": target_id}, msg_id=1, timeout=timeout)
        wid = (w.get("result") or {}).get("windowId")
        if wid is None:
            raise WsError("no window id for target")
        bw.command("Browser.setWindowBounds",
                   {"windowId": wid, "bounds": {"windowState": "fullscreen"}},
                   msg_id=2, timeout=timeout)
        return True
    finally:
        bw.close()


# When the fnOS page calls window.open(url, "_blank", "noopener") to launch an
# app (e.g. 影视), Chromium's kiosk mode opens it as another fullscreen tab that
# covers the fnOS home, so the user can no longer click back to the main page.
# Forcing a window size makes Chromium create a separate normal window instead,
# leaving the fullscreen fnOS home visible behind it.
FNOS_OPEN_HIJACK = r"""
(function () {
  if (window.__dhPopupHijack) return;
  window.__dhPopupHijack = true;
  var orig = window.open;
  window.open = function (u, n, f) {
    var feats = String(f || '');
    if (!/width\s*=/.test(feats)) {
      feats += (feats ? ',' : '') + 'width=1280,height=800';
    }
    return orig.call(window, u, n, feats);
  };
})();
"""


_FNOS_HIJACKED = set()


# Chromium --kiosk swallows the Fullscreen API exit: a player's exit button
# calls document.exitFullscreen() but the window never leaves fullscreen and
# document.fullscreenElement stays set. Only a CDP window-state change clears
# it. Wrap exitFullscreen in fnOS app pages so the button also beacons our local
# server, which restores the window via CDP (see cdp_normalize_fullscreen).
FNOS_EXIT_FS_HIJACK = r"""
(function () {
  // Versioned guard: v1 set this to true; v2 must be able to replace it even
  // on an already-loaded page that still carries the old wrappers.
  if (window.__dhExitFsHijack === 2) return;
  window.__dhExitFsHijack = 2;
  function beacon() {
    try {
      var im = new Image();
      im.src = 'http://127.0.0.1:8899/api/exit-fullscreen?t=' + Date.now();
    } catch (e) {}
  }
  function wrap(obj, name) {
    var orig = obj[name];
    if (typeof orig !== 'function' || orig.__dhWrapped) return;
    var fn = function () {
      var r;
      try { r = orig.apply(this, arguments); } catch (e) {}
      beacon();
      return r;
    };
    fn.__dhWrapped = true;
    obj[name] = fn;
  }
  // Cover every exit entry the player may call. The fnOS/trim player has
  // webkitCancelFullScreen too, which was previously unwrapped and left the
  // kiosk window stuck in fullscreen.
  ['exitFullscreen', 'webkitExitFullscreen', 'webkitCancelFullScreen',
   'mozCancelFullScreen', 'msExitFullscreen'].forEach(function (n) { wrap(document, n); });
  // Some players exit via the element method. Wrap the prototypes too.
  [Element.prototype, HTMLElement.prototype, HTMLVideoElement.prototype].forEach(function (proto) {
    if (!proto) return;
    ['exitFullscreen', 'webkitExitFullscreen', 'webkitCancelFullScreen',
     'msExitFullscreen'].forEach(function (n) { wrap(proto, n); });
  });
})();
"""

FNOS_PAGE_HIJACK = FNOS_OPEN_HIJACK + "\n" + FNOS_EXIT_FS_HIJACK


def _inject_fnos_hijack(t, port=9222, timeout=10, force=False):
    """Inject the fnOS page hijacks into one page target.

    Idempotent by target id: an already-injected target is skipped unless
    *force* is set. Use force after a navigation replaced the document (e.g.
    returning to the fnOS home), which drops the Runtime.evaluate injection on
    the old document.
    """
    tid = t.get("id")
    if not tid:
        return False
    if not force and tid in _FNOS_HIJACKED:
        return False
    try:
        ws = WS(t["webSocketDebuggerUrl"], timeout=timeout).connect()
        try:
            ws.command("Page.enable", timeout=timeout)
            ws.command("Page.addScriptToEvaluateOnNewDocument",
                       {"source": FNOS_PAGE_HIJACK}, timeout=timeout)
            ws.command("Runtime.evaluate",
                       {"expression": FNOS_PAGE_HIJACK}, timeout=timeout)
            _FNOS_HIJACKED.add(tid)
            return True
        finally:
            ws.close()
    except Exception:
        # A target can vanish between list and connect (popup closing).
        return False


def fnos_small_popups(port=9222, timeout=10):
    """Install fnOS page hijacks (small popups + fullscreen exit) on every fnOS
    page target, including app windows opened from the home page.

    addScriptToEvaluateOnNewDocument makes them survive SPA/reload; Runtime
    .evaluate applies them to the already-loaded document too. Idempotent per
    target id so repeated calls (startup + mode switch) never stack scripts.
    """
    for t in cdp_targets(port):
        if t.get("type") != "page" or FNOS_MARK not in t.get("url", ""):
            continue
        _inject_fnos_hijack(t, port, timeout)
    return True


def cdp_normalize_fullscreen(port=9222, keep_url=None, timeout=10):
    """Set every fullscreen page window back to normal except *keep_url*.

    Used to exit a video player's fullscreen in kiosk mode, where the Fullscreen
    API exit is swallowed. Clearing the window state also clears the page's
    document.fullscreenElement. Returns the URLs that were restored.
    """
    keep = (keep_url or "").rstrip("/")
    bw = cdp_browser(port, timeout=timeout)
    restored = []
    try:
        for i, t in enumerate(cdp_targets(port), start=1):
            if t.get("type") != "page":
                continue
            url = t.get("url", "")
            if keep and url.rstrip("/") == keep:
                continue
            if ":8899/menu" in url or ":8899/preview" in url:
                continue
            w = bw.command("Browser.getWindowForTarget",
                           {"targetId": t.get("id")}, msg_id=i * 3 + 1, timeout=8)
            wid = (w.get("result") or {}).get("windowId")
            if wid is None:
                continue
            b = bw.command("Browser.getWindowBounds",
                           {"windowId": wid}, msg_id=i * 3 + 2, timeout=8)
            bounds = (b.get("result") or {}).get("bounds") or {}
            if bounds.get("windowState") == "fullscreen":
                bw.command("Browser.setWindowBounds",
                           {"windowId": wid, "bounds": {"windowState": "normal"}},
                           msg_id=i * 3 + 3, timeout=8)
                restored.append(url)
        return restored
    finally:
        bw.close()


# ---------------------------------------------------------------- windowed mode
# The kiosk menu lives in the main chromium window. Launching a program should
# open a SEPARATE, normal-sized window on top of the desktop instead of
# replacing the menu page (full-screen behaviour). All calls below talk to the
# browser-level DevTools endpoint so they can create/close/re-size windows.

MENU_MARK = ":8899/menu"  # identifies the persistent desktop/menu window
PREVIEW_MARK = ":8899/preview"  # the remote preview page (not a program)
FNOS_MARK = "127.0.0.1:5666"  # fnOS web shown fullscreen instead of the desktop
# All of these are app-owned windows, never user programs.
UI_MARKS = (MENU_MARK, PREVIEW_MARK, FNOS_MARK)


def is_ui_window(url):
    """True for the desktop / preview / chromium-internal pages."""
    u = url or ""
    return any(m in u for m in UI_MARKS) or u.startswith("chrome://")


def cdp_browser(port=9222, timeout=5):
    """Connect to the browser-level DevTools websocket."""
    import time as _ignored  # noqa: F401  (kept for symmetry with callers)
    ver = http_json("http://127.0.0.1:%d/json/version" % port, timeout=timeout)
    url = ver.get("webSocketDebuggerUrl")
    if not url:
        raise WsError("no browser websocket in /json/version")
    return WS(url, timeout=timeout).connect()


def cdp_open_window(url, port=9222, ratio=0.82, min_w=480, min_h=320):
    """Open *url* in a real new window sized as a normal (non-fullscreen) window.

    The desktop/menu window is left untouched, so the Windows-style desktop
    stays visible behind the program window. Returns the new target id.
    """
    import time as _t
    bw = cdp_browser(port, timeout=10)
    try:
        r = bw.command("Target.createTarget",
                       {"url": url, "newWindow": True}, msg_id=1, timeout=15)
        tid = (r.get("result") or {}).get("targetId")
        if not tid:
            raise WsError("createTarget failed: %s" % r)
        # Give the new window a moment to materialise before resizing.
        _t.sleep(0.7)
        try:
            w = bw.command("Browser.getWindowForTarget",
                           {"targetId": tid}, msg_id=2, timeout=8)
            res = w.get("result") or {}
            wid = res.get("windowId")
            cur = res.get("bounds") or {}
            cw0, ch0 = int(cur.get("width") or 0), int(cur.get("height") or 0)
            if wid is not None and cw0 > 0 and ch0 > 0:
                cw, ch = max(min_w, int(cw0 * ratio)), max(min_h, int(ch0 * ratio))
                left = int(cur.get("left") or 0) + max(0, (cw0 - cw) // 2)
                top = int(cur.get("top") or 0) + max(0, (ch0 - ch) // 7)
                bounds = {"left": left, "top": top,
                          "width": cw, "height": ch, "windowState": "normal"}
                bw.command("Browser.setWindowBounds",
                           {"windowId": wid, "bounds": bounds}, msg_id=3, timeout=8)
        except Exception:
            # Resizing is best-effort; the window itself is already open.
            pass
        return tid
    finally:
        bw.close()


def cdp_program_windows(port=9222):
    """Return page targets that are program windows (exclude the desktop/menu)."""
    out = []
    for t in cdp_targets(port):
        if t.get("type") != "page":
            continue
        u = t.get("url", "")
        if is_ui_window(u):
            continue
        out.append({"id": t.get("id"), "url": u, "title": t.get("title", "")})
    return out


def cdp_close_windows(port=9222, keep=MENU_MARK):
    """Close every page window except the desktop/menu. Returns closed urls."""
    bw = cdp_browser(port, timeout=10)
    closed = []
    try:
        targets = [t for t in cdp_targets(port) if t.get("type") == "page"]
        for i, t in enumerate(targets, start=1):
            u = t.get("url", "")
            if is_ui_window(u):
                continue
            tid = t.get("id")
            if not tid:
                continue
            try:
                bw.command("Target.closeTarget",
                           {"targetId": tid}, msg_id=i, timeout=8)
                closed.append(u)
            except Exception:
                pass
        return closed
    finally:
        bw.close()


def cdp_close_window(url_part, port=9222):
    """Close the single program window whose url contains *url_part*."""
    bw = cdp_browser(port, timeout=10)
    try:
        for i, t in enumerate([t for t in cdp_targets(port)
                               if t.get("type") == "page"], start=1):
            u = t.get("url", "")
            if is_ui_window(u):
                continue
            if url_part and url_part in u:
                bw.command("Target.closeTarget",
                           {"targetId": t["id"]}, msg_id=i, timeout=8)
                return True
        return False
    finally:
        bw.close()


def cdp_window_state(action, port=9222):
    """Maximize or restore the current program window.

    Only 'maximize' and 'restore' are supported: the kiosk/Weston stack does
    not implement a reliable system 'minimized' state (capturing a minimized
    window times out and restore is inconsistent). 'minimize' is therefore
    handled by the caller as "close window / back to desktop".

    Returns a dict with ok, action and the resulting bounds.
    """
    action = str(action or "")
    if action not in ("maximize", "restore"):
        raise WsError("unsupported window action: %s" % action)
    target, is_program = pick_target(port)
    if not target or not is_program:
        raise WsError("no program window")
    tid = target.get("id")
    bw = cdp_browser(port, timeout=10)
    try:
        w = bw.command("Browser.getWindowForTarget",
                       {"targetId": tid}, msg_id=1, timeout=8)
        res = w.get("result") or {}
        wid = res.get("windowId")
        if wid is None:
            raise WsError("no window id for program target")
        bw.command("Browser.setWindowBounds",
                   {"windowId": wid,
                    "bounds": {"windowState": "maximized" if action == "maximize" else "normal"}},
                   msg_id=2, timeout=8)
        b = bw.command("Browser.getWindowBounds",
                       {"windowId": wid}, msg_id=3, timeout=8)
        return {"ok": True, "action": action, "bounds": (b.get("result") or {}).get("bounds") or {}}
    finally:
        bw.close()


def pick_target(port=9222, prefer_program=True):
    """The same target the preview captures: program window if open, else desktop."""
    targets = [t for t in cdp_targets(port) if t.get("type") == "page"]
    program = [t for t in targets if not is_ui_window(t.get("url", ""))]
    desktop = [t for t in targets if MENU_MARK in t.get("url", "")]
    if prefer_program and program:
        return program[-1], True
    return (desktop[0] if desktop else (targets[0] if targets else None)), False


def cdp_capture(port=9222, prefer_program=True, quality=72):
    """Capture the big screen with its CSS viewport size.

    Returns (base64-jpeg, is_program, url, viewport_w, viewport_h). The
    viewport lets the preview map clicks back to CSS pixel coordinates.
    """
    target, is_program = pick_target(port, prefer_program)
    if not target:
        raise WsError("no page target to capture")
    ws = WS(target["webSocketDebuggerUrl"], timeout=20).connect()
    try:
        metrics = ws.command("Page.getLayoutMetrics", timeout=20)
        cs = (metrics.get("result") or {}).get("cssLayoutViewport") or {}
        r = ws.command("Page.captureScreenshot",
                       {"format": "jpeg", "quality": quality}, timeout=20)
        data = (r.get("result") or {}).get("data")
        if not data:
            raise WsError("capture returned no data")
        return (data, is_program, target.get("url", ""),
                int(cs.get("clientWidth") or 0), int(cs.get("clientHeight") or 0))
    finally:
        ws.close()


def cdp_capture_frame(port=9222, quality=60):
    """Base64 JPEG of the captured target without the layout-metrics round trip."""
    target, _ = pick_target(port)
    if not target:
        raise WsError("no page target to capture")
    ws = WS(target["webSocketDebuggerUrl"], timeout=8).connect()
    try:
        r = ws.command("Page.captureScreenshot",
                       {"format": "jpeg", "quality": quality,
                        "optimizeForSpeed": True}, timeout=8)
        data = (r.get("result") or {}).get("data")
        if not data:
            raise WsError("capture returned no data")
        return data
    finally:
        ws.close()


KEY_VK = {
    "Backspace": 8, "Tab": 9, "Enter": 13, "Shift": 16, "Control": 17,
    "Alt": 18, "Escape": 27, " ": 32, "PageUp": 33, "PageDown": 34,
    "End": 35, "Home": 36, "ArrowLeft": 37, "ArrowUp": 38,
    "ArrowRight": 39, "ArrowDown": 40, "Delete": 46,
}


def cdp_input(payload, port=9222, timeout=8):
    """Forward preview mouse/keyboard input to the captured target."""
    target, _ = pick_target(port)
    if not target:
        raise WsError("no page target")
    typ = payload.get("type")
    ws = WS(target["webSocketDebuggerUrl"], timeout=timeout).connect()
    try:
        if typ in ("move", "down", "up", "click"):
            x = float(payload.get("x") or 0)
            y = float(payload.get("y") or 0)
            if typ in ("move", "click"):
                ws.command("Input.dispatchMouseEvent",
                           {"type": "mouseMoved", "x": x, "y": y}, timeout=timeout)
            if typ in ("down", "click"):
                ws.command("Input.dispatchMouseEvent",
                           {"type": "mousePressed", "x": x, "y": y,
                            "button": "left", "buttons": 1, "clickCount": 1},
                           timeout=timeout)
            if typ in ("up", "click"):
                ws.command("Input.dispatchMouseEvent",
                           {"type": "mouseReleased", "x": x, "y": y,
                            "button": "left", "buttons": 0, "clickCount": 1},
                           timeout=timeout)
        elif typ == "key":
            key = str(payload.get("key") or "")
            code = str(payload.get("code") or "")
            text = str(payload.get("text") or "")
            vk = KEY_VK.get(key)
            if vk is None and len(key) == 1 and ord(key) < 128:
                vk = ord(key.upper())
            base = {"key": key, "code": code,
                    "windowsVirtualKeyCode": vk or 0,
                    "nativeVirtualKeyCode": vk or 0}
            if text:
                base["text"] = text
            ws.command("Input.dispatchKeyEvent", dict(base, type="keyDown"), timeout=timeout)
            ws.command("Input.dispatchKeyEvent", dict(base, type="keyUp"), timeout=timeout)
        else:
            raise WsError("unknown input type: %s" % typ)
    finally:
        ws.close()
