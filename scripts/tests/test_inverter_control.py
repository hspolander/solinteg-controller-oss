"""Tests for scripts/services/inverter_control.py — the module that actually writes to
the inverter's Modbus registers. Uses fakes.FakeModbusClient (no real hardware/network).

Run: python3 -m unittest scripts.tests.test_inverter_control -v   (from the repo root)
     or: python3 -m unittest discover -s scripts/tests
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "services"))

from fakes import install_pymodbus_stub  # noqa: E402

install_pymodbus_stub()

import inverter_control as ic  # noqa: E402


def make_inverter(soc_pct: float = 50.0) -> ic.Inverter:
    inv = ic.Inverter(host="test-host")
    inv.client.regs[ic.REG_SOC] = int(round(soc_pct * 100))
    return inv


def set_already_in_ems_mode(inv: ic.Inverter, priority: int) -> None:
    """Pre-populate registers so _already_set_for(priority) reads True — simulates the
    inverter already being mid-charge/discharge from a prior tick (the fast-path case)."""
    inv.client.regs[ic.REG_MAX_AC_OUTPUT] = ic.GRID_CAP_RAW
    inv.client.regs[ic.REG_MAX_AC_INPUT] = (-ic.GRID_CAP_RAW) & 0xFFFF
    inv.client.regs[ic.REG_PRIORITY] = priority
    inv.client.regs[ic.REG_WORK_MODE] = ic.WORK_MODE_EMS_BATTCTRL


class InverterControlTestCase(unittest.TestCase):
    def setUp(self):
        self._armed_patch = mock.patch.object(ic, "ARMED", True)
        self._sign_patch = mock.patch.object(ic, "SIGN", "neg_charge")
        self._sleep_patch = mock.patch.object(ic.time, "sleep")  # skip real rate-limit/settle delays
        self._armed_patch.start()
        self._sign_patch.start()
        self._sleep_patch.start()
        ic._forced_active = False
        ic.set_full_charge_due(False)

    def tearDown(self):
        mock.patch.stopall()
        ic._forced_active = False
        ic.set_full_charge_due(False)


class ForceChargeTests(InverterControlTestCase):
    def test_full_setup_sequence_when_not_already_set(self):
        inv = make_inverter(soc_pct=50.0)
        ic.force_charge(inv, 3000)

        writes = inv.client.write_calls()
        written_addrs = [addr for addr, _ in writes]
        # caps + priority must land before the power target; power before the mode switch
        self.assertLess(written_addrs.index(ic.REG_MAX_AC_INPUT), written_addrs.index(ic.REG_BATT_POWER_TARGET))
        self.assertLess(written_addrs.index(ic.REG_MAX_AC_OUTPUT), written_addrs.index(ic.REG_BATT_POWER_TARGET))
        self.assertLess(written_addrs.index(ic.REG_PRIORITY), written_addrs.index(ic.REG_BATT_POWER_TARGET))
        self.assertLess(written_addrs.index(ic.REG_BATT_POWER_TARGET), written_addrs.index(ic.REG_WORK_MODE))

        self.assertEqual(dict(writes)[ic.REG_PRIORITY], 0)  # PV priority for charging
        self.assertEqual(dict(writes)[ic.REG_WORK_MODE], ic.WORK_MODE_EMS_BATTCTRL)
        # neg_charge sign: charging encodes as a NEGATIVE raw target
        self.assertEqual(inv.client.regs[ic.REG_BATT_POWER_TARGET], (-300) & 0xFFFF)
        self.assertTrue(ic._forced_active)

    def test_fast_path_skips_setup_writes_when_already_set(self):
        inv = make_inverter(soc_pct=50.0)
        set_already_in_ems_mode(inv, priority=0)

        ic.force_charge(inv, 3000)

        writes = inv.client.write_calls()
        written_addrs = {addr for addr, _ in writes}
        # only the power target should be rewritten — everything else was already correct
        self.assertEqual(written_addrs, {ic.REG_BATT_POWER_TARGET})
        self.assertTrue(ic._forced_active)

    def test_zero_power_returns_to_auto_instead_of_forcing(self):
        inv = make_inverter(soc_pct=50.0)
        ic.force_charge(inv, 0)

        writes = dict(inv.client.write_calls())
        self.assertEqual(writes.get(ic.REG_WORK_MODE), ic.WORK_MODE_GENERAL)
        self.assertEqual(writes.get(ic.REG_BATT_POWER_TARGET), 0)
        self.assertFalse(ic._forced_active)

    def test_at_or_above_soc_ceiling_returns_to_auto_instead_of_charging(self):
        inv = make_inverter(soc_pct=ic.SOC_CEILING_PCT)
        ic.force_charge(inv, 3000)

        writes = dict(inv.client.write_calls())
        self.assertEqual(writes.get(ic.REG_WORK_MODE), ic.WORK_MODE_GENERAL)
        self.assertNotIn(ic.REG_PRIORITY, writes)  # never entered the charge setup path
        self.assertFalse(ic._forced_active)

    def test_a_due_full_charge_lifts_the_ceiling_to_100(self):
        ic.set_full_charge_due(True)
        inv = make_inverter(soc_pct=ic.SOC_CEILING_PCT + 0.5)
        ic.force_charge(inv, 3000)
        writes = dict(inv.client.write_calls())
        self.assertEqual(writes.get(ic.REG_WORK_MODE), ic.WORK_MODE_EMS_BATTCTRL)
        self.assertTrue(ic._forced_active)

    def test_a_due_full_charge_still_stops_at_100(self):
        ic.set_full_charge_due(True)
        inv = make_inverter(soc_pct=100.0)
        ic.force_charge(inv, 3000)
        self.assertEqual(dict(inv.client.write_calls()).get(ic.REG_WORK_MODE), ic.WORK_MODE_GENERAL)
        self.assertFalse(ic._forced_active)

    def test_disarmed_never_touches_the_client(self):
        ic.ARMED = False
        try:
            inv = make_inverter(soc_pct=50.0)
            ic.force_charge(inv, 3000)
            self.assertEqual(inv.client.write_calls(), [])
        finally:
            ic.ARMED = True


class ForceDischargeTests(InverterControlTestCase):
    def test_full_setup_sequence_when_not_already_set(self):
        inv = make_inverter(soc_pct=50.0)
        ic.force_discharge(inv, 2000)

        writes = dict(inv.client.write_calls())
        self.assertEqual(writes[ic.REG_PRIORITY], 1)  # battery priority for discharging
        self.assertEqual(writes[ic.REG_WORK_MODE], ic.WORK_MODE_EMS_BATTCTRL)
        # neg_charge sign: discharge is the OPPOSITE of charge -> POSITIVE raw target
        self.assertEqual(inv.client.regs[ic.REG_BATT_POWER_TARGET], 200)
        self.assertTrue(ic._forced_active)

    def test_fast_path_skips_setup_writes_when_already_set(self):
        inv = make_inverter(soc_pct=50.0)
        set_already_in_ems_mode(inv, priority=1)

        ic.force_discharge(inv, 2000)

        written_addrs = {addr for addr, _ in inv.client.write_calls()}
        self.assertEqual(written_addrs, {ic.REG_BATT_POWER_TARGET})

    def test_at_or_below_soc_floor_returns_to_auto_instead_of_discharging(self):
        inv = make_inverter(soc_pct=ic.SOC_FLOOR_PCT)
        ic.force_discharge(inv, 2000)

        writes = dict(inv.client.write_calls())
        self.assertEqual(writes.get(ic.REG_WORK_MODE), ic.WORK_MODE_GENERAL)
        self.assertNotIn(ic.REG_PRIORITY, writes)
        self.assertFalse(ic._forced_active)


class ReturnToAutoCapRestoreTests(InverterControlTestCase):
    """Pins restore_ac_limits' contract. It is a no-op against today's behaviour (nothing
    ever writes a restrictive 50208/50209), so these tests are what stop a future PV-only
    charge (REG_MAX_AC_INPUT=0) or battery-freeze (both 0) from leaking a restrictive cap
    into the following run of idle slots. See restore_ac_limits' docstring."""

    def test_leaving_a_forced_state_restores_unrestricted_caps_before_the_mode_write(self):
        inv = make_inverter(soc_pct=50.0)
        ic.force_charge(inv, 3000)          # establishes the forced state
        self.assertTrue(ic._forced_active)
        inv.client.calls.clear()            # isolate return_to_auto's own writes

        ic.return_to_auto(inv)

        writes = inv.client.write_calls()
        addrs = [addr for addr, _ in writes]
        self.assertIn(ic.REG_MAX_AC_OUTPUT, addrs)
        self.assertIn(ic.REG_MAX_AC_INPUT, addrs)
        self.assertEqual(dict(writes)[ic.REG_MAX_AC_OUTPUT], ic.GRID_CAP_RAW)
        self.assertEqual(dict(writes)[ic.REG_MAX_AC_INPUT], (-ic.GRID_CAP_RAW) & 0xFFFF)
        # Both caps must land while 50000 is still EMS BattCtrl — the doc's write-order claim
        # is that EMS limit writes outside EMS BattCtrl can be ignored.
        self.assertLess(addrs.index(ic.REG_MAX_AC_OUTPUT), addrs.index(ic.REG_WORK_MODE))
        self.assertLess(addrs.index(ic.REG_MAX_AC_INPUT), addrs.index(ic.REG_WORK_MODE))
        self.assertFalse(ic._forced_active)

    def test_idle_to_idle_does_not_write_caps(self):
        """The common path: no forced state was ever established, so return_to_auto must keep
        its exact previous cost — mode + target only, no cap writes."""
        inv = make_inverter(soc_pct=50.0)
        self.assertFalse(ic._forced_active)

        ic.return_to_auto(inv)

        addrs = [addr for addr, _ in inv.client.write_calls()]
        self.assertNotIn(ic.REG_MAX_AC_OUTPUT, addrs)
        self.assertNotIn(ic.REG_MAX_AC_INPUT, addrs)
        self.assertEqual(addrs, [ic.REG_WORK_MODE, ic.REG_BATT_POWER_TARGET])

    def test_disarmed_leaving_a_forced_state_writes_nothing(self):
        """Preserves dispatch_loop's "never even open a connection when disarmed" — the cap
        restore must go through write_u16's disarmed short-circuit like every other write."""
        inv = make_inverter(soc_pct=50.0)
        ic._forced_active = True
        ic.ARMED = False
        try:
            ic.return_to_auto(inv)
            self.assertEqual(inv.client.write_calls(), [])
        finally:
            ic.ARMED = True


