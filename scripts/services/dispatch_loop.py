#!/usr/bin/env python3
"""
Dispatch loop: applies the web app's DP battery plan to the real inverter.

Reads the latest optimizer_runs row for today (dispatch_json: DispatchSlot[] — the same
plan shown on the dashboard) from telemetry.db, finds the entry for the current 15-min
Stockholm slot, and drives the inverter to match it via inverter_control.py's
force_charge/force_discharge/return_to_auto. Runs continuously, re-checking every
DISPATCH_LOOP_INTERVAL_S and re-asserting an unchanged CHARGE/DISCHARGE target at least
every DISPATCH_REASSERT_S (cheap insurance — see MODBUS.md's setpoint-persistence probe,
which confirmed a written setpoint holds for a full slot on its own, so this isn't
load-bearing, just a backstop). An unchanged IDLE target is never re-asserted on a timer,
only on an actual transition into it — General mode doesn't decay on its own, and
periodically re-writing it would blindly overwrite a mode the owner set by hand via the
inverter's own app. The very first decision after a (re)start is always applied
regardless (last_target starts as None), which is what self-heals a setpoint a crashed
prior instance left forced.

CONNECTION MODEL: this process does NOT hold a persistent Modbus connection — it opens
one only to apply/re-assert a target, then closes it immediately. It runs as a fully
separate process from modbus_poller.py (which does hold a persistent connection).
Empirically (2026-07-02) the poller's connection ran undisturbed through five separate
connect/write/close cycles from other scripts, including two that held a connection for
16+ minutes each — a second, brief, on-demand connection appears safe on this dongle.
Keeping this loop's connections brief and infrequent (at most once a minute) minimizes
overlap regardless, rather than relying on that finding being airtight.

SAFETY:
  - Disarmed by default (SOLINTEG_CONTROL_ARMED unset in solinteg.env) — every register
    write is a no-op (see inverter_control.write_u16), so this is safe to run
    continuously in shadow mode: it computes and logs every decision it WOULD make
    against the live plan, without ever touching a register. Note idle-slot decisions
    never even open a connection when disarmed (return_to_auto's writes short-circuit
    before connecting); charge/discharge decisions still open a connection to read the
    real SoC for the ceiling/floor check inside force_charge/force_discharge, but write
    nothing.
  - Every decision is logged to the control_actions table (timestamp, slot, planned
    action, power, armed, outcome) — see deploy/schema.sql.
  - No optimizer plan for today, or no matching slot, is treated as 'idle'
    (return_to_auto) — never silently left on a stale forced setpoint because data is
    missing.
  - A failed apply attempts return_to_auto as its own fail-safe rather than leaving a
    half-applied setpoint — reverted before the failure is logged, so a telemetry.db
    write error (shared WAL db, contention is realistic) can never skip the revert.
    Neither error outcome records last_target (next_last_target), so the next tick retries
    instead of treating the target as handled: after 'error_revert_failed' the previous
    slot's forced setpoint may still be running, and after 'error_reverted' the inverter is
    in auto — in both cases it is NOT at the target the loop just tried to apply. Recording
    it would make needs_apply() consider the target satisfied and delay recovery by a full
    DISPATCH_REASSERT_S (added 2026-07-08 for the failed-revert half; extended to
    'error_reverted' after measuring that asymmetry live).
  - A failure in decide() itself (e.g. a corrupt dispatch_json row) also triggers a
    best-effort revert, so a run of bad data can't leave a previous slot's forced setpoint
    running indefinitely just because a new one can't be computed. Only the FIRST failure of
    a streak reverts (handle_decide_failure, retried until the revert succeeds) — once armed, a persistent
    failure (the same bad row on every tick) must not re-write the register every 60s
    forever, which would repeatedly stomp any mode the owner set by hand via the inverter's
    own app. The flag clears the moment decide() succeeds again, so a fresh failure later
    still reverts.
  - Before forcing a charge/discharge, actual live SoC is checked against the plan's
    assumed starting SoC for this slot (DISPATCH_SOC_DIVERGENCE_KWH). The plan is only as fresh as
    the last optimizer_runs row — an unexpectedly sunny/cloudy stretch can leave actual
    SoC well off its trajectory for up to an hour — and slot_power_w's calculated power is
    only correct relative to the plan's assumed baseline, not the real one. Beyond the
    threshold we no longer trust that number and fall back to auto (logged as
    'skipped_divergence') instead of forcing a target computed from a stale starting point.
    The expected/actual/drift values are logged in `detail` on EVERY such check, not just
    ones that trip the threshold — query control_actions for that history if you want to
    tune the threshold itself against real data instead of a guess.
  - Before forcing (or continuing to force) a CHARGE, the plan's funding for it is
    checked against live solar (check_solar_funding) — on EVERY loop iteration while
    the charge is active, not just at the moment it starts. decide() re-reads live.json
    and re-runs the check every LOOP_INTERVAL_S, and that result is folded into the
    target used for the apply decision (effective_target), so a cloud rolling in
    mid-slot triggers an immediate fallback to auto rather than waiting for the slot
    boundary or the next DISPATCH_REASSERT_S. The DP plans each charge against forecast
    solar; force_charge opens grid import at the full cap, so if that solar doesn't
    materialize the inverter would silently buy the difference at full price — the one
    place a forecast miss directly costs money. From the same optimizer_runs row's
    inputs_json we compute how much of the charge the plan meant to fund from solar
    surplus vs the grid, compare with the live surplus (pv_w − house_load_w from the
    poller's live.json), and if forcing it would buy more than
    DISPATCH_SOLAR_SHORTFALL_KWH beyond the plan we fall back to auto instead (logged
    as 'skipped_solar_shortfall'; if solar recovers mid-slot, the same per-iteration
    check flips back and forcing resumes at the plan's target). Auto (self-use) still
    charges from whatever surplus actually exists, so skipping wastes no real solar. If
    live.json is missing or stale the check can't see current solar, so slots the plan
    funds mostly from solar are skipped conservatively. Funding numbers are logged in
    `detail` on EVERY forced-charge decision (like the SoC-divergence numbers) so the
    threshold can be tuned from real control_actions data.
  - Before forcing a DISCHARGE, the plan-only power target (from slot_power_w, based
    purely on the DP's own SoC trajectory) is corrected against live load/solar
    (live_discharge_power_w, gated by DISPATCH_LIVE_LOAD_TRACKING) — added 2026-07-12
    after an evening where an ordinary appliance spike (thousands of watts above the
    load model's forecast for that slot) leaked straight to the grid at full retail
    price: 50207 is a FIXED battery-power register, so holding the plan's forecast-
    based figure while real load runs above forecast means the excess is bought from
    the grid regardless of how much SoC sits unused in the battery. The correction
    targets the plan's intended NET GRID POSITION for this slot (dispatch[idx].gridKwh,
    +import/−export) rather than its fixed battery-power figure: given live pv_w/
    house_load_w, `required_w = house_load_w − pv_w − planned_grid_w` is the battery
    power that would make the REAL grid flow match what the plan intended, so a load
    spike is absorbed by the battery instead of leaking to the grid, and — symmetric,
    same formula — an over-forecast load lowers the discharge instead of over-
    exporting. Only ever overrides the plan when live.json is fresh (same
    LIVE_MAX_AGE_S staleness rule as the charge-side check); missing/stale data falls
    back to the plan-only figure, unchanged from before this existed. Still clamped to
    hardware limits (clamp_power_w) and still subject to the SoC-floor check inside
    force_discharge and the SOC_DIVERGENCE_KWH guard below — deliberately NOT given its
    own separate cap: a sustained forecast miss across many slots is exactly what
    SOC_DIVERGENCE_KWH (multi-slot) and the SoC floor (absolute) are already for, and
    every replan (hourly, or any dashboard view) re-anchors the DP to the real live SoC
    anyway, so spending more of the reserve now than the plan assumed simply means the
    next plan sees less energy available and re-optimizes the rest of the day around
    that — the same "react now, let the next replan account for it" philosophy as the
    solar-funding check above, not a new safety model. house_load_w/pv_w and the
    resulting target are logged in `detail`/`detail_json` on every discharge decision,
    live or plan-only, so this can be reviewed the same way as the other guards via control_actions. Three refinements added 2026-07-13 after the first night live:
    (1) a live-tracked target of 0 W (surplus covers the house mid-slot) demotes the
    tick to idle/auto instead of calling force_discharge(0) — EMS BattCtrl parked at
    0 W blocks self-consumption, the exact anti-pattern MODBUS.md warns about
    (inverter_control.py now also refuses 0 W as a backstop); (2) the divergence
    guard's expectation is time-interpolated within the slot (plan_expected_soc_now)
    so per-tick retargets late in a high-power slot don't read normal within-slot
    depletion as drift; (3) retargets smaller than LIVE_LOAD_DEADBAND_W wait for the
    next reassert, so load noise doesn't write the register every tick.
  - An idle decision only writes the auto/General register when the loop's own last
    confirmed write left something else set (loop_in_auto, apply_decision) — idle slot
    boundaries still log their control_actions row (armed-coverage measurement reads row
    cadence as "loop alive", see lib/oracle.ts's ARMED_SEGMENT_CAP_MS), but no longer
    re-poke General mode every 15 min, which would blindly overwrite a mode the owner set
    by hand via the inverter's own app.
  - SIGTERM/SIGINT and normal shutdown always revert to auto.
  - Every loop iteration — idle or not, successful or not — touches a heartbeat file
    (DISPATCH_HEARTBEAT_PATH). This is deliberately NOT the same signal as a fresh
    control_actions row: those are only written on an actual target change or the periodic
    reassert, so a long, healthy idle stretch can leave control_actions silent for hours by
    design (see the reassert comment above) — that silence must not look like a dead loop.
    scripts/services/watchdog.py, a separate process, watches this file: if it goes stale while
    armed, it forces the inverter back to auto itself, since a hard crash here (OOM kill,
    power loss) skips this script's own SIGTERM/SIGINT fail-safe entirely.

REPLAN TRIGGERS: beyond the timer-driven render cadence
  (at least hourly via solinteg-telemetry.timer, plus AutoRefresh every 5 min, plus any
  real page view), this loop can now ask the web app to compute a fresh plan the moment it
  notices the CURRENT one looks wrong, rather than only ever consuming whichever optimizer_runs
  row happens to be newest. maybe_request_replan() below is a small, debounced, fire-and-forget
  POST to DISPATCH_REPLAN_URL, called from five places: preemptive SoC drift past
  DISPATCH_REPLAN_DRIFT_KWH (deliberately tighter, and checked earlier, than
  DISPATCH_SOC_DIVERGENCE_KWH itself — the idea is that a fresh, live-anchored plan usually
  already exists by the time drift would otherwise cross that guard's own wider threshold), an
  actual skipped_divergence or skipped_solar_shortfall outcome, no plan row covering "now" at
  all, and today's plan still missing tomorrow's prices (has_tomorrow == 0) once it's past
  13:05 Stockholm — Nord Pool's day-ahead release window (see DOMAIN.md). This is a NUDGE, never
  a dependency: POST /api/replan runs the exact same producePlan() a normal dashboard render
  already calls (see lib/plan.ts), so every way this can end up doing nothing — the
  DISPATCH_REPLAN_TRIGGERS=0 kill switch, still being inside the DISPATCH_REPLAN_DEBOUNCE_S
  window, "shadow" mode (logs the decision, never calls out), or the HTTP request itself
  erroring or timing out — degrades to EXACTLY the behaviour from before this feature existed:
  the loop keeps acting on the newest optimizer_runs row and simply waits for the next
  timer-driven render to produce a fresher one. It never touches a register, a guard threshold,
  or a fail-safe path directly — it can only ever cause the WEB APP to compute (and, SoC
  permitting — see logOptimizerRun's publish gate — publish) a plan sooner than the timer
  schedule would have on its own.

Environment variables (beyond inverter_control.py's own SOLINTEG_* / SOLINTEG_CONTROL_ARMED):
  TELEMETRY_DB_PATH             SQLite path (default /opt/solinteg/telemetry.db)
  DISPATCH_LOOP_INTERVAL_S      how often to check for a slot change (default 60) — also the
                                dominant bound on how fast live_discharge_power_w can react to
                                a sudden load (e.g. a heat pump compressor starting): worst case
                                is roughly this value + POLL_INTERVAL (modbus_poller.py's own
                                sampling interval, live.json can't be fresher than that) + the
                                apply latency (~1 s now that inverter_control.py's fast path
                                skips redundant setup writes when already mid-discharge, ~8-9 s
                                on the first entry into a forced setpoint). Safe to lower well
                                below the 60 s default for this reason — the fast path means a
                                shorter interval mostly just means more (cheap, ~1 s) on-demand
                                Modbus connections rather than more long ones; still worth
                                watching journalctl for connection errors after lowering it a
                                lot, since the underlying dongle only tolerates one connection
                                at a time (see MODBUS.md) and this doesn't change that ceiling,
                                just how often it's approached.
  DISPATCH_REASSERT_S           max time between re-writes of an unchanged target (default 300)
  DISPATCH_SOC_DIVERGENCE_KWH   max |plan-assumed − actual| starting SoC (kWh) before a
                                forced target is skipped as stale (default 3.0; logged as
                                'skipped_divergence')
  DISPATCH_SOLAR_SHORTFALL_KWH  extra grid kWh a forced charge may buy vs the plan before
                                falling back to auto (default 0.5)
  DISPATCH_LIVE_LOAD_TRACKING   "0" disables live_discharge_power_w's correction, reverting
                                discharge slots to the plan's fixed forecast-based power
                                (default "1" — on). Kill switch, not a tuning knob: flip to
                                "0" and restart the service if this ever needs to be ruled
                                out while investigating something else.
  DISPATCH_DISCHARGE_FOLLOW     "0" | "shadow" | "1" (default "1"): run discharge slots whose
                                planned grid position is ~zero in auto instead of live-load
                                tracking (follow_decision). "shadow" changes nothing but tags
                                eligible rows (detail_json follow_eligible=1).
  DISPATCH_FOLLOW_MAX_GRID_W    |planned grid| at or under this counts as ~zero (default 300).
  SOLINTEG_AUTO_EMULATION       "0" | "shadow" | "1" (default "shadow"): stay in
                                EMS with a load-following setpoint instead of switching to auto,
                                to keep 50000 (flash) writes within the daily budget. See the
                                MODE-WRITE BUDGET note beside the constant.
  SOLINTEG_EMULATE_GAP_MAX_MIN  auto gaps up to this long are emulated (default 30).
  SOLINTEG_MODE_WRITE_BUDGET    50000 writes per Stockholm day (default 10; 0 = no budget).
  SOLINTEG_MODE_WRITE_BUDGET_SCOPE  "general" (default): only writes of General (0x101) count,
                                since EMS-mode writes are not stored in flash (per Solinteg
                                support); "all": every 50000 write counts.
  SOLINTEG_EMULATE_MIN_DISCHARGE_SOC_PCT  no emulated discharge below this SoC (default 12).
  DISPATCH_LIVE_LOAD_ROUND_W   live-tracked discharge target is rounded to the nearest this
                                many watts (default 100) — precision of the written setpoint,
                                not the write-frequency control (that's the deadband below).
  DISPATCH_LIVE_LOAD_DEADBAND_W same-slot same-action retargets smaller than this (default
                                250) are deferred to the next REASSERT_S write instead of
                                being applied on their own tick — stops ordinary load noise
                                from writing the register every tick, without touching the
                                reaction to a genuinely large change (which clears the band
                                immediately). Must be > DISPATCH_LIVE_LOAD_ROUND_W to have
                                any effect.
  INVERTER_DATA_PATH            the poller's live.json (default /opt/solinteg/live.json) —
                                POLL_INTERVAL (modbus_poller.py, default 30) governs how fresh
                                this can ever be, independent of this loop's own interval.
  DISPATCH_HEARTBEAT_PATH       liveness file for scripts/services/watchdog.py (default
                                /opt/solinteg/dispatch-heartbeat.json)
  DISPATCH_REPLAN_TRIGGERS      "1" (default) POSTs to DISPATCH_REPLAN_URL on the five trigger
                                conditions in the REPLAN TRIGGERS section above; "0" disables
                                the feature entirely (kill switch — reverts to the pre-feature,
                                timer-only cadence); "shadow" computes the same decision and
                                logs it (INFO) but never calls out, for watching trigger
                                frequency before it's allowed to touch the web app
  DISPATCH_REPLAN_DRIFT_KWH     preemptive SoC-drift threshold in kWh for requesting a replan
                                (default 1.5 — HALF of DISPATCH_SOC_DIVERGENCE_KWH's own
                                default, so this fires before that guard would ever need to
                                skip a forced target)
  DISPATCH_REPLAN_DEBOUNCE_S    minimum seconds between replan requests, regardless of which
                                trigger(s) fired or how many times in that window (default 120)
  DISPATCH_REPLAN_URL           where to POST the replan request (default
                                http://localhost:3000/api/replan — the web app runs on the same
                                NUC, see solinteg-web.service)
  DISPATCH_MAX_PLAN_AGE_S       oldest plan (by logged_at) the loop acts on; older, or stamped
                                > 5 min in the future (wrong clock), idles in auto and asks
                                for a replan (default 2700; 0 disables)
  DISPATCH_DECIDE_FAIL_ALERT_S  seconds of consecutive decide() failures before an alert
                                (default 900; converted to ticks at DISPATCH_LOOP_INTERVAL_S)
  DISPATCH_DISARMED_CHECK_ALERT_S  seconds of failed disarmed mode checks before an URGENT
                                alert (default 600)
"""

