"""Tests for the decision-math and the apply half of scripts/services/dispatch_loop.py —
slot indexing, SoC-drift interpolation, the solar-funding/live-load-tracking guards, and (since
2026-08-07) the write-gating and apply/recover path that used to be inline in main().

Still deliberately does NOT test decide()/main() end-to-end: decide() needs a populated
telemetry.db and main() is an infinite loop over wall-clock time. What changed is that the
non-trivial logic main() used to hold inline — effective_target / needs_apply /
check_soc_divergence / apply_decision — is now extracted and testable, so the guards and the
two-level failure recovery are no longer verified only by reading them. Verify the
live-behaviour side against your deployment's own control_actions rows.

Run: python3 -m unittest scripts.tests.test_dispatch_loop -v   (from the repo root)
     or: python3 -m unittest discover -s scripts/tests
"""
import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "services"))

from fakes import install_pymodbus_stub  # noqa: E402

install_pymodbus_stub()

import dispatch_loop as dl  # noqa: E402
import inverter_control as ic  # noqa: E402

STOCKHOLM = ZoneInfo("Europe/Stockholm")
UTC = ZoneInfo("UTC")


def make_dispatch(n: int, start: str = "2026-01-15T00:00:00", soc_start: float = 10.0, soc_step: float = -0.5):
    soc = soc_start
    slots = []
    for i in range(n):
        soc += soc_step
        slots.append({"startTime": start, "socAfter": round(soc, 3), "gridKwh": 0.1 * i})
    return slots


def stockholm(iso: str) -> datetime:
    return datetime.strptime(iso, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=STOCKHOLM)


class SlotIndexForInstantTests(unittest.TestCase):
    def test_at_the_first_slot_start(self):
        dispatch = make_dispatch(4)
        now = stockholm("2026-01-15T00:00:00").astimezone(UTC)
        self.assertEqual(dl.slot_index_for_instant(dispatch, now), 0)

    def test_partway_into_a_later_slot(self):
        dispatch = make_dispatch(4)
        now = stockholm("2026-01-15T00:00:00").astimezone(UTC) + timedelta(minutes=16)
        self.assertEqual(dl.slot_index_for_instant(dispatch, now), 1)

    def test_before_the_plan_starts_returns_none(self):
        dispatch = make_dispatch(4)
        now = stockholm("2026-01-15T00:00:00").astimezone(UTC) - timedelta(minutes=1)
        self.assertIsNone(dl.slot_index_for_instant(dispatch, now))

    def test_past_the_end_of_the_plan_returns_none(self):
        dispatch = make_dispatch(4)  # covers 1 hour
        now = stockholm("2026-01-15T00:00:00").astimezone(UTC) + timedelta(hours=2)
        self.assertIsNone(dl.slot_index_for_instant(dispatch, now))

    def test_empty_dispatch_returns_none(self):
        self.assertIsNone(dl.slot_index_for_instant([], datetime.now(UTC)))

    def test_anchors_on_elapsed_time_across_a_dst_spring_forward_gap(self):
        # 2026-03-29 is a Stockholm spring-forward day (02:00 -> 03:00 doesn't exist).
        # dispatch[0] starts just before the gap; real elapsed time must still land on
        # slot 1 rather than crashing or misindexing on the missing wall-clock hour.
        dispatch = make_dispatch(4, start="2026-03-29T01:45:00")
        now = stockholm("2026-03-29T01:45:00").astimezone(UTC) + timedelta(minutes=20)
        self.assertEqual(dl.slot_index_for_instant(dispatch, now), 1)


class ExpectedPrevSocKwhTests(unittest.TestCase):
    def test_first_slot_uses_the_plans_own_start_soc(self):
        dispatch = make_dispatch(4)
        self.assertEqual(dl.expected_prev_soc_kwh(dispatch, 0, start_soc_kwh=12.34), 12.34)

    def test_later_slot_uses_the_previous_slots_socafter(self):
        dispatch = make_dispatch(4)
        self.assertEqual(dl.expected_prev_soc_kwh(dispatch, 2, start_soc_kwh=12.34), dispatch[1]["socAfter"])


class PlanExpectedSocNowTests(unittest.TestCase):
    def setUp(self):
        self.dispatch = make_dispatch(4, soc_start=10.0, soc_step=-1.0)  # slot idx0 socAfter=9.0
        self.slot_start_utc = stockholm("2026-01-15T00:00:00").astimezone(UTC)

    def test_at_slot_start_returns_prev_soc(self):
        got = dl.plan_expected_soc_now(self.dispatch, 0, prev_soc=10.0, now=self.slot_start_utc)
        self.assertAlmostEqual(got, 10.0)

    def test_at_slot_end_returns_socafter(self):
        now = self.slot_start_utc + timedelta(minutes=15)
        got = dl.plan_expected_soc_now(self.dispatch, 0, prev_soc=10.0, now=now)
        self.assertAlmostEqual(got, self.dispatch[0]["socAfter"])

    def test_midpoint_interpolates_linearly(self):
        now = self.slot_start_utc + timedelta(minutes=7.5)
        got = dl.plan_expected_soc_now(self.dispatch, 0, prev_soc=10.0, now=now)
        self.assertAlmostEqual(got, (10.0 + self.dispatch[0]["socAfter"]) / 2, places=3)

    def test_before_slot_start_clamps_to_prev_soc(self):
        now = self.slot_start_utc - timedelta(minutes=5)
        got = dl.plan_expected_soc_now(self.dispatch, 0, prev_soc=10.0, now=now)
        self.assertAlmostEqual(got, 10.0)

    def test_past_slot_end_clamps_to_socafter(self):
        now = self.slot_start_utc + timedelta(minutes=45)
        got = dl.plan_expected_soc_now(self.dispatch, 0, prev_soc=10.0, now=now)
        self.assertAlmostEqual(got, self.dispatch[0]["socAfter"])


class SlotPowerWTests(unittest.TestCase):
    def test_discharge_magnitude_matches_the_planned_soc_delta(self):
        dispatch = [{"socAfter": 9.75}]
        # 0.25 kWh drop over a 0.25 h slot = 1000 W
        self.assertEqual(dl.slot_power_w(dispatch, 0, prev_soc=10.0), 1000)

    def test_clamps_to_the_hardware_power_limits(self):
        dispatch = [{"socAfter": -900.0}]  # absurd delta, must clamp not overflow
        self.assertEqual(dl.slot_power_w(dispatch, 0, prev_soc=10.0), min(ic.BATTERY_MAX_W, ic.GRID_CAP_W))


class CheckSolarFundingTests(unittest.TestCase):
    def test_no_inputs_for_slot_reports_unable_to_check(self):
        skip, detail, numbers = dl.check_solar_funding([], 0, charge_kwh=2.0, surplus_w=500)
        self.assertFalse(skip)
        self.assertEqual(numbers, {})

    def test_no_live_surplus_skips_conservatively_past_the_threshold(self):
        inputs = [{"solarKwh": 3.0, "consumptionKwh": 0.0}]  # plan expects the full charge from solar
        skip, _detail, numbers = dl.check_solar_funding(inputs, 0, charge_kwh=3.0, surplus_w=None)
        self.assertTrue(skip)
        self.assertGreater(numbers["solar_shortfall_kwh"], numbers["solar_shortfall_limit_kwh"])

    def test_no_live_surplus_but_plan_barely_uses_solar_does_not_skip(self):
        inputs = [{"solarKwh": 0.05, "consumptionKwh": 0.0}]
        skip, _detail, _numbers = dl.check_solar_funding(inputs, 0, charge_kwh=3.0, surplus_w=None)
        self.assertFalse(skip)

    def test_live_surplus_matching_the_plans_own_solar_assumption_does_not_skip(self):
        # plan assumed 3.0 kWh of solar surplus funds this charge (the rest of need_kwh,
        # inflated by round-trip losses, was always going to come from the grid) — live
        # surplus matching that SAME 3.0 kWh means reality matched the plan exactly.
        inputs = [{"solarKwh": 3.0, "consumptionKwh": 0.0}]
        surplus_w = 3.0 / dl.SLOT_HOURS * 1000
        skip, _detail, numbers = dl.check_solar_funding(inputs, 0, charge_kwh=3.0, surplus_w=surplus_w)
        self.assertFalse(skip)
        self.assertAlmostEqual(numbers["solar_shortfall_kwh"], 0.0, places=2)

    def test_live_surplus_far_below_plan_skips(self):
        inputs = [{"solarKwh": 3.0, "consumptionKwh": 0.0}]  # plan assumed solar covers it all
        skip, _detail, numbers = dl.check_solar_funding(inputs, 0, charge_kwh=3.0, surplus_w=0.0)
        self.assertTrue(skip)
        self.assertGreater(numbers["solar_shortfall_kwh"], 0)


class LiveDischargePowerWTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.live_json_path = Path(self.tmpdir.name) / "live.json"
        self._orig_path = dl.LIVE_JSON_PATH
        self._orig_enabled = dl.LIVE_LOAD_TRACKING_ENABLED
        dl.LIVE_JSON_PATH = str(self.live_json_path)
        dl.LIVE_LOAD_TRACKING_ENABLED = True

    def tearDown(self):
        dl.LIVE_JSON_PATH = self._orig_path
        dl.LIVE_LOAD_TRACKING_ENABLED = self._orig_enabled
        self.tmpdir.cleanup()

    def write_live_json(self, now: datetime, pv_w: float, house_load_w: float):
        self.live_json_path.write_text(json.dumps({
            "timestamp": now.isoformat(),
            "pv_w": pv_w,
            "house_load_w": house_load_w,
        }))

    def test_disabled_falls_back_to_planned_power_unchanged(self):
        dl.LIVE_LOAD_TRACKING_ENABLED = False
        dispatch = [{"gridKwh": 0.0}]
        power_w, detail, numbers = dl.live_discharge_power_w(dispatch, 0, datetime.now(UTC), planned_power_w=1200)
        self.assertEqual(power_w, 1200)
        self.assertEqual(numbers, {})
        self.assertIn("disabled", detail)

    def test_missing_live_json_falls_back_to_planned_power(self):
        dispatch = [{"gridKwh": 0.0}]
        power_w, detail, numbers = dl.live_discharge_power_w(dispatch, 0, datetime.now(UTC), planned_power_w=1200)
        self.assertEqual(power_w, 1200)
        self.assertEqual(numbers, {})
        self.assertIn("missing/stale", detail)

    def test_load_spike_beyond_plan_increases_discharge(self):
        now = datetime.now(UTC)
        # plan assumed net export of 0 (gridKwh=0 over 0.25h); live load is much higher than
        # live PV, so the battery must cover the extra load beyond what was planned.
        self.write_live_json(now, pv_w=500, house_load_w=3500)
        dispatch = [{"gridKwh": 0.0}]
        power_w, _detail, numbers = dl.live_discharge_power_w(dispatch, 0, now, planned_power_w=1000)
        # required_w = house_load - pv - planned_grid_w = 3500 - 500 - 0 = 3000
        self.assertEqual(power_w, 3000)
        self.assertEqual(numbers["live_house_load_w"], 3500)
        self.assertEqual(numbers["live_pv_w"], 500)


class ApplyTargetRouting(unittest.TestCase):
    """apply_target() is the whole executor half of the ACTION CONTRACT (see dispatch_loop.py's
    note beside FORCED_ACTIONS, and lib/__tests__/action-contract.test.ts for the TS half).
    It previously had no coverage at all, which is how an unknown action silently resolving to
    auto stayed invisible."""

    def setUp(self):
        self.calls = []
        self._orig = (dl.force_charge, dl.force_discharge, dl.return_to_auto, dl.force_hold)
        dl.force_charge = lambda inv, w: self.calls.append(("charge", w))
        dl.force_discharge = lambda inv, w: self.calls.append(("discharge", w))
        dl.return_to_auto = lambda inv: self.calls.append(("auto", None))
        dl.force_hold = lambda inv, min_soc: self.calls.append(("hold", min_soc))

    def tearDown(self):
        dl.force_charge, dl.force_discharge, dl.return_to_auto, dl.force_hold = self._orig

    def test_hold_routes_to_force_hold_with_the_soc_minimum(self):
        dl.apply_target(object(), "hold", 0)
        self.assertEqual(self.calls, [("hold", dl.HOLD_MIN_SOC_PCT)])

    def test_hold_is_a_forced_action(self):
        # One action for both hold flavours (executor-derived no-solar hold, and the planner's
        # gated solar hold): both are the same register act, a battery frozen at 0 W.
        self.assertIn("hold", dl.FORCED_ACTIONS)
        self.assertNotIn("hold", dl.AUTO_ACTIONS)

    def test_follow_returns_to_auto(self):
        dl.apply_target(object(), "follow", 0)
        self.assertEqual(self.calls, [("auto", None)])

    def test_follow_is_an_executor_action_executed_in_auto(self):
        self.assertIn("follow", dl.EXECUTOR_ACTIONS)
        self.assertNotIn("follow", dl.FORCED_ACTIONS + dl.AUTO_ACTIONS)
        self.assertIn("follow", dl.AUTO_MODE_ACTIONS)
        self.assertNotIn("hold", dl.AUTO_MODE_ACTIONS)  # hold is EMS 0 W, not auto

    def test_charge_forces_a_charge_setpoint(self):
        dl.apply_target(object(), "charge", 1500)
        self.assertEqual(self.calls, [("charge", 1500)])

    def test_discharge_forces_a_discharge_setpoint(self):
        dl.apply_target(object(), "discharge", 2000)
        self.assertEqual(self.calls, [("discharge", 2000)])

    def test_idle_returns_to_auto_without_warning(self):
        # 'idle' is a declared AUTO_ACTION, so auto is intended and must stay quiet — otherwise
        # the warning below would fire on every idle slot and become noise nobody reads.
        with self.assertLogs("solinteg.dispatch", level="WARNING") as caught:
            dl.log.warning("sentinel")  # assertLogs requires at least one record
            dl.apply_target(object(), "idle", 0)
        self.assertEqual(self.calls, [("auto", None)])
        self.assertEqual([r for r in caught.output if "sentinel" not in r], [])

    def test_unknown_action_still_fails_safe_but_warns_loudly(self):
        # The scenario this exists for: the optimizer emits an action this executor does not
        # implement. Auto is still the right fail-safe, but it must not be silent — auto
        # CHARGES from surplus, which for a hold-style action would be the opposite of what
        # was planned. "frobnicate" stands in for any action neither declared nor implemented.
        with self.assertLogs("solinteg.dispatch", level="WARNING") as caught:
            dl.apply_target(object(), "frobnicate", 0)
        self.assertEqual(self.calls, [("auto", None)])
        joined = "\n".join(caught.output)
        self.assertIn("unrecognised dispatch action", joined)
        self.assertIn("frobnicate", joined)

    def test_declared_vocabularies_are_disjoint(self):
        # An action in both tuples would make the contract test's union check pass while
        # apply_target's actual routing stayed ambiguous.
        self.assertEqual(set(dl.FORCED_ACTIONS) & set(dl.AUTO_ACTIONS), set())


class EffectiveTargetTests(unittest.TestCase):
    """The solar-funding guard folded into the target actually applied."""

    def test_charge_that_cannot_be_solar_funded_becomes_idle_at_zero(self):
        self.assertEqual(dl.effective_target("charge", 4000, solar_skip=True), ("idle", 0, True))

    def test_charge_that_can_be_funded_passes_through(self):
        self.assertEqual(dl.effective_target("charge", 4000, solar_skip=False), ("charge", 4000, False))

    def test_the_guard_only_applies_to_charges(self):
        # solar_skip is meaningless for a discharge — check_solar_funding never even runs for
        # one — so a stale True must not silently cancel a planned discharge.
        self.assertEqual(dl.effective_target("discharge", 3000, solar_skip=True), ("discharge", 3000, False))

    def test_idle_passes_through(self):
        self.assertEqual(dl.effective_target("idle", 0, solar_skip=False), ("idle", 0, False))


