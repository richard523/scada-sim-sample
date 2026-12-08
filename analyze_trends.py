"""
Degradation & anomaly report: pulls the last N minutes for one pump plus the
fleet-wide anomaly view, computes a rolling 5-minute z-score on vibration,
prints a fleet snapshot, and writes a PNG chart.

Env:
  TARGET_DEVICE    default ST1_PUMP_01
  WINDOW_MINUTES   default 30 (use 1440 for the last day, 10080 for the full 7-day backfill)
  DATABASE_URL     default postgresql://scada:scada_password@localhost:5433/scada_db

Run:  .venv/bin/python analyze_trends.py
"""
import os

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import pandas as pd  # noqa: E402
import psycopg  # noqa: E402

DB_URL = os.getenv("DATABASE_URL", "postgresql://scada:scada_password@localhost:5433/scada_db")
TARGET_DEVICE = os.getenv("TARGET_DEVICE", "ST1_PUMP_01")
WINDOW_MINUTES = int(os.getenv("WINDOW_MINUTES", "30"))


def fetch(device_id: str):
    with psycopg.connect(DB_URL) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT ts, pressure_psi, vibration_mms, temp_c, power_kw, is_running
                FROM pump_telemetry
                WHERE device_id = %s
                  AND ts >= NOW() - make_interval(mins => %s)
                ORDER BY ts ASC
                """,
                (device_id, WINDOW_MINUTES),
            )
            cols = [d.name for d in cur.description]
            df = pd.DataFrame(cur.fetchall(), columns=cols)

            cur.execute("SELECT * FROM v_pump_anomalies ORDER BY device_id")
            acols = [d.name for d in cur.description]
            anomalies = pd.DataFrame(cur.fetchall(), columns=acols)
    return df, anomalies


def generate_report(df: pd.DataFrame, anomalies: pd.DataFrame, device_id: str):
    if df.empty:
        print(f"No telemetry found for {device_id} in the last {WINDOW_MINUTES} minutes.")
        print("Is poller_service.py running? Or set WINDOW_MINUTES=1440 after backfill.")
        return

    df["ts"] = pd.to_datetime(df["ts"])
    df = df.set_index("ts")

    df["vib_roll_mean"] = df["vibration_mms"].rolling("5min").mean()
    df["vib_roll_std"] = df["vibration_mms"].rolling("5min").std()
    df["vib_zscore"] = (df["vibration_mms"] - df["vib_roll_mean"]) / df["vib_roll_std"].replace(0, pd.NA)
    spikes = df[df["vib_zscore"].abs() > 2.5]

    print("\n=== Fleet anomaly snapshot (v_pump_anomalies) ===")
    if anomalies.empty:
        print("(no running pumps with data in the last 15 minutes)")
    else:
        print(anomalies.to_string(index=False))
    print(f"\nPump {device_id}: {len(df)} samples, {len(spikes)} vibration spikes (|Z| > 2.5)")

    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(12, 7), sharex=True)
    fig.suptitle(f"SCADA Telemetry & Degradation Analysis: {device_id}", fontsize=14)

    ax1.plot(df.index, df["pressure_psi"], label="Pressure (PSI)", color="#1f77b4", alpha=0.8)
    ax1.set_ylabel("Pressure (PSI)")
    ax1.grid(True, linestyle="--", alpha=0.4)
    ax1.legend(loc="upper left")

    ax2.plot(df.index, df["vibration_mms"], label="Vibration (mm/s)", color="#ff7f0e", alpha=0.6)
    ax2.plot(df.index, df["vib_roll_mean"], label="5-min rolling mean", color="#2ca02c", linewidth=2)
    if not spikes.empty:
        ax2.scatter(spikes.index, spikes["vibration_mms"], color="red", zorder=5,
                    label="Anomaly (|Z| > 2.5)")
    ax2.set_ylabel("Vibration (mm/s)")
    ax2.set_xlabel("Timestamp (UTC)")
    ax2.grid(True, linestyle="--", alpha=0.4)
    ax2.legend(loc="upper left")

    plt.tight_layout()
    out_file = f"{device_id.lower()}_degradation_report.png"
    plt.savefig(out_file, dpi=150)
    print(f"Saved chart to {out_file}")


if __name__ == "__main__":
    telemetry_df, fleet_anomalies = fetch(TARGET_DEVICE)
    generate_report(telemetry_df, fleet_anomalies, TARGET_DEVICE)