import json
import logging
import os
import signal
import sqlite3
import sys
import time
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import common  # sibling module (scripts/services/) — script dir is sys.path[0]
import inverter_control
from inverter_control import (
    ARMED,
    SOC_FLOOR_PCT,
    soc_ceiling_pct,
    Inverter,
    force_charge,
    force_discharge,
    force_emulated_auto,
    force_hold,
    force_return_to_auto,
    return_to_auto,
    clamp_power_w,
    WORK_MODE_EMS_BATTCTRL,
)
import notify

log = logging.getLogger("solinteg.dispatch")

DB_PATH = os.environ.get("TELEMETRY_DB_PATH", "/opt/solinteg/telemetry.db")
LOOP_INTERVAL_S = int(os.environ.get("DISPATCH_LOOP_INTERVAL_S", "60"))
REASSERT_S = int(os.environ.get("DISPATCH_REASSERT_S", "300"))
STOCKHOLM = ZoneInfo("Europe/Stockholm")
UTC = ZoneInfo("UTC")
SLOT_HOURS = 0.25

# ACTION CONTRACT with the TypeScript optimizer's `Action` union (lib/optimizer.ts).
#
# apply_target() below forces a setpoint for FORCED_ACTIONS and returns to auto for everything
# else. That "everything else" is the hazard: an action type added on the TS side but unknown
# here does not fail - it silently takes the auto path, and auto CHARGES from solar surplus.
# For a hold-style action ("don't charge, export the surplus") that is the exact opposite of
# what was planned, and nothing in the plan-vs-actual telemetry would name the cause.
#
# So the vocabulary is declared here rather than left implicit, and
# lib/__tests__/action-contract.test.ts asserts these two tuples together cover every member of
# the TS union. Adding an action there fails that test until it is either given a branch below
# or listed in AUTO_ACTIONS as a deliberate auto mapping. See CONTRIBUTING.md.
FORCED_ACTIONS = ("charge", "discharge", "hold")
# 'hold' = freeze the battery at 0 W (inverter_control.force_hold: EMS BattCtrl, 50207 = 0, caps
# left open). It reaches apply_target() two ways:
#   - derived HERE from a plan 'idle' slot that leaves load to the grid while keeping charge
#     (hold_decision): the no-solar "grid covers the house, battery holds" case. This is the one
#     probed on-device (scripts/tools/probe_hold_freeze.py) and the one an armed install runs;
#   - emitted by the optimizer (lib/plan.ts's gated hold mode: freeze SoC and export a solar
#     surplus). That flavour stays forced OFF while control is armed: the freeze has only been
#     probed WITHOUT solar, so a plan-emitted hold only ever reaches here on a disarmed install,
#     where writes are no-ops. Both are the same register act, hence one action.
AUTO_ACTIONS = ("idle",)
# Actions the EXECUTOR derives on its own, which the optimizer never emits (so they sit outside
# the contract above). "follow" is a plan `discharge` slot whose grid position is ~zero,
# executed in auto so the inverter covers the house itself; see follow_decision(). "emulate" is
# auto done from EMS BattCtrl (setpoint = live load − PV) to save a 50000 flash write; see
# resolve_emulation().
EXECUTOR_ACTIONS = ("follow", "emulate")
# Actions the inverter executes in auto/General mode. Write-gating treats them alike: no timed
# re-assert (General doesn't decay, and re-poking would overwrite a mode set in the inverter's
# own app) and no register write when the loop already left the inverter in auto.
AUTO_MODE_ACTIONS = ("idle", "follow")

# One real source of truth: same env var name lib/constants.ts reads, matching hardcoded
# fallback default (kept in sync by lib/__tests__/constants-cross-language.test.ts).
BATTERY_KWH = float(os.environ.get("SOLINTEG_BATTERY_KWH", "25.6"))  # usable capacity
# How far actual SoC may drift from the plan's assumed starting point for this slot before
# we stop trusting the plan's calculated power and fall back to auto instead. The plan is
# only as fresh as the last optimizer_runs row (recomputed on a dashboard view, or hourly
# via solinteg-telemetry.timer) — an unexpectedly sunny/cloudy stretch can leave actual SoC
# meaningfully off the plan's trajectory for up to that long. A stale plan's power target
# is calculated from the WRONG baseline (see slot_power_w), so beyond this threshold we no
# longer trust it enough to force it blindly.
SOC_DIVERGENCE_KWH = float(os.environ.get("DISPATCH_SOC_DIVERGENCE_KWH", "3.0"))
# Solar-funding guard (see check_solar_funding): how much MORE grid energy a forced charge may
# buy than the plan intended before we fall back to auto instead. 0.5 kWh/slot = a sustained
# 2 kW of missing solar — small enough to cap the cost of a forecast bust, large enough that
# ordinary forecast noise doesn't constantly veto planned charges.
SOLAR_SHORTFALL_KWH = float(os.environ.get("DISPATCH_SOLAR_SHORTFALL_KWH", "0.5"))
# Kill switch for live_discharge_power_w (see module docstring) — "0" reverts discharge
# slots to the plan's fixed forecast-based power, same as before this existed.
LIVE_LOAD_TRACKING_ENABLED = os.environ.get("DISPATCH_LIVE_LOAD_TRACKING", "1") != "0"
# Round the live-tracked target to the nearest this-many watts — keeps the written
# setpoint from carrying meaningless single-watt precision. The write-frequency control is
# the DEADBAND below, not this rounding (first night's data: 100 W rounding alone produced
# a write every ~81 s, ordinary load noise crosses one bucket almost every tick).
LIVE_LOAD_ROUND_W = int(os.environ.get("DISPATCH_LIVE_LOAD_ROUND_W", "100"))
# An unchanged-slot, unchanged-action retarget is only applied when it moves the power by
# at least this much; smaller moves wait for the next REASSERT_S write (bounded cost:
# 250 W held wrong for 300 s ≈ 0.02 kWh ≈ 4 öre — noise). A heat-pump-scale change
# (thousands of W) clears this immediately, so reaction latency to the events this
# tracking exists for is unaffected. Must be > LIVE_LOAD_ROUND_W to do anything.
LIVE_LOAD_DEADBAND_W = int(os.environ.get("DISPATCH_LIVE_LOAD_DEADBAND_W", "250"))
LIVE_JSON_PATH = os.environ.get("INVERTER_DATA_PATH", "/opt/solinteg/live.json")
LIVE_MAX_AGE_S = 120  # same staleness rule as lib/inverter.ts