class NeedsApplyTests(unittest.TestCase):
    """Write-gating: the three rules in tension (change / reassert / deadband)."""

    def test_first_decision_after_restart_always_applies(self):
        # last_target is None on startup — this is what self-heals a setpoint a crashed prior
        # instance left forced, so it must apply even for a plain idle.
        self.assertTrue(dl.needs_apply(("t0", "idle", 0), None, "idle", 0, due_for_reassert=False))

    def test_unchanged_idle_target_does_not_rewrite(self):
        t = ("t0", "idle", 0)
        self.assertFalse(dl.needs_apply(t, t, "idle", 0, due_for_reassert=False))

    def test_unchanged_idle_target_is_never_reasserted_on_a_timer(self):
        # The load-bearing one: General mode doesn't decay, so a timed re-poke would blindly
        # overwrite a work mode the owner set by hand in the inverter's own app.
        t = ("t0", "idle", 0)
        self.assertFalse(dl.needs_apply(t, t, "idle", 0, due_for_reassert=True))

    def test_unchanged_forced_target_is_reasserted_on_the_timer(self):
        t = ("t0", "discharge", 3000)
        self.assertFalse(dl.needs_apply(t, t, "discharge", 3000, due_for_reassert=False))
        self.assertTrue(dl.needs_apply(t, t, "discharge", 3000, due_for_reassert=True))

    def test_a_new_slot_always_applies(self):
        self.assertTrue(dl.needs_apply(("t1", "idle", 0), ("t0", "idle", 0), "idle", 0, False))

    def test_retarget_below_the_deadband_waits_for_the_next_reassert(self):
        last = ("t0", "discharge", 3000)
        small = 3000 + dl.LIVE_LOAD_DEADBAND_W - 1
        self.assertFalse(dl.needs_apply(("t0", "discharge", small), last, "discharge", small, False))

    def test_retarget_at_or_above_the_deadband_applies_immediately(self):
        # A heat-pump-scale change must not be delayed by the noise filter.
        last = ("t0", "discharge", 3000)
        big = 3000 + dl.LIVE_LOAD_DEADBAND_W
        self.assertTrue(dl.needs_apply(("t0", "discharge", big), last, "discharge", big, False))

    def test_a_suppressed_small_move_still_applies_once_it_is_due_for_reassert(self):
        last = ("t0", "discharge", 3000)
        small = 3000 + dl.LIVE_LOAD_DEADBAND_W - 1
        self.assertTrue(dl.needs_apply(("t0", "discharge", small), last, "discharge", small, True))

    def test_unchanged_follow_target_is_never_reasserted_on_a_timer(self):
        # follow runs in General mode, same as idle: a timed re-poke would overwrite a mode set
        # by hand in the inverter's own app.
        t = ("t0", "follow", 0)
        self.assertFalse(dl.needs_apply(t, t, "follow", 0, due_for_reassert=True))

    def test_discharge_to_follow_within_a_slot_applies(self):
        self.assertTrue(dl.needs_apply(("t0", "follow", 0), ("t0", "discharge", 3000), "follow", 0, False))

    def test_an_action_change_within_a_slot_is_never_deadband_suppressed(self):
        # charge -> discharge is a direction reversal, not load noise, however small the delta.
        last = ("t0", "charge", 100)
        self.assertTrue(dl.needs_apply(("t0", "discharge", 100), last, "discharge", 100, False))


class NextLastTargetTests(unittest.TestCase):
    """What gets recorded as "the inverter is now at this target" after an apply.

    `last_target` is the input needs_apply() gates on, so recording a target the inverter is NOT
    at silently delays recovery by a full DISPATCH_REASSERT_S.
    """

    TARGET = ("t0", "discharge", 3000)

    def test_a_successful_apply_records_the_target(self):
        self.assertEqual(dl.next_last_target("applied", self.TARGET), self.TARGET)

    def test_error_reverted_records_nothing(self):
        """The fail-safe revert succeeded, so the inverter is in AUTO — recording the forced
        target claims otherwise. This path used to fall through to the success branch, and on the
        reference deployment that cost the full reassert interval (294-309 s measured) against
        16-21 s for the failed-revert path, i.e. the milder failure recovered slower."""
        self.assertIsNone(dl.next_last_target("error_reverted", self.TARGET))

    def test_error_revert_failed_records_nothing(self):
        self.assertIsNone(dl.next_last_target("error_revert_failed", self.TARGET))

    def test_both_error_paths_now_agree(self):
        self.assertEqual(dl.next_last_target("error_reverted", self.TARGET),
                         dl.next_last_target("error_revert_failed", self.TARGET))

    def test_the_guard_skips_deliberately_keep_the_target(self):
        """NOT failures: the guard chose auto on purpose and has already asked for a fresh plan,
        so retrying every tick would re-trip the same guard and log a row every LOOP_INTERVAL_S.
        These wait for a changed target — a new plan, or solar recovering."""
        for outcome in ("skipped_divergence", "skipped_solar_shortfall"):
            with self.subTest(outcome=outcome):
                self.assertEqual(dl.next_last_target(outcome, self.TARGET), self.TARGET)

    def test_a_reverted_error_makes_the_very_next_tick_re_apply(self):
        """The two functions composed — the property that actually matters. Same slot, same
        target, no reassert due: it must still apply, because the inverter is in auto."""
        last = dl.next_last_target("error_reverted", self.TARGET)
        self.assertTrue(dl.needs_apply(self.TARGET, last, "discharge", 3000,
                                       due_for_reassert=False))

    def test_a_successful_apply_still_suppresses_the_next_identical_tick(self):
        """The other side of it — the fix must not turn every steady discharge tick into a write."""
        last = dl.next_last_target("applied", self.TARGET)
        self.assertFalse(dl.needs_apply(self.TARGET, last, "discharge", 3000,
                                        due_for_reassert=False))


class FakeInverter:
    """Stands in for inverter_control.Inverter in apply_decision tests."""

    def __init__(self, soc_pct=50.0, fail_on=None):
        self._soc_pct = soc_pct
        self.closed = False
        self.fail_on = fail_on or set()

    def soc_pct(self):
        if "soc" in self.fail_on:
            raise RuntimeError("modbus read failed")
        return self._soc_pct

    def close(self):
        self.closed = True


