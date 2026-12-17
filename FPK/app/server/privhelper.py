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

UNIT = "/etc/systemd/system/through-desktop.service"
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


def _pactl(args, check=True):
    env = dict(os.environ)
    env["XDG_RUNTIME_DIR"] = "/run/user/0"
    p = subprocess.run(["/usr/bin/pactl"] + list(args), env=env,
                       capture_output=True, text=True, timeout=15)
    if check and p.returncode != 0:
        raise SystemExit("pactl failed: " + (p.stderr or p.stdout or "").strip())
    return p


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
After=systemd-user-sessions.service network-online.target
Wants=network-online.target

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
           card=cfg.get("drm_card", "card1"), port=port, menu=menu)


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
    run(["systemctl", "daemon-reload"])
    print("unit written")


def action_display_on():
    need_root()
    try:
        action_audio_apply()
    except Exception:
        pass
    run(["systemctl", "start", "through-desktop.service"])
    print("display on")


def action_display_off():
    need_root()
    run(["systemctl", "stop", "through-desktop.service"], check=False)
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
    run(["systemctl", "start", "fnos-kodi.service"], check=False)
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
    if cfg.get("audio_card") and cfg.get("audio_profile"):
        try:
            _pactl(["set-card-profile", cfg["audio_card"], cfg["audio_profile"]])
        except SystemExit:
            pass
    if cfg.get("audio_sink"):
        try:
            _pactl(["set-default-sink", cfg["audio_sink"]])
        except SystemExit:
            pass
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
    _pactl(["set-default-sink", _check_sink(sys.argv[2])])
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


ACTIONS = {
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
