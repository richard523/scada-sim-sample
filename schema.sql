-- ============================================================================
-- SCADA Pump Fleet — PostgreSQL / TimescaleDB schema
--
-- Applied automatically by docker-compose on first container start, or manually:
--   psql "postgresql://scada:scada_password@localhost:5433/scada_db" -f schema.sql
--
-- Works on plain PostgreSQL too (hypertable conversion is skipped gracefully).
-- ============================================================================

-- 1. Asset registry: safety thresholds live in the DB, not hardcoded in services
CREATE TABLE IF NOT EXISTS assets (
    device_id         TEXT PRIMARY KEY,
    unit_id           INTEGER UNIQUE NOT NULL,
    station_name      TEXT NOT NULL,
    max_pressure_psi  DOUBLE PRECISION NOT NULL DEFAULT 55.0,
    max_temp_c        DOUBLE PRECISION NOT NULL DEFAULT 85.0,
    max_vibration_mms DOUBLE PRECISION NOT NULL DEFAULT 7.5
);

-- 2. High-frequency telemetry (becomes a hypertable when TimescaleDB is present)
CREATE TABLE IF NOT EXISTS pump_telemetry (
    ts            TIMESTAMPTZ      NOT NULL,
    device_id     TEXT             NOT NULL REFERENCES assets(device_id),
    pressure_psi  DOUBLE PRECISION NOT NULL,
    flow_gpm      DOUBLE PRECISION NOT NULL,
    temp_c        DOUBLE PRECISION NOT NULL,
    vibration_mms DOUBLE PRECISION NOT NULL,
    power_kw      DOUBLE PRECISION NOT NULL,
    is_running    BOOLEAN          NOT NULL,
    PRIMARY KEY (device_id, ts)
);

-- 3. Alarm log
CREATE TABLE IF NOT EXISTS alarm_events (
    alarm_id     BIGSERIAL PRIMARY KEY,
    ts           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    device_id    TEXT NOT NULL REFERENCES assets(device_id),
    severity     TEXT NOT NULL CHECK (severity IN ('WARNING', 'CRITICAL')),
    alarm_type   TEXT NOT NULL,
    metric_value DOUBLE PRECISION NOT NULL,
    acknowledged BOOLEAN NOT NULL DEFAULT FALSE
);

-- 4. Command audit trail (source: AUTO_SAFETY / SCADA_API / OPERATOR)
CREATE TABLE IF NOT EXISTS control_audit (
    cmd_id     BIGSERIAL PRIMARY KEY,
    ts        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    device_id TEXT NOT NULL REFERENCES assets(device_id),
    source    TEXT NOT NULL,
    command   TEXT NOT NULL,
    success   BOOLEAN NOT NULL
);

-- Seed the fleet: 10 pumps across 2 stations
INSERT INTO assets (device_id, unit_id, station_name, max_pressure_psi, max_temp_c, max_vibration_mms)
VALUES
    ('ST1_PUMP_01',  1, 'North Booster',  55.0, 85.0, 7.5),
    ('ST1_PUMP_02',  2, 'North Booster',  55.0, 85.0, 7.5),
    ('ST1_PUMP_03',  3, 'North Booster',  55.0, 85.0, 7.5),
    ('ST1_PUMP_04',  4, 'North Booster',  55.0, 85.0, 7.5),
    ('ST1_PUMP_05',  5, 'North Booster',  55.0, 85.0, 7.5),
    ('ST2_PUMP_01',  6, 'South Transfer', 65.0, 90.0, 8.0),
    ('ST2_PUMP_02',  7, 'South Transfer', 65.0, 90.0, 8.0),
    ('ST2_PUMP_03',  8, 'South Transfer', 65.0, 90.0, 8.0),
    ('ST2_PUMP_04',  9, 'South Transfer', 65.0, 90.0, 8.0),
    ('ST2_PUMP_05', 10, 'South Transfer', 65.0, 90.0, 8.0)
ON CONFLICT (device_id) DO NOTHING;

-- TimescaleDB (optional): convert telemetry to a time-partitioned hypertable.
-- DO-block + exception handling keeps this file runnable on plain PostgreSQL.
DO $tsdb$
BEGIN
    BEGIN
        CREATE EXTENSION IF NOT EXISTS timescaledb;
    EXCEPTION WHEN OTHERS THEN
        RAISE NOTICE 'TimescaleDB extension unavailable; running on plain PostgreSQL.';
    END;

    IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'timescaledb') THEN
        BEGIN
            -- 1-day chunks: retention drops whole chunks, so smaller chunks
            -- mean old data leaves on time instead of up to a week late.
            PERFORM create_hypertable('pump_telemetry', 'ts',
                                      chunk_time_interval => INTERVAL '1 day',
                                      if_not_exists => TRUE);
            -- Auto-delete telemetry older than 7 days (housekeeping.py keeps
            -- this in step with TELEMETRY_RETENTION_DAYS).
            PERFORM add_retention_policy('pump_telemetry', INTERVAL '7 days', if_not_exists => TRUE);
        EXCEPTION WHEN OTHERS THEN
            RAISE NOTICE 'create_hypertable / retention policy skipped: %', SQLERRM;
        END;
    END IF;
END
$tsdb$;

-- Composite index: per-device time-window scans (baseline queries, dashboards).
-- (device_id, ts DESC) serves "latest N for device X" and range scans without
-- touching other devices' data.
CREATE INDEX IF NOT EXISTS idx_telemetry_dev_ts ON pump_telemetry (device_id, ts DESC);
CREATE INDEX IF NOT EXISTS idx_alarm_dev_ts     ON alarm_events (device_id, ts DESC);

-- Rolling 15-minute baseline + z-score anomaly view.
CREATE OR REPLACE VIEW v_pump_anomalies AS
WITH recent_data AS (
    SELECT *
    FROM pump_telemetry
    WHERE ts >= NOW() - INTERVAL '15 minutes'
      AND is_running = TRUE
),
baselines AS (
    SELECT
        device_id,
        AVG(pressure_psi)     AS avg_p,
        STDDEV(pressure_psi)   AS std_p,
        AVG(vibration_mms)     AS avg_vib,
        STDDEV(vibration_mms)  AS std_vib
    FROM recent_data
    GROUP BY device_id
),
latest AS (
    SELECT DISTINCT ON (device_id) *
    FROM recent_data
    ORDER BY device_id, ts DESC
)
SELECT
    l.ts,
    l.device_id,
    l.pressure_psi,
    ROUND(b.avg_p::numeric, 2) AS baseline_pressure,
    ROUND(((l.pressure_psi - b.avg_p) / NULLIF(b.std_p, 0))::numeric, 2)     AS pressure_zscore,
    l.vibration_mms,
    ROUND(((l.vibration_mms - b.avg_vib) / NULLIF(b.std_vib, 0))::numeric, 2) AS vibration_zscore
FROM latest l
JOIN baselines b ON l.device_id = b.device_id;
