#!/usr/bin/env python3
"""
Solinteg inverter control library (standalone, no Home Assistant).

Implements force-charge / force-discharge / return-to-auto via verified Modbus
holding registers. See MODBUS.md for the register map and the on-device probes
that MUST pass before this is allowed to command power.

SAFETY MODEL — this module refuses to act unless two gates are explicitly set:

  SOLINTEG_CONTROL_ARMED=1        master arm; without it every write is a no-op
                                  (logged as "DISARMED").
  SOLINTEG_50207_SIGN=neg_charge  the verified sign convention for reg 50207.
                                  force_charge/force_discharge refuse to run until
                                  this is set to the value confirmed by
                                  scripts/tools/probe_50207_sign.py ("neg_charge" if a
                                  NEGATIVE target charges, "pos_charge" otherwise).

On any unhandled error, SIGTERM/SIGINT, or interpreter exit, the inverter is
reverted to General (self-use) mode — never left parked in a forced setpoint.

RE-TARGETING LATENCY: force_charge/force_discharge write 5 registers (export/import caps,
priority, power target, mode), each write rate-limited >=WRITE_MIN_INTERVAL_S apart — the
full sequence takes ~8-9 s. Both now read back (unrate-limited) whether the caps/priority/
mode are ALREADY correct for the requested direction before writing them, skipping straight
to the power-target write when they are — the common case once anything is re-targeting an
already-active discharge/charge (e.g. a live-load-tracking dispatch loop reacting to a
changing house load). Cuts a routine re-target from ~8-9 s to about one write's worth (~1 s).
Pure optimization: end state is identical, this only skips writes that would have had no effect.

Hardware limits (source of truth: lib/constants.ts; defaults below kept in sync by
lib/__tests__/constants-cross-language.test.ts, same pattern as SOLINTEG_SOC_FLOOR_PCT):
  battery 15.36 kW, grid ~11 kW (3x16A). Power is clamped to these before encoding.
  Override via SOLINTEG_BATTERY_MAX_W / SOLINTEG_GRID_CAP_W for a different install.

Requires: pip install "pymodbus>=3.13,<4"  (uses device_id= kwarg; renamed from slave= in 3.x)
"""

import atexit
import logging
import os
import signal
import sys
import time

try:
    from pymodbus.client import ModbusTcpClient
    from pymodbus.exceptions import ModbusException
except ImportError:
    sys.exit("pymodbus not installed — run: pip install 'pymodbus>=3.13,<4'")

log = logging.getLogger("solinteg.control")

# ── Configuration ────────────────────────────────────────────────────────────
HOST = os.environ.get("SOLINTEG_HOST", "")
PORT = int(os.environ.get("SOLINTEG_PORT", "502"))
SLAVE_ID = int(os.environ.get("SOLINTEG_SLAVE_ID", "1"))
ARMED = os.environ.get("SOLINTEG_CONTROL_ARMED", "") == "1"
SIGN = os.environ.get("SOLINTEG_50207_SIGN", "")  # "neg_charge" | "pos_charge" | ""

# ── Hardware limits ──
# Defaults mirror BATTERY_MAX_KW/GRID_KW in lib/constants.ts (kept in sync by
# lib/__tests__/constants-cross-language.test.ts), same pattern as SOC_FLOOR_PCT below.
BATTERY_MAX_W = int(os.environ.get("SOLINTEG_BATTERY_MAX_W", "15360"))
GRID_CAP_W = int(os.environ.get("SOLINTEG_GRID_CAP_W", "11000"))
# Default mirrors BATTERY_MIN_SOC_KWH in lib/constants.ts (kept in sync by
# lib/__tests__/constants-cross-language.test.ts).
SOC_FLOOR_PCT = float(os.environ.get("SOLINTEG_SOC_FLOOR_PCT", "8"))
SOC_CEILING_PCT = float(os.environ.get("SOLINTEG_SOC_CEILING_PCT", "98"))

