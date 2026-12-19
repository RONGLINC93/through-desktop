#!/usr/bin/python3
"""through-desktop privileged helper.

Invoked only via sudoers whitelist by the unprivileged app user.
Each action is validated before touching the system. Kept deliberately small:
install browser/compositor, manage the display systemd unit, switch VT, and
launch/stop native fullscreen programs.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time

UNIT = "/etc/systemd/system/through-desktop.service"
AUDIO_UNIT = "/etc/systemd/system/through-desktop-audio.service"
DISPLAY_USER = os.environ.get("DH_USER", "through-desktop")
DISPLAY_GROUP = os.environ.get("DH_GROUP", DISPLAY_USER)
APPDEST = os.environ.get("DH_TARGET", "/vol1/@appcenter/through-desktop")
VAR = os.environ.get("DH_VAR", "/vol1/@appdata/through-desktop")
# sudo resets the environment, so the app conf dir must have a stable default.
# install_callback and server.py both write config.json here.
ETC = os.environ.get("DH_ETC", "/vol1/@appconf/through-desktop")


def run(cmd, check=True, capture=False):
    p = subprocess.run(cmd, stdout=subprocess.PIPE if capture else None,
                       stderr=subprocess.STDOUT, text=True)
    if check and p.returncode != 0:
        raise SystemExit("command failed (%d): %s" % (p.returncode, " ".join(cmd)))
    return p


def need_root():
    if os.geteuid() != 0:
        raise SystemExit("this helper must run as root")


def _load_cfg():
    for cfg_path in (os.path.join(ETC, "config.json"),
                     os.path.join(VAR, "config.json")):
        if os.path.exists(cfg_path):
            try:
                return json.load(open(cfg_path, encoding="utf-8")) or {}
            except Exception:
                pass
    return {}


def _active_pulse_runtime():
    """Pick the runtime dir that actually has a live pulse socket.

    Historically this app's audio ran as root on /run/user/0. On current
    systems it runs in the desktop user's session (e.g. /run/user/1000),
    where /run/user/0/pulse is empty. Probe both so either layout works.
    """
    # 优先用应用自己的 root 私有 pipewire 栈（不依赖任何登录会话）。
    own = "/run/through-desktop-xdg"
    if os.path.exists(os.path.join(own, "pulse", "native")):
        return own
    for rt in ("/run/user/0", "/run/user/1000"):
        if os.path.exists(os.path.join(rt, "pulse", "native")):
            return rt
    return own


def _pactl(args, check=True, runtime=None):
    if runtime is None:
        runtime = _active_pulse_runtime()
    env = dict(os.environ)
    sock = os.path.join(runtime, "pulse", "native")
    # root cannot use another user's runtime as XDG_RUNTIME_DIR ("not owned by
    # us"); connect to its socket directly instead. Own runtime keeps old way.
    if (os.geteuid() == 0 and runtime not in ("/run/user/0", "/run/through-desktop-xdg")
            and os.path.exists(sock)):
        env["PULSE_SERVER"] = "unix:" + sock
        env.pop("XDG_RUNTIME_DIR", None)
    else:
        env["XDG_RUNTIME_DIR"] = runtime
        env.pop("PULSE_SERVER", None)
    p = subprocess.run(["/usr/bin/pactl"] + list(args), env=env,
                       capture_output=True, text=True, timeout=15)
    if check and p.returncode != 0:
        raise SystemExit("pactl failed: " + (p.stderr or p.stdout or "").strip())
    return p


def _ensure_display_pulse():
    """Chromium uses its own XDG_RUNTIME_DIR; expose the live pulse socket there."""
    d = "/run/through-desktop-xdg/pulse"
    link = os.path.join(d, "native")
    active = _active_pulse_runtime()
    try:
        os.makedirs(d, exist_ok=True)
        # 私有 pipewire 栈的 socket 就在本目录，Chromium 直接可见；
        # 只删旧软链（指向 /run/user/0 或别的 runtime），绝不能删真实 socket：
        # 否则内核仍在监听但文件节点消失，pactl 会报 Connection refused。
        if active == "/run/through-desktop-xdg":
            if os.path.islink(link):
                os.unlink(link)
            return
        target = os.path.join(active, "pulse", "native")
        if os.path.islink(link) and os.readlink(link) != target:
            os.unlink(link)
        if not os.path.lexists(link):
            os.symlink(target, link)
    except OSError:
        pass


def _audio_cards():
    p = _pactl(["list", "cards"])
    cards = []
    cur = None
    section = ""
    for line in (p.stdout or "").splitlines():
        s = line.strip()
        if line.startswith("Card #"):
            cur = {"id": line.split("#", 1)[1].strip(), "name": "",
                   "description": "", "profiles": [], "active": ""}
            cards.append(cur)
            section = ""
            continue
        if cur is None:
            continue
        if line.startswith("\tName: "):
            cur["name"] = line.split(":", 1)[1].strip()
        elif s.startswith("device.description"):
            cur["description"] = s.split("=", 1)[1].strip().strip('"')
        elif line.startswith("\tProfiles:"):
            section = "profiles"
        elif line.startswith("\tActive Profile:"):
            cur["active"] = line.split(":", 1)[1].strip()
            section = ""
        elif line.startswith("\tPorts:"):
            section = ""
        elif section == "profiles" and line.startswith("\t\t") and ": " in s:
            name, rest = s.split(": ", 1)
            cur["profiles"].append({
                "name": name.strip(),
                "desc": rest.split(" (sinks:")[0].strip(),
                "available": "available: yes" in rest,
            })
    return cards


def _audio_sinks():
    p = _pactl(["list", "sinks"])
    sinks = []
    cur = None
    for line in (p.stdout or "").splitlines():
        if line.startswith("Sink #"):
            cur = {"id": line.split("#", 1)[1].strip(), "name": "",
                   "desc": "", "mute": False, "volume": 0}
            sinks.append(cur)
        elif cur is None:
            continue
        elif line.startswith("\tName: "):
            cur["name"] = line.split(":", 1)[1].strip()
        elif line.startswith("\tDescription: "):
            cur["desc"] = line.split(":", 1)[1].strip()
        elif line.startswith("\tMute: "):
            cur["mute"] = "yes" in line
        elif line.startswith("\tVolume: "):
            m = re.search(r"(\d+)%", line)
            if m:
                cur["volume"] = int(m.group(1))
    return sinks


def _default_sink():
    p = _pactl(["info"])
    for line in (p.stdout or "").splitlines():
        if line.startswith("Default Sink: "):
            return line.split(":", 1)[1].strip()
    return ""


def _move_sink_inputs(sink, runtime):
    """Move existing playback streams to *sink* in the given runtime."""
    p = _pactl(["list", "short", "sink-inputs"], check=False, runtime=runtime)
    if p.returncode != 0:
        return
    for line in (p.stdout or "").splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        idx, current = parts[0].strip(), parts[1].strip()
        if idx and current != sink:
            _pactl(["move-sink-input", idx, sink], check=False, runtime=runtime)


def _apply_sink_config(sink):
    """Make *sink* the default, unmute it, and move live streams onto it.

    WirePlumber persists mute state, and changing the default sink alone does
    not move streams that are already playing. Both must be applied so audio
    follows the configured HDMI output without switching modes manually.
    """
    if not sink:
        return
    runtimes = []
    for rt in (_active_pulse_runtime(), "/run/through-desktop-xdg"):
        if rt not in runtimes:
            runtimes.append(rt)
    for runtime in runtimes:
        try:
            _pactl(["set-default-sink", sink], runtime=runtime)
            _pactl(["set-sink-mute", sink, "0"], runtime=runtime)
            _move_sink_inputs(sink, runtime)
        except SystemExit:
            pass


def action_install_deps():
    """Install chromium + weston if missing. Idempotent."""
    need_root()
    have_chromium = shutil.which("chromium") or os.path.exists("/usr/bin/chromium")
    have_weston = shutil.which("weston")
    if not have_chromium or not have_weston:
        run(["apt-get", "update", "-qq"])
        pkgs = []
        if not have_chromium:
            pkgs.append("chromium")
        if not have_weston:
            pkgs.append("weston")
        run(["apt-get", "install", "-y", "-qq"] + pkgs)
    print("deps ready")


def _unit_content(cfg):
    port = int(cfg.get("cdp_port", 9222))
    menu = cfg.get("menu_url", "http://127.0.0.1:8899/menu")
    cr = "/usr/bin/chromium"
    # DRM/KMS + VT control require root (same as the kodi-passthrough unit,
    # which uses '+' on ExecStartPre). Running weston as the app user fails with
    # "client is not active" / "not a KMS device" because libseat cannot grab
    # the seat. Chromium runs as root too, so it needs --no-sandbox.
    return """[Unit]