class MiscTests(InverterControlTestCase):
    def test_clamp_power_w_respects_battery_and_grid_caps(self):
        self.assertEqual(ic.clamp_power_w(-500), 0)
        self.assertEqual(ic.clamp_power_w(10**9), min(ic.BATTERY_MAX_W, ic.GRID_CAP_W))
        self.assertEqual(ic.clamp_power_w(1234), 1234)

    def test_charge_sign_requires_confirmed_convention(self):
        ic.SIGN = ""
        self.assertRaises(RuntimeError, ic._charge_sign)



class ForceHoldTests(InverterControlTestCase):
    """force_hold: EMS BattCtrl at 0 W with the caps OPEN (probed on-device). The
    caps must never be written restrictive here: nothing a hold writes may need undoing beyond
    the mode itself."""

    def test_cold_start_writes_open_caps_then_zero_power_then_mode(self):
        inv = make_inverter(soc_pct=60.0)
        self.assertTrue(ic.force_hold(inv, 15.0))
        writes = inv.client.write_calls()
        addrs = [a for a, _ in writes]
        self.assertIn((ic.REG_MAX_AC_OUTPUT, ic.GRID_CAP_RAW), writes)
        self.assertIn((ic.REG_MAX_AC_INPUT, (-ic.GRID_CAP_RAW) & 0xFFFF), writes)
        self.assertNotIn((ic.REG_MAX_AC_OUTPUT, 0), writes)
        self.assertNotIn((ic.REG_MAX_AC_INPUT, 0), writes)
        self.assertLess(addrs.index(ic.REG_BATT_POWER_TARGET), addrs.index(ic.REG_WORK_MODE))
        self.assertEqual(inv.client.regs[ic.REG_BATT_POWER_TARGET], 0)
        self.assertEqual(inv.client.regs[ic.REG_WORK_MODE], ic.WORK_MODE_EMS_BATTCTRL)
        self.assertTrue(ic._forced_active)

    def test_from_a_discharge_only_the_power_register_is_written(self):
        inv = make_inverter(soc_pct=60.0)
        set_already_in_ems_mode(inv, priority=1)
        ic.force_hold(inv, 15.0)
        self.assertEqual(inv.client.write_calls(), [(ic.REG_BATT_POWER_TARGET, 0)])

    def test_below_the_minimum_it_returns_to_auto_instead(self):
        inv = make_inverter(soc_pct=12.0)
        self.assertFalse(ic.force_hold(inv, 15.0))
        self.assertEqual(inv.client.regs[ic.REG_WORK_MODE], ic.WORK_MODE_GENERAL)
        self.assertNotIn(ic.WORK_MODE_EMS_BATTCTRL, [v for a, v in inv.client.write_calls() if a == ic.REG_WORK_MODE])
        self.assertFalse(ic._forced_active)

    def test_return_to_auto_after_a_hold_reasserts_open_caps_before_the_mode(self):
        inv = make_inverter(soc_pct=60.0)
        ic.force_hold(inv, 15.0)
        n = len(inv.client.write_calls())
        ic.return_to_auto(inv)
        after = [a for a, _ in inv.client.write_calls()[n:]]
        self.assertLess(after.index(ic.REG_MAX_AC_INPUT), after.index(ic.REG_WORK_MODE))
        self.assertEqual(inv.client.regs[ic.REG_WORK_MODE], ic.WORK_MODE_GENERAL)