# ── Registers (verified — see MODBUS.md) ──
REG_WORK_MODE = 50000          # U16 enum
REG_BATT_POWER_TARGET = 50207  # S16, 0.01 kW (raw = W/10)
# 50208/50209 cap the INVERTER's own AC exchange, NOT the site's utility-meter flow —
# house load sits downstream, so the meter can show more import than 50209 allows
# (inverter input for charging + house load). Renamed from REG_MAX_EXPORT/REG_MAX_IMPORT
# 2026-08-05 because those names implied a meter-level/fuse guard they do not provide;
# the real site-level cap registers are 50007/50009, which we do not write. See MODBUS.md.
REG_MAX_AC_OUTPUT = 50208        # S16, 0.01 kW (>= 0); 0 = real zero, 200 kW = unrestricted
REG_MAX_AC_INPUT = 50209         # S16, 0.01 kW (<= 0); 0 blocks inverter AC input outright
REG_PRIORITY = 50210           # U16 enum: 0=PV, 1=Battery
REG_BATTERY_POWER = 30258      # S32 W (read; -ve = charging)
REG_SOC = 33000                # U16 x0.01 %
REG_SOC_PROTECT_ENABLE = 52502 # U16 enum: 0=off, 1=on
REG_SOC_MIN = 52503            # U16, 0.1 %, 5..100 (raw = int(pct/0.1))

WORK_MODE_GENERAL = 0x101       # self-use / automatic
WORK_MODE_EMS_BATTCTRL = 0x303  # lets us command battery power via 50207

GRID_CAP_RAW = GRID_CAP_W // 10  # 1100

WRITE_MIN_INTERVAL_S = 2.0   # rate-limit: >=2 s between physical writes
SETTLE_S = 0.4               # delay before reading a written register back
POWER_TOL_RAW = 5            # readback tolerance in 0.01 kW units (=50 W)


# Periodic full charge. The 98 % ceiling means grid-funded charging never reaches 100 %, so in
# winter the BMS never re-anchors its SoC estimate at the top and the coulomb count drifts. It
# then corrects at the bottom instead: on 2026-10-13 (7 days after the last 100 %) and
# 2026-11-09 (12 days after) the BMS found the pack empty at a displayed 9.2 % / 8.0 % and
# re-scaled to ~0 %. Solinteg (2026-11-04) recommends a full charge at regular intervals.
# dispatch_loop sets this flag when no reading reached FULL_CHARGE_REACHED_PCT within its
# window; while it is set, the ceiling is 100 % instead of SOC_CEILING_PCT.
FULL_CHARGE_CEILING_PCT = 100.0
_full_charge_due = False


def set_full_charge_due(due: bool) -> None:
    global _full_charge_due
    _full_charge_due = bool(due)


def soc_ceiling_pct() -> float:
    """The charge ceiling in force right now: 100 % while a full charge is due, else
    SOC_CEILING_PCT."""
    return FULL_CHARGE_CEILING_PCT if _full_charge_due else SOC_CEILING_PCT


def clamp_power_w(power_w: int) -> int:
    """Clamp a requested power magnitude to the binding hardware limit."""
    return max(0, min(int(power_w), BATTERY_MAX_W, GRID_CAP_W))


class RateLimiter:
    def __init__(self, min_interval: float = WRITE_MIN_INTERVAL_S) -> None:
        self.min_interval = min_interval
        self._last = 0.0

    def wait(self) -> None:
        dt = time.monotonic() - self._last
        if dt < self.min_interval:
            time.sleep(self.min_interval - dt)
        self._last = time.monotonic()


