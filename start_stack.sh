#!/usr/bin/env bash
# Start the full SCADA stack: TimescaleDB (docker), simulator, poller, API.
set -euo pipefail
cd "$(dirname "$0")"

export DATABASE_URL="${DATABASE_URL:-postgresql://scada:scada_password@localhost:5433/scada_db}"
export MODBUS_HOST="${MODBUS_HOST:-127.0.0.1}"
export MODBUS_PORT="${MODBUS_PORT:-5020}"

echo "== 1/3 database =="
docker compose up -d timescaledb
for i in $(seq 1 60); do
  if docker exec scada_timescaledb pg_isready -U scada -d scada_db -q 2>/dev/null; then
    echo "timescaledb ready"; break
  fi
  sleep 2
done

echo "== 2/3 python venv =="
if [ ! -d .venv ]; then
  uv venv --python 3.11 .venv
fi
uv pip install -q --python .venv/bin/python -r requirements.txt

echo "== 3/3 services =="
mkdir -p logs
for svc in sim_farm poller_service api_server housekeeping; do
  if [ -f "logs/$svc.pid" ] && kill -0 "$(cat "logs/$svc.pid")" 2>/dev/null; then
    echo "$svc already running (pid $(cat logs/$svc.pid))"
    continue
  fi
  .venv/bin/python spawn_daemon.py "logs/$svc.log" "logs/$svc.pid" .venv/bin/python "$svc.py"
  sleep 0.5
  echo "started $svc (pid $(cat logs/$svc.pid))"
done

sleep 3
echo ""
echo "== recent logs =="
tail -n 2 logs/sim_farm.log logs/poller_service.log logs/api_server.log logs/housekeeping.log 2>/dev/null
echo ""
echo "API docs:   http://localhost:8000/docs"
echo "Pumps:      curl -s localhost:8000/pumps"
echo "Alarms:     curl -s localhost:8000/alarms/active"
echo "Status:     ./status_stack.sh"
