"""
Virtual pump farm: 10 simulated centrifugal booster pumps on VFDs, exposed over
Modbus TCP at 127.0.0.1:5020.

Register map per pump (holding registers, unit_id 1..10):
    [0] pressure_psi  * 100   discharge pressure
    [1] flow_gpm      * 10
    [2] temp_c        * 10    motor/bearing housing temperature
    [3] vibration_mms * 100   RMS velocity
    [4] power_kw      * 10    electrical input power
    [5] is_running    (1/0)
    [6] command       (1 = START, 2 = STOP) -- written by poller/API, auto-cleared
    [7] fault inject  (1 = bearing wear, 2 = water hammer, 3 = control failure,
                       4 = cavitation) -- write to force a fault, auto-cleared
    [8] speed_pct     * 10    VFD speed, read-only
    [9] active fault  (0 = none, codes as in [7]), read-only

Physics (1 s step):
  * Pump curve with affinity laws:   H = H0 * n^2 - k * Q^2
  * System curve:                    H = H_static + R * Q^2
    R comes from downstream demand, which follows a diurnal water-use pattern
    (morning and evening peaks, a night trough) plus slow random wander.
  * A PI loop on VFD speed holds the station's discharge-pressure setpoint, so
    pressure is steady while flow, speed and power follow demand.
  * Electrical power from hydraulic power over pump efficiency (best at the
    best-efficiency point, BEP) and motor efficiency.
  * Temperature is a first-order thermal lag toward a load-dependent target
    (minutes, not seconds); a stopped pump cools toward ambient.
  * Vibration scales with speed^2 and rises when running away from BEP.
  * Soft start/stop ramps on the VFD; a resonance bump on the way up.

Faults (rare and evolving, so trips happen a few times an hour across the
fleet, not every few seconds; rate set by SIM_FAULTS_PER_PUMP_HR):
  1 BEARING_WEAR     vibration and temperature creep up over ~15-40 min until
                     the HIGH_VIBRATION trip fires
  2 WATER_HAMMER     a downstream valve slams: a decaying pressure surge lasting
                     a few seconds; a 2 s poll may or may not catch it
  3 CONTROL_FAILURE  VFD speed runs away to 100% while a downstream valve
                     throttles: pressure climbs over 1-3 min to OVERPRESSURE
  4 CAVITATION       suction loss: head drops, pressure and flow turn noisy,
                     vibration bursts; clears by itself after a few minutes

A stopped pump is restarted by a "local operator" after AUTO_RESTART_AFTER_S,
who also clears the fault (bearing replaced, controller reset) so the demo
keeps producing data.

Run:  .venv/bin/python sim_farm.py
"""
import asyncio
import logging
import math
import os
import random
import time

from pymodbus.datastore import (
    ModbusSequentialDataBlock,
    ModbusServerContext,
    ModbusSlaveContext,
)
from pymodbus.server import StartAsyncTcpServer

logging.basicConfig(level=logging.INFO, format="%(asctime)s [SIM] %(levelname)s %(message)s")
log = logging.getLogger("sim")

LISTEN_HOST, LISTEN_PORT = "127.0.0.1", 5020
DT = 1.0                                   # physics step, seconds
AUTO_RESTART_AFTER_S = float(os.getenv("SIM_AUTO_RESTART_S", "120"))
FAULTS_PER_PUMP_HR = float(os.getenv("SIM_FAULTS_PER_PUMP_HR", "0.4"))

PUMPS = [
    ("ST1_PUMP_01", 1), ("ST1_PUMP_02", 2), ("ST1_PUMP_03", 3),
    ("ST1_PUMP_04", 4), ("ST1_PUMP_05", 5),
    ("ST2_PUMP_01", 6), ("ST2_PUMP_02", 7), ("ST2_PUMP_03", 8),
    ("ST2_PUMP_04", 9), ("ST2_PUMP_05", 10),
]

# Station design data. Shutoff head (h0) sits above the trip threshold, so a
# runaway VFD against a closing valve can really overpressure the line.
STATIONS = {
    "ST1": dict(setpoint=32.0, h0=62.0, q_max=1000.0, h_at_qmax=25.0, h_static=12.0,
                q_bep=700.0, demand_min=320.0, demand_max=770.0, rated_kw=18.0),
    "ST2": dict(setpoint=42.0, h0=75.0, q_max=1200.0, h_at_qmax=35.0, h_static=15.0,
                q_bep=850.0, demand_min=450.0, demand_max=920.0, rated_kw=26.0),
}