class Inverter:
    """Thin pymodbus wrapper: persistent connection, checked + verified writes."""

    def __init__(self, host: str = HOST, port: int = PORT, unit: int = SLAVE_ID):
        if not host:
            raise ValueError("SOLINTEG_HOST not set")
        self.unit = unit
        self.client = ModbusTcpClient(host, port=port, timeout=5)
        self._rl = RateLimiter()

    # — connection —
    def _ensure(self) -> None:
        if not self.client.connected:
            if not self.client.connect():
                raise ModbusException(f"connect failed {self.client}")

    def close(self) -> None:
        try:
            self.client.close()
        except Exception:
            pass

    # — reads —
    def read_u16(self, addr: int) -> int:
        self._ensure()
        rr = self.client.read_holding_registers(addr, count=1, device_id=self.unit)
        if rr.isError():
            raise ModbusException(f"read {addr} -> {rr}")
        return rr.registers[0]

    def read_s16(self, addr: int) -> int:
        v = self.read_u16(addr)
        return v - 0x10000 if v & 0x8000 else v

    def read_s32(self, addr: int) -> int:
        self._ensure()
        rr = self.client.read_holding_registers(addr, count=2, device_id=self.unit)
        if rr.isError():
            raise ModbusException(f"read {addr} -> {rr}")
        hi, lo = rr.registers
        u = (hi << 16) | lo
        return u - 0x100000000 if u & 0x80000000 else u

    def soc_pct(self) -> float:
        return round(self.read_u16(REG_SOC) * 0.01, 2)

    def battery_power_w(self) -> int:
        return self.read_s32(REG_BATTERY_POWER)

    def work_mode(self) -> int:
        return self.read_u16(REG_WORK_MODE)

    # — writes —
    def write_u16(self, addr: int, value: int, *, verify: bool = True) -> None:
        """FC06 write of a single holding register. value may be a signed S16
        (encoded two's-complement). Checks the Modbus result and reads back."""
        if not _writes_enabled():
            log.warning("DISARMED: skipping write %d = %d (set SOLINTEG_CONTROL_ARMED=1)", addr, value)
            return
        raw = value & 0xFFFF
        self._ensure()
        self._rl.wait()
        rr = self.client.write_register(addr, raw, device_id=self.unit)
        if rr.isError():
            raise ModbusException(f"write {addr}={value} (raw {raw}) -> {rr}")
        if verify:
            time.sleep(SETTLE_S)
            got = self.read_u16(addr)
            if got != raw:
                # power registers may clamp; tolerate small differences there
                signed_got = got - 0x10000 if got & 0x8000 else got
                if addr == REG_BATT_POWER_TARGET and abs(signed_got - value) <= POWER_TOL_RAW:
                    return
                raise ValueError(f"write not applied: {addr} wrote {value} (raw {raw}), read {got}")


# ── Control sequences ──────────────────────────────────────────────────────────

def _charge_sign() -> int:
    """+1 or -1 for the charge direction of reg 50207, per the confirmed probe."""
    if SIGN == "neg_charge":
        return -1
    if SIGN == "pos_charge":
        return +1
    raise RuntimeError(
        "50207 sign convention not confirmed. Run scripts/tools/probe_50207_sign.py and "
        "set SOLINTEG_50207_SIGN=neg_charge|pos_charge before forcing charge/discharge."
    )


def restore_ac_limits(inv: Inverter) -> None:
    """Reassert unrestricted (±GRID_CAP) inverter AC limits on 50208/50209.

    A NO-OP IN TODAY'S BEHAVIOUR, ON PURPOSE. force_charge/force_discharge only ever write
    these two registers to the same symmetric ±GRID_CAP values, so nothing can currently
    leave a restrictive cap behind and this rewrites what is already there.

    It exists because the moment anything writes a RESTRICTIVE value — `REG_MAX_AC_INPUT=0`
    for a hardware-enforced PV-only charge, or both at 0 for a battery freeze/hold — leaving
    that state would otherwise leave the restriction in force. `return_to_auto` did not touch
    these registers, and an auto slot never calls force_*, so nothing would reassert them:
    a stale 0 would silently cripple self-consumption for the whole run of idle slots that
    follows. It self-heals on the next charge/discharge slot (a stale 0 fails
    `_already_set_for`, forcing the full setup sequence), so the damage is bounded — but an
    overnight run of idle slots is easily 8+ hours of the battery not serving the house.

    If you extend this controller with any mode that restricts 50208/50209 — a PV-only charge,
    a battery hold/freeze, an export cap — this is the function that keeps it from leaking.

    Prior art that this is a real failure mode and not a hypothetical: the HA-based YOUEMS
    package for the same inverter family carries a whole automation (`ems_common_controls`)
    whose only job is reasserting unrestricted EMS limits on every working-mode transition,
    explicitly "so a previous qEMS limit cannot remain effective after leaving EMS BattCtrl".

    CAVEAT — order matters and is not fully confirmed. A third-party reverse-engineering doc
    for this inverter family reports that EMS limit writes are ignored unless the inverter is
    already IN EMS BattCtrl (MODBUS.md's write-order review item). If that holds symmetrically,
    these writes only land while 50000 is still 0x303 — hence the call site below is BEFORE the
    mode write, not after. Unconfirmed on the reference unit; verify on yours before relying on
    a restrictive cap.
    """
    # Logged because this is otherwise an invisible write path: it only ever MATTERS in a
    # failure mode that does not exist yet, so without a line here there is no way to confirm
    # from the journal that it ran at all (write_u16 logs nothing on success).
    log.info("restore_ac_limits: 50208 -> +%d, 50209 -> -%d (unrestricted)", GRID_CAP_RAW, GRID_CAP_RAW)
    inv.write_u16(REG_MAX_AC_OUTPUT, GRID_CAP_RAW, verify=False)
    inv.write_u16(REG_MAX_AC_INPUT, (-GRID_CAP_RAW) & 0xFFFF, verify=False)