class ApplyDecisionTests(unittest.TestCase):
    """The apply/recover path lifted out of main() on 2026-08-07. Until then this was the one
    part of the executor with no unit coverage — including both failure branches, where the
    ordering (revert BEFORE logging) and the loop_in_auto bookkeeping are load-bearing."""

    def setUp(self):
        self.con = sqlite3.connect(":memory:")
        self.con.execute("""
            CREATE TABLE control_actions (
                id INTEGER PRIMARY KEY, timestamp TEXT NOT NULL, slot_time TEXT,
                planned_action TEXT NOT NULL, power_w INTEGER, armed INTEGER NOT NULL,
                outcome TEXT NOT NULL, detail TEXT, detail_json TEXT)
        """)
        self.applied = []
        self.replans = []
        self.inverters = []
        self.revert_fails = False

        def _make_inverter():
            inv = FakeInverter(soc_pct=self.soc_pct, fail_on=self.inverter_fail_on)
            self.inverters.append(inv)
            return inv

        self.soc_pct = 50.0
        self.inverter_fail_on = set()
        self._orig = (dl.Inverter, dl.apply_target, dl.return_to_auto, dl.maybe_request_replan)
        dl.Inverter = _make_inverter
        dl.apply_target = lambda inv, a, w: self.applied.append((a, w))
        dl.return_to_auto = lambda inv: (_ for _ in ()).throw(RuntimeError("revert failed")) \
            if self.revert_fails else self.applied.append(("auto", 0))
        dl.maybe_request_replan = lambda reason: self.replans.append(reason)

    def tearDown(self):
        dl.Inverter, dl.apply_target, dl.return_to_auto, dl.maybe_request_replan = self._orig
        self.con.close()

    def rows(self):
        return self.con.execute(
            "SELECT planned_action, power_w, outcome, detail FROM control_actions").fetchall()

    def test_normal_charge_applies_and_logs_one_row(self):
        # expected SoC matches actual (50% of 25.6 = 12.8 kWh) — no drift, no guard.
        outcome, in_auto = dl.apply_decision(
            self.con, "t0", "charge", 4000, expected_soc_kwh=12.8, solar_skipped_now=False,
            detail="", numbers={}, loop_in_auto=False)
        self.assertEqual(outcome, "applied")
        self.assertFalse(in_auto)
        self.assertEqual(self.applied, [("charge", 4000)])
        self.assertEqual(len(self.rows()), 1)
        self.assertTrue(all(inv.closed for inv in self.inverters))  # connection never leaked

    def test_solar_shortfall_demotes_to_auto_and_requests_a_replan(self):
        outcome, in_auto = dl.apply_decision(
            self.con, "t0", "charge", 4000, expected_soc_kwh=12.8, solar_skipped_now=True,
            detail="shortfall 1.2 kWh", numbers={}, loop_in_auto=False)
        self.assertEqual(outcome, "skipped_solar_shortfall")
        self.assertTrue(in_auto)
        # Demoted to idle, which apply_target routes to return_to_auto (see ApplyTargetRouting).
        # The point here is that the planned charge was never applied.
        self.assertEqual(self.applied, [("idle", 0)])
        self.assertIn("solar_shortfall", self.replans)

    def test_soc_divergence_demotes_to_auto_and_requests_a_replan(self):
        # plan expected 20 kWh, live SoC is 12.8 -> 7.2 kWh drift, way past the 3.0 guard
        outcome, in_auto = dl.apply_decision(
            self.con, "t0", "discharge", 3000, expected_soc_kwh=20.0, solar_skipped_now=False,
            detail="", numbers={}, loop_in_auto=False)
        self.assertEqual(outcome, "skipped_divergence")
        self.assertTrue(in_auto)
        self.assertEqual(self.applied, [("idle", 0)])  # not the planned discharge
        self.assertIn("divergence_skip", self.replans)

    def test_idle_while_already_in_auto_logs_a_row_but_writes_no_register(self):
        # The row still matters: armed-coverage measurement reads control_actions cadence as
        # "the loop is alive" (lib/oracle.ts ARMED_SEGMENT_CAP_MS).
        outcome, in_auto = dl.apply_decision(
            self.con, "t0", "idle", 0, expected_soc_kwh=None, solar_skipped_now=False,
            detail="", numbers={}, loop_in_auto=True)
        self.assertEqual(outcome, "applied")
        self.assertTrue(in_auto)
        self.assertEqual(self.applied, [])          # no register poked
        self.assertEqual(len(self.rows()), 1)       # but the heartbeat row is there
        self.assertEqual(self.inverters, [])        # and no connection was even opened

    def test_idle_when_the_loop_is_not_known_to_be_in_auto_does_write(self):
        outcome, in_auto = dl.apply_decision(
            self.con, "t0", "idle", 0, expected_soc_kwh=None, solar_skipped_now=False,
            detail="", numbers={}, loop_in_auto=False)
        self.assertEqual(outcome, "applied")
        self.assertTrue(in_auto)
        self.assertEqual(self.applied, [("idle", 0)])

    def test_a_failed_apply_reverts_to_auto_and_still_logs(self):
        self.inverter_fail_on = {"soc"}  # blow up inside the divergence check
        outcome, in_auto = dl.apply_decision(
            self.con, "t0", "discharge", 3000, expected_soc_kwh=12.8, solar_skipped_now=False,
            detail="", numbers={}, loop_in_auto=False)
        self.assertEqual(outcome, "error_reverted")
        self.assertTrue(in_auto)
        self.assertEqual(self.applied, [("auto", 0)])
        self.assertEqual(self.rows()[0][2], "error_reverted")

    def test_a_failed_apply_whose_revert_also_fails_reports_unconfirmed_state(self):
        # Both failed, so the inverter may still be running the previous slot's setpoint.
        # loop_in_auto MUST go False: the next idle tick has to write rather than assume auto.
        self.inverter_fail_on = {"soc"}
        self.revert_fails = True
        outcome, in_auto = dl.apply_decision(
            self.con, "t0", "discharge", 3000, expected_soc_kwh=12.8, solar_skipped_now=False,
            detail="", numbers={}, loop_in_auto=False)
        self.assertEqual(outcome, "error_revert_failed")
        self.assertFalse(in_auto)
        row = self.rows()[0]
        self.assertEqual(row[2], "error_revert_failed")
        self.assertIn("revert also failed", row[3])

    def test_a_telemetry_write_failure_cannot_skip_the_fail_safe_revert(self):
        # telemetry.db is a shared WAL file and contention is realistic. The revert must
        # already have happened by the time logging is attempted.
        self.inverter_fail_on = {"soc"}
        self.con.close()  # every log_action from here on raises
        outcome, in_auto = dl.apply_decision(
            self.con, "t0", "discharge", 3000, expected_soc_kwh=12.8, solar_skipped_now=False,
            detail="", numbers={}, loop_in_auto=False)
        self.assertEqual(outcome, "error_reverted")
        self.assertEqual(self.applied, [("auto", 0)])  # reverted despite the logging failure
        self.con = sqlite3.connect(":memory:")         # keep tearDown happy


class CheckSocDivergenceTests(unittest.TestCase):
    def setUp(self):
        self.replans = []
        self._orig = dl.maybe_request_replan
        dl.maybe_request_replan = lambda reason: self.replans.append(reason)

    def tearDown(self):
        dl.maybe_request_replan = self._orig

    def test_small_drift_records_the_numbers_without_skipping_or_replanning(self):
        numbers = {}
        # 50% of 25.6 = 12.8 kWh actual; expect 12.9 -> 0.1 kWh drift, under both thresholds.
        skip, detail = dl.check_soc_divergence(FakeInverter(50.0), 12.9, "t0", "discharge", numbers)
        self.assertFalse(skip)
        self.assertAlmostEqual(numbers["soc_drift_kwh"], 0.1, places=2)
        self.assertEqual(numbers["soc_drift_limit_kwh"], dl.SOC_DIVERGENCE_KWH)
        self.assertEqual(self.replans, [])
        self.assertIn("drift", detail)

    def test_drift_past_the_replan_threshold_asks_for_a_plan_but_still_applies(self):
        # Between REPLAN_DRIFT_KWH (1.5) and SOC_DIVERGENCE_KWH (3.0): nudge, don't skip.
        numbers = {}
        skip, _ = dl.check_soc_divergence(FakeInverter(50.0), 12.8 + 2.0, "t0", "discharge", numbers)
        self.assertFalse(skip)
        self.assertEqual(self.replans, ["drift"])

    def test_drift_past_the_divergence_guard_skips(self):
        numbers = {}
        skip, _ = dl.check_soc_divergence(FakeInverter(50.0), 12.8 + 5.0, "t0", "discharge", numbers)
        self.assertTrue(skip)
        self.assertEqual(self.replans, ["drift"])  # the caller adds 'divergence_skip'

    def test_the_numbers_are_recorded_even_when_the_guard_does_not_trip(self):
        # This is what eventually lets the threshold be tuned from the real everyday
        # distribution in your own control_actions rows instead of a guess.
        numbers = {}
        dl.check_soc_divergence(FakeInverter(50.0), 12.8, "t0", "charge", numbers)
        self.assertIn("soc_drift_kwh", numbers)
        self.assertIn("soc_drift_limit_kwh", numbers)



