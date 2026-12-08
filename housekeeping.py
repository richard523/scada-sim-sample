"""
Housekeeping daemon: keeps disk usage bounded by deleting old data on a timer.

Every HOUSEKEEPING_INTERVAL_MIN (default 15) it:
  1. Telemetry: TimescaleDB's retention policy drops whole day-chunks older than
     TELEMETRY_RETENTION_DAYS (cheap: a file unlink, not row-by-row DELETEs).
     This job makes sure that policy exists, and on plain PostgreSQL (no
     TimescaleDB) falls back to a batched DELETE.
  2. Alarms and command audit: DELETE rows older than EVENT_RETENTION_DAYS.
  3. Logs: any logs/*.log over LOG_MAX_MB is cut down to its newest
     LOG_KEEP_MB. Services hold the files with O_APPEND, so trimming in place
     is safe: their next write lands at the new end of file.

Env (defaults): TELEMETRY_RETENTION_DAYS=7  EVENT_RETENTION_DAYS=30
                LOG_MAX_MB=5  LOG_KEEP_MB=1  HOUSEKEEPING_INTERVAL_MIN=15

Run:  .venv/bin/python housekeeping.py          (loop)
      .venv/bin/python housekeeping.py --once   (single pass, then exit)
"""
import argparse
import logging
import os
import time
from pathlib import Path

import psycopg

logging.basicConfig(level=logging.INFO, format="%(asctime)s [HOUSEKEEPING] %(levelname)s %(message)s")
log = logging.getLogger("housekeeping")

DB_URL = os.getenv("DATABASE_URL", "postgresql://scada:scada_password@localhost:5433/scada_db")
TELEMETRY_DAYS = int(os.getenv("TELEMETRY_RETENTION_DAYS", "7"))
EVENT_DAYS = int(os.getenv("EVENT_RETENTION_DAYS", "30"))
LOG_MAX_BYTES = int(float(os.getenv("LOG_MAX_MB", "5")) * 1024 * 1024)
LOG_KEEP_BYTES = int(float(os.getenv("LOG_KEEP_MB", "1")) * 1024 * 1024)
INTERVAL_S = float(os.getenv("HOUSEKEEPING_INTERVAL_MIN", "15")) * 60
LOG_DIR = Path(__file__).resolve().parent / "logs"


def prune_database():
    with psycopg.connect(DB_URL, autocommit=True) as conn:
        has_tsdb = conn.execute(
            "SELECT 1 FROM pg_extension WHERE extname = 'timescaledb'").fetchone() is not None

        if has_tsdb:
            # Idempotent: keep the policy in step with TELEMETRY_RETENTION_DAYS.
            current = conn.execute(
                """SELECT (config->>'drop_after')::interval = %s::interval
                   FROM timescaledb_information.jobs
                   WHERE proc_name = 'policy_retention' AND hypertable_name = 'pump_telemetry'""",
                (f"{TELEMETRY_DAYS} days",)).fetchone()
            if not (current and current[0]):
                conn.execute("SELECT remove_retention_policy('pump_telemetry', if_exists => TRUE)")
                conn.execute("SELECT add_retention_policy('pump_telemetry', %s::interval)",
                             (f"{TELEMETRY_DAYS} days",))
                log.info("db: retention policy set to %d days", TELEMETRY_DAYS)
            dropped = conn.execute(
                "SELECT count(*) FROM drop_chunks('pump_telemetry', older_than => %s::interval)",
                (f"{TELEMETRY_DAYS} days",)).fetchone()[0]
            telemetry_msg = f"{dropped} telemetry chunk(s) dropped"
        else:
            total = 0
            while True:   # batched so a big backlog never holds one giant lock
                n = conn.execute(
                    """DELETE FROM pump_telemetry WHERE ctid IN (
                           SELECT ctid FROM pump_telemetry
                           WHERE ts < NOW() - %s::interval LIMIT 50000)""",
                    (f"{TELEMETRY_DAYS} days",)).rowcount
                total += n
                if n == 0:
                    break
            telemetry_msg = f"{total} telemetry row(s) deleted"

        alarms = conn.execute("DELETE FROM alarm_events WHERE ts < NOW() - %s::interval",
                              (f"{EVENT_DAYS} days",)).rowcount
        audits = conn.execute("DELETE FROM control_audit WHERE ts < NOW() - %s::interval",
                              (f"{EVENT_DAYS} days",)).rowcount
        size = conn.execute("SELECT pg_size_pretty(pg_database_size(current_database()))").fetchone()[0]

    log.info("db: %s, %d alarm(s) and %d audit row(s) deleted; database size %s",
             telemetry_msg, alarms, audits, size)


def trim_logs():
    for path in sorted(LOG_DIR.glob("*.log")):
        size = path.stat().st_size
        if size <= LOG_MAX_BYTES:
            continue
        with open(path, "r+b") as f:
            f.seek(-LOG_KEEP_BYTES, os.SEEK_END)
            f.readline()                      # start on a whole line
            tail = f.read()
            f.seek(0)
            f.truncate()
            f.write(f"--- trimmed by housekeeping: kept newest {len(tail)} of {size} bytes ---\n".encode())
            f.write(tail)
        log.info("log: trimmed %s from %.1f MB to %.1f MB", path.name, size / 2**20, len(tail) / 2**20)


def run_once():
    try:
        prune_database()
    except Exception as exc:
        log.error("database pruning failed: %r", exc)
    try:
        trim_logs()
    except Exception as exc:
        log.error("log trimming failed: %r", exc)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="run one pass and exit")
    args = parser.parse_args()

    log.info("retention: telemetry %dd, alarms/audit %dd, logs > %.0f MB trimmed to %.0f MB, every %.0f min",
             TELEMETRY_DAYS, EVENT_DAYS, LOG_MAX_BYTES / 2**20, LOG_KEEP_BYTES / 2**20, INTERVAL_S / 60)
    run_once()
    if args.once:
        return
    while True:
        time.sleep(INTERVAL_S)
        run_once()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log.info("housekeeping stopped")
