#!/usr/bin/env bash
# Quick health snapshot of the running stack.
set -uo pipefail
cd "$(dirname "$0")"
export DATABASE_URL="${DATABASE_URL:-postgresql://scada:scada_password@localhost:5433/scada_db}"

echo "== processes =="
for svc in sim_farm poller_service api_server housekeeping; do
  if [ -f "logs/$svc.pid" ] && kill -0 "$(cat "logs/$svc.pid")" 2>/dev/null; then
    echo "  $svc: running (pid $(cat logs/$svc.pid))"
  else
    echo "  $svc: NOT RUNNING"
  fi
done

echo ""
echo "== api =="
curl -s --max-time 3 localhost:8000/healthz || echo "  (api not responding)"
echo ""

echo "== database =="
if docker exec scada_timescaledb pg_isready -U scada -d scada_db -q 2>/dev/null; then
  docker exec scada_timescaledb psql -U scada -d scada_db -t -c "
    SELECT 'telemetry rows: '   || COUNT(*) FROM pump_telemetry;
    SELECT 'alarms: '           || COUNT(*) FROM alarm_events;
    SELECT 'audit rows: '       || COUNT(*) FROM control_audit;
    SELECT 'running pumps: '    || COUNT(*) FROM (
        SELECT DISTINCT ON (device_id) is_running FROM pump_telemetry
        ORDER BY device_id, ts DESC) t WHERE t.is_running;"
else
  echo "  (database not reachable)"
fi

echo ""
echo "== last log lines =="
tail -n 1 logs/sim_farm.log logs/poller_service.log logs/api_server.log 2>/dev/null