# HOLD (OFF by default). The optimizer plans "grid covers the house, battery holds" in no-solar
# deficit slots: an `idle` slot never plans SoC to fall (any fall is labelled 'discharge',
# lib/optimizer.ts), so idle + grid-covered load means it deliberately chose not to spend the
# battery there. Self-use spends it anyway, and the leak grows as solar shrinks: on the
# reference deployment a few kWh a month in summer, tens of kWh by early autumn. Replayed over
# three past winters on archived weather forecasts, executing it saved a few hundred kr per
# winter, mostly on cold days. The mechanism, EMS BattCtrl at 0 W with the caps open, was probed
# on-device (MODBUS.md, scripts/tools/probe_hold_freeze.py) - probe your own unit first.
HOLD_ENABLED = os.environ.get("SOLINTEG_HOLD_ENABLED", "0") == "1"
# The two plan-side thresholds mirror lib/chart-utils.ts (HOLD_LOAD_FROM_GRID_KWH,
# HOLD_SOC_HEADROOM_KWH), so the dashboard's hold bands are exactly the slots executed as holds.
HOLD_LOAD_FROM_GRID_KWH = 0.15
HOLD_SOC_HEADROOM_KWH = 1.0
# Live-side guards. Above this PV surplus a hold would block the battery charging from the sun,
# which auto does for free, so the slot runs as auto instead.
HOLD_MAX_SURPLUS_W = float(os.environ.get("SOLINTEG_HOLD_MAX_SURPLUS_W", "100"))
# Never hold below this SoC: the inverter's own floor behaviour inside EMS mode is unprobed, and
# the replay found the guard costs nothing (a battery that low has little left worth holding).
HOLD_MIN_SOC_PCT = float(os.environ.get("SOLINTEG_HOLD_MIN_SOC_PCT", "15"))

# FOLLOW (ON by default since the reference deployment's live evaluation). Live-load tracking
# (live_discharge_power_w) chases load spikes from Python, so it lags by up to POLL_INTERVAL +
# LOOP_INTERVAL_S at both ends of every spike: the start leaks to the grid at the buy price, and
# the end exports the battery's surplus at the sell price. On the reference deployment, ~90% of
# large load falls under EMS-mode tracking exported on the next poll (avg ~4 kW), against none in
# auto; short immersion-heater pulses in cold weather make that many overshoots a night. When the
# plan's own grid position for a discharge slot is ~zero, "the battery covers the house" is
# exactly what auto does natively, with no lag in either direction. ±300 W is inside the DP's
# SoC discretisation (193 levels over the pack ≈ 0.13 kWh ≈ 0.5 kW per slot on a 25.6 kWh pack),
# i.e. noise, not a planned exchange; most discharge slots qualify. Auto's floor is the
# inverter's own on-grid SoC protection (set_soc_floor), the same one force_discharge already
# hands over to at the floor. Measured live on the reference deployment, it cut the export from
# discharge slots by ~95% and battery churn by ~60%. Set "shadow" to compare tagged rows first.
# "0" = off, "shadow" = decide as before but log which slots would follow, "1" = execute.
DISCHARGE_FOLLOW = os.environ.get("DISPATCH_DISCHARGE_FOLLOW", "1")
FOLLOW_MAX_GRID_W = float(os.environ.get("DISPATCH_FOLLOW_MAX_GRID_W", "300"))


# MODE-WRITE BUDGET. 50000 (working mode) is flash-backed and Solinteg recommends at most 10
# writes a day; the reference deployment averaged ~37 before this existed (MODBUS.md). Every
# auto <-> EMS switch is one write, and most auto stints were a single slot between two EMS
# stints. When the inverter is in EMS and the next tick resolves to auto, resolve_emulation()
# decides between:
#   - real auto (one write out, one back), or
#   - "emulate": stay in EMS BattCtrl with setpoint = live load − PV (no write).
# Emulate when the auto gap until the next EMS slot is <= EMULATE_GAP_MAX_MIN, or when leaving
# would not leave budget to come back (writes today + 2 > MODE_WRITE_BUDGET; + 1 if no EMS slot
# is planned for the rest of the day). Never leaving without budget to return is the point: the
# budget can run out while we are in EMS (cheap: the rest of the day is emulated), never while
# we are in auto with a planned charge ahead (expensive: the charge would be skipped).
# NOT budgeted, always allowed: restart self-heal, error reverts, shutdown, watchdog, live data
# stale while emulating, SoC under the floor. Entering EMS from auto is also always allowed (a
# skipped forced charge costs far more than one write); over budget it is flagged in the row.
# "0" = off, "shadow" (the default here) = decide and tag rows (detail_json
# emulation=shadow:<choice>) but change nothing, "1" = execute. Every real 50000 write is
# recorded in mode_writes in all three modes, so shadow shows your own write count first.
# The reference deployment runs "1"; its cost there was small (the 60 s tick lag behind a
# fast load change), but run shadow on YOUR install before turning it on.
#
# BUDGET SCOPE. Solinteg support confirmed (2026-11) that a 50000 value sent from EMS
# (0x301-0x303) is not stored in the inverter, so it has no write-cycle limit; General (0x101)
# is. So by default only writes of General count: leaving EMS costs 1, coming back costs 0.
# "all" = count every 50000 write.
AUTO_EMULATION = os.environ.get("SOLINTEG_AUTO_EMULATION", "shadow")
EMULATE_GAP_MAX_MIN = float(os.environ.get("SOLINTEG_EMULATE_GAP_MAX_MIN", "30"))
MODE_WRITE_BUDGET = int(os.environ.get("SOLINTEG_MODE_WRITE_BUDGET", "10"))
MODE_WRITE_BUDGET_SCOPE = os.environ.get("SOLINTEG_MODE_WRITE_BUDGET_SCOPE", "general")
WORK_MODE_GENERAL_RAW = 0x101  # inverter_control.WORK_MODE_GENERAL; mode_writes.mode stores it
# Below this SoC an emulated auto does not discharge: auto itself tapers there (MODBUS.md).
EMULATE_MIN_DISCHARGE_SOC_PCT = float(os.environ.get("SOLINTEG_EMULATE_MIN_DISCHARGE_SOC_PCT", "12"))


# Periodic full charge (see FULL_CHARGE_CEILING_PCT in inverter_control): when no reading
# reached FULL_CHARGE_REACHED_PCT in the last FULL_CHARGE_INTERVAL_DAYS, the 98 % ceiling is
# lifted to 100 % until one does. 0 disables. The plan already targets the full pack (the
# optimizer never modelled the ceiling), so lifting it is enough for a nightly charge to finish.
FULL_CHARGE_INTERVAL_DAYS = float(os.environ.get("SOLINTEG_FULL_CHARGE_INTERVAL_DAYS", "3"))
FULL_CHARGE_REACHED_PCT = 99.5


def full_charge_due(con: sqlite3.Connection, now: datetime) -> bool:
    """True when the last FULL_CHARGE_INTERVAL_DAYS hold readings but none at or above
    FULL_CHARGE_REACHED_PCT. No readings at all (poller down, fresh DB) means unknown, and
    unknown keeps the normal ceiling."""
    if FULL_CHARGE_INTERVAL_DAYS <= 0:
        return False
    since = (now - timedelta(days=FULL_CHARGE_INTERVAL_DAYS)).isoformat()
    row = con.execute("SELECT COUNT(*), MAX(soc_pct) FROM readings WHERE timestamp >= ?",
                      (since,)).fetchone()
    if not row or not row[0] or row[1] is None:
        return False
    return float(row[1]) < FULL_CHARGE_REACHED_PCT


def refresh_full_charge_due(con: sqlite3.Connection, now: datetime) -> None:
    """Push full_charge_due() into inverter_control, logging transitions. A failure keeps the
    previous value: a DB hiccup must not flip the ceiling or break the tick."""
    try:
        due = full_charge_due(con, now)
    except sqlite3.Error as exc:
        log.warning("full-charge check failed (%s) — keeping ceiling %.1f%%", exc, soc_ceiling_pct())
        return
    if due != inverter_control._full_charge_due:
        log.info("full charge %s — charge ceiling now %.1f%%",
                 f"due (no SoC >= {FULL_CHARGE_REACHED_PCT}% in {FULL_CHARGE_INTERVAL_DAYS:g} days)"
                 if due else "reached", inverter_control.FULL_CHARGE_CEILING_PCT if due
                 else inverter_control.SOC_CEILING_PCT)
    inverter_control.set_full_charge_due(due)


def read_live_soc_pct(now: datetime):
    """Live SoC % from live.json, or None if missing/stale — same staleness rule as
    read_live_reading."""
    data = common.read_json(LIVE_JSON_PATH)
    if data is None:
        return None
    try:
        if (now - datetime.fromisoformat(data["timestamp"])).total_seconds() > LIVE_MAX_AGE_S:
            return None
        return float(data["soc_pct"])
    except (ValueError, KeyError, TypeError):
        return None


def hold_decision(slot: dict, now: datetime):
    """Should this plan `idle` slot be executed as a hold? Returns (hold, why).

    All of it must hold, or the slot stays plain auto (today's behaviour):
      - the feature flag is on;
      - the plan leaves real load to the grid here (loadFromGridKwh) while the battery sits
        clearly above the floor after the slot: the planner chose to keep that energy;
      - live data is fresh, shows no meaningful solar surplus (a hold would stop the battery
        charging from it) and SoC is at or above HOLD_MIN_SOC_PCT.
    Missing live data means no hold: auto is the fail-safe, never a guess.
    """
    if not HOLD_ENABLED:
        return False, ""
    from_grid = float(slot.get("loadFromGridKwh") or 0.0)
    if from_grid < HOLD_LOAD_FROM_GRID_KWH:
        return False, ""
    floor_kwh = SOC_FLOOR_PCT / 100 * BATTERY_KWH
    soc_after = float(slot.get("socAfter") or 0.0)
    if soc_after < floor_kwh + HOLD_SOC_HEADROOM_KWH:
        return False, f"no hold: plan leaves the battery near the floor ({soc_after:.2f} kWh)"
    live = read_live_reading(now)
    soc = read_live_soc_pct(now)
    if live is None or soc is None:
        return False, "no hold: no fresh live reading"
    surplus = max(0.0, live[0] - live[1])
    if surplus > HOLD_MAX_SURPLUS_W:
        return False, f"no hold: live solar surplus {surplus:.0f} W — auto charges it"
    if soc < HOLD_MIN_SOC_PCT:
        return False, f"no hold: SoC {soc:.1f}% below hold minimum {HOLD_MIN_SOC_PCT:.0f}%"
    return True, (f"hold: plan leaves {from_grid:.2f} kWh of load to the grid and keeps "
                  f"{soc_after:.1f} kWh in the battery; SoC {soc:.1f}%")


def follow_decision(slot: dict):
    """Is this plan `discharge` slot one auto can execute natively? Returns (eligible, why).

    Eligible when the feature is on (or in shadow) and the plan's net grid exchange for the slot
    is within ±FOLLOW_MAX_GRID_W: the plan means "cover the house", not "sell" or "cover part of
    it". Needs no live data — auto reads the house load itself — so a stale live.json, which
    leaves live-load tracking on the plan-only figure, is no reason to fall back here.
    """
    if DISCHARGE_FOLLOW not in ("1", "shadow"):
        return False, ""
    grid_kwh = slot.get("gridKwh")
    if grid_kwh is None:
        return False, ""
    planned_grid_w = float(grid_kwh) / SLOT_HOURS * 1000
    if abs(planned_grid_w) > FOLLOW_MAX_GRID_W:
        return False, ""
    return True, (f"follow: planned grid {planned_grid_w:+.0f} W is ~zero, so auto covers the "
                  f"house load natively")