NONE, BEARING_WEAR, WATER_HAMMER, CONTROL_FAILURE, CAVITATION = 0, 1, 2, 3, 4
FAULT_NAMES = {BEARING_WEAR: "BEARING_WEAR", WATER_HAMMER: "WATER_HAMMER",
               CONTROL_FAILURE: "CONTROL_FAILURE", CAVITATION: "CAVITATION"}
FAULT_WEIGHTS = [(BEARING_WEAR, 0.35), (WATER_HAMMER, 0.25),
                 (CONTROL_FAILURE, 0.20), (CAVITATION, 0.20)]

MIN_SPEED, ACCEL_PER_S, DECEL_PER_S = 0.30, 0.10, 0.20   # VFD limits (fraction of rated)
KP, KI = 0.004, 0.003                                    # PI gains, speed per psi


def local_hour() -> float:
    t = time.localtime()
    return t.tm_hour + t.tm_min / 60 + t.tm_sec / 3600


def diurnal_demand(hour: float) -> float:
    """0..1 water demand: night trough, 07:00 and 19:00 peaks."""
    def bump(center, width):
        d = min(abs(hour - center), 24 - abs(hour - center))
        return math.exp(-(d / width) ** 2)
    return min(1.0, 0.15 + 0.75 * bump(7.0, 1.8) + 0.85 * bump(19.0, 2.2) + 0.35 * bump(13.0, 4.0))


def clamp(x, lo, hi):
    return max(lo, min(hi, x))


