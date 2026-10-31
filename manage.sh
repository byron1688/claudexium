#!/bin/bash
set -euo pipefail

cd "$(dirname "$0")"
mkdir -p var
PROJECT_DIR="$(pwd -P)"
PID_FILE="var/dashboard.pid"
LOG_FILE="var/dashboard.log"
PORT="${ACD_PORT:-8777}"

read_pid() {
  [[ -f "$PID_FILE" ]] || return 1
  local pid
  pid="$(tr -dc '0-9' < "$PID_FILE")"
  [[ -n "$pid" ]] || return 1
  printf '%s' "$pid"
}

pid_command() {
  ps -p "$1" -o command= 2>/dev/null || true
}

pid_cwd() {
  lsof -a -p "$1" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p' | head -n 1 || true
}

port_pids() {
  lsof -tiTCP:"$PORT" -sTCP:LISTEN 2>/dev/null | sort -u || true
}

is_dashboard() {
  local pid="$1" command cwd
  kill -0 "$pid" 2>/dev/null || return 1
  command="$(pid_command "$pid")"
  cwd="$(pid_cwd "$pid")"
  [[ "$command" == *"uvicorn"* ]] || return 1
  [[ "$command" == *"server:app"* ]] || return 1
  [[ "$cwd" == "$PROJECT_DIR" ]]
}

top_dashboard_pid() {
  local current="$1" parent
  while true; do
    parent="$(ps -p "$current" -o ppid= 2>/dev/null | tr -d ' ' || true)"
    [[ "$parent" =~ ^[0-9]+$ ]] || break
    (( parent > 1 )) || break
    is_dashboard "$parent" || break
    current="$parent"
  done
  printf '%s' "$current"
}

terminate_dashboard() {
  local pid="$1"
  echo "stopping previous dashboard: pid=$pid"
  kill -TERM "$pid" 2>/dev/null || true
  for _ in {1..20}; do
    kill -0 "$pid" 2>/dev/null || return 0
    sleep 0.25
  done
  if is_dashboard "$pid"; then
    echo "dashboard did not stop gracefully; killing verified pid $pid" >&2
    kill -KILL "$pid"
  fi
}

clear_dashboard_port() {
  local pids pid root seen attempts
  for attempts in {1..3}; do
    pids="$(port_pids)"
    [[ -n "$pids" ]] || return 0

    # Validate every listener before stopping anything. A different app using the
    # configured port must never be killed automatically.
    for pid in $pids; do
      if ! is_dashboard "$pid"; then
        echo "Port $PORT is occupied by an unrelated process; refusing to kill it:" >&2
        lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >&2 || true
        return 1
      fi
    done

    seen=" "
    for pid in $pids; do
      root="$(top_dashboard_pid "$pid")"
      case "$seen" in
        *" $root "*) continue ;;
      esac
      terminate_dashboard "$root"
      seen="$seen$root "
    done

    for _ in {1..20}; do
      [[ -z "$(port_pids)" ]] && return 0
      sleep 0.25
    done
  done

  echo "Port $PORT is still occupied after stopping the previous dashboard." >&2
  return 1
}

discover_dashboard_pid() {
  local pid
  for pid in $(port_pids); do
    if is_dashboard "$pid"; then
      top_dashboard_pid "$pid"
      return 0
    fi
  done
  return 1
}

status() {
  local pid
  if ! pid="$(read_pid)" || ! is_dashboard "$pid"; then
    pid="$(discover_dashboard_pid)" || true
    if [[ -n "$pid" ]]; then
      printf '%s\n' "$pid" > "$PID_FILE"
    fi
  fi
  if [[ -n "${pid:-}" ]] && is_dashboard "$pid"; then
    echo "dashboard running: pid=$pid url=http://127.0.0.1:$PORT"
    ps -p "$pid" -o pid=,etime=,command=
    echo "direct child processes:"
    ps -axo pid=,ppid=,etime=,command= | awk -v parent="$pid" '$2 == parent {print}'
    return 0
  fi
  echo "dashboard stopped"
  return 1
}

start() {
  clear_dashboard_port
  : > "$PID_FILE"
  printf '\n=== dashboard start %s port=%s ===\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$PORT" >> "$LOG_FILE"
  nohup ./run.sh "$PORT" >>"$LOG_FILE" 2>&1 &
  local pid=$!
  printf '%s\n' "$pid" > "$PID_FILE"
  sleep 1
  if ! is_dashboard "$pid"; then
    echo "dashboard failed to start; see $LOG_FILE" >&2
    tail -n 30 "$LOG_FILE" >&2 || true
    exit 1
  fi
  status
}

stop() {
  local pid
  if pid="$(read_pid)" && is_dashboard "$pid"; then
    terminate_dashboard "$(top_dashboard_pid "$pid")"
  fi
  if [[ -z "$(port_pids)" ]]; then
    : > "$PID_FILE"
    echo "dashboard stopped"
    return 0
  fi
  if ! discover_dashboard_pid >/dev/null 2>&1; then
    echo "Port $PORT is occupied by an unrelated process; refusing to kill it:" >&2
    lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >&2 || true
    return 1
  fi
  clear_dashboard_port
  : > "$PID_FILE"
  if [[ -n "$(port_pids)" ]]; then
    echo "dashboard failed to release port $PORT" >&2
    return 1
  fi
  if [[ -z "${pid:-}" ]]; then
    echo "recovered an untracked dashboard from port $PORT"
  fi
  echo "dashboard stopped"
}

logs() {
  if [[ ! -f "$LOG_FILE" ]]; then
    echo "dashboard is not running"
    return 0
  fi
  tail -n "${1:-100}" "$LOG_FILE"
}

case "${1:-status}" in
  start) start ;;
  stop) stop ;;
  restart) stop; start ;;
  status) status ;;
  logs) logs "${2:-100}" ;;
  *) echo "Usage: $0 {start|stop|restart|status|logs [lines]}" >&2; exit 2 ;;
esac
