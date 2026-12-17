#!/usr/bin/python3
"""through-desktop privileged helper.

Invoked only via sudoers whitelist by the unprivileged app user.
Each action is validated before touching the system. Kept deliberately small:
install browser/compositor, manage the display systemd unit, switch VT, and
launch/stop native fullscreen programs.
"""
import json
import os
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


ACTIONS = {
    "install-deps": action_install_deps,
    "write-unit": action_write_unit,
    "display-on": action_display_on,
    "display-off": action_display_off,
    "status": action_status,
    "kodi-on": action_kodi_on,
    "kodi-off": action_kodi_off,
}


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in ACTIONS:
        raise SystemExit("usage: privhelper.py {%s}" % "|".join(ACTIONS))
    ACTIONS[sys.argv[1]]()


if __name__ == "__main__":
    main()