class IndustrialPumpSim:
    def __init__(self, unit_id: int, device_id: str):
        self.unit_id = unit_id
        self.device_id = device_id
        s = STATIONS[device_id[:3]]
        self.s = s
        # Each unit is a little different off the production line.
        self.h0 = s["h0"] * random.uniform(0.97, 1.03)
        self.k = (s["h0"] - s["h_at_qmax"]) / s["q_max"] ** 2
        self.q_bep = s["q_bep"] * random.uniform(0.95, 1.05)
        self.vib_base = random.uniform(2.4, 3.1)
        self.demand_share = random.uniform(0.85, 1.15)

        self.is_running = True
        self.speed = 0.85                       # fraction of rated speed
        self.demand_wander = 0.0                # slow random walk on demand
        self.temp = 50.0 + random.uniform(-3, 3)
        self.pressure = s["setpoint"]
        self.flow = 0.0
        self.vibration = self.vib_base
        self.power = 0.0
        self.restart_in = 0.0
        self.run_time = 600.0                   # seconds since last start

        self.fault = NONE
        self.fault_t = 0.0                      # seconds since fault began
        self.fault_params = {}
        self.wear = 0.0                         # bearing wear 0..1

    # ---- commands ----------------------------------------------------------
    def start(self, reason: str):
        if self.is_running:
            return
        if self.fault != NONE:
            log.info("unit %s (%s): operator cleared %s before restart",
                     self.unit_id, self.device_id, FAULT_NAMES[self.fault])
            self.clear_fault()
        self.is_running = True
        self.restart_in = 0.0
        self.run_time = 0.0
        log.info("unit %s (%s): START (%s)", self.unit_id, self.device_id, reason)

    def stop(self, reason: str):
        if not self.is_running:
            return
        self.is_running = False
        self.restart_in = AUTO_RESTART_AFTER_S
        log.warning("unit %s (%s): STOP (%s)", self.unit_id, self.device_id, reason)

    def inject_fault(self, code: int, reason: str):
        if code not in FAULT_NAMES or not self.is_running:
            return
        self.fault, self.fault_t = code, 0.0
        if code == BEARING_WEAR:
            self.wear = max(self.wear, 0.03)
            self.fault_params = {"rate": random.uniform(1 / 1000, 1 / 450)}
        elif code == WATER_HAMMER:
            self.fault_params = {"amp": random.uniform(18, 38), "tau": random.uniform(2.0, 4.5),
                                 "period": random.uniform(1.6, 3.2)}
        elif code == CONTROL_FAILURE:
            self.fault_params = {"throttle_rate": random.uniform(0.02, 0.05)}
        elif code == CAVITATION:
            self.fault_params = {"duration": random.uniform(120, 480),
                                 "head_loss": random.uniform(0.10, 0.25)}
        log.warning("unit %s (%s): fault %s begins (%s)",
                    self.unit_id, self.device_id, FAULT_NAMES[code], reason)

    def clear_fault(self):
        self.fault, self.fault_t, self.fault_params, self.wear = NONE, 0.0, {}, 0.0

    def maybe_random_fault(self):
        if self.fault != NONE or not self.is_running or self.run_time < 300:
            return
        if random.random() < FAULTS_PER_PUMP_HR / 3600 * DT:
            r, acc = random.random(), 0.0
            for code, w in FAULT_WEIGHTS:
                acc += w
                if r <= acc:
                    self.inject_fault(code, "random")
                    return

    # ---- physics -----------------------------------------------------------
    def step(self, context: ModbusServerContext, hour: float, ambient: float):
        slave = context[self.unit_id]
        cmd, inject = slave.getValues(3, 6, count=2)
        if cmd == 1:
            self.start("Modbus START command")
        elif cmd == 2:
            self.stop("Modbus STOP command")
        if inject:
            self.inject_fault(inject, "forced via register 7")

        if not self.is_running:
            self.restart_in -= DT
            if self.restart_in <= 0:
                self.start("local operator auto-restart")

        self.maybe_random_fault()
        if self.fault != NONE:
            self.fault_t += DT
        s, fp = self.s, self.fault_params

        # Demand -> system resistance R (sized so demand flow lands at setpoint).
        self.demand_wander = clamp(self.demand_wander * 0.998 + random.gauss(0, 0.004), -0.15, 0.15)
        frac = clamp(diurnal_demand(hour) + self.demand_wander, 0.0, 1.0)
        demand = (s["demand_min"] + frac * (s["demand_max"] - s["demand_min"])) * self.demand_share
        r_sys = (s["setpoint"] - s["h_static"]) / demand ** 2
        if self.fault == CONTROL_FAILURE:
            r_sys *= 1 + fp["throttle_rate"] * self.fault_t       # valve throttling shut

        # Effective pump head (cavitation robs head).
        h0 = self.h0
        cav = self.fault == CAVITATION
        if cav:
            h0 *= 1 - fp["head_loss"] * random.uniform(0.6, 1.4)

        # VFD speed: soft-start ramp, PI on pressure, or runaway on control failure.
        if self.is_running:
            self.run_time += DT
            if self.fault == CONTROL_FAILURE:
                target = 1.0
            else:
                err = s["setpoint"] - self.pressure
                target = self.speed + KI * err * DT + KP * (err - getattr(self, "_last_err", err))
                self._last_err = err
            target = clamp(target, MIN_SPEED, 1.0)
            self.speed = min(target, self.speed + ACCEL_PER_S * DT) if target > self.speed \
                else max(target, self.speed - DECEL_PER_S * DT)
        else:
            self.speed = max(0.0, self.speed - DECEL_PER_S * DT)
            self._last_err = 0.0

        # Operating point: intersection of pump and system curves.
        n = self.speed
        head_avail = h0 * n * n - s["h_static"]
        q = math.sqrt(head_avail / (self.k + r_sys)) if head_avail > 0 else 0.0
        p = s["h_static"] + r_sys * q * q if q > 0 else h0 * n * n
        if not self.is_running and n == 0.0:
            p = 0.0

        # Transients and measurement noise.
        if self.fault == WATER_HAMMER:
            t = self.fault_t
            p += fp["amp"] * math.exp(-t / fp["tau"]) * math.cos(2 * math.pi * t / fp["period"])
            if t > 6 * fp["tau"]:
                log.info("unit %s (%s): water hammer surge decayed", self.unit_id, self.device_id)
                self.clear_fault()
        if cav:
            p += random.gauss(0, 1.8)
            q *= random.uniform(0.88, 1.0)
            if self.fault_t > fp["duration"]:
                log.info("unit %s (%s): cavitation cleared (suction recovered)",
                         self.unit_id, self.device_id)
                self.clear_fault()
        if n > 0:
            p += random.gauss(0, 0.25) + 0.3 * math.sin(time.time() * 2.1 + self.unit_id)
            q *= 1 + random.gauss(0, 0.006)
        self.pressure = max(0.0, p)
        self.flow = max(0.0, q)

        # Power: hydraulic hp -> kW, over pump efficiency (peaks at BEP) and motor efficiency.
        q_bep_n = self.q_bep * max(n, 0.05)
        off_bep = (self.flow - q_bep_n) / q_bep_n if n > 0 else 0.0
        eff = clamp(0.80 * (1 - 0.9 * off_bep ** 2), 0.25, 0.80)
        hyd_kw = self.flow * self.pressure / 1714 * 0.746
        self.power = (hyd_kw / eff / 0.93 + 0.4 * n) if n > 0 else 0.0

        # Bearing wear grows faster as it gets worse.
        if self.fault == BEARING_WEAR and self.is_running:
            self.wear = min(1.0, self.wear + fp["rate"] * (self.wear + 0.05) * DT)

        # Vibration (mm/s RMS).
        if n > 0:
            v = n * n * self.vib_base * (1 + 1.6 * off_bep ** 2)
            if self.is_running and self.run_time < 15 and 0.35 < n < 0.6:
                v += 1.2                                            # passing through resonance
            v += 7.0 * self.wear ** 2 * n
            if cav:
                v += random.uniform(1.0, 3.5) + (random.random() < 0.08) * random.uniform(2, 4)
            v *= 1 + random.gauss(0, 0.04)
            self.vibration = max(0.0, v)
        else:
            self.vibration = 0.0

        # Temperature: first-order lag toward load-dependent target.
        if self.is_running:
            low_flow_heat = 12.0 * clamp(1 - self.flow / (0.3 * q_bep_n), 0, 1)
            target = (ambient + 22 + 14 * self.power / s["rated_kw"]
                      + 28 * self.wear + low_flow_heat + (4 if cav else 0))
            tau = 480.0
        else:
            target, tau = ambient, 1200.0
        self.temp += (target - self.temp) * DT / tau + random.gauss(0, 0.03)

        def reg(x, scale):
            return int(clamp(round(x * scale), 0, 65535))

        slave.setValues(3, 0, [
            reg(self.pressure, 100),
            reg(self.flow, 10),
            reg(self.temp, 10),
            reg(self.vibration, 100),
            reg(self.power, 10),
            1 if self.is_running else 0,
            0,                      # command register cleared after handling
            0,                      # fault-inject register cleared after handling
            reg(self.speed * 100, 10),
            self.fault,
        ])