# Called with the new mode on every REAL write of 50000 (see set_work_mode). dispatch_loop.py
# sets it to record the write in telemetry.db's mode_writes table, which its daily write budget
# counts. None (the default, and the CLI's case) means writes are not recorded.
MODE_WRITE_HOOK = None


def set_work_mode(inv: Inverter, mode: int) -> bool:
    """The one place that writes 50000. Returns True when it actually wrote.

    50000 is stored in EEPROM/FLASH, and Solinteg recommends at most 10 writes a day
    (MODBUS.md, 2026-11-04). So a write of the mode the inverter is already in is skipped:
    before 2026-11-04 every charge<->discharge switch (different priority, so no fast path)
    rewrote 0x303 over 0x303, a flash write the readings-based count could not even see.
    A failed readback writes anyway, since the write is what the caller needs to happen.
    The hook is called BEFORE the write, so a write that fails mid-way is still counted:
    over-counting only makes the budget more cautious.
    """
    if not _writes_enabled():
        inv.write_u16(REG_WORK_MODE, mode)  # logs the skipped write, opens no connection
        return False
    try:
        if inv.work_mode() == mode:
            log.info("set_work_mode: already 0x%X — no write (50000 is flash-backed)", mode)
            return False
    except Exception as exc:  # noqa: BLE001 — the write below is the fail-safe path
        log.warning("set_work_mode: readback failed (%s) — writing 0x%X anyway", exc, mode)
    if MODE_WRITE_HOOK is not None:
        try:
            MODE_WRITE_HOOK(mode)
        except Exception as exc:  # noqa: BLE001 — recording must never block a mode change
            log.error("set_work_mode: recording the write failed: %s", exc)
    inv.write_u16(REG_WORK_MODE, mode)
    return True


def return_to_auto(inv: Inverter) -> None:
    """Hand dispatch back to the inverter's self-use logic. The fail-safe state."""
    global _forced_active
    log.info("return_to_auto: working mode -> General (0x101)")
    # Gated on _forced_active for the same reason the exit/signal fail-safe below is: only a
    # forced EMS BattCtrl state this process established can have restricted caps, so the
    # common idle→idle path keeps its exact current cost and behaviour (no extra writes, and
    # writes still short-circuit when disarmed, preserving dispatch_loop's "never even open a
    # connection when disarmed"). Runs BEFORE the mode write — see restore_ac_limits' caveat.
    # Costs ~2×WRITE_MIN_INTERVAL_S on a leave-forced transition; acceptable because the
    # inverter is in a known commanded state throughout, not a runaway one.
    if _forced_active:
        restore_ac_limits(inv)
    set_work_mode(inv, WORK_MODE_GENERAL)
    inv.write_u16(REG_BATT_POWER_TARGET, 0, verify=False)
    _forced_active = False


# True only inside force_return_to_auto: the one write sequence allowed while DISARMED.
_safe_revert_override = False


def _writes_enabled() -> bool:
    return ARMED or _safe_revert_override


def force_return_to_auto(inv: Inverter) -> None:
    """return_to_auto that also runs when DISARMED.

    Disarming must leave the inverter in General, but if the armed process's own shutdown
    revert failed, every later write was a no-op and nothing could ever undo the forced state.
    Going back to General (with the AC caps reasserted, since the process that forced the
    inverter may have left them restricted) is always the safe direction, so it is exempt from
    the arm switch. Callers decide WHEN (disarmed dispatch_loop on a non-General readback; the
    watchdog on a dead loop); this only lifts the gate for the duration of the revert."""
    global _safe_revert_override, _forced_active
    _safe_revert_override = True
    _forced_active = True  # reassert caps too: we don't know what the forcing process left
    try:
        return_to_auto(inv)
    finally:
        _safe_revert_override = False