class HoldDecisionTests(unittest.TestCase):
    """hold_decision() turns a plan `idle` slot into an executed hold. Every guard here exists
    because getting it wrong is silent: a hold in a sunny slot blocks free PV charging, and a
    hold on stale data freezes the battery against a house the plan never saw."""

    NOW = datetime(2026, 12, 10, 18, 0, tzinfo=timezone.utc)
    SLOT = {"action": "idle", "loadFromGridKwh": 0.6, "socAfter": 14.0}

    def setUp(self):
        self._orig = (dl.HOLD_ENABLED, dl.read_live_reading, dl.read_live_soc_pct)
        dl.HOLD_ENABLED = True
        self.live = (0.0, 2400.0)   # pv_w, house_load_w: a winter evening
        self.soc = 55.0
        dl.read_live_reading = lambda now: self.live
        dl.read_live_soc_pct = lambda now: self.soc

    def tearDown(self):
        dl.HOLD_ENABLED, dl.read_live_reading, dl.read_live_soc_pct = self._orig

    def test_planned_grid_covered_slot_on_a_dark_evening_holds(self):
        hold, why = dl.hold_decision(self.SLOT, self.NOW)
        self.assertTrue(hold)
        self.assertIn("hold:", why)

    def test_flag_off_never_holds(self):
        dl.HOLD_ENABLED = False
        self.assertEqual(dl.hold_decision(self.SLOT, self.NOW), (False, ""))

    def test_slot_without_grid_covered_load_is_plain_auto(self):
        self.assertFalse(dl.hold_decision({**self.SLOT, "loadFromGridKwh": 0.05}, self.NOW)[0])

    def test_battery_near_the_floor_is_not_worth_holding(self):
        # 8 % of 25.6 = 2.05 kWh floor; under floor + 1 kWh the plan is not "keeping" anything.
        self.assertFalse(dl.hold_decision({**self.SLOT, "socAfter": 2.5}, self.NOW)[0])

    def test_live_solar_surplus_means_auto_so_the_battery_can_charge(self):
        self.live = (3000.0, 800.0)
        hold, why = dl.hold_decision(self.SLOT, self.NOW)
        self.assertFalse(hold)
        self.assertIn("surplus", why)

    def test_low_live_soc_means_auto(self):
        self.soc = 12.0
        hold, why = dl.hold_decision(self.SLOT, self.NOW)
        self.assertFalse(hold)
        self.assertIn("minimum", why)

    def test_no_fresh_live_data_means_auto(self):
        self.live = None
        self.assertFalse(dl.hold_decision(self.SLOT, self.NOW)[0])


class ApplyDecisionHoldTests(ApplyDecisionTests):
    """A hold through the real apply path: no divergence check (expected_soc_kwh is None), the
    loop is no longer in auto afterwards, and the row says 'hold', so a leakage query over
    planned_action = 'idle' rows measures what is left after holds."""

    def test_hold_applies_skips_divergence_and_leaves_auto(self):
        outcome, in_auto = dl.apply_decision(
            self.con, "t0", "hold", 0, expected_soc_kwh=None, solar_skipped_now=False,
            detail="hold: ...", numbers={}, loop_in_auto=True)
        self.assertEqual(outcome, "applied")
        self.assertFalse(in_auto)
        self.assertEqual(self.applied, [("hold", 0)])
        self.assertEqual(self.rows()[0][:3], ("hold", 0, "applied"))


class FollowDecisionTests(unittest.TestCase):
    """follow_decision() picks the discharge slots auto can execute natively. Getting it wrong
    the other way is silent too: auto covers the WHOLE house load, so a slot planned to sell, or
    to cover only part of the load, must stay on live-load tracking."""

    def setUp(self):
        self._orig = dl.DISCHARGE_FOLLOW
        dl.DISCHARGE_FOLLOW = "1"

    def tearDown(self):
        dl.DISCHARGE_FOLLOW = self._orig

    def slot(self, grid_kwh):
        return {"action": "discharge", "gridKwh": grid_kwh, "socAfter": 12.0}

    def test_near_zero_planned_grid_follows(self):
        follow, why = dl.follow_decision(self.slot(-0.019))  # -76 W, a typical near-zero plan
        self.assertTrue(follow)
        self.assertIn("follow:", why)

    def test_both_edges_of_the_band_are_inclusive(self):
        edge = dl.FOLLOW_MAX_GRID_W / 1000 * dl.SLOT_HOURS
        self.assertTrue(dl.follow_decision(self.slot(edge))[0])
        self.assertTrue(dl.follow_decision(self.slot(-edge))[0])

    def test_a_planned_sale_stays_on_tracking(self):
        self.assertFalse(dl.follow_decision(self.slot(-1.0))[0])  # -4 kW export

    def test_partial_cover_stays_on_tracking(self):
        self.assertFalse(dl.follow_decision(self.slot(0.25))[0])  # +1 kW import planned

    def test_missing_grid_figure_stays_on_tracking(self):
        self.assertFalse(dl.follow_decision({"action": "discharge"})[0])

    def test_off_never_follows(self):
        dl.DISCHARGE_FOLLOW = "0"
        self.assertEqual(dl.follow_decision(self.slot(0.0)), (False, ""))

    def test_shadow_still_classifies(self):
        # decide() keeps tracking in shadow and only tags the row; the classifier must still say yes.
        dl.DISCHARGE_FOLLOW = "shadow"
        self.assertTrue(dl.follow_decision(self.slot(0.0))[0])


class ApplyDecisionFollowTests(ApplyDecisionTests):
    """A follow through the real apply path: it runs the SoC-divergence check (so drift still
    triggers replans), and it is auto as far as write-gating and loop_in_auto are concerned."""

    def test_follow_from_a_forced_mode_writes_and_leaves_the_loop_in_auto(self):
        outcome, in_auto = dl.apply_decision(
            self.con, "t0", "follow", 0, expected_soc_kwh=12.8, solar_skipped_now=False,
            detail="follow: ...", numbers={}, loop_in_auto=False)
        self.assertEqual(outcome, "applied")
        self.assertTrue(in_auto)
        self.assertEqual(self.applied, [("follow", 0)])
        self.assertEqual(self.rows()[0][:3], ("follow", 0, "applied"))

    def test_follow_while_already_in_auto_logs_a_row_but_writes_no_register(self):
        outcome, in_auto = dl.apply_decision(
            self.con, "t1", "follow", 0, expected_soc_kwh=12.8, solar_skipped_now=False,
            detail="follow: ...", numbers={}, loop_in_auto=True)
        self.assertEqual(outcome, "applied")
        self.assertEqual(self.applied, [])
        self.assertEqual(len(self.rows()), 1)  # the slot-boundary row the oracle reads

    def test_follow_still_runs_the_divergence_check(self):
        numbers = {}
        dl.apply_decision(
            self.con, "t0", "follow", 0, expected_soc_kwh=12.8 + 2.0, solar_skipped_now=False,
            detail="follow: ...", numbers=numbers, loop_in_auto=True)
        self.assertIn("soc_drift_kwh", numbers)
        self.assertIn("drift", self.replans)