def plan_slot_needs_ems(slot: dict) -> bool:
    """Will this FUTURE plan slot run in EMS mode? Plan-side only (no live data for the future):
    a charge, a discharge that does not follow, or an idle slot meeting hold_decision's plan-side
    thresholds. Live guards can still turn one of these into auto on the day; the gap is then
    re-evaluated on that tick."""
    action = slot.get("action")
    if action in ("charge", "hold"):  # 'hold' here is the planner's gated solar hold
        return True
    if action == "discharge":
        follow, _ = follow_decision(slot)
        return not (follow and DISCHARGE_FOLLOW == "1")
    if action == "idle" and HOLD_ENABLED:
        floor_kwh = SOC_FLOOR_PCT / 100 * BATTERY_KWH
        return (float(slot.get("loadFromGridKwh") or 0.0) >= HOLD_LOAD_FROM_GRID_KWH
                and float(slot.get("socAfter") or 0.0) >= floor_kwh + HOLD_SOC_HEADROOM_KWH)
    return False


def auto_gap(dispatch: list, idx: int, now: datetime):
    """Minutes from now until the next plan slot after idx that needs EMS mode, and whether that
    slot starts on the same Stockholm day. (None, False) when no later slot in the plan needs EMS.
    Slot starts come from dispatch[0]'s anchor plus elapsed time, DST-safe the same way as
    slot_index_for_instant.

    When the CURRENT slot itself is planned EMS, an auto-bound tick can only come from a live
    guard (live solar surplus, live surplus covering a planned discharge), which flips back as
    soon as the surplus dips; the gap then ends with this slot at the latest. Without this the
    gap was measured to the next EMS slot (often hours away) and the loop spent real writes on
    guard flapping: on the reference deployment about half of all exits to General lasted <= 15
    min, sometimes three in four minutes. The plan-based gap applies
    again at the next slot boundary."""
    first_start = datetime.strptime(dispatch[0]["startTime"], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=STOCKHOLM)
    first_utc = first_start.astimezone(UTC)
    if plan_slot_needs_ems(dispatch[idx]):
        end_utc = first_utc + timedelta(seconds=(idx + 1) * 15 * 60)
        return max(0.0, (end_utc - now).total_seconds() / 60), True
    for j in range(idx + 1, len(dispatch)):
        if plan_slot_needs_ems(dispatch[j]):
            start_utc = first_utc + timedelta(seconds=j * 15 * 60)
            gap_min = (start_utc - now).total_seconds() / 60
            return gap_min, stockholm_date(start_utc) == stockholm_date(now)
    return None, False


def emulation_choice(gap_min, ems_ahead_today: bool, writes_today: int,
                     budget: int | None = None, gap_max_min: float | None = None,
                     scope: str | None = None):
    """The inverter is in EMS and this tick resolves to auto: switch to real auto, or emulate?
    Returns ("auto" | "emulate", why). Pure, so the budget arithmetic is unit-tested directly.

    budget <= 0 disables the budget (the gap rule still applies). scope "general" counts only
    the write out to General (the way back into EMS is free); "all" counts both."""
    budget = MODE_WRITE_BUDGET if budget is None else budget
    gap_max_min = EMULATE_GAP_MAX_MIN if gap_max_min is None else gap_max_min
    scope = MODE_WRITE_BUDGET_SCOPE if scope is None else scope
    if gap_min is not None and gap_min <= gap_max_min:
        return "emulate", f"auto gap {gap_min:.0f} min <= {gap_max_min:.0f} min: staying in EMS"
    if budget <= 0:
        return "auto", "no write budget configured"
    needed = 2 if ems_ahead_today and scope == "all" else 1
    gap_txt = "open-ended" if gap_min is None else f"{gap_min:.0f} min"
    if writes_today + needed <= budget:
        return "auto", (f"auto gap {gap_txt}: switching to auto ({writes_today}+{needed} of "
                        f"{budget} mode writes today)")
    return "emulate", (f"mode-write budget: {writes_today} of {budget} used today, leaving EMS "
                       f"needs {needed} — emulating auto for this {gap_txt} gap")


def emulated_setpoint_w(live):
    """Signed battery setpoint (+discharge/−charge) that does what auto would: cover the house
    from the battery, put PV surplus into it. None without fresh live data."""
    if live is None:
        return None
    pv_w, house_load_w = live
    required = round((house_load_w - pv_w) / LIVE_LOAD_ROUND_W) * LIVE_LOAD_ROUND_W
    mag = clamp_power_w(abs(required))
    return mag if required >= 0 else -mag


def resolve_emulation(action: str, power_w: int, in_ems: bool, numbers: dict, writes_today: int,
                      live, soc_pct, mode: str | None = None):
    """Turn an auto-bound tick into "emulate" when that saves a 50000 write. See the MODE-WRITE
    BUDGET note beside AUTO_EMULATION. Returns (action, power_w, why) — unchanged unless it
    emulates. Records its reasoning in `numbers` in place.

    "Auto-bound" also covers a forced action that force_charge/force_discharge would refuse at
    the ceiling/floor and turn into auto inside the apply, pre-empted here from live SoC.
    in_ems must mean the LOOP put the inverter in EMS (last_target known and not auto): from an
    unknown state (restart) auto is the self-heal and is never second-guessed."""
    mode = AUTO_EMULATION if mode is None else mode
    if mode not in ("1", "shadow") or not in_ems:
        return action, power_w, ""
    refused = soc_pct is not None and (
        (action == "charge" and soc_pct >= soc_ceiling_pct())
        or (action == "discharge" and soc_pct <= SOC_FLOOR_PCT))
    if action not in AUTO_MODE_ACTIONS and not refused:
        return action, power_w, ""
    choice, why = emulation_choice(numbers.get("auto_gap_min"),
                                   bool(numbers.get("ems_ahead_today")), writes_today)
    setpoint = emulated_setpoint_w(live) if choice == "emulate" else None
    if choice == "emulate" and setpoint is None:
        choice, why = "auto", "live data stale — auto instead of emulating (not budgeted)"
    if choice == "emulate" and soc_pct is not None and soc_pct < SOC_FLOOR_PCT:
        choice, why = "auto", f"SoC {soc_pct:.1f}% under the floor — auto (not budgeted)"
    numbers["mode_writes_today"] = writes_today
    if mode == "shadow":
        numbers["emulation"] = f"shadow:{choice}"
        return action, power_w, f"[shadow: would {choice}: {why}]"
    numbers["emulation"] = choice
    if choice == "auto":
        return action, power_w, why
    return "emulate", setpoint, why
# Same env var lib/constants.ts's BATTERY_RT_EFF reads (kept in sync by the cross-language test).
BATTERY_RT_EFF = float(os.environ.get("SOLINTEG_BATTERY_RT_EFF", "0.96"))
ONE_WAY_EFF = BATTERY_RT_EFF ** 0.5
HEARTBEAT_PATH = os.environ.get("DISPATCH_HEARTBEAT_PATH", "/opt/solinteg/dispatch-heartbeat.json")
# See the module docstring's REPLAN TRIGGERS section for the full design. "0"/"1"/"shadow"
# (not a bare bool) so a rollout can watch the trigger rate in journalctl in shadow mode before
# it's allowed to actually reach the web app.
REPLAN_TRIGGERS = os.environ.get("DISPATCH_REPLAN_TRIGGERS", "1")
REPLAN_DRIFT_KWH = float(os.environ.get("DISPATCH_REPLAN_DRIFT_KWH", "1.5"))
REPLAN_DEBOUNCE_S = int(os.environ.get("DISPATCH_REPLAN_DEBOUNCE_S", "120"))
REPLAN_URL = os.environ.get("DISPATCH_REPLAN_URL", "http://localhost:3000/api/replan")

# Module-level: last time (time.monotonic(), immune to wall-clock jumps) a replan was actually
# requested — real POST or shadow-logged, either counts as "a request" for debounce purposes, so
# shadow mode's log line is itself rate-limited the same way the real call would be, rather than
# firing on every tick. 0.0 ("never") means the very first qualifying trigger always goes through.
_last_replan_request_monotonic = 0.0


def maybe_request_replan(reason: str) -> None:
    """Ask the web app to compute (and, live-SoC permitting, publish — see logOptimizerRun's
    publish gate) a fresh plan right now, instead of leaving this loop to act on a plan that's
    up to an hour stale until the next timer-driven render. See the module docstring's REPLAN
    TRIGGERS section for the full design and why every failure mode here is safe by construction.

    reason is one of "drift" / "divergence_skip" / "solar_shortfall" / "no_plan" /
    "stale_plan" / "awaiting_tomorrow" (see the call sites) — carried only for the log line, so journalctl
    shows which condition is driving replan traffic.

    Never raises: disabled (DISPATCH_REPLAN_TRIGGERS=0) and still-debounced both return silently
    since neither is noteworthy; "shadow" logs at INFO and returns without calling out; a real
    request logs its outcome at INFO (success) or WARNING (any exception) but never propagates
    the exception — a dead/unreachable web app must degrade to the pre-feature timer cadence,
    not take down the tick that happened to notice the problem. Never retries on its own either;
    the debounce window is what stands in for a retry/backoff policy here. The only way this can
    delay the calling tick is the bounded 10 s request timeout below — an accepted cost, since
    the debounce keeps it to at most one attempt per DISPATCH_REPLAN_DEBOUNCE_S no matter how
    many ticks' worth of trigger conditions are true in that window.
    """
    global _last_replan_request_monotonic
    if REPLAN_TRIGGERS == "0":
        return
    if time.monotonic() - _last_replan_request_monotonic < REPLAN_DEBOUNCE_S:
        return
    _last_replan_request_monotonic = time.monotonic()

    if REPLAN_TRIGGERS == "shadow":
        log.info("replan trigger (shadow) reason=%s — DISPATCH_REPLAN_TRIGGERS=shadow, not calling %s", reason, REPLAN_URL)
        return

    try:
        req = urllib.request.Request(REPLAN_URL, data=b"", method="POST")
        with urllib.request.urlopen(req, timeout=10) as resp:
            log.info("replan trigger reason=%s -> POST %s HTTP %s", reason, REPLAN_URL, resp.status)
    except Exception as exc:  # noqa: BLE001 — a replan nudge must never affect the tick itself
        log.warning("replan trigger reason=%s failed (%s) — continuing on the existing plan", reason, exc)