def set_soc_floor(inv: Inverter, floor_pct: float = SOC_FLOOR_PCT) -> None:
    """Enable the inverter's native on-grid SoC protection at floor_pct.

    This is independent of EMS BattCtrl (50207/50000=0x303) — it constrains the
    inverter's own self-use logic, so it protects the battery even while our
    control loop is disarmed or not running. Does not require SOLINTEG_50207_SIGN.
    """
    if not (5.0 <= floor_pct <= 100.0):
        raise ValueError(f"floor_pct {floor_pct} outside valid range 5..100")
    raw = int(round(floor_pct / 0.1))
    log.info("set_soc_floor: enabling on-grid SoC protection at %.1f%% (raw %d)", floor_pct, raw)
    inv.write_u16(REG_SOC_MIN, raw)
    inv.write_u16(REG_SOC_PROTECT_ENABLE, 1)


def _already_set_for(inv: "Inverter", priority: int) -> bool:
    """True when export/import caps, priority, and work mode already match what
    force_charge/force_discharge would otherwise (re-)write — i.e. we're already in a
    forced setpoint of the same direction. Reads are NOT rate-limited (only write_u16 is),
    so this costs ~4 quick round-trips to find out whether 4 writes + a 0.3 s settle can be
    skipped — specifically so a live-load re-target only has to write the ONE register that
    actually changed — the power target — instead of repeating the ~8 s five-write setup
    sequence every time, which is the dominant source of latency in reacting to a fast,
    large load change (e.g. a heat pump compressor starting). Purely an optimization: the
    end state is identical either way, this only skips writes that would have had no effect.
    If the inverter is in any OTHER state (cold start, coming from idle/auto, or the
    opposite direction), this correctly returns False and the full setup sequence below
    runs exactly as before."""
    return (
        inv.read_u16(REG_MAX_AC_OUTPUT) == GRID_CAP_RAW
        and inv.read_s16(REG_MAX_AC_INPUT) == -GRID_CAP_RAW
        and inv.read_u16(REG_PRIORITY) == priority
        and inv.read_u16(REG_WORK_MODE) == WORK_MODE_EMS_BATTCTRL
    )


