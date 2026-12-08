"""
Async Modbus TCP poller, safety engine, and TimescaleDB batch writer.

- Loads pump assets (including safety thresholds) from the assets table.
- Polls all 10 virtual pumps concurrently (one TCP connection per pump).
- Trips pumps (Modbus STOP) on threshold breach, logging a CRITICAL alarm
  plus an AUTO_SAFETY audit row.
- Batch-inserts telemetry, alarms, and audits into PostgreSQL/TimescaleDB.

Env:
  DATABASE_URL       default postgresql://scada:scada_password@localhost:5433/scada_db
  MODBUS_HOST/PORT   default 127.0.0.1:5020
  POLL_INTERVAL_SEC  default 2.0

Run:  .venv/bin/python poller_service.py
"""
import asyncio
import logging
import os
from datetime import datetime, timezone

import psycopg
from psycopg.rows import dict_row
from pymodbus.client import AsyncModbusTcpClient
from pymodbus.exceptions import ModbusException

logging.basicConfig(level=logging.INFO, format="%(asctime)s [POLLER] %(levelname)s %(message)s")
log = logging.getLogger("poller")

DB_URL = os.getenv("DATABASE_URL", "postgresql://scada:scada_password@localhost:5433/scada_db")
MODBUS_HOST = os.getenv("MODBUS_HOST", "127.0.0.1")
MODBUS_PORT = int(os.getenv("MODBUS_PORT", "5020"))
POLL_INTERVAL_SEC = float(os.getenv("POLL_INTERVAL_SEC", "2.0"))
MODBUS_TIMEOUT_SEC = float(os.getenv("MODBUS_TIMEOUT_SEC", "2.0"))
CMD_START, CMD_STOP = 1, 2


def load_assets() -> list[dict]:
    """Safety thresholds come from the DB, not hardcoded."""
    with psycopg.connect(DB_URL, row_factory=dict_row) as conn:
        return conn.execute("SELECT * FROM assets ORDER BY unit_id").fetchall()


async def with_retry(factory, retries: int = 3, base_delay: float = 0.25):
    """Retry an awaitable-producing callable with exponential backoff."""
    for attempt in range(1, retries + 1):
        try:
            return await factory()
        except (ModbusException, OSError, asyncio.TimeoutError) as exc:
            if attempt == retries:
                raise
            delay = base_delay * 2 ** (attempt - 1)
            log.warning("modbus retry %s/%s after %r (sleeping %.2fs)", attempt, retries, exc, delay)
            await asyncio.sleep(delay)


def persist_cycle(telemetry_rows, alarm_rows, audit_rows):
    if not (telemetry_rows or alarm_rows or audit_rows):
        return
    with psycopg.connect(DB_URL) as conn:
        with conn.cursor() as cur:
            if telemetry_rows:
                cur.executemany(
                    """
                    INSERT INTO pump_telemetry
                        (ts, device_id, pressure_psi, flow_gpm, temp_c,
                         vibration_mms, power_kw, is_running)
                    VALUES
                        (%(ts)s, %(device_id)s, %(pressure_psi)s, %(flow_gpm)s, %(temp_c)s,
                         %(vibration_mms)s, %(power_kw)s, %(is_running)s)
                    ON CONFLICT (device_id, ts) DO NOTHING
                    """,
                    telemetry_rows,
                )
            if alarm_rows:
                cur.executemany(
                    """
                    INSERT INTO alarm_events (device_id, severity, alarm_type, metric_value)
                    VALUES (%(device_id)s, %(severity)s, %(alarm_type)s, %(metric_value)s)
                    """,
                    alarm_rows,
                )
            if audit_rows:
                cur.executemany(
                    """
                    INSERT INTO control_audit (device_id, source, command, success)
                    VALUES (%(device_id)s, %(source)s, %(command)s, %(success)s)
                    """,
                    audit_rows,
                )
        conn.commit()


class PumpLink:
    """One TCP connection per pump: concurrent polls stay protocol-safe."""

    def __init__(self, asset: dict):
        self.asset = asset
        self.client = AsyncModbusTcpClient(MODBUS_HOST, port=MODBUS_PORT, timeout=MODBUS_TIMEOUT_SEC)

    @property
    def unit_id(self) -> int:
        return self.asset["unit_id"]

    @property
    def device_id(self) -> str:
        return self.asset["device_id"]

    async def ensure_connected(self):
        """Connect with a hard timeout: pymodbus' internal reconnect backoff
        (up to 300s) must never be able to freeze the poll loop."""
        if not self.client.connected:
            await asyncio.wait_for(self.client.connect(), timeout=MODBUS_TIMEOUT_SEC + 1.0)

    def close(self):
        self.client.close()


async def poll_one(link: PumpLink):
    asset = link.asset
    try:
        await link.ensure_connected()
        rr = await with_retry(
            lambda: link.client.read_holding_registers(address=0, count=6, slave=link.unit_id)
        )
        if rr.isError() or len(rr.registers) < 6:
            log.error("read failed for %s: %s", link.device_id, rr)
            return None, [], []

        r = rr.registers
        row = {
            "ts": datetime.now(timezone.utc),
            "device_id": link.device_id,
            "pressure_psi": round(r[0] / 100.0, 2),
            "flow_gpm": round(r[1] / 10.0, 1),
            "temp_c": round(r[2] / 10.0, 1),
            "vibration_mms": round(r[3] / 100.0, 2),
            "power_kw": round(r[4] / 10.0, 1),
            "is_running": bool(r[5]),
        }

        alarms, audits = [], []
        trip = None
        if row["is_running"] and row["pressure_psi"] > asset["max_pressure_psi"]:
            trip = ("OVERPRESSURE", row["pressure_psi"])
        elif row["is_running"] and row["vibration_mms"] > asset["max_vibration_mms"]:
            trip = ("HIGH_VIBRATION", row["vibration_mms"])

        if trip:
            alarm_type, value = trip
            log.error("CRITICAL %s on %s (%s) -> sending STOP", alarm_type, link.device_id, value)
            wr = await with_retry(
                lambda: link.client.write_register(address=6, value=CMD_STOP, slave=link.unit_id)
            )
            ok = not wr.isError()
            alarms.append({
                "device_id": link.device_id,
                "severity": "CRITICAL",
                "alarm_type": alarm_type,
                "metric_value": value,
            })
            audits.append({
                "device_id": link.device_id,
                "source": "AUTO_SAFETY",
                "command": "STOP",
                "success": ok,
            })

        return row, alarms, audits

    except Exception as exc:
        log.error("polling %s failed: %r", link.device_id, exc)
        return None, [], []


async def main():
    assets = load_assets()
    if not assets:
        log.error("no assets found in DB; apply schema.sql first")
        return

    links = [PumpLink(a) for a in assets]
    for link in links:
        await link.ensure_connected()
    log.info(
        "polling %d pumps at %s:%s every %.1fs (db: %s)",
        len(links), MODBUS_HOST, MODBUS_PORT, POLL_INTERVAL_SEC, DB_URL,
    )

    try:
        while True:
            results = await asyncio.gather(*(poll_one(link) for link in links))
            t_rows, a_rows, c_rows = [], [], []
            for row, alarms, audits in results:
                if row:
                    t_rows.append(row)
                a_rows.extend(alarms)
                c_rows.extend(audits)

            await asyncio.to_thread(persist_cycle, t_rows, a_rows, c_rows)
            log.info("cycle: %d readings, %d critical alarms", len(t_rows), len(a_rows))
            await asyncio.sleep(POLL_INTERVAL_SEC)
    finally:
        for link in links:
            link.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("poller stopped")
