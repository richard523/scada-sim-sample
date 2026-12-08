# scada-sim-sample

A fully local, self-contained SCADA pump-fleet simulator: 10 virtual
Modbus TCP pumps with realistic physics, an async poller with a safety-trip
engine, TimescaleDB telemetry, a FastAPI control layer, and optional Grafana
dashboards. Runs anywhere with Docker and Python 3.11 — no external services,
no cloud, no real hardware.

```
                    writes telemetry + alarms
sim_farm.py  <---->  poller_service.py  ----->  TimescaleDB (Docker, port 5433)
 (10 pumps,            safety trips                   |
  Modbus TCP            AUTO_SAFETY STOPs              +--> Grafana (port 3000)
  port 5020)                    ^                     |
                                |  reads thresholds + maintenance flags
                                |
api_server.py (FastAPI, port 8000) <---- you (curl / dashboard)
```

## Quick start

Requirements: Docker, Python 3.11, and [`uv`](https://docs.astral.sh/uv/)
(the start script uses it to build the venv).

```bash
git clone <this repo> && cd scada-sim-sample
./start_stack.sh          # TimescaleDB (docker) + simulator + poller + API
./status_stack.sh         # health snapshot
./stop_stack.sh           # stops the services (--db also stops the DB)
```

No `uv`? Replace the venv step yourself, the scripts only need
`.venv/bin/python` to exist:

```bash
python3.11 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

## What runs

| Service          | Port | What it is                                                  |
|------------------|------|-------------------------------------------------------------|
| TimescaleDB      | 5433 | Postgres 16 + TimescaleDB, hypertable telemetry (Docker)    |
| sim_farm.py      | 5020 | 10 virtual pumps as a Modbus TCP server (127.0.0.1)         |
| poller_service.py| -    | Polls all 10 pumps every 2s, trips on thresholds, writes DB |
| api_server.py    | 8000 | FastAPI: live state, anomalies, alarms, START/STOP commands |
| housekeeping.py  | -    | Every 15 min: deletes old data and trims big log files      |
| Grafana          | 3000 | Live dashboards, datasource pre-provisioned (optional)      |

Grafana is behind a compose profile: `docker compose --profile grafana up -d`.

## Verify it works (30 seconds)

```bash
curl -s localhost:8000/healthz                       # {"status":"ok","assets":10,...}
curl -s localhost:8000/pumps | head -c 300            # latest reading per pump
curl -s localhost:8000/alarms/active | head -c 300    # unacknowledged alarms
curl -s localhost:8000/anomalies | head -c 300        # rolling z-scores

# remote control (watch logs/sim_farm.log react, then it auto-restarts in 2 min):
curl -s -X POST localhost:8000/pumps/ST1_PUMP_01/command \
  -H 'Content-Type: application/json' -d '{"command":"STOP"}'
```

Interactive API docs: http://localhost:8000/docs

## Simulator physics

`sim_farm.py` models centrifugal booster pumps on variable-speed drives: a
pump curve with affinity laws meets a system curve driven by a daily
water-demand pattern (morning and evening peaks), and a PI loop on drive
speed holds each station's pressure setpoint (ST1 32 psi, ST2 42 psi). Flow,
speed and power follow demand; temperature lags load over minutes; vibration
rises away from the best-efficiency point.

Faults are rare and develop over time (about 0.4 per pump per hour, set with
`SIM_FAULTS_PER_PUMP_HR`): bearing wear (vibration creeps up over 15-40 min
to a HIGH_VIBRATION trip), water hammer (a short pressure surge the 2 s poll
may miss), control failure (drive runs away, pressure climbs to
OVERPRESSURE) and cavitation (noisy pressure and flow, vibration bursts).
Force one on demand by writing register 7, e.g. control failure on
ST1_PUMP_01:

```bash
.venv/bin/python -c "from pymodbus.client import ModbusTcpClient as C; c=C('127.0.0.1',port=5020); c.connect(); c.write_register(7,3,slave=1)"
```

## Data

A small sample dataset is committed under `data/`:

- `data/assets.csv` — the 10-pump fleet registry with safety thresholds
- `data/telemetry_24h.csv` — one day of telemetry, all pumps, downsampled
  to 1-minute buckets (~14k rows)
- `data/alarms_24h.csv` — one day of alarm events

For the full dummy dataset — 7 days of history (~200,000 rows at 30 s)
generated from the same pump physics as the live simulator, with scripted
fault stories — regenerate it in the running stack:

```bash
.venv/bin/python backfill_demo_data.py --reset
```

All data is synthetic. No real-world system, site, or credential is
represented.

## Data retention (automatic)

| What | Kept for | How |
|------|----------|-----|
| Telemetry | 7 days | TimescaleDB retention policy drops whole 1-day chunks |
| Alarms, command audit | 30 days | `housekeeping.py` DELETE every 15 min |
| `logs/*.log` | newest 1 MB once a file passes 5 MB | `housekeeping.py` trims in place |

Change with env vars `TELEMETRY_RETENTION_DAYS`, `EVENT_RETENTION_DAYS`,
`LOG_MAX_MB`, `LOG_KEEP_MB`. Run one pass now:
`.venv/bin/python housekeeping.py --once`.

## File map

```
schema.sql            tables, hypertable, seed data, anomaly view
docker-compose.yml    TimescaleDB (host port 5433) + optional Grafana profile
sim_farm.py           10-pump Modbus TCP simulator: pump/system curves, PI speed control, evolving faults
housekeeping.py       retention: drops old telemetry/alarms/audit, trims large logs
poller_service.py     async poller + safety engine + batch DB writer
api_server.py         FastAPI control/analytics layer
analyze_trends.py     rolling z-score chart per pump (PNG output)
backfill_demo_data.py 7 days of history from the sim physics, scripted stories (seed=42)
data/                 committed sample dataset (CSV)
grafana_dashboard.json  dashboard definition (4 panels), auto-provisioned by Grafana
grafana/provisioning/   Grafana datasource + dashboard provisioning (zero-touch setup)
start/stop/status_stack.sh  lifecycle helpers
spawn_daemon.py       double-fork daemonizer used by start_stack.sh
```

## Portability notes

- **Host port 5433, not 5432**: the compose file maps TimescaleDB to 5433 so
  it never collides with an existing local PostgreSQL. `DATABASE_URL`
  defaults in all services point there.
- **pymodbus is pinned to 3.9.2**: pymodbus 3.16 changed its API
  (`ModbusSlaveContext` removed, `slave=` renamed `device_id=`). Keep the pin.
- `schema.sql` runs on plain PostgreSQL too — hypertable conversion is
  skipped gracefully if the extension is unavailable.
- Services read configuration from env vars (`DATABASE_URL`, `MODBUS_HOST`,
  `MODBUS_PORT`, fault rate, retention knobs); nothing is hardcoded to a
  machine.
- Tested on macOS; the lifecycle scripts are plain bash, so any Linux (or
  WSL) with Docker works the same.
