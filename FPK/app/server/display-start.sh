#!/bin/bash
# through-desktop kiosk launcher: weston (DRM) + chromium, managed together.
set -u
CARD="${DH_CARD:-card1}"
PORT="${DH_CDP_PORT:-9222}"
MENU="${DH_MENU:-http://127.0.0.1:8899/menu}"
XDG="/run/through-desktop-xdg"
CHROME_HOME="${DH_CHROME_HOME:-/root/through-desktop}"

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

/usr/bin/chromium --kiosk --no-sandbox --no-first-run --no-default-browser-check \
  --disable-session-crashed-bubble --disable-dev-shm-usage \
  --remote-debugging-port="$PORT" --ozone-platform=wayland \
  --user-data-dir="$CHROME_HOME/chromium-profile" "$MENU" &
CPID=$!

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
