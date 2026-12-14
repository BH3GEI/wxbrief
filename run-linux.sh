#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
PY="$ROOT/.venv/bin/python"
VAR="${VAR:-$HOME/.wxbrief}"
RUN="$VAR/run"
DISP="${WX_DISPLAY:-:99}"
VNC_BIND="${VNC_BIND:-127.0.0.1}"
VNC_PORT="${VNC_PORT:-6080}"
BIND="${BIND:-127.0.0.1}"
PORT="${PORT:-3000}"
WECHAT_DIR="${WECHAT_DIR:-$HOME/xwechat_files}"

mkdir -p "$VAR" "$RUN"

is_alive() {
  local pf="$RUN/$1.pid"
  [ -f "$pf" ] && kill -0 "$(cat "$pf")" 2>/dev/null
}

start_bg() {
  local name="$1"; shift
  if is_alive "$name"; then
    echo "[$name] already running (pid $(cat "$RUN/$name.pid"))"
    return 0
  fi
  nohup "$@" >"$RUN/$name.log" 2>&1 </dev/null &
  echo $! >"$RUN/$name.pid"
  echo "[$name] started (pid $!)"
}

stop_bg() {
  local name="$1"
  local pf="$RUN/$name.pid"
  if [ -f "$pf" ]; then
    local pid
    pid="$(cat "$pf")"
    if kill -0 "$pid" 2>/dev/null; then
      kill "$pid" 2>/dev/null || true
      for _ in $(seq 1 20); do
        kill -0 "$pid" 2>/dev/null || break
        sleep 0.2
      done
      kill -9 "$pid" 2>/dev/null || true
      echo "[$name] stopped (pid $pid)"
    fi
    rm -f "$pf"
  fi
}

start_all() {
  # 1. Xvfb virtual display
  start_bg xvfb Xvfb "$DISP" -screen 0 1280x800x24 -ac -nolisten tcp
  sleep 0.5

  # 2. Session D-Bus (for WeChat tray / activate_tray)
  local dbus_sock="$RUN/dbus.sock"
  if ! is_alive dbus; then
    rm -f "$dbus_sock"
    start_bg dbus dbus-daemon --session --nofork --address="unix:path=$dbus_sock"
    sleep 0.3
  fi
  export DBUS_SESSION_BUS_ADDRESS="unix:path=$dbus_sock"
  export DISPLAY="$DISP"
  export WX_DISPLAY="$DISP"
  export WX_XAUTH=""
  export VAR WECHAT_DIR BIND PORT

  # 3. Lightweight window manager + Chinese IME (fcitx5)
  start_bg openbox openbox
  sleep 0.3
  export GTK_IM_MODULE=fcitx
  export QT_IM_MODULE=fcitx
  export XMODIFIERS=@im=fcitx
  export SDL_IM_MODULE=fcitx
  if command -v fcitx5 >/dev/null 2>&1; then
    start_bg fcitx5 fcitx5 -d --replace
    sleep 0.3
  fi

  # 4. Official Linux WeChat (PR_SET_PTRACER_ANY so same-user gdb can attach without root)
  start_bg wechat "$PY" -c '
import ctypes, os
PR_SET_PTRACER = 0x59616d61
PR_SET_PTRACER_ANY = ctypes.c_ulong(-1).value
try:
    ctypes.CDLL("libc.so.6").prctl(PR_SET_PTRACER, PR_SET_PTRACER_ANY, 0, 0, 0)
except Exception:
    pass
exe = "/opt/wechat/wechat" if os.path.exists("/opt/wechat/wechat") else "/usr/bin/wechat"
os.execv(exe, [exe])
'

  # 5. VNC + noVNC (browser QR login)
  start_bg x11vnc x11vnc -display "$DISP" -rfbport 5999 -localhost -forever -shared -nopw -noxdamage
  start_bg novnc websockify --web=/usr/share/novnc "$VNC_BIND:$VNC_PORT" 127.0.0.1:5999

  # 6. wxbrief capturer (gdb key capture + WeChat GUI sender with local Qwen4 Vision OCR)
  QWEN_OCR_URL="${QWEN_OCR_URL:-http://127.0.0.1:8095/openai/v1}" start_bg capturer "$PY" -u "$ROOT/content/capturer.py"

  # 7. wxbrief worker (read-only DB sync + Web UI + Agent JSON API)
  CAPTURE_REMOTE=1 start_bg worker "$PY" -u "$ROOT/content/app.py"

  echo ""
  echo "Ready:"
  echo "  WeChat Web VNC : http://$VNC_BIND:$VNC_PORT/vnc.html?autoconnect=1&resize=scale"
  echo "  wxbrief Web UI : http://$BIND:$PORT/"
  echo "  Logs dir       : $RUN/"
}

stop_all() {
  for s in worker capturer novnc x11vnc wechat openbox dbus xvfb; do
    stop_bg "$s"
  done
}

status_all() {
  for s in xvfb dbus openbox wechat x11vnc novnc capturer worker; do
    if is_alive "$s"; then
      printf "  %-10s RUNNING (pid %s)\n" "$s" "$(cat "$RUN/$s.pid")"
    else
      printf "  %-10s STOPPED\n" "$s"
    fi
  done
}

case "${1:-start}" in
  start)   start_all ;;
  stop)    stop_all ;;
  restart) stop_all; sleep 1; start_all ;;
  status)  status_all ;;
  logs)    tail -n 50 "$RUN"/*.log ;;
  *)       echo "Usage: $0 {start|stop|restart|status|logs}"; exit 1 ;;
esac
