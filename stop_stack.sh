#!/usr/bin/env bash
# Stop sim/poller/API/housekeeping (docker DB keeps running but is stopped too with --db)
set -euo pipefail
cd "$(dirname "$0")"

for svc in sim_farm poller_service api_server housekeeping; do
  pidfile="logs/$svc.pid"
  if [ -f "$pidfile" ]; then
    pid=$(cat "$pidfile")
    if kill -0 "$pid" 2>/dev/null; then
      kill "$pid" && echo "stopped $svc (pid $pid)"
    else
      echo "$svc not running (stale pidfile)"
    fi
    rm -f "$pidfile"
  else
    echo "$svc: no pidfile"
  fi
done

if [ "${1:-}" = "--db" ]; then
  docker compose stop timescaledb && echo "timescaledb stopped (data volume kept)"
else
  echo "note: timescaledb left running; ./stop_stack.sh --db to stop it too"
fi