def force_charge(inv: Inverter, power_w: int) -> None:
    global _forced_active
    sign = _charge_sign()
    power_w = clamp_power_w(power_w)
    if power_w == 0:
        # Never park in EMS BattCtrl holding 0 W — that blocks self-consumption entirely
        # (MODBUS.md: "Idle slot = return to automatic. Do NOT hold 0x303 with 50207=0").
        # Zero requested power means there is nothing to force; auto is the correct state.
        log.info("force_charge: 0 W requested — returning to auto instead (EMS at 0 W blocks self-use)")
        return_to_auto(inv)
        return
    soc = inv.soc_pct()
    ceiling = soc_ceiling_pct()
    if soc >= ceiling:
        log.info("force_charge: SoC %.1f%% >= ceiling %.1f%% — returning to auto instead", soc, ceiling)
        return_to_auto(inv)
        return
    raw = sign * (power_w // 10)
    already_set = _already_set_for(inv, priority=0)
    log.info("force_charge: %d W (raw %d), SoC %.1f%%%s", power_w, raw, soc,
             " (fast path — already in EMS charge mode)" if already_set else "")
    if not already_set:
        inv.write_u16(REG_MAX_AC_INPUT, (-GRID_CAP_RAW) & 0xFFFF)  # allow grid import
        inv.write_u16(REG_MAX_AC_OUTPUT, GRID_CAP_RAW)
        inv.write_u16(REG_PRIORITY, 0)                           # PV priority
    inv.write_u16(REG_BATT_POWER_TARGET, raw)                    # power before mode
    if not already_set:
        time.sleep(0.3)
        set_work_mode(inv, WORK_MODE_EMS_BATTCTRL)
    _forced_active = True


def force_discharge(inv: Inverter, power_w: int) -> None:
    global _forced_active
    sign = _charge_sign()
    power_w = clamp_power_w(power_w)
    if power_w == 0:
        # Same guard as force_charge — see the comment there and MODBUS.md.
        log.info("force_discharge: 0 W requested — returning to auto instead (EMS at 0 W blocks self-use)")
        return_to_auto(inv)
        return
    soc = inv.soc_pct()
    if soc <= SOC_FLOOR_PCT:
        log.info("force_discharge: SoC %.1f%% <= floor %.1f%% — returning to auto instead", soc, SOC_FLOOR_PCT)
        return_to_auto(inv)
        return
    raw = -sign * (power_w // 10)  # discharge = opposite of charge sign
    already_set = _already_set_for(inv, priority=1)
    log.info("force_discharge: %d W (raw %d), SoC %.1f%%%s", power_w, raw, soc,
             " (fast path — already in EMS discharge mode)" if already_set else "")
    if not already_set:
        inv.write_u16(REG_MAX_AC_OUTPUT, GRID_CAP_RAW)              # allow export
        inv.write_u16(REG_MAX_AC_INPUT, (-GRID_CAP_RAW) & 0xFFFF)
        inv.write_u16(REG_PRIORITY, 1)                           # battery priority
    inv.write_u16(REG_BATT_POWER_TARGET, raw)
    if not already_set:
        time.sleep(0.3)
        set_work_mode(inv, WORK_MODE_EMS_BATTCTRL)
    _forced_active = True


def force_hold(inv: Inverter, min_soc_pct: float) -> bool:
    """Freeze the battery: EMS BattCtrl at 0 W, caps left OPEN, so the grid covers the house.

    The one deliberate exception to "never park 0x303 at 50207=0" (force_charge/force_discharge
    refuse 0 W for that reason): in a no-solar deficit slot, blocking self-consumption IS the
    point. Probed on-device 2026-10-01 (MODBUS.md, scripts/tools/probe_hold_freeze.py): battery
    at 0 W, grid carried the whole house on all three phases, SoC unchanged, with NO restrictive
    cap written. That matters: nothing here can be left behind that return_to_auto would have to
    undo beyond the mode itself. Same register sequence as force_discharge at power 0, so a
    discharge -> hold transition takes the fast path (one write).

    The caller (dispatch_loop) only asks for a hold when there is no live solar surplus, because
    power 0 also blocks charging from PV. Returns False, having returned to auto instead, below
    min_soc_pct: the inverter's own SoC floor behaviour inside EMS mode is unprobed, and a
    battery that low has little left worth holding anyway.
    """
    global _forced_active
    soc = inv.soc_pct()
    if soc < min_soc_pct:
        log.info("force_hold: SoC %.1f%% < hold minimum %.1f%% — returning to auto instead", soc, min_soc_pct)
        return_to_auto(inv)
        return False
    already_set = _already_set_for(inv, priority=1)
    log.info("force_hold: battery held at 0 W, SoC %.1f%%%s", soc,
             " (fast path — already in EMS mode)" if already_set else "")
    if not already_set:
        inv.write_u16(REG_MAX_AC_OUTPUT, GRID_CAP_RAW)
        inv.write_u16(REG_MAX_AC_INPUT, (-GRID_CAP_RAW) & 0xFFFF)
        inv.write_u16(REG_PRIORITY, 1)
    inv.write_u16(REG_BATT_POWER_TARGET, 0)
    if not already_set:
        time.sleep(0.3)
        set_work_mode(inv, WORK_MODE_EMS_BATTCTRL)
    _forced_active = True
    return True


def force_emulated_auto(inv: Inverter, power_w: int, min_discharge_soc_pct: float) -> bool:
    """Stay in EMS BattCtrl and do what auto would: power_w is SIGNED (+discharge/−charge) and
    the caller (dispatch_loop) recomputes it every tick as live house load − PV.

    Exists to save 50000 writes (flash, Solinteg: <= 10/day): a short auto gap between two EMS
    stints costs two mode writes, this costs none. Replayed 2026-11-04 (MODBUS.md): the 60 s
    tick lag costs ~1.5 kr per 36 days at a 30-min gap cutoff.

    Guards, each a difference from auto chosen to be the cautious side:
      - SoC below SOC_FLOOR_PCT returns to auto. The inverter's native floor (52503) is what
        recovers a BMS re-scale like 2026-10-13, and whether it acts inside EMS mode is unprobed.
      - Below min_discharge_soc_pct no discharge (power clamped to 0). Auto tapers its
        discharge there (measured: 670 W of a 989 W load at 8.5-12 %); a full-load setpoint
        would drain to the floor faster than auto ever does.
      - At or above soc_ceiling_pct() no charge.
    Uses the proven register combinations: charge with PV priority (as force_charge), discharge
    and 0 W with battery priority (as force_discharge/force_hold). A direction change rewrites
    the caps and priority (RAM) but never the mode, which set_work_mode skips when unchanged.
    Returns False when it returned to auto instead.
    """
    global _forced_active
    sign = _charge_sign()
    soc = inv.soc_pct()
    if soc < SOC_FLOOR_PCT:
        log.info("force_emulated_auto: SoC %.1f%% < floor %.1f%% — returning to auto", soc, SOC_FLOOR_PCT)
        return_to_auto(inv)
        return False
    p = int(power_w)
    if p > 0 and soc < min_discharge_soc_pct:
        p = 0
    if p < 0 and soc >= soc_ceiling_pct():
        p = 0
    mag = clamp_power_w(abs(p))
    charging = p < 0
    priority = 0 if charging else 1
    raw = sign * (mag // 10) if charging else -sign * (mag // 10)
    already_set = _already_set_for(inv, priority=priority)
    log.info("force_emulated_auto: requested %+d W -> %s %d W (raw %d), SoC %.1f%%%s", power_w,
             "charge" if charging else "discharge", mag, raw, soc,
             " (fast path)" if already_set else "")
    if not already_set:
        inv.write_u16(REG_MAX_AC_OUTPUT, GRID_CAP_RAW)
        inv.write_u16(REG_MAX_AC_INPUT, (-GRID_CAP_RAW) & 0xFFFF)
        inv.write_u16(REG_PRIORITY, priority)
    inv.write_u16(REG_BATT_POWER_TARGET, raw)
    if not already_set:
        time.sleep(0.3)
        set_work_mode(inv, WORK_MODE_EMS_BATTCTRL)
    _forced_active = True
    return True


# ── Fail-safe: revert to auto on exit/crash/signal ──────────────────────────────
# _forced_active tracks whether THIS process actually put the inverter into a forced
# EMS BattCtrl setpoint (via force_charge/force_discharge) that hasn't been reverted
# yet. Commands that never touch the setpoint (status, set-floor, a completed auto)
# leave it False, so exit/signal cleanup only closes the connection — it does not
# reconnect and rewrite a mode that was never changed (which previously produced a
# spurious "Connection refused" error on every clean exit, and would otherwise risk
# clobbering a mode set deliberately via the inverter's own app).
_active_inv: "Inverter | None" = None
_forced_active = False


def _install_failsafe(inv: Inverter) -> None:
    global _active_inv
    _active_inv = inv

    def _revert(*_args):
        if _active_inv is None:
            return
        if ARMED and _forced_active:
            try:
                return_to_auto(_active_inv)
            except Exception as exc:  # noqa: BLE001
                log.error("fail-safe revert_to_auto failed: %s", exc)
        _active_inv.close()

    atexit.register(_revert)
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, lambda *_a: (_revert(), sys.exit(0)))
        except ValueError:
            pass  # not in main thread


# ── Manual CLI for bench testing ────────────────────────────────────────────────
def _main(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if len(argv) < 2:
        print("usage: inverter_control.py [status|auto|charge <W>|discharge <W>|set-floor [pct]]")
        return 2
    inv = Inverter()
    _install_failsafe(inv)
    cmd = argv[1]
    # No local close() here — the fail-safe installed above owns connection
    # teardown (and any needed revert) on exit, so it isn't closed twice.
    if cmd == "status":
        print(f"mode=0x{inv.work_mode():X}  SoC={inv.soc_pct()}%  battery={inv.battery_power_w()} W")
    elif cmd == "auto":
        return_to_auto(inv)
    elif cmd == "charge":
        force_charge(inv, int(argv[2]))
    elif cmd == "discharge":
        force_discharge(inv, int(argv[2]))
    elif cmd == "set-floor":
        set_soc_floor(inv, float(argv[2]) if len(argv) > 2 else SOC_FLOOR_PCT)
    else:
        print(f"unknown command: {cmd}")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv))
