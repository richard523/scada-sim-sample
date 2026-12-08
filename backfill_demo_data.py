"""
Backfill realistic demo history so the analytics queries have data immediately
(the live poller only produces data while it runs).

The history comes from the same physics as the live simulator: it runs
sim_farm.IndustrialPumpSim offline, one step per simulated second, with a
virtual poller that applies the real trip thresholds from the assets table
every 2 s. Telemetry is stored every CADENCE_S (30 s), plus every trip moment.
Random faults are off; only these scripted stories happen, every day
(all hours UTC, deterministic with seed=42):

  - ST1_PUMP_02: drive controller fails after every 2h of running; pressure
    climbs to an OVERPRESSURE trip (WARNING first), down 30 min, SCADA_API
    restart. Its worn impeller shakes (~6.9 mm/s) as flow collapses before
    each trip -> the worst actor: ~9 CRITICAL alarms/day, ~80% uptime, and
    #2 in North Booster by peak vibration
  - ST1_PUMP_03: misalignment 09:00-13:00, vibration ~7 mm/s, just under the
    7.5 trip (no alarm): highest peak vibration in North Booster
  - ST1_PUMP_01 ~08:00, ST1_PUMP_04 14:00-16:00, ST1_PUMP_05 18:00-19:00:
    shorter vibration elevations, also below trip
  - ST2_PUMP_04: water-hammer surges at :15 past 02,05,09,13,17,21 trip it on
    OVERPRESSURE, down 30 min each; each surge jolts vibration up ~3 mm/s
  - ST2_PUMP_05: operator maintenance stop 03:00-05:00 (+ a LOW_FLOW warning)

Usage:
  .venv/bin/python backfill_demo_data.py              # inserts only if telemetry is nearly empty
  .venv/bin/python backfill_demo_data.py --reset      # wipes telemetry/alarms/audit first
  .venv/bin/python backfill_demo_data.py --days 3     # history length (default 7 = retention)
  .venv/bin/python backfill_demo_data.py --dry-run    # simulate and summarize, no DB writes
"""
import argparse
import logging
import math
import os
import random
import time
from collections import Counter
from datetime import datetime, timedelta, timezone

import psycopg

import sim_farm as sf

DB_URL = os.getenv("DATABASE_URL", "postgresql://scada:scada_password@localhost:5433/scada_db")
CADENCE_S = 30
POLL_S = 2
DOWNTIME_S = 30 * 60
ST1_02_RUN_S = 2 * 3600
HAMMER_HOURS = (2, 5, 9, 13, 17, 21)

# (device, start hour UTC, end hour UTC, extra vibration mm/s): below-trip elevations
VIB_WINDOWS = [
    ("ST1_PUMP_01", 7.9, 8.6, 3.6),
    ("ST1_PUMP_03", 9.0, 13.0, 4.9),
    ("ST1_PUMP_04", 14.0, 16.0, 3.8),
    ("ST1_PUMP_05", 18.0, 19.0, 4.5),
]


class Regs:
    """Stand-in for a pymodbus slave context."""
    def __init__(self):
        self.r = [0] * 16

    def getValues(self, fc, addr, count=1):
        return self.r[addr:addr + count]

    def setValues(self, fc, addr, values):
        self.r[addr:addr + len(values)] = values


def vib_extra(device_id: str, hour: float) -> float:
    """Smooth 20-minute ramp in and out of each misalignment window."""
    for dev, h0, h1, amp in VIB_WINDOWS:
        if dev == device_id and h0 <= hour < h1:
            ramp = min(1.0, (hour - h0) * 3, (h1 - hour) * 3)
            return amp * ramp
    return 0.0