def mode_writes(inv: ic.Inverter) -> list[int]:
    return [v for a, v in inv.client.write_calls() if a == ic.REG_WORK_MODE]


class SetWorkModeTests(InverterControlTestCase):
    """50000 is flash-backed (Solinteg: <= 10 writes/day). set_work_mode is the only writer: it
    must skip a same-value write and report every real one to the hook the budget counts."""

    def setUp(self):
        super().setUp()
        self.recorded = []
        ic.MODE_WRITE_HOOK = self.recorded.append

    def tearDown(self):
        ic.MODE_WRITE_HOOK = None
        super().tearDown()

    def test_same_mode_is_not_rewritten_or_counted(self):
        inv = make_inverter()
        inv.client.regs[ic.REG_WORK_MODE] = ic.WORK_MODE_EMS_BATTCTRL
        self.assertFalse(ic.set_work_mode(inv, ic.WORK_MODE_EMS_BATTCTRL))
        self.assertEqual(mode_writes(inv), [])
        self.assertEqual(self.recorded, [])

    def test_a_change_is_written_and_counted_once(self):
        inv = make_inverter()
        inv.client.regs[ic.REG_WORK_MODE] = ic.WORK_MODE_GENERAL
        self.assertTrue(ic.set_work_mode(inv, ic.WORK_MODE_EMS_BATTCTRL))
        self.assertEqual(mode_writes(inv), [ic.WORK_MODE_EMS_BATTCTRL])
        self.assertEqual(self.recorded, [ic.WORK_MODE_EMS_BATTCTRL])

    def test_a_failed_readback_still_writes(self):
        inv = make_inverter()
        with mock.patch.object(inv, "work_mode", side_effect=RuntimeError("read failed")):
            self.assertTrue(ic.set_work_mode(inv, ic.WORK_MODE_GENERAL))
        self.assertEqual(mode_writes(inv), [ic.WORK_MODE_GENERAL])

    def test_a_failing_hook_never_blocks_the_write(self):
        ic.MODE_WRITE_HOOK = lambda mode: (_ for _ in ()).throw(RuntimeError("db locked"))
        inv = make_inverter()
        self.assertTrue(ic.set_work_mode(inv, ic.WORK_MODE_GENERAL))
        self.assertEqual(mode_writes(inv), [ic.WORK_MODE_GENERAL])

    def test_disarmed_touches_nothing_and_counts_nothing(self):
        inv = make_inverter()
        with mock.patch.object(ic, "ARMED", False):
            self.assertFalse(ic.set_work_mode(inv, ic.WORK_MODE_GENERAL))
        self.assertEqual(inv.client.calls, [])
        self.assertEqual(self.recorded, [])

    def test_discharge_to_charge_no_longer_rewrites_the_mode(self):
        # Different priority, so no fast path: caps and priority are rewritten (RAM), but before
        # 2026-11-04 so was 50000 = 0x303 over 0x303, a flash write nobody could see.
        inv = make_inverter(soc_pct=50.0)
        set_already_in_ems_mode(inv, priority=1)
        ic.force_charge(inv, 3000)
        self.assertEqual(mode_writes(inv), [])
        self.assertEqual(inv.client.regs[ic.REG_PRIORITY], 0)

    def test_auto_to_auto_revert_writes_no_mode(self):
        inv = make_inverter()
        inv.client.regs[ic.REG_WORK_MODE] = ic.WORK_MODE_GENERAL
        ic.return_to_auto(inv)
        self.assertEqual(mode_writes(inv), [])