class EmulationChoiceTests(unittest.TestCase):
    """The budget arithmetic. The rule that matters most: never leave EMS without budget to come
    back, so the budget can only run out while in EMS (cheap), never in auto before a charge.
    Pinned to scope "all" unless a test says otherwise; the general scope has its own tests."""

    def setUp(self):
        self._orig_scope = dl.MODE_WRITE_BUDGET_SCOPE
        dl.MODE_WRITE_BUDGET_SCOPE = "all"

    def tearDown(self):
        dl.MODE_WRITE_BUDGET_SCOPE = self._orig_scope

    def test_short_gap_is_emulated_regardless_of_budget(self):
        self.assertEqual(dl.emulation_choice(15, True, 0, budget=10, gap_max_min=30)[0], "emulate")

    def test_the_cutoff_is_inclusive(self):
        self.assertEqual(dl.emulation_choice(30, True, 0, budget=10, gap_max_min=30)[0], "emulate")

    def test_long_gap_with_budget_for_the_round_trip_goes_auto(self):
        self.assertEqual(dl.emulation_choice(90, True, 8, budget=10, gap_max_min=30)[0], "auto")

    def test_long_gap_without_budget_to_return_is_emulated(self):
        choice, why = dl.emulation_choice(90, True, 9, budget=10, gap_max_min=30)
        self.assertEqual(choice, "emulate")
        self.assertIn("9 of 10", why)

    def test_no_ems_later_today_needs_only_the_write_out(self):
        self.assertEqual(dl.emulation_choice(600, False, 9, budget=10, gap_max_min=30)[0], "auto")

    def test_open_ended_gap_needs_only_the_write_out(self):
        self.assertEqual(dl.emulation_choice(None, False, 9, budget=10, gap_max_min=30)[0], "auto")
        self.assertEqual(dl.emulation_choice(None, False, 10, budget=10, gap_max_min=30)[0], "emulate")

    def test_zero_budget_disables_the_budget_but_not_the_gap_rule(self):
        self.assertEqual(dl.emulation_choice(90, True, 50, budget=0, gap_max_min=30)[0], "auto")
        self.assertEqual(dl.emulation_choice(10, True, 50, budget=0, gap_max_min=30)[0], "emulate")

    def test_a_simulated_day_never_exceeds_the_budget(self):
        # Alternating 60-min auto gaps between EMS stints all day: leaves only while it can return.
        writes, in_ems = 1, True  # entered EMS once this morning
        for _ in range(30):
            if in_ems:
                if dl.emulation_choice(60, True, writes, budget=10, gap_max_min=30,
                                       scope="all")[0] == "auto":
                    writes += 1
                    in_ems = False
            else:
                writes += 1  # back into EMS for the next stint
                in_ems = True
        self.assertLessEqual(writes, 10)

    def test_general_scope_needs_only_the_write_out(self):
        # The way back into EMS (0x303) is not stored in flash, so it is not budgeted.
        self.assertEqual(dl.emulation_choice(90, True, 9, budget=10, gap_max_min=30,
                                             scope="general")[0], "auto")
        self.assertEqual(dl.emulation_choice(90, True, 10, budget=10, gap_max_min=30,
                                             scope="general")[0], "emulate")

    def test_general_scope_simulated_day_spends_at_most_the_budget_on_general(self):
        general, in_ems = 0, True
        for _ in range(30):
            if in_ems:
                if dl.emulation_choice(60, True, general, budget=10, gap_max_min=30,
                                       scope="general")[0] == "auto":
                    general += 1
                    in_ems = False
            else:
                in_ems = True  # free
        self.assertEqual(general, 10)


class AutoGapTests(unittest.TestCase):
    def setUp(self):
        self._orig = (dl.DISCHARGE_FOLLOW, dl.HOLD_ENABLED)
        dl.DISCHARGE_FOLLOW, dl.HOLD_ENABLED = "1", True

    def tearDown(self):
        dl.DISCHARGE_FOLLOW, dl.HOLD_ENABLED = self._orig

    @staticmethod
    def plan(actions, start="2026-01-15T10:00:00"):
        t0 = stockholm(start)
        out = []
        for i, a in enumerate(actions):
            slot = {"startTime": (t0 + timedelta(minutes=15 * i)).strftime("%Y-%m-%dT%H:%M:%S"),
                    "action": a if a != "follow" else "discharge", "socAfter": 15.0}
            if a == "follow":
                slot["gridKwh"] = 0.0
            elif a == "discharge":
                slot["gridKwh"] = -1.0  # a sale: stays in EMS
            elif a == "hold":
                slot.update(action="idle", loadFromGridKwh=0.5)
            out.append(slot)
        return out

    def test_gap_runs_to_the_next_ems_slot(self):
        plan = self.plan(["charge", "idle", "idle", "charge"])
        now = stockholm("2026-01-15T10:15:00").astimezone(UTC)  # start of slot 1
        self.assertEqual(dl.auto_gap(plan, 1, now), (30.0, True))

    def test_partway_through_a_slot_counts_only_the_remaining_time(self):
        plan = self.plan(["charge", "idle", "charge"])
        now = stockholm("2026-01-15T10:20:00").astimezone(UTC)
        self.assertEqual(dl.auto_gap(plan, 1, now)[0], 10.0)

    def test_follow_slots_are_part_of_the_gap_and_holds_end_it(self):
        plan = self.plan(["charge", "follow", "follow", "hold"])
        now = stockholm("2026-01-15T10:15:00").astimezone(UTC)
        self.assertEqual(dl.auto_gap(plan, 1, now)[0], 30.0)

    def test_holds_do_not_end_the_gap_when_hold_is_off(self):
        dl.HOLD_ENABLED = False
        plan = self.plan(["charge", "idle", "hold", "charge"])
        now = stockholm("2026-01-15T10:15:00").astimezone(UTC)
        self.assertEqual(dl.auto_gap(plan, 1, now)[0], 30.0)

    def test_a_live_guard_inside_a_planned_ems_slot_gaps_only_to_the_slot_end(self):
        # Slot 1 is a planned hold that a live solar surplus turns into auto; the next EMS slot
        # is hours away, but the guard flips back when the surplus dips, so this is a short gap
        # (emulated), not a long one worth a write of General.
        plan = self.plan(["charge", "hold"] + ["idle"] * 12 + ["charge"])
        now = stockholm("2026-01-15T10:20:00").astimezone(UTC)
        self.assertEqual(dl.auto_gap(plan, 1, now), (10.0, True))
        for kind in ("discharge", "charge"):
            plan = self.plan(["idle", kind] + ["idle"] * 12 + ["charge"])
            self.assertEqual(dl.auto_gap(plan, 1, now)[0], 10.0, kind)

    def test_a_follow_slot_is_not_a_live_guard_deviation(self):
        plan = self.plan(["charge", "follow", "idle", "charge"])
        now = stockholm("2026-01-15T10:20:00").astimezone(UTC)
        self.assertEqual(dl.auto_gap(plan, 1, now)[0], 25.0)

    def test_no_ems_slot_ahead_is_open_ended(self):
        plan = self.plan(["charge", "idle", "idle"])
        now = stockholm("2026-01-15T10:15:00").astimezone(UTC)
        self.assertEqual(dl.auto_gap(plan, 1, now), (None, False))

    def test_next_ems_slot_tomorrow_is_flagged_as_not_today(self):
        plan = self.plan(["charge", "idle", "idle", "charge"], start="2026-01-15T23:15:00")
        now = stockholm("2026-01-15T23:30:00").astimezone(UTC)
        self.assertEqual(dl.auto_gap(plan, 1, now), (30.0, False))