async def run_physics(pumps, context: ModbusServerContext):
    while True:
        hour = local_hour()
        ambient = 18.0 + 6.0 * math.sin((hour - 9.0) / 24 * 2 * math.pi)   # warmest ~15:00
        for p in pumps:
            try:
                p.step(context, hour, ambient)
            except Exception:
                log.exception("physics step failed for %s", p.device_id)
        await asyncio.sleep(DT)


async def main():
    pumps = [IndustrialPumpSim(uid, did) for did, uid in PUMPS]

    slaves = {}
    for p in pumps:
        block = ModbusSequentialDataBlock(0, [0] * 16)
        slaves[p.unit_id] = ModbusSlaveContext(hr=block)
    context = ModbusServerContext(slaves=slaves, single=False)

    # Settle every control loop before serving so the first reads are sane.
    hour = local_hour()
    for _ in range(120):
        for p in pumps:
            p.step(context, hour, 20.0)
    for p in pumps:
        p.temp = 48.0 + 14 * p.power / p.s["rated_kw"] + random.uniform(-2, 2)

    asyncio.create_task(run_physics(pumps, context))
    log.info("10-pump Modbus TCP farm listening on %s:%s (faults: %.2f per pump-hour)",
             LISTEN_HOST, LISTEN_PORT, FAULTS_PER_PUMP_HR)
    await StartAsyncTcpServer(context=context, address=(LISTEN_HOST, LISTEN_PORT))


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("simulator stopped")