def simulate(days: float, thresholds: dict):
    random.seed(42)
    sf.FAULTS_PER_PUMP_HR = 0.0           # scripted stories only
    sf.AUTO_RESTART_AFTER_S = 1e12        # restarts are scripted below
    logging.getLogger("sim").setLevel(logging.ERROR)

    end = int(time.time())
    start = end - int(days * 86400)
    utc_offset = datetime.now().astimezone().utcoffset().total_seconds()

    pumps = [sf.IndustrialPumpSim(uid, did) for did, uid in sf.PUMPS]
    ctx = {p.unit_id: Regs() for p in pumps}

    def local_hour(epoch):
        return ((epoch + utc_offset) % 86400) / 3600

    def ambient(hour):
        return 18.0 + 6.0 * math.sin((hour - 9.0) / 24 * 2 * math.pi)

    # Settle the control loops and temperatures before the window starts.
    h = local_hour(start)
    for _ in range(300):
        for p in pumps:
            p.step(ctx, h, ambient(h))
    for p in pumps:
        p.temp = ambient(h) + 22 + 14 * p.power / p.s["rated_kw"]

    rows, alarms, audits = [], [], []
    restart_at = {}                       # device -> (epoch, source)
    warned = set()                        # devices with a PRESSURE_HIGH warning this run

    def ts_of(epoch):
        return datetime.fromtimestamp(epoch, tz=timezone.utc)

    for epoch in range(start, end):
        utc_s = epoch % 86400
        utc_hour = utc_s / 3600
        lh = local_hour(epoch)
        amb = ambient(lh)

        # --- scripted events -------------------------------------------------
        for p in pumps:
            d = p.device_id
            if d in restart_at and epoch >= restart_at[d][0]:
                src = restart_at.pop(d)[1]
                p.start(f"{src} restart")
                warned.discard(d)
                audits.append((ts_of(epoch), d, src, "START", True))
            if not p.is_running or p.fault != sf.NONE:
                continue
            if d == "ST1_PUMP_02" and p.run_time >= ST1_02_RUN_S:
                p.inject_fault(sf.CONTROL_FAILURE, "scripted")
                p.fault_params["throttle_rate"] = random.uniform(0.004, 0.008)
            elif d == "ST2_PUMP_04" and utc_s % 3600 == 15 * 60 and int(utc_hour) in HAMMER_HOURS:
                p.inject_fault(sf.WATER_HAMMER, "scripted")
                p.fault_params.update(amp=random.uniform(34, 42), tau=4.0, period=20.0)
            elif d == "ST2_PUMP_05" and utc_s == 3 * 3600:
                p.stop("scheduled maintenance")
                audits.append((ts_of(epoch), d, "OPERATOR", "STOP", True))
                alarms.append((ts_of(epoch + 720), d, "WARNING", "LOW_FLOW", 0.0))
                restart_at[d] = (epoch + 2 * 3600, "OPERATOR")

        for p in pumps:
            p.step(ctx, lh, amb)

        # --- virtual poller ----------------------------------------------------
        polled = epoch % POLL_S == 0
        record = epoch % CADENCE_S == 0
        if not (polled or record):
            continue
        for p in pumps:
            r = ctx[p.unit_id].r
            d = p.device_id
            row = [r[0] / 100, r[1] / 10, r[2] / 10, r[3] / 100, r[4] / 10, bool(r[5])]
            extra = vib_extra(d, utc_hour)
            if extra and row[5]:
                row[3] = round(min(7.4, row[3] + extra * random.uniform(0.93, 1.07)), 2)
                row[2] = round(row[2] + extra * 0.8, 1)
            if d == "ST1_PUMP_02" and p.fault == sf.CONTROL_FAILURE and row[5]:
                # worn impeller: low-flow recirculation shakes it as flow collapses
                surge = 3.8 * min(1.0, p.fault_t / 90) * random.uniform(0.95, 1.05)
                row[3] = round(min(6.95, row[3] + surge), 2)
            if d == "ST2_PUMP_04" and p.fault == sf.WATER_HAMMER and row[5]:
                # the surge jolts the piping and the pump with it
                row[3] = round(row[3] + 3.2 * math.exp(-p.fault_t / 4.0), 2)

            tripped = False
            if polled and row[5]:
                max_p, max_v = thresholds[d]
                trip = None
                if row[0] > max_p:
                    trip = ("OVERPRESSURE", row[0])
                elif row[3] > max_v:
                    trip = ("HIGH_VIBRATION", row[3])
                elif row[0] > 0.9 * max_p and d not in warned:
                    warned.add(d)
                    alarms.append((ts_of(epoch), d, "WARNING", "PRESSURE_HIGH", row[0]))
                if trip:
                    tripped = True
                    ctx[p.unit_id].r[6] = 2            # STOP, applied on next step
                    alarms.append((ts_of(epoch), d, "CRITICAL", trip[0], trip[1]))
                    audits.append((ts_of(epoch), d, "AUTO_SAFETY", "STOP", True))
                    restart_at[d] = (epoch + DOWNTIME_S, "SCADA_API")

            if record or tripped:
                rows.append((ts_of(epoch), d, *row))

    return rows, alarms, audits


def summarize(rows, alarms, audits):
    print(f"{len(rows)} telemetry rows, {len(alarms)} alarms, {len(audits)} audit rows")
    up, n, peak = Counter(), Counter(), Counter()
    for r in rows:
        n[r[1]] += 1
        up[r[1]] += r[7]
        peak[r[1]] = max(peak[r[1]], r[5])
    crit = Counter(a[1] for a in alarms if a[2] == "CRITICAL")
    print(f"  {'device':12} {'uptime':>7} {'crit':>5} {'peak_vib':>9}")
    for d in sorted(n):
        print(f"  {d:12} {100 * up[d] / n[d]:6.1f}% {crit[d]:5} {peak[d]:9.2f}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--reset", action="store_true",
                        help="TRUNCATE telemetry/alarms/audit before inserting")
    parser.add_argument("--days", type=float, default=7.0, help="history length in days")
    parser.add_argument("--dry-run", action="store_true", help="simulate only, no DB writes")
    args = parser.parse_args()

    with psycopg.connect(DB_URL) as conn:
        thresholds = {d: (mp, mv) for d, mp, mv in conn.execute(
            "SELECT device_id, max_pressure_psi, max_vibration_mms FROM assets")}
        existing = conn.execute("SELECT COUNT(*) FROM pump_telemetry").fetchone()[0]
        if not args.reset and not args.dry_run and existing > 1000:
            print(f"Telemetry already has {existing} rows; rerun with --reset to rebuild demo data.")
            return

        t0 = time.time()
        print(f"simulating {args.days:g} days of 10 pumps at 1 s resolution...")
        rows, alarms, audits = simulate(args.days, thresholds)
        print(f"simulated in {time.time() - t0:.0f}s")
        summarize(rows, alarms, audits)
        if args.dry_run:
            return

        with conn.cursor() as cur:
            if args.reset:
                cur.execute("TRUNCATE pump_telemetry, alarm_events, control_audit RESTART IDENTITY")
                print(f"--reset: wiped {existing} telemetry rows and related tables")
            with cur.copy("COPY pump_telemetry (ts, device_id, pressure_psi, flow_gpm, temp_c, "
                          "vibration_mms, power_kw, is_running) FROM STDIN") as cp:
                for r in rows:
                    cp.write_row(r)
            cur.executemany(
                "INSERT INTO alarm_events (ts, device_id, severity, alarm_type, metric_value) "
                "VALUES (%s, %s, %s, %s, %s)", alarms)
            cur.executemany(
                "INSERT INTO control_audit (ts, device_id, source, command, success) "
                "VALUES (%s, %s, %s, %s, %s)", audits)
        conn.commit()
        print("done.")


if __name__ == "__main__":
    main()