Description=直通桌面 (Weston DRM + Chromium kiosk)
After=systemd-user-sessions.service network-online.target through-desktop-audio.service
Wants=network-online.target through-desktop-audio.service

[Service]
Type=simple
User=root
Group=root
SupplementaryGroups=video render audio input
Environment=HOME={home}
Environment=LIBGL_ALWAYS_SOFTWARE=0
Environment=DH_CARD={card}
Environment=DH_CDP_PORT={port}
Environment=DH_MENU={menu}
Environment=DH_CHROME_HOME={home}
WorkingDirectory={home}
StandardInput=null
StandardOutput=journal
StandardError=journal
ExecStartPre=/bin/mkdir -p {home}
ExecStartPre=/bin/chvt 7
ExecStartPre=/bin/sleep 1
ExecStart=/bin/bash {target}/server/display-start.sh
Restart=on-failure
RestartSec=5
TimeoutStopSec=20
KillSignal=SIGTERM
KillMode=control-group
SuccessExitStatus=143
ExecStopPost=/bin/chvt 1
ExecStopPost=/bin/systemctl --no-block start getty@tty1.service

[Install]
WantedBy=graphical.target
""".format(home="/root/through-desktop",
           target=APPDEST,
           card=cfg.get("drm_card", "card2"), port=port, menu=menu)


def _uid(name):
    try:
        return subprocess.check_output(["id", "-u", name], text=True).strip()
    except Exception:
        return "1000"


def action_write_unit():
    need_root()
    # config.json lives in the app conf dir (TRIM_PKGETC). Fall back to VAR
    # for compatibility with older installs that may have it there.
    cfg = {}
    for cfg_path in (os.path.join(ETC, "config.json"),
                     os.path.join(VAR, "config.json")):
        if os.path.exists(cfg_path):
            try:
                cfg = json.load(open(cfg_path, encoding="utf-8"))
                break
            except Exception:
                pass
    tmp = UNIT + ".tmp"
    with open(tmp, "w") as f:
        f.write(_unit_content(cfg))
    os.chmod(tmp, 0o644)
    shutil.move(tmp, UNIT)
    # 私有音频栈：root 运行的 pipewire 三件套，socket 固定在应用 runtime dir，
    # 不依赖任何登录会话（与 kodi 的系统级直通思路一致）。
    old_audio = ""
    if os.path.exists(AUDIO_UNIT):
        try:
            old_audio = open(AUDIO_UNIT, encoding="utf-8").read()
        except OSError:
            pass
    audio_unit = """[Unit]