class ResolveEmulationTests(unittest.TestCase):
    LIVE = (200.0, 1500.0)  # pv, house load -> +1300 W discharge

    def resolve(self, action="idle", power=0, in_ems=True, gap=15.0, ahead=1, writes=2,
                live=LIVE, soc=50.0, mode="1"):
        numbers = {"auto_gap_min": gap, "ems_ahead_today": ahead}
        out = dl.resolve_emulation(action, power, in_ems, numbers, writes, live, soc, mode=mode)
        return out, numbers

    def test_short_gap_in_ems_becomes_emulate_with_a_load_following_setpoint(self):
        (action, power, why), numbers = self.resolve()
        self.assertEqual((action, power), ("emulate", 1300))
        self.assertEqual(numbers["emulation"], "emulate")
        self.assertEqual(numbers["mode_writes_today"], 2)

    def test_pv_surplus_gives_a_charge_setpoint(self):
        (action, power, _), _ = self.resolve(live=(3000.0, 800.0))
        self.assertEqual((action, power), ("emulate", -2200))

    def test_off_changes_nothing(self):
        (action, power, why), numbers = self.resolve(mode="0")
        self.assertEqual((action, power, why), ("idle", 0, ""))
        self.assertNotIn("emulation", numbers)

    def test_from_auto_or_an_unknown_state_nothing_is_second_guessed(self):
        (action, _, _), _ = self.resolve(in_ems=False)
        self.assertEqual(action, "idle")

    def test_follow_is_auto_bound_too(self):
        (action, _, _), _ = self.resolve(action="follow")
        self.assertEqual(action, "emulate")

    def test_a_normal_forced_action_passes_through(self):
        (action, power, _), numbers = self.resolve(action="charge", power=3000)
        self.assertEqual((action, power), ("charge", 3000))
        self.assertNotIn("emulation", numbers)

    def test_a_charge_the_inverter_would_refuse_at_the_ceiling_is_emulated(self):
        (action, _, _), _ = self.resolve(action="charge", power=3000, soc=ic.SOC_CEILING_PCT)
        self.assertEqual(action, "emulate")

    def test_a_charge_past_98_passes_through_when_a_full_charge_is_due(self):
        ic.set_full_charge_due(True)
        try:
            (action, power, _), _ = self.resolve(action="charge", power=3000, soc=ic.SOC_CEILING_PCT)
        finally:
            ic.set_full_charge_due(False)
        self.assertEqual((action, power), ("charge", 3000))

    def test_long_gap_with_budget_goes_auto(self):
        (action, _, why), numbers = self.resolve(gap=120.0)
        self.assertEqual(action, "idle")
        self.assertEqual(numbers["emulation"], "auto")
        self.assertIn("switching to auto", why)

    def test_long_gap_without_budget_is_emulated(self):
        # writes=10: under the default "general" scope only the write out is budgeted, so 9
        # would still leave (see EmulationChoiceTests for the "all" scope's round-trip rule).
        (action, _, _), _ = self.resolve(gap=120.0, writes=10)
        self.assertEqual(action, "emulate")

    def test_stale_live_data_goes_auto(self):
        (action, _, why), numbers = self.resolve(live=None)
        self.assertEqual(action, "idle")
        self.assertEqual(numbers["emulation"], "auto")
        self.assertIn("stale", why)

    def test_under_the_floor_goes_auto(self):
        (action, _, _), _ = self.resolve(soc=dl.SOC_FLOOR_PCT - 1)
        self.assertEqual(action, "idle")

    def test_shadow_tags_the_row_but_changes_nothing(self):
        (action, power, why), numbers = self.resolve(mode="shadow")
        self.assertEqual((action, power), ("idle", 0))
        self.assertEqual(numbers["emulation"], "shadow:emulate")
        self.assertIn("[shadow: would emulate", why)


class ModeWritesTodayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.con = dl.init_db(str(Path(self.tmp.name) / "t.db"))

    def tearDown(self):
        self.con.close()
        self.tmp.cleanup()

    def insert(self, when_utc: datetime):
        self.con.execute("INSERT INTO mode_writes (timestamp, mode, source) VALUES (?, 257, 'x')",
                         (when_utc.isoformat(),))

    def test_counts_from_stockholm_midnight_not_utc_midnight(self):
        # 2026-01-15: Stockholm midnight = 23:00 UTC the day before.
        self.insert(datetime(2026, 1, 14, 22, 59, tzinfo=UTC))  # yesterday, local
        self.insert(datetime(2026, 1, 14, 23, 1, tzinfo=UTC))   # today, local
        self.insert(datetime(2026, 1, 15, 9, 0, 0, 123456, tzinfo=UTC))
        now = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
        self.assertEqual(dl.mode_writes_today(self.con, now), 2)

    def test_record_mode_write_is_counted(self):
        dl.record_mode_write(self.con, 771, "apply:charge")
        self.assertEqual(dl.mode_writes_today(self.con, datetime.now(UTC), scope="all"), 1)

    def test_general_scope_counts_only_writes_of_general(self):
        dl.record_mode_write(self.con, 771, "apply:charge")
        dl.record_mode_write(self.con, 257, "apply:idle")
        now = datetime.now(UTC)
        self.assertEqual(dl.mode_writes_today(self.con, now, scope="general"), 1)
        self.assertEqual(dl.mode_writes_today(self.con, now, scope="all"), 2)


class FullChargeDueTests(unittest.TestCase):
    NOW = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.con = dl.init_db(str(Path(self.tmp.name) / "t.db"))
        self.con.execute("CREATE TABLE IF NOT EXISTS readings (timestamp TEXT NOT NULL, soc_pct REAL)")
        ic.set_full_charge_due(False)

    def tearDown(self):
        self.con.close()
        self.tmp.cleanup()
        ic.set_full_charge_due(False)

    def reading(self, hours_ago: float, soc: float):
        when = self.NOW - timedelta(hours=hours_ago, microseconds=123456)
        self.con.execute("INSERT INTO readings (timestamp, soc_pct) VALUES (?, ?)",
                         (when.isoformat(), soc))

    def test_due_when_the_window_peaked_at_98(self):
        # The 2026-10-28..11-09 pattern: daily peaks of 94-98.9 % from a 98 % ceiling.
        for day in range(4):
            self.reading(24 * day + 2, 98.6)
            self.reading(24 * day + 12, 8.0)
        self.assertTrue(dl.full_charge_due(self.con, self.NOW))

    def test_not_due_after_a_full_charge_inside_the_window(self):
        self.reading(70, 100.0)
        self.reading(2, 98.6)
        self.assertFalse(dl.full_charge_due(self.con, self.NOW))

    def test_a_full_charge_older_than_the_window_does_not_count(self):
        self.reading(dl.FULL_CHARGE_INTERVAL_DAYS * 24 + 1, 100.0)
        self.reading(2, 98.6)
        self.assertTrue(dl.full_charge_due(self.con, self.NOW))

    def test_no_readings_keeps_the_normal_ceiling(self):
        self.assertFalse(dl.full_charge_due(self.con, self.NOW))

    def test_zero_interval_disables_it(self):
        self.reading(2, 50.0)
        old = dl.FULL_CHARGE_INTERVAL_DAYS
        dl.FULL_CHARGE_INTERVAL_DAYS = 0
        try:
            self.assertFalse(dl.full_charge_due(self.con, self.NOW))
        finally:
            dl.FULL_CHARGE_INTERVAL_DAYS = old

    def test_refresh_sets_the_inverter_ceiling(self):
        self.reading(2, 98.6)
        dl.refresh_full_charge_due(self.con, self.NOW)
        self.assertEqual(ic.soc_ceiling_pct(), 100.0)
        self.reading(1, 100.0)
        dl.refresh_full_charge_due(self.con, self.NOW)
        self.assertEqual(ic.soc_ceiling_pct(), ic.SOC_CEILING_PCT)

    def test_refresh_keeps_the_previous_value_on_a_db_error(self):
        ic.set_full_charge_due(True)
        self.con.execute("DROP TABLE readings")
        dl.refresh_full_charge_due(self.con, self.NOW)
        self.assertEqual(ic.soc_ceiling_pct(), 100.0)


class EmulateActionTests(ApplyDecisionTests):
    def test_emulate_is_an_executor_action_in_ems_mode(self):
        self.assertIn("emulate", dl.EXECUTOR_ACTIONS)
        self.assertNotIn("emulate", dl.AUTO_MODE_ACTIONS)

    def test_apply_target_routes_emulate_to_force_emulated_auto(self):
        calls = []
        orig = dl.force_emulated_auto
        dl.force_emulated_auto = lambda inv, p, soc: calls.append((p, soc))
        try:
            self._orig[1](object(), "emulate", -700)  # the real apply_target (setUp stubs dl's)
        finally:
            dl.force_emulated_auto = orig
        self.assertEqual(calls, [(-700, dl.EMULATE_MIN_DISCHARGE_SOC_PCT)])

    def test_emulate_applies_keeps_the_loop_out_of_auto_and_skips_divergence(self):
        numbers = {}
        outcome, in_auto = dl.apply_decision(
            self.con, "t0", "emulate", 1300, expected_soc_kwh=None, solar_skipped_now=False,
            detail="auto gap 15 min", numbers=numbers, loop_in_auto=False)
        self.assertEqual(outcome, "applied")
        self.assertFalse(in_auto)
        self.assertEqual(self.applied, [("emulate", 1300)])
        self.assertNotIn("soc_drift_kwh", numbers)

    def test_emulate_retargets_respect_the_deadband(self):
        last = ("t0", "emulate", 1300)
        self.assertFalse(dl.needs_apply(("t0", "emulate", 1400), last, "emulate", 1400, False))
        self.assertTrue(dl.needs_apply(("t0", "emulate", 2000), last, "emulate", 2000, False))


