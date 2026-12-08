"""
FastAPI layer over the pump fleet: live state, rolling anomalies, alarms,
and remote START/STOP with full command auditing.

Endpoints:
  GET  /healthz                       liveness + asset count
  GET  /pumps                         latest reading per pump
  GET  /anomalies                     v_pump_anomalies (rolling z-score view)
  GET  /alarms/active                 unacknowledged alarms (latest 50)
  POST /pumps/{device_id}/command      body: {"command": "START"|"STOP", "source": "SCADA_API"}

Run:  .venv/bin/python api_server.py     (or: uvicorn api_server:app --port 8000)
"""
import os
from datetime import datetime, timezone

import psycopg
import uvicorn
from fastapi import FastAPI, HTTPException
from psycopg.rows import dict_row
from pydantic import BaseModel
from pymodbus.client import AsyncModbusTcpClient

DB_URL = os.getenv("DATABASE_URL", "postgresql://scada:scada_password@localhost:5433/scada_db")
MODBUS_HOST = os.getenv("MODBUS_HOST", "127.0.0.1")
MODBUS_PORT = int(os.getenv("MODBUS_PORT", "5020"))
MODBUS_TIMEOUT_SEC = 2.0
CMD_MAP = {"START": 1, "STOP": 2}

app = FastAPI(title="SCADA Pump Control & Analytics API", version="1.0.0")


class CommandRequest(BaseModel):
    command: str
    source: str = "SCADA_API"


@app.get("/healthz")
def healthz():
    with psycopg.connect(DB_URL) as conn:
        n = conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
    return {"status": "ok", "assets": n, "time": datetime.now(timezone.utc).isoformat()}


@app.get("/pumps")
def pumps():
    sql = """
        SELECT a.device_id, a.unit_id, a.station_name,
               t.ts, t.pressure_psi, t.flow_gpm, t.temp_c,
               t.vibration_mms, t.power_kw, t.is_running
        FROM assets a
        LEFT JOIN LATERAL (
            SELECT * FROM pump_telemetry p
            WHERE p.device_id = a.device_id
            ORDER BY p.ts DESC
            LIMIT 1
        ) t ON TRUE
        ORDER BY a.unit_id;
    """
    with psycopg.connect(DB_URL, row_factory=dict_row) as conn:
        return conn.execute(sql).fetchall()


@app.get("/anomalies")
def anomalies():
    with psycopg.connect(DB_URL, row_factory=dict_row) as conn:
        return conn.execute("SELECT * FROM v_pump_anomalies ORDER BY device_id").fetchall()


@app.get("/alarms/active")
def active_alarms():
    with psycopg.connect(DB_URL, row_factory=dict_row) as conn:
        return conn.execute(
            """
            SELECT * FROM alarm_events
            WHERE acknowledged = FALSE
            ORDER BY ts DESC
            LIMIT 50
            """
        ).fetchall()


@app.post("/pumps/{device_id}/command")
async def send_command(device_id: str, req: CommandRequest):
    command = req.command.upper()
    if command not in CMD_MAP:
        raise HTTPException(status_code=400, detail="Command must be START or STOP")

    with psycopg.connect(DB_URL, row_factory=dict_row) as conn:
        asset = conn.execute(
            "SELECT unit_id FROM assets WHERE device_id = %s", (device_id,)
        ).fetchone()
    if not asset:
        raise HTTPException(status_code=404, detail=f"Unknown device_id: {device_id}")

    client = AsyncModbusTcpClient(MODBUS_HOST, port=MODBUS_PORT, timeout=MODBUS_TIMEOUT_SEC)
    try:
        await client.connect()
        wr = await client.write_register(
            address=6, value=CMD_MAP[command], slave=asset["unit_id"]
        )
        success = not wr.isError()
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Modbus unavailable: {exc}") from exc
    finally:
        client.close()

    with psycopg.connect(DB_URL) as conn:
        conn.execute(
            """
            INSERT INTO control_audit (device_id, source, command, success)
            VALUES (%s, %s, %s, %s)
            """,
            (device_id, req.source, command, success),
        )
        conn.commit()

    return {"device_id": device_id, "command": command, "success": success}


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000)