Description=直通桌面 私有音频服务 (PipeWire)
After=systemd-user-sessions.service
Wants=systemd-user-sessions.service

[Service]
Type=simple
User=root
Group=root
SupplementaryGroups=audio
Environment=XDG_RUNTIME_DIR=/run/through-desktop-xdg
ExecStartPre=/bin/mkdir -p /run/through-desktop-xdg/pulse
ExecStart=/bin/bash {target}/server/audio-start.sh
Restart=on-failure
RestartSec=5
KillMode=control-group
TimeoutStopSec=10

[Install]
WantedBy=multi-user.target
""".format(target=APPDEST)
    au_tmp = AUDIO_UNIT + ".tmp"
    with open(au_tmp, "w") as f:
        f.write(audio_unit)
    os.chmod(au_tmp, 0o644)
    shutil.move(au_tmp, AUDIO_UNIT)
    run(["systemctl", "daemon-reload"])
    run(["systemctl", "enable", "through-desktop-audio.service"], check=False)
    # 开机自动打开大屏：按配置启用/禁用显示服务的开机自启。只改开机行为，
    # 不立即 start/stop，避免保存程序列表时打断当前正在显示的大屏。
    if cfg.get("autostart"):
        run(["systemctl", "enable", "through-desktop.service"], check=False)
    else:
        run(["systemctl", "disable", "through-desktop.service"], check=False)
    # 保存程序/切换显示都会调用 write-unit；音频单元没变时不要重启音频栈，
    # 否则会打断正在播放的声音并与切卡后的 audio-apply 产生竞态。
    if old_audio != audio_unit:
        run(["systemctl", "restart", "through-desktop-audio.service"], check=False)
    print("unit written")


def action_display_on():
    need_root()
    # 关大屏时音频服务会被停掉。先启动音频私有栈并等待 socket 就绪，
    # 再应用音频配置——顺序反了会导致 audio_apply 连不上 socket 被吞掉，
    # 表现为"切换显示输出后音频没跟着切"。
    run(["systemctl", "start", "through-desktop-audio.service"], check=False)
    sock = "/run/through-desktop-xdg/pulse/native"
    for _ in range(40):
        if os.path.exists(sock):
            try:
                if _pactl(["info"], check=False).returncode == 0:
                    break
            except Exception:
                pass
        time.sleep(0.25)
    try:
        action_audio_apply()
    except Exception:
        pass
    run(["systemctl", "start", "through-desktop.service"])
    print("display on")


def action_display_off():
    need_root()
    run(["systemctl", "stop", "through-desktop.service"], check=False)
    # 私有音频服务随大屏关闭，避免空转残留。
    run(["systemctl", "stop", "through-desktop-audio.service"], check=False)
    run(["/bin/chvt", "1"], check=False)
    run(["systemctl", "--no-block", "start", "getty@tty1.service"], check=False)
    print("display off")


def action_status():
    p = run(["systemctl", "is-active", "through-desktop.service"], check=False, capture=True)
    active = (p.stdout or "").strip()
    print(json.dumps({"service": active}))


def action_kodi_on():
    need_root()
    run(["systemctl", "stop", "through-desktop.service"], check=False)
    # 外部 Kodi 单元可能未安装；失败必须返回给调用方，不能假报启动成功。
    run(["systemctl", "start", "fnos-kodi.service"])
    print("kodi on")


def action_kodi_off():
    need_root()
    run(["systemctl", "stop", "fnos-kodi.service"], check=False)
    run(["systemctl", "start", "through-desktop.service"], check=False)
    print("kodi off")


def action_audio_list():
    need_root()
    try:
        data = {"ok": True, "cards": _audio_cards(),
                "sinks": _audio_sinks(), "default_sink": _default_sink()}
    except (SystemExit, Exception) as e:
        data = {"ok": False, "error": str(e)}
    print(json.dumps(data, ensure_ascii=False))


def action_audio_apply():
    need_root()
    cfg = _load_cfg()
    _ensure_display_pulse()
    if cfg.get("audio_card") and cfg.get("audio_profile"):
        try:
            _pactl(["set-card-profile", cfg["audio_card"], cfg["audio_profile"]])
        except SystemExit:
            pass
    if cfg.get("audio_sink"):
        sink = cfg["audio_sink"]
        for _ in range(12):
            try:
                if any(s["name"] == sink for s in _audio_sinks()):
                    break
            except SystemExit:
                pass
            time.sleep(0.25)
        else:
            sink = ""
        _apply_sink_config(sink)
    print("audio applied")


def _check_sink(sink):
    for s in _audio_sinks():
        if sink in (s["name"], s["id"]):
            return s["name"]
    raise SystemExit("sink not found: %s" % sink)


def action_audio_profile():
    need_root()
    if len(sys.argv) < 4:
        raise SystemExit("usage: privhelper.py audio-profile <card> <profile>")
    card, profile = sys.argv[2], sys.argv[3]
    found = next((c for c in _audio_cards() if card in (c["name"], c["id"])), None)
    if not found:
        raise SystemExit("card not found: %s" % card)
    if profile not in [p["name"] for p in found["profiles"]]:
        raise SystemExit("profile not allowed: %s" % profile)
    _pactl(["set-card-profile", found["name"], profile])
    print("profile set")


def action_audio_sink():
    need_root()
    if len(sys.argv) < 3:
        raise SystemExit("usage: privhelper.py audio-sink <sink>")
    _apply_sink_config(_check_sink(sys.argv[2]))
    print("sink set")


def action_audio_volume():
    need_root()
    if len(sys.argv) < 4:
        raise SystemExit("usage: privhelper.py audio-volume <sink> <0-150>")
    try:
        vol = int(sys.argv[3])
    except ValueError:
        raise SystemExit("volume must be a number")
    if vol < 0 or vol > 150:
        raise SystemExit("volume out of range")
    _pactl(["set-sink-volume", _check_sink(sys.argv[2]), "%d%%" % vol])
    print("volume set")


def action_audio_mute():
    need_root()
    if len(sys.argv) < 4:
        raise SystemExit("usage: privhelper.py audio-mute <sink> <0|1>")
    _pactl(["set-sink-mute", _check_sink(sys.argv[2]),
            "1" if sys.argv[3] == "1" else "0"])
    print("mute set")


# Titles that mean "this is not the app's own page" (generic gateway/dashboard
# shells returned for unmatched paths). Used to reject false-positive URLs.
_FAKE_TITLES = ("dpanel", "invalid token", "fnos", "飞牛", "login - dpanel")


def _probe_url(url, timeout=2):
    """Return (ok, title) for a localhost URL, using a short bounded request."""
    import urllib.request
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status < 200 or resp.status >= 400:
                return False, ""
            body = resp.read(24000).decode("utf-8", "replace")
    except Exception:
        return False, ""
    m = re.search(r"<title[^>]*>(.*?)</title>", body, re.I | re.S)
    title = (m.group(1).strip()[:60] if m else "")
    low = title.lower()
    if any(x in low for x in _FAKE_TITLES):
        return False, title
    return True, title


def _app_candidate_urls(appdir):
    """Extract candidate localhost URLs from an app's ui/config.

    Returns a list of (url, title) hints. Numeric-port 'url' entries become a
    direct http://127.0.0.1:<port><path> candidate. Variables such as
    ${wizard_http_port} are resolved from config/*.json when possible.
    """
    cfg = os.path.join(appdir, "ui", "config")
    if not os.path.isfile(cfg):
        return []
    try:
        data = json.load(open(cfg, encoding="utf-8", errors="replace"))
    except Exception:
        return []
    # Collect simple ${var} -> value from the app's own config json files.
    variables = {}
    conf_dir = os.path.join(appdir, "config")
    if os.path.isdir(conf_dir):
        for fn in os.listdir(conf_dir):
            if not fn.endswith(".json"):
                continue
            try:
                j = json.load(open(os.path.join(conf_dir, fn), encoding="utf-8",
                                   errors="replace"))
                if isinstance(j, dict):
                    variables.update({k: str(v) for k, v in j.items()
                                      if isinstance(v, (str, int))})
            except Exception:
                pass
    out = []
    entries = data.get(".url", {}) if isinstance(data, dict) else {}
    for v in entries.values():
        if not isinstance(v, dict):
            continue
        port = str(v.get("port", "")).strip()
        m = re.match(r"\$\{(\w+)\}", port)
        if m:
            port = variables.get(m.group(1), "")
        if not port.isdigit():
            continue
        proto = v.get("protocol") or "http"
        if proto not in ("http", "https"):
            proto = "http"
        path = v.get("url", "") or "/"
        if not str(path).startswith("/"):
            path = "/" + str(path)
        out.append(("%s://127.0.0.1:%s%s" % (proto, port, path),
                    str(v.get("title", ""))))
    return out


_APP_ICON_EXTS = (".png", ".svg", ".jpg", ".jpeg", ".webp")


def _app_icon(appname, appdir):
    """Copy an installed app's real icon into the served static directory.

    fnOS apps normally ship ui/images/icon_*.png (or .svg). The web UI can only
    load files under through-desktop/server/static, so copy the best candidate
    there and return a relative URL such as 'appicons/miniPaint.png'. Returns
    '' when no usable icon file exists.
    """
    dest_dir = os.path.join(APPDEST, "server", "static", "appicons")
    candidates = []
    for d in (os.path.join(appdir, "ui", "images"),
              os.path.join(appdir, "ui"), appdir):
        if not os.path.isdir(d):
            continue
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for fn in names:
            low = fn.lower()
            if not low.endswith(_APP_ICON_EXTS):
                continue
            full = os.path.join(d, fn)
            if not os.path.isfile(full):
                continue
            try:
                size = os.path.getsize(full)
            except OSError:
                size = 0
            # Prefer icon-named files, then higher resolution / larger file.
            preferred = 0 if "icon" in low else 1
            m = re.search(r"(\d{2,4})", low)
            res = int(m.group(1)) if m else 0
            candidates.append((preferred, -res, -size, full, low))
    if not candidates:
        return ""
    candidates.sort()
    src = candidates[0][3]
    ext = os.path.splitext(candidates[0][4])[1]
    icon_url = "appicons/%s%s" % (appname, ext)
    dest = os.path.join(dest_dir, appname + ext)
    try:
        os.makedirs(dest_dir, exist_ok=True)
        shutil.copyfile(src, dest)
        os.chmod(dest_dir, 0o755)
        os.chmod(dest, 0o644)
        return icon_url
    except OSError:
        return ""


def action_list_apps():
    """List installed fnOS apps that are directly reachable on localhost.

    Uses appcenter-cli for authoritative app names/descriptions, then reads
    each app's ui/config for a numeric local port and verifies reachability.
    Only verified apps are returned, with a ready-to-use target URL. This is
    the data source for the management page's 'scan installed apps' feature.
    """
    need_root()
    cli = "/usr/trim/bin/appcenter-cli"
    app_root = "/vol1/@appcenter"
    names = {}
    if os.path.exists(cli):
        p = subprocess.run([cli, "list"], stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, text=True, timeout=40)
        for line in (p.stdout or "").splitlines():
            if "│" not in line and "|" not in line:
                continue
            parts = [c.strip() for c in re.split(r"[|│]", line)]
            parts = [c for c in parts if c != ""]
            if len(parts) < 4:
                continue
            appname, display, _ver, status = parts[0], parts[1], parts[2], parts[3]
            if not appname or set(appname) <= set("─┌├└│ "):
                continue
            if appname.lower() in ("app", "appname"):
                continue
            names[appname] = (display or appname, status)
    rows = []
    for appname, (display, status) in sorted(names.items()):
        low = appname.lower()
        if low == "through-desktop":
            continue
        if (re.match(r"^(nodejs|python|java|bunjs|git|bun|nvidia-|fn-desk)", low)
                or low.startswith("trim.")
                or low.startswith("fndesk_")
                or low.endswith(("_source", "-source"))
                or "driver" in low or "cuda" in low):
            continue
        appdir = os.path.join(app_root, appname)
        seen = set()
        for url, hint in _app_candidate_urls(appdir):
            if url in seen:
                continue
            seen.add(url)
            ok, title = _probe_url(url)
            if not ok:
                continue
            # Prefer the app's Chinese display name; fall back to probed title.
            label = display if display and "${" not in display else (title or hint or display)
            rows.append({"id": appname, "name": label, "appname": appname,
                         "status": status, "target": url, "type": "web",
                         "title": title, "icon": _app_icon(appname, appdir)})
            break  # one verified URL per app is enough
    print(json.dumps({"ok": True, "scanned": len(names), "apps": rows},
                     ensure_ascii=False))


ACTIONS = {
    "list-apps": action_list_apps,
    "install-deps": action_install_deps,
    "write-unit": action_write_unit,
    "display-on": action_display_on,
    "display-off": action_display_off,
    "status": action_status,
    "kodi-on": action_kodi_on,
    "kodi-off": action_kodi_off,
    "audio-list": action_audio_list,
    "audio-apply": action_audio_apply,
    "audio-profile": action_audio_profile,
    "audio-sink": action_audio_sink,
    "audio-volume": action_audio_volume,
    "audio-mute": action_audio_mute,
}


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in ACTIONS:
        raise SystemExit("usage: privhelper.py {%s}" % "|".join(ACTIONS))
    ACTIONS[sys.argv[1]]()


if __name__ == "__main__":
    main()