class ApplyDecisionLoggingAfterSuccessTests(ApplyDecisionTests):
    def test_a_logging_failure_after_a_good_apply_does_not_revert(self):
        # Review 1.5: the setpoint was applied fine; a locked telemetry.db must not undo it
        # (that cost a flash write and an EMS->auto->EMS bounce).
        self.con.close()  # every log_action from here on raises
        outcome, in_auto = dl.apply_decision(
            self.con, "t0", "discharge", 3000, expected_soc_kwh=12.8, solar_skipped_now=False,
            detail="", numbers={}, loop_in_auto=False)
        self.assertNotIn(outcome, ("error_reverted", "error_revert_failed"))
        self.assertEqual(self.applied, [("discharge", 3000)])  # no ("auto", 0) after it
        self.con = sqlite3.connect(":memory:")


class DecideFailureStreakTests(unittest.TestCase):
    """Review 1.2: a failed revert must not count as done, and a long streak must alert."""

    def setUp(self):
        self.reverts = []
        self.sent = []
        self.revert_ok = False
        self._orig = (dl.revert_best_effort, dl.notify.send, dl.DECIDE_FAIL_ALERT_TICKS)
        dl.revert_best_effort = lambda: (self.reverts.append(1), self.revert_ok)[1]
        dl.notify.send = lambda title, msg, priority=None, tags=None: self.sent.append((title, priority))
        dl.DECIDE_FAIL_ALERT_TICKS = 3

    def tearDown(self):
        dl.revert_best_effort, dl.notify.send, dl.DECIDE_FAIL_ALERT_TICKS = self._orig

    def test_a_failed_revert_is_retried_every_tick_until_one_succeeds(self):
        streak = {}
        dl.handle_decide_failure(streak, RuntimeError("x"))
        dl.handle_decide_failure(streak, RuntimeError("x"))
        self.assertEqual(len(self.reverts), 2)
        self.revert_ok = True
        dl.handle_decide_failure(streak, RuntimeError("x"))
        dl.handle_decide_failure(streak, RuntimeError("x"))
        dl.handle_decide_failure(streak, RuntimeError("x"))
        self.assertEqual(len(self.reverts), 3)  # stops once one has succeeded

    def test_a_long_streak_alerts_once_urgent_while_the_revert_keeps_failing(self):
        streak = {}
        for _ in range(6):
            dl.handle_decide_failure(streak, RuntimeError("x"))
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][1], dl.notify.PRIORITY_URGENT)

    def test_a_reverted_streak_alerts_at_high_not_urgent(self):
        self.revert_ok = True
        streak = {}
        for _ in range(3):
            dl.handle_decide_failure(streak, RuntimeError("x"))
        self.assertEqual([p for _, p in self.sent], [dl.notify.PRIORITY_HIGH])


class FakeModeInverter:
    def __init__(self, mode, fail=False):
        self.mode, self.fail, self.closed = mode, fail, False

    def work_mode(self):
        if self.fail:
            raise RuntimeError("connect failed")
        return self.mode

    def close(self):
        self.closed = True


class EnsureGeneralWhileDisarmedTests(unittest.TestCase):
    """Review 1.1: a disarmed loop must undo an EMS state the armed instance failed to revert,
    and leave any other (hand-set) mode alone."""

    def setUp(self):
        self.forced = []
        self.sent = []
        self.inv = FakeModeInverter(ic.WORK_MODE_EMS_BATTCTRL)
        self._orig = (dl.Inverter, dl.force_return_to_auto, dl.notify.send, dl.DISARMED_CHECK_ALERT_TICKS)
        dl.Inverter = lambda: self.inv
        dl.force_return_to_auto = lambda inv: self.forced.append(inv.mode)
        dl.notify.send = lambda title, msg, priority=None, tags=None: self.sent.append(priority)
        dl.DISARMED_CHECK_ALERT_TICKS = 2

    def tearDown(self):
        dl.Inverter, dl.force_return_to_auto, dl.notify.send, dl.DISARMED_CHECK_ALERT_TICKS = self._orig

    def test_ems_left_behind_is_forced_back_once_and_reported(self):
        state = {}
        dl.ensure_general_while_disarmed(state)
        dl.ensure_general_while_disarmed(state)
        self.assertEqual(self.forced, [ic.WORK_MODE_EMS_BATTCTRL])
        self.assertEqual(self.sent, [dl.notify.PRIORITY_HIGH])
        self.assertTrue(self.inv.closed)

    def test_general_or_a_hand_set_mode_is_left_alone(self):
        for mode in (ic.WORK_MODE_GENERAL, 0x102):
            self.inv = FakeModeInverter(mode)
            dl.ensure_general_while_disarmed({})
        self.assertEqual(self.forced, [])
        self.assertEqual(self.sent, [])

    def test_unreadable_inverter_retries_then_alerts_urgent_once(self):
        self.inv = FakeModeInverter(ic.WORK_MODE_EMS_BATTCTRL, fail=True)
        state = {}
        for _ in range(4):
            dl.ensure_general_while_disarmed(state)
        self.assertEqual(self.sent, [dl.notify.PRIORITY_URGENT])
        self.assertFalse(state.get("confirmed"))


class ForceReturnToAutoTests(unittest.TestCase):
    """Review 1.1: the revert to General goes through even when disarmed, and the gate closes
    again afterwards."""

    def test_writes_while_disarmed_then_regates(self):
        writes = []
        orig = (ic.ARMED, ic.return_to_auto)
        ic.ARMED = False
        ic.return_to_auto = lambda inv: writes.append(ic._writes_enabled())
        try:
            ic.force_return_to_auto(object())
            self.assertEqual(writes, [True])
            self.assertFalse(ic._writes_enabled())
        finally:
            ic.ARMED, ic.return_to_auto = orig
            ic._forced_active = False


class PlanAgeTests(unittest.TestCase):
    """Review 1.3/1.4: a plan too old, or stamped in the future, is not acted on."""

    NOW = datetime(2026, 12, 11, 9, 0, tzinfo=timezone.utc)

    def setUp(self):
        self.con = sqlite3.connect(":memory:")
        self.con.execute("CREATE TABLE optimizer_runs (logged_at TEXT, price_date TEXT)")

    def tearDown(self):
        self.con.close()

    def _log(self, minutes_ago):
        t = (self.NOW - timedelta(minutes=minutes_ago)).isoformat().replace("+00:00", "Z")
        self.con.execute("INSERT INTO optimizer_runs VALUES (?, '2026-12-11')", (t,))

    def test_age_is_measured_from_the_newest_plan(self):
        self._log(120)
        self._log(10)
        self.assertAlmostEqual(dl.plan_age_s(self.con, "2026-12-11", self.NOW), 600, delta=1)
        self.assertIsNone(dl.plan_age_s(self.con, "2026-12-12", self.NOW))

    def test_reason(self):
        self.assertIsNone(dl.plan_too_old_reason(None))
        self.assertIsNone(dl.plan_too_old_reason(20 * 60))
        self.assertIn("min old", dl.plan_too_old_reason(dl.MAX_PLAN_AGE_S + 60))
        self.assertIn("future", dl.plan_too_old_reason(-3600))
        self.assertIsNone(dl.plan_too_old_reason(-60))  # small clock skew is fine


class TicksForTests(unittest.TestCase):
    """Alert thresholds are in time: the NUC's 15 s interval must not make them 4x faster."""

    def test_converts_seconds_at_the_loop_interval(self):
        orig = dl.LOOP_INTERVAL_S
        try:
            dl.LOOP_INTERVAL_S = 15
            self.assertEqual(dl._ticks_for(900), 60)
            dl.LOOP_INTERVAL_S = 60
            self.assertEqual(dl._ticks_for(900), 15)
            self.assertEqual(dl._ticks_for(61), 2)   # rounds up, never alerts early
            self.assertEqual(dl._ticks_for(0), 1)
        finally:
            dl.LOOP_INTERVAL_S = orig

if __name__ == "__main__":
    unittest.main()