def init_db(path: str) -> sqlite3.Connection:
    con = common.telemetry_connect(path)
    # Canonical schema for all telemetry.db tables: deploy/schema.sql — keep this in sync.
    con.execute("""
        CREATE TABLE IF NOT EXISTS control_actions (
            id             INTEGER PRIMARY KEY,
            timestamp      TEXT NOT NULL,
            slot_time      TEXT,
            planned_action TEXT NOT NULL,
            power_w        INTEGER,
            armed          INTEGER NOT NULL,
            outcome        TEXT NOT NULL,
            detail         TEXT,
            detail_json    TEXT
        )
    """)
    # Additive migration for DBs created before detail_json existed (2026-07-03) — same
    # pattern as modbus_poller.py's soh_pct/battery_temp_c migration: CREATE TABLE IF NOT
    # EXISTS is a no-op on an existing table, so old columns must be added explicitly.
    # Safe to run repeatedly: ignores "duplicate column" if already applied.
    try:
        con.execute("ALTER TABLE control_actions ADD COLUMN detail_json TEXT")
    except sqlite3.OperationalError:
        pass  # already applied
    con.execute("CREATE INDEX IF NOT EXISTS idx_control_ts ON control_actions(timestamp)")
    con.execute("""
        CREATE TABLE IF NOT EXISTS mode_writes (
            id        INTEGER PRIMARY KEY,
            timestamp TEXT NOT NULL,
            mode      INTEGER NOT NULL,
            source    TEXT
        )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS idx_mode_writes_ts ON mode_writes(timestamp)")
    con.commit()
    return con


def record_mode_write(con: sqlite3.Connection, mode: int, source: str) -> None:
    """One real 50000 write (inverter_control.MODE_WRITE_HOOK). Feeds the daily budget."""
    con.execute("INSERT INTO mode_writes (timestamp, mode, source) VALUES (?, ?, ?)",
                (datetime.now(UTC).isoformat(), mode, source))
    con.commit()


def mode_writes_today(con: sqlite3.Connection, now: datetime, scope: str | None = None) -> int:
    """Budgeted 50000 writes since Stockholm midnight: only writes of General under scope
    "general" (the default, see MODE_WRITE_BUDGET_SCOPE), every write under "all". Persisted, so
    a restart does not reset the budget."""
    scope = MODE_WRITE_BUDGET_SCOPE if scope is None else scope
    local = now.astimezone(STOCKHOLM)
    midnight_utc = local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)
    if scope == "all":
        row = con.execute("SELECT COUNT(*) FROM mode_writes WHERE timestamp >= ?",
                          (midnight_utc.isoformat(),)).fetchone()
    else:
        row = con.execute("SELECT COUNT(*) FROM mode_writes WHERE timestamp >= ? AND mode = ?",
                          (midnight_utc.isoformat(), WORK_MODE_GENERAL_RAW)).fetchone()
    return int(row[0]) if row else 0


def log_action(con: sqlite3.Connection, slot_time, planned_action, power_w, outcome, detail="",
                detail_json: dict | None = None) -> None:
    """detail_json carries the exact figures behind this decision (buy/sell price,
    solar-shortfall, SoC-drift, each with its threshold) for the dashboard's Dispatch
    card gauges — see decide()'s docstring for where each field comes from. detail
    (free text) stays the human-readable log message; detail_json is never parsed
    from it, so future wording changes to `detail` can't silently break the UI."""
    con.execute(
        """INSERT INTO control_actions
           (timestamp, slot_time, planned_action, power_w, armed, outcome, detail, detail_json)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (datetime.now(UTC).isoformat(), slot_time, planned_action, power_w,
         1 if ARMED else 0, outcome, detail,
         json.dumps(detail_json) if detail_json is not None else None),
    )
    con.commit()


def stockholm_date(now: datetime) -> str:
    return now.astimezone(STOCKHOLM).strftime("%Y-%m-%d")


def load_latest_plan(con: sqlite3.Connection, price_date: str):
    """The most recently logged optimizer run for this Stockholm date as
    (start_soc_kwh, dispatch slots, optimizer input slots, has_tomorrow), or
    (None, None, None, None). inputs_json rides along for the solar-funding check: it holds the
    per-slot forecast solarKwh/consumptionKwh the dispatch plan was computed from. has_tomorrow
    (added alongside the replan-trigger feature) is the plan's own record of whether tomorrow's
    day-ahead prices were released yet at the time it was computed — read here so the
    awaiting_tomorrow replan trigger in decide() doesn't need a second query."""
    row = con.execute(
        """SELECT start_soc_kwh, dispatch_json, inputs_json, has_tomorrow FROM optimizer_runs
           WHERE price_date = ? ORDER BY logged_at DESC LIMIT 1""",
        (price_date,),
    ).fetchone()
    if row is None:
        return None, None, None, None
    start_soc_kwh, dispatch_json, inputs_json, has_tomorrow = row
    return start_soc_kwh, json.loads(dispatch_json), json.loads(inputs_json), has_tomorrow


# Oldest plan the loop will act on. A live web app logs a new plan at
# least every ~21 min (14-day max gap on the reference deployment), so 45 min means the web app or its
# timers are down; beyond that the loop idles (auto) instead of running a plan built on hours-old
# SoC and forecasts. A plan stamped more than PLAN_FUTURE_TOLERANCE_S in the future means the
# clock is wrong (dead RTC, no NTP yet) and is refused the same way.
MAX_PLAN_AGE_S = int(os.environ.get("DISPATCH_MAX_PLAN_AGE_S", "2700"))
PLAN_FUTURE_TOLERANCE_S = 300


def plan_age_s(con: sqlite3.Connection, price_date: str, now: datetime):
    """Seconds since the newest plan for price_date was logged, or None if unreadable."""
    row = con.execute(
        "SELECT MAX(logged_at) FROM optimizer_runs WHERE price_date = ?", (price_date,)).fetchone()
    if not row or row[0] is None:
        return None
    try:
        logged = datetime.fromisoformat(row[0].replace("Z", "+00:00"))
    except ValueError:
        return None
    if logged.tzinfo is None:
        logged = logged.replace(tzinfo=UTC)
    return (now - logged).total_seconds()


def plan_too_old_reason(age_s) -> str | None:
    """Why a plan of this age must not be acted on, or None if it's usable."""
    if age_s is None or MAX_PLAN_AGE_S <= 0:
        return None
    if age_s > MAX_PLAN_AGE_S:
        return f"latest plan is {age_s / 60:.0f} min old (limit {MAX_PLAN_AGE_S / 60:.0f})"
    if age_s < -PLAN_FUTURE_TOLERANCE_S:
        return f"latest plan is stamped {-age_s / 60:.0f} min in the future (clock wrong?)"
    return None


def slot_index_for_instant(dispatch: list, now: datetime):
    """Which array index in the plan covers `now`, found by REAL elapsed time since the
    plan's OWN FIRST SLOT rather than by matching DispatchSlot.startTime as a string.

    The web app slices the optimizer's input down to "from now onward" before solving
    (see lib/slot-utils.ts's currentSlotIndexInPrices) so optimizeDispatch's own index 0
    lines up with the live SoC reading it's given, instead of always being midnight —
    fixed 2026-07-03 after a mid-day SoC divergence bug traced to the old full-day
    version anchoring a live "right now" SoC reading to a fictitious midnight. That
    means dispatch[0] is whatever slot was current AT PLAN-COMPUTATION TIME, not
    today's midnight, so the elapsed-time anchor here has to be dispatch[0]'s own
    startTime, not price_date's midnight.

    DispatchSlot.startTime is a naive Stockholm local string (the UTC offset is stripped
    in lib/prices.ts) — on the autumn DST fall-back day, 02:00-03:00 local occurs twice,
    so two genuinely different array entries can share an identical string. Anchoring
    elapsed time off dispatch[0] (rather than matching each slot by string) sidesteps
    that the same way the old midnight-anchored version did, with one narrow residual
    edge case: if the plan itself was computed during that repeated hour, interpreting
    dispatch[0]'s own label is briefly ambiguous (Python's zoneinfo resolves to the
    first occurrence, fold=0) — at most one hour, one day a year, and self-correcting
    on the next replan (the web app recomputes on every page view and hourly via
    solinteg-telemetry.timer; this loop rechecks every LOOP_INTERVAL_S regardless).
    """
    if not dispatch:
        return None
    first_start = datetime.strptime(dispatch[0]["startTime"], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=STOCKHOLM)
    first_start_utc = first_start.astimezone(UTC)
    idx = int((now - first_start_utc).total_seconds() // (15 * 60))
    return idx if 0 <= idx < len(dispatch) else None


def expected_prev_soc_kwh(dispatch: list, idx: int, start_soc_kwh: float) -> float:
    """SoC the plan expected at the START of slot idx (its baseline for this slot's delta)."""
    return start_soc_kwh if idx == 0 else dispatch[idx - 1]["socAfter"]


def plan_expected_soc_now(dispatch: list, idx: int, prev_soc: float, now: datetime) -> float:
    """The plan's expected SoC at THIS MOMENT: the start-of-slot baseline advanced linearly
    toward this slot's socAfter by the fraction of the slot already elapsed.

    Added 2026-07-13. The divergence guard used to compare live SoC against the START-of-
    slot expectation, which was fine when checks only ran at slot boundaries and occasional
    reasserts — but live-load tracking (2026-07-12) re-checks on every retarget, i.e.
    potentially every tick, all the way through the slot. Against a start-of-slot baseline,
    a perfectly-on-plan 11 kW discharge reads as ~2.7 kWh of "drift" by the end of its own
    slot — pure within-slot depletion, nearly the whole 3.0 kWh threshold — so a late-slot
    retarget could false-trip skipped_divergence with zero real forecast error. Interpolating
    the expectation to "now" makes drift mean what the guard intends: deviation FROM the
    plan's trajectory, not progress ALONG it. (Anchor arithmetic matches
    slot_index_for_instant — elapsed time since dispatch[0]'s own start, DST-safe the same
    way.) `expected`/`drift` in control_actions rows changed meaning at this date — don't
    mix pre/post distributions when tuning the threshold.
    """
    first_start = datetime.strptime(dispatch[0]["startTime"], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=STOCKHOLM)
    slot_start_utc = first_start.astimezone(UTC) + timedelta(seconds=idx * 15 * 60)
    frac = (now - slot_start_utc).total_seconds() / (15 * 60)
    frac = min(1.0, max(0.0, frac))
    return prev_soc + (dispatch[idx]["socAfter"] - prev_soc) * frac


def slot_power_w(dispatch: list, idx: int, prev_soc: float) -> int:
    """Battery power needed this slot to realize the planned socAfter transition."""
    delta_kwh = dispatch[idx]["socAfter"] - prev_soc
    return clamp_power_w(abs(delta_kwh) / SLOT_HOURS * 1000)


def read_live_reading(now: datetime):
    """Live (pv_w, house_load_w) from the poller's live.json, or None if the file is
    missing, unreadable, or stale (> LIVE_MAX_AGE_S). The poller rewrites it every 30 s,
    so stale means the poller is down and we have no trustworthy picture of current
    conditions."""
    data = common.read_json(LIVE_JSON_PATH)
    if data is None:
        return None
    try:
        age_s = (now - datetime.fromisoformat(data["timestamp"])).total_seconds()
        if age_s > LIVE_MAX_AGE_S:
            return None
        return float(data["pv_w"]), float(data["house_load_w"])
    except (ValueError, KeyError, TypeError):
        return None


def read_live_solar_surplus_w(now: datetime):
    """Live PV surplus (pv_w − house_load_w, floored at 0), or None — see read_live_reading."""
    live = read_live_reading(now)
    if live is None:
        return None
    pv_w, house_load_w = live
    return max(0.0, pv_w - house_load_w)


def live_discharge_power_w(dispatch: list, idx: int, now: datetime, planned_power_w: int):
    """Battery discharge power that holds this slot's REAL grid exchange at what the plan
    intended (dispatch[idx].gridKwh, +import/−export), given live pv_w/house_load_w —
    instead of blindly holding the plan's fixed forecast-based power while a load spike
    (or a solar miss) leaks straight to/from the grid at full price. See the module
    docstring's SAFETY section for the reasoning and the bounds this is still subject to.

    Returns (power_w, detail, numbers). Falls back to planned_power_w — unchanged from
    before this existed — when live.json is missing/stale or tracking is disabled via
    DISPATCH_LIVE_LOAD_TRACKING; detail/numbers still report why in that case.
    """
    if not LIVE_LOAD_TRACKING_ENABLED:
        return planned_power_w, "live load tracking disabled (DISPATCH_LIVE_LOAD_TRACKING=0)", {}

    live = read_live_reading(now)
    if live is None:
        return planned_power_w, "live.json missing/stale — holding plan-only power target", {}

    pv_w, house_load_w = live
    grid_kwh = dispatch[idx].get("gridKwh")
    planned_grid_w = (float(grid_kwh) / SLOT_HOURS * 1000) if grid_kwh is not None else 0.0
    required_w = house_load_w - pv_w - planned_grid_w
    power_w = clamp_power_w(round(required_w / LIVE_LOAD_ROUND_W) * LIVE_LOAD_ROUND_W)
    detail = (
        f"live load {house_load_w:.0f} W, pv {pv_w:.0f} W, planned grid {planned_grid_w:.0f} W "
        f"(+import/-export) -> battery {power_w} W (plan-only would be {planned_power_w} W)"
    )
    numbers = {
        "live_house_load_w": round(house_load_w),
        "live_pv_w": round(pv_w),
        "planned_grid_w": round(planned_grid_w),
        "planned_power_w": planned_power_w,
    }
    return power_w, detail, numbers


def check_solar_funding(inputs: list, idx: int, charge_kwh: float, surplus_w):
    """Should a forced charge fall back to auto because live solar can't fund it as planned?

    The DP prices each charge against the slot's forecast solar surplus; whatever that
    doesn't cover it accounts as a grid buy. force_charge opens grid import at the full
    cap and commands battery power, so if the forecast solar doesn't show up the inverter
    silently buys the difference at full price — the one place a forecast miss directly
    costs money. Compare the plan's intended grid share of this charge against what the
    live surplus implies, and skip when the extra buy would exceed SOLAR_SHORTFALL_KWH.
    Skipping wastes no real solar: auto (self-use) still charges from any actual surplus.

    surplus_w=None (no live data) skips conservatively when the plan funds more than the
    threshold from solar. Returns (skip, detail, numbers): detail always carries the
    numbers as human-readable text so the threshold can be tuned from telemetry; numbers
    carries the SAME figures structured (solar_shortfall_kwh/solar_shortfall_limit_kwh)
    for the dashboard's gauge — see log_action's detail_json. Empty dict when the check
    couldn't run at all (no optimizer inputs for this slot).
    """
    if not inputs or idx >= len(inputs):
        return False, "no optimizer inputs for slot — solar-funding check not possible", {}
    slot = inputs[idx]
    need_kwh = charge_kwh / ONE_WAY_EFF  # battery input energy incl. one-way losses
    planned_surplus_kwh = max(0.0, float(slot.get("solarKwh") or 0.0) - float(slot.get("consumptionKwh") or 0.0))
    planned_grid_kwh = need_kwh - min(planned_surplus_kwh, need_kwh)
    planned_solar_kwh = need_kwh - planned_grid_kwh

    if surplus_w is None:
        skip = planned_solar_kwh > SOLAR_SHORTFALL_KWH
        detail = (
            f"live solar unknown (live.json missing/stale); plan funds "
            f"{planned_solar_kwh:.2f} of {need_kwh:.2f} kWh from solar"
        )
        # No live surplus reading to compare against, so the "shortfall" here is the
        # whole plan-assumed solar share — the most conservative reading of the risk.
        numbers = {"solar_shortfall_kwh": round(planned_solar_kwh, 3), "solar_shortfall_limit_kwh": SOLAR_SHORTFALL_KWH}
        return skip, detail, numbers

    live_surplus_kwh = surplus_w / 1000.0 * SLOT_HOURS  # if the current surplus held all slot
    projected_grid_kwh = need_kwh - min(live_surplus_kwh, need_kwh)
    shortfall_kwh = projected_grid_kwh - planned_grid_kwh
    detail = (
        f"charge {need_kwh:.2f} kWh input: planned grid {planned_grid_kwh:.2f} kWh, "
        f"live surplus {surplus_w:.0f} W -> projected grid {projected_grid_kwh:.2f} kWh, "
        f"solar shortfall {shortfall_kwh:.2f} kWh (threshold {SOLAR_SHORTFALL_KWH})"
    )
    numbers = {"solar_shortfall_kwh": round(shortfall_kwh, 3), "solar_shortfall_limit_kwh": SOLAR_SHORTFALL_KWH}
    return shortfall_kwh > SOLAR_SHORTFALL_KWH, detail, numbers


def decide(con: sqlite3.Connection, now: datetime):
    """Returns (slot_time, action, power_w, expected_soc_kwh, solar_skip, detail, numbers).

    expected_soc_kwh is the plan's expected SoC AT THIS MOMENT (time-interpolated within
    the slot — see plan_expected_soc_now; the start-of-slot value alone would conflate
    normal within-slot depletion with real drift once live-load tracking re-checks every
    tick) — None for idle/no-plan cases, where it's meaningless. The caller compares it
    against the actual live SoC before committing to a forced charge/discharge; see
    SOC_DIVERGENCE_KWH.

    solar_skip is True when a planned charge should fall back to auto because live solar
    can't fund it the way the plan assumed (see check_solar_funding); detail carries the
    funding numbers on every charge decision, tripped or not.

    numbers is a dict of the exact figures behind this decision — buy_ore/sell_ore for
    the current slot; solar_shortfall_kwh/solar_shortfall_limit_kwh for a charge action;
    grid_kwh (the plan's net grid exchange, +import/−export) for a discharge action, so
    the dashboard can tell a grid sale from covering the house load;
    next_action/next_action_time (the next non-idle slot's action + startTime) for an
    idle action, so the dashboard can say e.g. "next charge at 14:45" — for the
    dashboard's Dispatch card (see log_action's detail_json). Always a dict, never None;
    a key is simply absent when that particular check didn't run this iteration or there
    is no more non-idle activity left in the loaded plan. The caller (main()) adds
    soc_drift_kwh/soc_drift_limit_kwh to this SAME dict after the SoC-divergence check,
    since that needs a live inverter connection decide() doesn't hold.
    """
    price_date = stockholm_date(now)
    start_soc_kwh, dispatch, inputs, has_tomorrow = load_latest_plan(con, price_date)

    if dispatch is None:
        # No plan row at all for today — the loop is about to sit idle for lack of data, not
        # because that's what the plan calls for. Ask the web app to compute one now rather
        # than waiting for the next timer-driven render (see the module docstring's REPLAN
        # TRIGGERS section).
        maybe_request_replan("no_plan")
        return None, "idle", 0, None, False, f"no optimizer plan logged for {price_date}", {}

    stale = plan_too_old_reason(plan_age_s(con, price_date, now))
    if stale:
        maybe_request_replan("stale_plan")
        return None, "idle", 0, None, False, stale, {}

    idx = slot_index_for_instant(dispatch, now)
    if idx is None:
        # A plan exists but doesn't cover THIS instant (now is before its first slot or past
        # its last) — same "treated as idle for lack of a usable plan" situation as above.
        maybe_request_replan("no_plan")
        return None, "idle", 0, None, False, f"now falls outside the {len(dispatch)}-slot plan logged for {price_date}", {}

    # Once per tick (this is the only place in decide() reached once a valid plan+slot match is
    # found): if today's plan predates Nord Pool's day-ahead release and it's now past that
    # ~13:00 release window, ask for a replan so the DP can extend its horizon into tomorrow
    # instead of waiting for the 13:22/13:42 Stockholm timer entries
    # (see deploy/solinteg-telemetry.timer) to pick the new prices up on their own.
    now_stockholm = now.astimezone(STOCKHOLM)
    if has_tomorrow == 0 and (now_stockholm.hour, now_stockholm.minute) >= (13, 5):
        maybe_request_replan("awaiting_tomorrow")

    slot_time = dispatch[idx]["startTime"]  # the plan's own label, for logging only
    action = dispatch[idx]["action"]
    prev_soc = expected_prev_soc_kwh(dispatch, idx, start_soc_kwh)
    power_w = slot_power_w(dispatch, idx, prev_soc) if action != "idle" else 0

    numbers: dict = {}
    if inputs and idx < len(inputs):
        slot_inputs = inputs[idx]
        if slot_inputs.get("buyPrice") is not None:
            numbers["buy_ore"] = round(float(slot_inputs["buyPrice"]), 2)
        if slot_inputs.get("sellPrice") is not None:
            numbers["sell_ore"] = round(float(slot_inputs["sellPrice"]), 2)
    # For resolve_emulation (main): how long an auto stretch starting now would last. A bug here
    # must leave the keys absent (= open-ended gap, the pre-2026-11-04 behaviour), never throw.
    try:
        gap_min, ems_ahead_today = auto_gap(dispatch, idx, now)
        numbers["auto_gap_min"] = None if gap_min is None else round(gap_min, 1)
        numbers["ems_ahead_today"] = 1 if ems_ahead_today else 0
    except Exception as exc:  # noqa: BLE001
        log.warning("auto-gap lookahead failed (%s) — treating the gap as open-ended", exc)

    if action == "idle":
        # For the dashboard's "next action" framing on an idle slot — cheap to compute
        # since dispatch[] is already loaded; first non-idle slot at or after this one.
        for future in dispatch[idx + 1:]:
            if future["action"] != "idle":
                numbers["next_action"] = future["action"]
                numbers["next_action_time"] = future["startTime"]
                break
        # A bug in the hold classifier must degrade to plain auto (today's behaviour), never
        # throw into the revert-every-iteration error path.
        try:
            hold, why = hold_decision(dispatch[idx], now)
        except Exception as exc:  # noqa: BLE001
            log.warning("hold classification failed (%s) — staying in auto", exc)
            hold, why = False, f"hold classification failed: {exc}"
        if hold:
            action = "hold"
            numbers["load_from_grid_kwh"] = round(float(dispatch[idx].get("loadFromGridKwh") or 0.0), 3)
        if why:
            detail_hold = why
        else:
            detail_hold = ""
    else:
        detail_hold = ""

    solar_skip, detail = False, ""
    follow, why_follow = False, ""
    if action == "discharge":
        # The plan's net grid exchange for this slot (+import/−export, DispatchSlot.gridKwh)
        # — lets the dashboard say whether this discharge sells to the grid or just covers
        # the house load, instead of labelling every discharge a grid sale.
        grid_kwh = dispatch[idx].get("gridKwh")
        if grid_kwh is not None:
            numbers["grid_kwh"] = round(float(grid_kwh), 3)
        # A bug in the follow classifier must degrade to live-load tracking (the old
        # behaviour), never throw into the revert-every-iteration error path.
        try:
            follow, why_follow = follow_decision(dispatch[idx])
        except Exception as exc:  # noqa: BLE001
            log.warning("follow classification failed (%s) — using live-load tracking", exc)
            follow, why_follow = False, ""
    if follow and DISCHARGE_FOLLOW == "1":
        action, power_w, detail = "follow", 0, why_follow
        numbers["follow"] = 1
    elif action == "discharge":
        # A bug here must degrade to the plan-only figure (the old behaviour), not throw —
        # same reasoning as the charge-side guard below.
        try:
            power_w, detail, live_numbers = live_discharge_power_w(dispatch, idx, now, power_w)
            numbers.update(live_numbers)
        except Exception as exc:  # noqa: BLE001
            log.warning("live-load discharge tracking failed (%s) — using plan-only power", exc)
            detail = f"live-load tracking failed: {exc}"
        if follow:
            # Shadow mode: unchanged behaviour, but the row records that auto would have run it.
            numbers["follow_eligible"] = 1
            detail = f"{detail} [shadow: would follow]"
        if power_w == 0:
            # Live pv/load says no battery discharge is needed right now (e.g. the sun broke
            # through mid-slot and the surplus covers the house). force_discharge(0) would
            # park the inverter in EMS BattCtrl holding 0 W, which BLOCKS self-consumption —
            # MODBUS.md is explicit: idle means return to auto, never 0x303 with 50207=0.
            # Demote this tick to idle/auto (auto charges the surplus into the battery, which
            # is strictly better than parking); the per-tick retarget re-promotes to a real
            # discharge the moment load returns.
            action = "idle"
            detail = f"live surplus covers the planned discharge — auto instead of EMS 0 W ({detail})"
    if action == "charge":
        # A bug in this advisory guard must degrade to "no check" (the old behaviour),
        # not throw — an exception here would put the outer loop into its
        # revert-every-iteration error path over what is only insurance.
        try:
            surplus_w = read_live_solar_surplus_w(now)
            charge_kwh = dispatch[idx]["socAfter"] - prev_soc
            solar_skip, detail, solar_numbers = check_solar_funding(inputs, idx, charge_kwh, surplus_w)
            numbers.update(solar_numbers)
        except Exception as exc:  # noqa: BLE001
            log.warning("solar-funding check failed (%s) — proceeding without it", exc)
            solar_skip, detail = False, f"solar-funding check failed: {exc}"
    if detail_hold:
        detail = detail_hold
    # No SoC-divergence check for a hold: it forces no power computed from the plan's baseline,
    # and a frozen battery cannot run away from the plan in either direction.
    expected_soc_now = (plan_expected_soc_now(dispatch, idx, prev_soc, now)
                        if action not in ("idle", "hold") else None)
    return slot_time, action, power_w, expected_soc_now, solar_skip, detail, numbers


def apply_target(inv: Inverter, action: str, power_w: int) -> None:
    """Apply one dispatch decision. See the ACTION CONTRACT note beside FORCED_ACTIONS.

    Auto stays the fall-through for anything unrecognised - it is the fail-safe, and guessing
    at an unknown action against a live inverter would be worse. But an unrecognised action is
    still a bug (the plan wanted something this executor cannot do), so it is logged loudly
    instead of passing silently.
    """
    if action == "charge":
        force_charge(inv, power_w)
    elif action == "discharge":
        force_discharge(inv, power_w)
    elif action == "hold":
        force_hold(inv, HOLD_MIN_SOC_PCT)
    elif action == "follow":
        return_to_auto(inv)  # auto/self-use covers the house load itself, without our poll lag
    elif action == "emulate":
        force_emulated_auto(inv, power_w, EMULATE_MIN_DISCHARGE_SOC_PCT)
    else:
        if action not in AUTO_ACTIONS:
            log.warning(
                "unrecognised dispatch action %r — falling back to auto. The plan expected "
                "behaviour this executor does not implement; auto CHARGES from solar surplus, "
                "which may be the opposite of what was planned. See the ACTION CONTRACT note "
                "in this module.",
                action,
            )
        return_to_auto(inv)


def write_heartbeat(now: datetime) -> None:
    """Touched every loop iteration regardless of outcome — see the module docstring's
    SAFETY note on why this, not control_actions freshness, is watchdog.py's liveness
    signal. Atomic write (temp file + rename) matching modbus_poller.py's live.json pattern."""
    try:
        common.write_json_atomic(HEARTBEAT_PATH, {"timestamp": now.isoformat()})
    except OSError as exc:
        # Swallowed on purpose: failing to write the heartbeat must not kill the tick. The
        # resulting staleness is exactly what watchdog.py is for — it will force auto itself.
        log.error("failed to write heartbeat: %s", exc)


# What the loop is doing when a 50000 write happens, recorded with it (mode_writes.source).
_mode_write_source = "startup"


def revert_best_effort() -> bool:
    """Revert to auto; True when it succeeded (or was a disarmed no-op), False on failure."""
    try:
        inv = Inverter()
        try:
            return_to_auto(inv)
        finally:
            inv.close()
        return True
    except Exception as exc:  # noqa: BLE001
        log.error("revert_best_effort failed: %s", exc)
        return False


def _ticks_for(seconds: int) -> int:
    """Consecutive loop ticks spanning `seconds` at LOOP_INTERVAL_S (the NUC runs 15 s, not the
    60 s default, so thresholds are set in time and converted, never in raw ticks)."""
    return max(1, -(-seconds // max(1, LOOP_INTERVAL_S)))


# How long decide() must keep failing before an alert. A corrupt plan row is usually replaced
# by the next replan within ~10 min, so 15 min means it isn't clearing on its own.
DECIDE_FAIL_ALERT_TICKS = _ticks_for(int(os.environ.get("DISPATCH_DECIDE_FAIL_ALERT_S", "900")))


def handle_decide_failure(streak: dict, exc: Exception) -> None:
    """One failed decide() tick. Reverts to auto until a revert has
    actually SUCCEEDED in this streak (a failed revert used to count as done, leaving the
    previous slot's forced setpoint running), then stops re-writing (see main()'s comment on
    owner-set modes). Alerts once per streak after DECIDE_FAIL_ALERT_TICKS ticks (15 min), since the
    heartbeat stays fresh and no control_actions row is written, so nothing else would."""
    global _mode_write_source
    streak["count"] = streak.get("count", 0) + 1
    if not streak.get("reverted"):
        log.error("loop iteration failed: %s — falling back to auto", exc)
        _mode_write_source = "revert:decide_failed"
        streak["reverted"] = revert_best_effort()
    else:
        log.error("loop iteration still failing (%s) — already reverted, not re-writing", exc)
    if streak["count"] >= DECIDE_FAIL_ALERT_TICKS and not streak.get("alerted"):
        state = ("reverted to auto" if streak["reverted"]
                 else "the revert to auto has ALSO failed, so the inverter may still be forced")
        notify.send(
            "Solinteg: dispatch loop failing",
            f"The dispatch loop has failed to decide an action for "
            f"~{streak['count'] * LOOP_INTERVAL_S / 60:.0f} min ({exc}); {state}. Check solinteg-dispatch's journal on the NUC.",
            priority=notify.PRIORITY_HIGH if streak["reverted"] else notify.PRIORITY_URGENT,
            tags=["warning"])
        streak["alerted"] = True


# How long the disarmed readback/revert may keep failing before an URGENT alert.
DISARMED_CHECK_ALERT_TICKS = _ticks_for(int(os.environ.get("DISPATCH_DISARMED_CHECK_ALERT_S", "600")))


def last_logged_armed(con: sqlite3.Connection):
    """Was the most recent control_actions row written by an ARMED loop? None when unknown
    (no rows, or the table is unreadable)."""
    try:
        row = con.execute("SELECT armed FROM control_actions ORDER BY id DESC LIMIT 1").fetchone()
    except sqlite3.Error:
        return None
    return None if row is None else bool(row[0])


def ensure_general_while_disarmed(state: dict) -> None:
    """Disarmed only, until it succeeds once per process: read 50000 and, if the inverter is in
    EMS BattCtrl (0x303, the only mode this loop forces), force it back to General
    (force_return_to_auto is exempt from the arm switch). Any other mode is left alone: it was
    set by hand, and disarmed means hands off. Disarming restarts this loop, and without this the
    only revert is the armed instance's shutdown write; if that failed, the inverter would stay
    forced indefinitely while the owner believed control was disarmed. One read per process when
    all is well.

    Only after an ARMED run: main() sets state["prev_armed"] from the last logged decision before
    this process started. False (the previous loop was disarmed too, e.g. an install that has
    never armed, perhaps evaluating this controller next to another one that uses EMS mode)
    means this never touches the inverter, as disarmed mode promises."""
    if state.get("confirmed"):
        return
    if state.get("prev_armed") is False:
        state["confirmed"] = True
        return
    try:
        inv = Inverter()
        try:
            mode = inv.work_mode()
            if mode == WORK_MODE_EMS_BATTCTRL:
                log.warning("disarmed but inverter is in EMS BattCtrl (0x%X) — forcing General", mode)
                force_return_to_auto(inv)
                notify.send(
                    "Solinteg: inverter was left forced after disarm",
                    f"Control is disarmed but the inverter was still in EMS BattCtrl (0x{mode:X}), "
                    f"so the armed loop's shutdown revert must have failed. Returned it to General "
                    f"(self-use).",
                    priority=notify.PRIORITY_HIGH, tags=["warning"])
        finally:
            inv.close()
        state["confirmed"] = True
    except Exception as exc:  # noqa: BLE001
        state["failures"] = state.get("failures", 0) + 1
        log.error("disarmed mode check failed (%d): %s", state["failures"], exc)
        if state["failures"] >= DISARMED_CHECK_ALERT_TICKS and not state.get("alerted"):
            notify.send(
                "Solinteg: can't confirm the inverter is in self-use",
                f"Control is disarmed, but for ~{state['failures'] * LOOP_INTERVAL_S / 60:.0f} min the loop "
                f"could neither "
                f"read nor reset the inverter's work mode ({exc}). It may still be in a forced "
                f"charge/discharge/hold. Check it in the inverter app.",
                priority=notify.PRIORITY_URGENT, tags=["rotating_light"])
            state["alerted"] = True


# ── The apply half ───────────────────────────────────────────────────────────────────────────
#
# decide() has always been a separate, testable function; everything BELOW the decision — fold
# in the solar guard, decide whether this tick warrants a register write at all, run the
# SoC-staleness guard, apply, log, and recover from a failed apply — used to live inline in
# main()'s loop body: ~165 lines at five levels of nesting, and (per this module's test file)
# the one part of the executor with no unit coverage at all. Split out 2026-08-07 with the
# logic bit-identical; scripts/tests/test_dispatch_loop.py now covers each piece.


def effective_target(action: str, power_w: int, solar_skip: bool):
    """Fold the solar-funding guard into the target actually applied.

    Returns (action, power_w, solar_skipped). decide() re-runs check_solar_funding against a
    fresh live.json on EVERY call, so folding the result into the target here — rather than
    treating it as a side note — is what makes a mid-slot cloud pass (or a mid-slot solar
    recovery) register as a real target CHANGE and get applied immediately, instead of sitting
    on the previously-applied setpoint until the slot boundary or the next REASSERT_S. During a
    forced charge that gap would be up to 5 minutes of uncapped grid import at full price.
    """
    solar_skipped = action == "charge" and solar_skip
    return ("idle" if solar_skipped else action, 0 if solar_skipped else power_w, solar_skipped)


def needs_apply(target, last_target, effective_action: str, effective_power: int,
                due_for_reassert: bool) -> bool:
    """Does this tick warrant actually writing a register?

    Three rules, in tension:
      - A genuine target change always applies — including the very first decision after a
        restart, since last_target starts as None. That is what self-heals a setpoint a crashed
        prior instance left forced.
      - An unchanged target is re-asserted on REASSERT_S, but ONLY when it is non-idle. General
        mode doesn't decay on its own, so re-poking it on a timer would blindly overwrite a mode
        the owner set by hand in the inverter's own app.
      - A same-slot, same-action retarget smaller than LIVE_LOAD_DEADBAND_W waits for the next
        reassert. Live-load tracking moves the bucketed power on almost every iteration (first
        night on the reference install: a write every ~81 s) and chasing ±100-200 W of ordinary
        load noise buys nothing. A real event (a heat pump starting: thousands of W) clears the
        deadband immediately, so reaction latency to the events that tracking exists for is
        unaffected. The caller keeps the APPLIED power in last_target while suppressing, so slow
        creep accumulates against it and still applies once it sums past the band.
    """
    small_power_move = (
        last_target is not None
        and target[:2] == last_target[:2]
        and effective_action not in AUTO_MODE_ACTIONS
        and abs(effective_power - last_target[2]) < LIVE_LOAD_DEADBAND_W
    )
    return (target != last_target and not small_power_move) or (
        due_for_reassert and effective_action not in AUTO_MODE_ACTIONS
    )


# Outcomes after which the inverter is NOT at `target` — the apply failed and the loop either
# reverted to auto or could not confirm what state it left behind. Recording `target` for these
# would tell needs_apply() the target is already satisfied.
_UNAPPLIED_OUTCOMES = ("error_reverted", "error_revert_failed")


def next_last_target(outcome: str, target):
    """What to record as the last-applied target, given how the apply actually turned out.

    `last_target` means "what the inverter is currently set to", and needs_apply() reads it that
    way. So it may only be recorded when the apply really landed.

    Both error outcomes therefore record None, which makes the next tick retry:
      - error_revert_failed: the revert failed too, so the inverter may still be running the
        PREVIOUS slot's forced setpoint. Recording an unchanged idle target here would leave that
        stale setpoint running until the next slot boundary — or forever when slot_time is None.
      - error_reverted: the fail-safe revert SUCCEEDED, so the inverter is in auto — which is
        precisely why `target` is the wrong thing to record. This path used to fall through to the
        success branch, and the bug is worth describing because it is invisible until the error
        rate rises: the loop believed a forced target was live while the inverter sat in auto, and
        since needs_apply() only re-asserts an unchanged non-idle target on REASSERT_S, recovery
        waited the FULL reassert interval. Measured on the reference deployment during a period of
        Modbus link degradation: error_reverted rows recovered in 294-309 s while
        error_revert_failed rows recovered on the next tick at 16-21 s — the milder failure
        recovering slower than the worse one. Both now retry on the next tick.

    The SKIP outcomes deliberately keep `target` and must not be added here. skipped_divergence
    and skipped_solar_shortfall are not failures: the guard chose auto on purpose and has already
    asked for a fresh plan (maybe_request_replan), so retrying every tick would just re-trip the
    same guard and log a row every LOOP_INTERVAL_S. They wait for a changed target — a new plan,
    or solar recovering — which is the intended behaviour.

    NOTE the cost of retrying on the next tick during a SUSTAINED outage: one control_actions row
    per LOOP_INTERVAL_S rather than per REASSERT_S. Accepted because that is already
    error_revert_failed's behaviour, and because a transient Modbus blip typically clears on the
    very next tick. healthcheck.py's alert de-duplication is what keeps a long outage from
    becoming a push storm.
    """
    return None if outcome in _UNAPPLIED_OUTCOMES else target


def check_soc_divergence(inv: Inverter, expected_soc_kwh: float, slot_time, action: str,
                          numbers: dict):
    """Compare live SoC against the plan's expectation for THIS MOMENT; returns (skip, detail).

    Records the drift figures in `numbers` in place on EVERY charge/discharge decision, not just
    ones that trip SOC_DIVERGENCE_KWH — that everyday distribution is what eventually lets the
    threshold be tuned from real control_actions data rather than a guess. decide()'s docstring
    names main() as the writer of these two keys; this is that writer.

    Two thresholds fire here, deliberately different: REPLAN_DRIFT_KWH (tighter) just ASKS for a
    fresh plan, so that by the time drift would reach SOC_DIVERGENCE_KWH a live-anchored plan
    usually already exists; SOC_DIVERGENCE_KWH (wider) is the one that actually refuses to force
    a power target computed from a stale baseline.
    """
    actual_soc_kwh = inv.soc_pct() / 100 * BATTERY_KWH
    drift = abs(actual_soc_kwh - expected_soc_kwh)
    detail = (f"expected {expected_soc_kwh:.2f} kWh, actual "
              f"{actual_soc_kwh:.2f} kWh, drift {drift:.2f} kWh")
    numbers["soc_drift_kwh"] = round(drift, 3)
    numbers["soc_drift_limit_kwh"] = SOC_DIVERGENCE_KWH
    if abs(drift) > REPLAN_DRIFT_KWH:
        maybe_request_replan("drift")
    if drift > SOC_DIVERGENCE_KWH:
        log.warning(
            "slot=%s action=%s planned from %.2f kWh but actual is %.2f kWh "
            "(drift %.2f kWh > %.2f kWh) — plan is stale, falling back to "
            "auto instead of forcing a power target computed from the wrong "
            "starting point", slot_time, action, expected_soc_kwh,
            actual_soc_kwh, drift, SOC_DIVERGENCE_KWH,
        )
        return True, detail
    return False, detail


def apply_decision(con: sqlite3.Connection, slot_time, action: str, power_w: int,
                    expected_soc_kwh, solar_skipped_now: bool, detail: str, numbers: dict,
                    loop_in_auto: bool):
    """Run the guards, write the register, log the control_actions row. Returns
    (outcome, loop_in_auto).

    Never raises: an apply failure reverts to auto as its own fail-safe and is reported through
    `outcome`, because the caller's own error path is for a failed DECISION, not a failed apply.
    Ordering inside the failure path matters and is load-bearing — revert FIRST, log second, so
    a telemetry.db write error (shared WAL, contention is realistic) can never skip the revert.
    """
    inv = None  # opened lazily — an idle→idle slot boundary needs no connection
    applied_action, applied_power = action, power_w
    outcome = "applied"
    try:
        if solar_skipped_now:
            # Live solar can't fund this charge the way the plan assumed — forcing it would buy
            # the difference from the grid at full price. Auto still charges from whatever
            # surplus actually exists, so skipping wastes no real solar.
            log.warning("slot=%s planned charge can't be solar-funded as "
                        "planned (%s) — falling back to auto instead of "
                        "buying the difference", slot_time, detail)
            applied_action, applied_power = "idle", 0
            outcome = "skipped_solar_shortfall"
            maybe_request_replan("solar_shortfall")
        elif action != "idle" and expected_soc_kwh is not None:
            inv = Inverter()
            # Appended to the funding detail (charge slots) rather than replacing it, so one
            # row carries both guards.
            skip, soc_detail = check_soc_divergence(inv, expected_soc_kwh, slot_time, action, numbers)
            detail = f"{detail}; {soc_detail}" if detail else soc_detail
            if skip:
                applied_action, applied_power = "idle", 0
                outcome = "skipped_divergence"
                maybe_request_replan("divergence_skip")
        # Never stomp an owner-set mode: when the loop's own last write already left the
        # inverter in auto, an idle decision (planned, or a guard demotion above) needs no
        # register write. The row below is STILL logged — it carries the skip outcomes, and
        # armed-coverage measurement reads row cadence as "loop alive" (silence >
        # ARMED_SEGMENT_CAP_MS counts as down — lib/oracle.ts).
        if not (applied_action in AUTO_MODE_ACTIONS and loop_in_auto):
            if inv is None:
                inv = Inverter()
            apply_target(inv, applied_action, applied_power)
        loop_in_auto = applied_action in AUTO_MODE_ACTIONS
        # A failed telemetry write here must not be treated as a failed apply: that used to
        # revert a setpoint that was applied fine, costing a flash write.
        try:
            log_action(con, slot_time, applied_action, applied_power, outcome, detail, detail_json=numbers)
        except Exception as exc_log:  # noqa: BLE001
            log.error("log_action failed after a successful apply: %s", exc_log)
        log.info("slot=%s action=%s power=%dW armed=%s -> %s%s",
                  slot_time, applied_action, applied_power, ARMED, outcome,
                  f" ({detail})" if detail else "")
    except Exception as exc:  # noqa: BLE001
        log.error("apply failed for slot=%s action=%s power=%dW: %s — "
                  "falling back to auto", slot_time, applied_action, applied_power, exc)
        try:
            if inv is None:
                inv = Inverter()
            return_to_auto(inv)
            outcome, detail = "error_reverted", str(exc)
            loop_in_auto = True
        except Exception as exc2:  # noqa: BLE001
            log.error("fail-safe return_to_auto also failed: %s", exc2)
            outcome, detail = "error_revert_failed", f"{exc} | revert also failed: {exc2}"
            loop_in_auto = False  # inverter state unconfirmed — next idle must write
        try:
            log_action(con, slot_time, applied_action, applied_power, outcome, detail, detail_json=numbers)
        except Exception as exc3:  # noqa: BLE001
            log.error("log_action failed after apply error: %s", exc3)
    finally:
        if inv is not None:
            inv.close()
    return outcome, loop_in_auto


def main() -> None:
    global _mode_write_source
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    con = init_db(DB_PATH)
    # Every real 50000 write lands in mode_writes, tagged with what the loop was doing.
    inverter_control.MODE_WRITE_HOOK = lambda mode: record_mode_write(con, mode, _mode_write_source)
    log.info("Dispatch loop starting. ARMED=%s HOLD=%s FOLLOW=%s EMULATION=%s gap<=%.0fmin "
             "budget=%d/day interval=%ds reassert=%ds", ARMED, HOLD_ENABLED, DISCHARGE_FOLLOW,
             AUTO_EMULATION, EMULATE_GAP_MAX_MIN, MODE_WRITE_BUDGET, LOOP_INTERVAL_S, REASSERT_S)
    if not ARMED:
        log.warning("Running DISARMED — decisions are computed and logged to "
                     "control_actions, but no register is actually written. "
                     "Safe for shadow-mode validation against the live plan.")

    last_target = None  # (slot_time, effective_action, effective_power) — post-guard, as applied
    # True when the loop's own last confirmed write/revert left the inverter in auto (or an
    # idle decision needed no write because of this flag). Gates idle register writes: an
    # idle decision while this is True logs its control_actions row but writes nothing, so
    # a mode the owner set by hand is never stomped by idle slot boundaries. Starts False
    # (inverter state unknown) so the first idle decision after a restart still writes auto
    # once — that's the self-heal for a setpoint a crashed prior instance left forced.
    loop_in_auto = False
    last_write_monotonic = 0.0
    # Set the moment decide() fails and we've reverted for it; cleared the moment decide()
    # succeeds again. Without this, a PERSISTENT decide() failure (e.g. a corrupt
    # dispatch_json row that never gets fixed) would call revert_best_effort() — and thus
    # write registers — on every single 60s tick forever, which once armed means repeatedly
    # stomping any mode the owner set by hand via the inverter's own app. One revert per
    # failure streak is enough; the fail-safe state doesn't need re-asserting on a timer any
    # more than a normal idle slot does (see the reassert comment below). handle_decide_failure
    # keeps the streak state: count, reverted (only once a revert really succeeded), alerted.
    decide_failure: dict = {}
    disarmed_check: dict = {"prev_armed": last_logged_armed(con)}
    stop = {"flag": False}

    def _request_shutdown(*_args):
        stop["flag"] = True

    signal.signal(signal.SIGTERM, _request_shutdown)
    signal.signal(signal.SIGINT, _request_shutdown)

    while not stop["flag"]:
        iteration_now = datetime.now(UTC)
        refresh_full_charge_due(con, iteration_now)
        if not ARMED:
            ensure_general_while_disarmed(disarmed_check)
        try:
            slot_time, action, power_w, expected_soc_kwh, solar_skip, detail, numbers = decide(con, iteration_now)
            # decide() just succeeded — any prior failure streak is over. Reset last_target
            # to None too, matching the restart self-heal behaviour: the failure streak's
            # revert already forced auto, so whatever decide() computes now (even if it's the
            # exact same target as before the streak) must still be applied, not skipped
            # because it happens to equal a last_target from before the forced revert.
            if decide_failure:
                decide_failure = {}
                last_target = None
            effective_action, effective_power, solar_skipped_now = effective_target(
                action, power_w, solar_skip)
            # Mode-write budget (see AUTO_EMULATION). in_ems: the loop itself left the inverter
            # in EMS, so an auto-bound tick would cost a 50000 write. A bug here must degrade to
            # the pre-2026-11-04 behaviour (plain auto), never into the decide-failure path.
            in_ems = (not loop_in_auto and last_target is not None
                      and last_target[1] not in AUTO_MODE_ACTIONS)
            try:
                writes_today = mode_writes_today(con, iteration_now)
                effective_action, effective_power, why_emulation = resolve_emulation(
                    effective_action, effective_power, in_ems, numbers, writes_today,
                    read_live_reading(iteration_now), read_live_soc_pct(iteration_now))
                if effective_action == "emulate":
                    action, power_w = "emulate", effective_power
                    expected_soc_kwh, solar_skipped_now = None, False
                if why_emulation:
                    detail = f"{detail}; {why_emulation}" if detail else why_emulation
                if (loop_in_auto and effective_action not in AUTO_MODE_ACTIONS
                        and MODE_WRITE_BUDGET_SCOPE == "all"
                        and 0 < MODE_WRITE_BUDGET <= writes_today):
                    numbers["over_budget"] = 1  # entering EMS anyway: see AUTO_EMULATION
            except Exception as exc:  # noqa: BLE001
                log.warning("mode-write budget step failed (%s) — plain behaviour this tick", exc)
            target = (slot_time, effective_action, effective_power)
            due_for_reassert = (time.monotonic() - last_write_monotonic) >= REASSERT_S

            if needs_apply(target, last_target, effective_action, effective_power, due_for_reassert):
                _mode_write_source = f"apply:{effective_action}"
                outcome, loop_in_auto = apply_decision(
                    con, slot_time, action, power_w, expected_soc_kwh, solar_skipped_now,
                    detail, numbers, loop_in_auto)
                # Only record the target when the inverter is actually AT it — see
                # next_last_target() for why both error outcomes (not just the failed revert)
                # must leave it unset so the next tick retries.
                last_target = next_last_target(outcome, target)
                last_write_monotonic = time.monotonic()
        except Exception as exc:  # noqa: BLE001
            # decide() itself failed (e.g. a corrupt dispatch_json row) — we don't know
            # the intended action, but we must not leave a previous slot's forced setpoint
            # running indefinitely just because this iteration couldn't compute a new one.
            # Revert until one revert succeeds, then stop — see handle_decide_failure and decide_failure's
            # definition above for why a persistent failure must not re-revert every tick.
            handle_decide_failure(decide_failure, exc)

        # Always touched, success or failure — see write_heartbeat's docstring.
        write_heartbeat(datetime.now(UTC))

        for _ in range(LOOP_INTERVAL_S):
            if stop["flag"]:
                break
            time.sleep(1)

    log.info("Shutting down — reverting to auto.")
    _mode_write_source = "revert:shutdown"
    revert_best_effort()


if __name__ == "__main__":
    main()