class ForceEmulatedAutoTests(InverterControlTestCase):
    """Auto done from EMS BattCtrl: signed setpoint, no mode write once in EMS, cautious at the
    SoC edges. SIGN is neg_charge here: charge raw is negative, discharge raw positive."""

    def raw_power(self, inv):
        v = inv.client.regs[ic.REG_BATT_POWER_TARGET]
        return v - 0x10000 if v & 0x8000 else v

    def test_positive_is_a_discharge_with_battery_priority(self):
        inv = make_inverter(soc_pct=50.0)
        self.assertTrue(ic.force_emulated_auto(inv, 1200, 12.0))
        self.assertEqual(self.raw_power(inv), 120)
        self.assertEqual(inv.client.regs[ic.REG_PRIORITY], 1)
        self.assertEqual(inv.client.regs[ic.REG_WORK_MODE], ic.WORK_MODE_EMS_BATTCTRL)
        self.assertTrue(ic._forced_active)

    def test_negative_is_a_charge_with_pv_priority(self):
        inv = make_inverter(soc_pct=50.0)
        ic.force_emulated_auto(inv, -800, 12.0)
        self.assertEqual(self.raw_power(inv), -80)
        self.assertEqual(inv.client.regs[ic.REG_PRIORITY], 0)

    def test_from_a_hold_only_the_power_register_is_written(self):
        inv = make_inverter(soc_pct=50.0)
        set_already_in_ems_mode(inv, priority=1)
        ic.force_emulated_auto(inv, 900, 12.0)
        self.assertEqual(inv.client.write_calls(), [(ic.REG_BATT_POWER_TARGET, 90)])

    def test_direction_change_rewrites_priority_but_never_the_mode(self):
        inv = make_inverter(soc_pct=50.0)
        set_already_in_ems_mode(inv, priority=1)
        ic.force_emulated_auto(inv, -500, 12.0)
        self.assertEqual(mode_writes(inv), [])
        self.assertEqual(inv.client.regs[ic.REG_PRIORITY], 0)

    def test_no_discharge_in_the_taper_band(self):
        inv = make_inverter(soc_pct=10.0)
        self.assertTrue(ic.force_emulated_auto(inv, 1500, 12.0))
        self.assertEqual(self.raw_power(inv), 0)
        self.assertEqual(inv.client.regs[ic.REG_WORK_MODE], ic.WORK_MODE_EMS_BATTCTRL)

    def test_pv_charging_still_allowed_in_the_taper_band(self):
        inv = make_inverter(soc_pct=10.0)
        ic.force_emulated_auto(inv, -600, 12.0)
        self.assertEqual(self.raw_power(inv), -60)

    def test_under_the_floor_it_returns_to_auto(self):
        inv = make_inverter(soc_pct=ic.SOC_FLOOR_PCT - 0.5)
        self.assertFalse(ic.force_emulated_auto(inv, 0, 12.0))
        self.assertEqual(inv.client.regs[ic.REG_WORK_MODE], ic.WORK_MODE_GENERAL)
        self.assertFalse(ic._forced_active)

    def test_no_charge_at_the_ceiling(self):
        inv = make_inverter(soc_pct=ic.SOC_CEILING_PCT)
        ic.force_emulated_auto(inv, -2000, 12.0)
        self.assertEqual(self.raw_power(inv), 0)

    def test_charges_past_98_when_a_full_charge_is_due(self):
        ic.set_full_charge_due(True)
        inv = make_inverter(soc_pct=ic.SOC_CEILING_PCT)
        ic.force_emulated_auto(inv, -2000, 12.0)
        self.assertEqual(self.raw_power(inv), -200)

    def test_power_is_clamped_to_the_hardware_limit(self):
        inv = make_inverter(soc_pct=50.0)
        ic.force_emulated_auto(inv, 50_000, 12.0)
        self.assertEqual(self.raw_power(inv), ic.clamp_power_w(50_000) // 10)


if __name__ == "__main__":
    unittest.main()
