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

# 清理上次残留的原生 socket / pulse socket 与锁文件，避免 Address already in use
rm -f "$XDG/pipewire-0" "$XDG/pipewire-0.lock" \
      "$XDG/pulse/native" "$XDG/pulse/pid" 2>/dev/null || true

PW=""
PWP=""
WP=""
cleanup(){
  local p
  for p in "$PWP" "$WP" "$PW"; do
    [ -n "$p" ] && kill -TERM "$p" 2>/dev/null || true
  done
  sleep 1
  for p in "$PWP" "$WP" "$PW"; do
    [ -n "$p" ] && kill -KILL "$p" 2>/dev/null || true
  done
}
trap cleanup EXIT
trap 'exit 0' INT TERM

# 先启动 pipewire，等原生 socket 就绪后再启动依赖它的进程；并发启动会让
# pipewire-pulse / wireplumber 在管道还没建好时连接失败（Host is down）。
/usr/bin/pipewire >"$XDG/pipewire.log" 2>&1 &
PW=$!

i=0
while [ $i -lt 80 ]; do
  [ -S "$XDG/pipewire-0" ] && break
  kill -0 "$PW" 2>/dev/null || break
  sleep 0.25
  i=$((i+1))
done
if [ ! -S "$XDG/pipewire-0" ]; then
  echo "pipewire socket not ready" >>"$XDG/pipewire.log" 2>&1
  exit 1
fi

# 默认配置的 server.address=unix:native 在本机不会绑定到私有 runtime，
# 生成一份显式 socket 路径的配置供 pipewire-pulse 使用。
if ! grep -q 'unix:/run/through-desktop-xdg/pulse/native' "$XDG/pipewire-pulse.conf" 2>/dev/null; then
  sed 's#unix:native#unix:/run/through-desktop-xdg/pulse/native#' \
    /usr/share/pipewire/pipewire-pulse.conf > "$XDG/pipewire-pulse.conf" 2>/dev/null || true
fi

/usr/bin/pipewire-pulse -c "$XDG/pipewire-pulse.conf" >"$XDG/pipewire-pulse.log" 2>&1 &
PWP=$!
/usr/bin/wireplumber >"$XDG/wireplumber.log" 2>&1 &
WP=$!

i=0
while [ $i -lt 80 ]; do
  [ -S "$XDG/pulse/native" ] && break
  kill -0 "$PWP" 2>/dev/null || break
  sleep 0.25
  i=$((i+1))
done
if [ ! -S "$XDG/pulse/native" ]; then
  echo "pulse socket not ready" >>"$XDG/pipewire-pulse.log" 2>&1
  exit 1
fi

# 任一核心进程退出则整组退出，交由 systemd 重启。
while true; do
  kill -0 "$PW" 2>/dev/null || break
  kill -0 "$PWP" 2>/dev/null || break
  kill -0 "$WP" 2>/dev/null || break
  sleep 1
done
