#!/bin/bash
# through-desktop kiosk launcher: weston (DRM) + chromium, managed together.
set -u
CARD="${DH_CARD:-card2}"
PORT="${DH_CDP_PORT:-9222}"
MENU="${DH_MENU:-http://127.0.0.1:8899/menu}"
XDG="/run/through-desktop-xdg"
CHROME_HOME="${DH_CHROME_HOME:-/root/through-desktop}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

mkdir -p "$XDG" "$CHROME_HOME"
chmod 700 "$XDG"

# Stale wayland socket/lock from a previous run prevents a fresh weston.
rm -f "$XDG/wayland-1" "$XDG/wayland-1.lock"

export XDG_RUNTIME_DIR="$XDG"
export WAYLAND_DISPLAY=wayland-1
export XDG_SESSION_TYPE=wayland

/usr/bin/weston --backend=drm --drm-device="$CARD" --xwayland --idle-time=0 &
WPID=$!

# Wait for the wayland socket to appear (weston ready).
i=0
while [ $i -lt 40 ]; do
  [ -S "$XDG/wayland-1" ] && break
  kill -0 "$WPID" 2>/dev/null || { echo "weston died during startup" >&2; exit 1; }
  sleep 0.25; i=$((i+1))
done

# 应用中心直接拉起 through-desktop.service 时不会走 display-on；
# 等私有音频 socket 就绪并重新应用配置，确保 Chromium 首次枚举就看到 HDMI。
i=0
while [ $i -lt 40 ]; do
  [ -S "$XDG/pulse/native" ] && break
  sleep 0.25; i=$((i+1))
done
if [ -S "$XDG/pulse/native" ]; then
  /usr/bin/python3 "$SCRIPT_DIR/privhelper.py" audio-apply >/dev/null 2>&1 || true
fi

/usr/bin/chromium --kiosk --no-sandbox --no-first-run --no-default-browser-check \
  --autoplay-policy=no-user-gesture-required \
  --disable-session-crashed-bubble --disable-dev-shm-usage \
  --remote-debugging-port="$PORT" --ozone-platform=wayland \
  --user-data-dir="$CHROME_HOME/chromium-profile" "$MENU" &
CPID=$!

# 首次开屏时 Chromium 可能早于私有音频栈完成设备枚举，导致无声；
# 模式切换会重新导航 kiosk 页面来触发枚举，这里对所有启动路径统一做一次。
/usr/bin/python3 - "$SCRIPT_DIR" "$MENU" "$PORT" <<'PY' || true
import sys, time
sys.path.insert(0, sys.argv[1])
import wsclient
for _ in range(20):
    try:
        wsclient.kiosk_navigate(sys.argv[2], int(sys.argv[3]))
        break
    except Exception:
        time.sleep(0.5)
PY

cleanup(){
  kill -TERM "$CPID" "$WPID" 2>/dev/null || true
  sleep 1
  kill -KILL "$CPID" "$WPID" 2>/dev/null || true
  rm -f "$XDG/wayland-1" "$XDG/wayland-1.lock"
}
trap cleanup EXIT INT TERM

# Keep the script alive; if either child dies, bring the group down so systemd
# can restart cleanly.
while true; do
  kill -0 "$WPID" 2>/dev/null || { echo "weston exited" >&2; break; }
  kill -0 "$CPID" 2>/dev/null || { echo "chromium exited" >&2; break; }
  sleep 1
done
