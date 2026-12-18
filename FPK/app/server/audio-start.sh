#!/bin/bash
# through-desktop 私有音频服务：root 运行的 pipewire + wireplumber + pipewire-pulse。
# 与 Kodi 的系统级直通思路一致：不依赖任何登录用户会话 / XDG_RUNTIME_DIR，
# socket 固定在 /run/through-desktop-xdg/pulse/native，供大屏 Chromium
# (XDG_RUNTIME_DIR=/run/through-desktop-xdg) 与后端 privhelper 使用。
set -u
XDG="/run/through-desktop-xdg"
mkdir -p "$XDG/pulse"
chmod 700 "$XDG"

export XDG_RUNTIME_DIR="$XDG"
export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG/bus"

# 私有 dbus（避免依赖 user@会话的 bus）
if [ ! -S "$XDG/bus" ]; then
  /usr/bin/dbus-daemon --session --address="unix:path=$XDG/bus" --fork >/dev/null 2>&1 || true
fi

# 清理上次残留的 pipewire 原生 socket，避免占用
rm -f "$XDG/pipewire-0" "$XDG/pipewire-0.lock" 2>/dev/null || true

# 启动三件套；脚本常驻由 systemd 管理（单实例，无需手动清理旧进程）。
/usr/bin/pipewire >"$XDG/pipewire.log" 2>&1 &
PW=$!
/usr/bin/pipewire-pulse >"$XDG/pipewire-pulse.log" 2>&1 &
PWP=$!
/usr/bin/wireplumber >"$XDG/wireplumber.log" 2>&1 &
WP=$!

cleanup(){
  kill -TERM "$PWP" "$WP" "$PW" 2>/dev/null || true
  sleep 1
  kill -KILL "$PWP" "$WP" "$PW" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

# 任一核心进程退出则整组退出，交由 systemd 重启。
while true; do
  kill -0 "$PW" 2>/dev/null || break
  kill -0 "$PWP" 2>/dev/null || break
  kill -0 "$WP" 2>/dev/null || break
  sleep 1
done
