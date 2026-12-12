#!/usr/bin/env python3
"""
Solinteg system healthcheck: periodic sweep of telemetry.db for signs the pipeline has
degraded, with push alerts via notify.py.

Distinct from watchdog.py (which ONLY guards against a stuck armed setpoint and is kept
deliberately minimal): this covers the rest of "is the system actually working" — poller/
weather staleness, a missing daily price/battery plan, and dispatch errors. None of these
need an inverter-safety response, just your attention; see watchdog.py for the one that does.

Run as a one-shot systemd timer (deploy/solinteg-healthcheck.timer), a few minutes' interval.

Alerts are de-duplicated via a small state file. An issue alerts when it is new, when its
CLASSIFICATION changes (a check's optional 5th tuple element, defaulting to its severity — see
should_alert()), or when HEALTHCHECK_ALERT_COOLDOWN_S has passed and it is still unresolved.
It is declared resolved, with a ✅ notice, only after HEALTHCHECK_RESOLVE_QUIET_S with no
recurrence. One-shot notices (state keys prefixed "oneshot:") are different: sent exactly once
ever, never repeated, never "resolved" — for milestones rather than problems. Keys prefixed
"probe:" are neither: they are a check's own bookkeeping (see check_weather_fallback_dead).

These rules were rewritten after the simpler ones behaved badly on an INTERMITTENT fault, which
is worth knowing if you are tempted to simplify them back. Resolving after a single clean run
deleted the state entry, so the next occurrence took the "new" path and pushed again: a flapping
hardware fault (a degrading Modbus link, recurring every few hours) cost an alert plus a
"resolved" notice every single time, and the multi-hour cooldown never engaged at all. The two
fixes are symmetric — hold the entry through a quiet period so a recurrence is recognised as the
same standing issue, and compare classification rather than mere presence so an alert still fires
the moment the KIND of failure changes.

Environment (beyond notify.py's own NTFY_*):
  TELEMETRY_DB_PATH             SQLite path (default /opt/solinteg/telemetry.db)
  HEALTHCHECK_STATE_PATH        dedup state (default /opt/solinteg/healthcheck-state.json)
  HEALTHCHECK_ALERT_COOLDOWN_S  minimum time between repeat alerts for the same issue
                                (default 14400 = 4 h)
  HEALTHCHECK_RESOLVE_QUIET_S   how long an issue must be absent before it is declared resolved
                                (default 10800 = 3 h) — set well above the recurrence gap of a
                                flapping fault, else each blip reads as a brand-new issue
  PLAN_GRACE_AFTER_MIDNIGHT_S   suppress the "no prices/plan today" checks this long after
                                Stockholm midnight (default 1800) — the rows only exist once
                                the first post-midnight render lands (solinteg-telemetry.timer
                                runs a few minutes past midnight for exactly this)
  WEATHER_FALLBACK_PROBE_INTERVAL_H
                                how often to actively exercise the second weather tier while it
                                is believed healthy (default 24; 0 disables the probe — set that
                                if SOLAR_FORECAST_MODEL is not 'metno_nordic', since the tier
                                does not exist then). Each probe costs thredds.met.no a live
                                NetCDF subset, so this is a daily liveness check, not a health
                                metric to sample tightly.
  WEATHER_FALLBACK_PROBE_RETRY_INTERVAL_H
                                how often to re-probe while the LAST probe failed (default 2).
                                Deliberately shorter than WEATHER_FALLBACK_PROBE_INTERVAL_H and
                                than HEALTHCHECK_ALERT_COOLDOWN_S: most failures here are met.no
                                having a slow moment, not a real outage, so a transient miss
                                should get a fresh chance to clear itself before the next repeat
                                push goes out, not wait a full day for it. A verdict that stays
                                failed across several retries still alerts every cooldown, same
                                as before.
  WEATHER_FALLBACK_URL          the probe endpoint (default
                                http://localhost:3000/api/weather-fallback-check)
  WEATHER_FALLBACK_TIMEOUT_S    probe timeout (default 120 — the route's own worst case is
                                RUN_LOOKBACK_ATTEMPTS x THREDDS_FETCH_TIMEOUT_MS = 100 s)
  ORACLE_REVIEW_MIN_DAYS        one-shot: send a single "oracle-review data is ready" notice
                                once this many status='ok' oracle_daily rows exist
                                (default 16; 0 disables)
  PROBE_READY_MIN_PV_W          daily notice: live conditions suit
                                scripts/tools/probe_50209_pv_only.py right now. The value is
                                the PV floor in W. **Default 0 = OFF** — this is opt-in,
                                since it is a "go run this probe" nag and most installs never
                                need to. Set e.g. 3000 to enable. See probe_conditions_ready()
                                for what the other thresholds mean and when it is worth it.
  PROBE_READY_WINDOW_S          how far back the conditions window looks (default 600)
  PROBE_READY_MAX_PV_SWING      max (pv_max-pv_min)/pv_max across the window (default 0.25)
  PROBE_READY_MIN_SURPLUS_W     min avg(pv) - avg(house_load) (default 2000)
  PROBE_READY_MAX_SOC_PCT       max current SoC, so the charge has headroom (default 85)
  PROBE_READY_MIN_SAMPLES       min readings in the window to trust min/max (default 30)
  POLLER_STALE_S                readings table max age before flagging (default 300 — 10x
                                the poller's 30 s interval)
  WEATHER_STALE_S               weather table max age (last row WITH a temperature) before
                                flagging (default 43200 = 12 h). The
                                station drives no dispatch decision, only the load forecast's
                                14-day cold-snap scaling and offline analyses, so only a
                                long outage is worth a push. Re-pushes weekly, not every 4 h
                                (ALERT_COOLDOWN_BY_KEY).
  CONTROL_ERROR_WINDOW_S        how far back to look for error_reverted/error_revert_failed
                                rows (default 900)
  DISK_FREE_MIN_PCT            minimum free space on / before alerting (default 10) - a full
                                disk breaks telemetry writes and the nightly backup alike
  SOLAR_CACHE_WRITE_LAG_MAX_S  how far solar-forecast-cache.json's fetchedAt may lag a run that
                                just used a live forecast before the WRITE path (not just the
                                fallback chain) counts as broken (default 7200 = 2h). See
                                check_solar_cache_write_broken.
  SOC_COLLAPSE_WINDOW_S        check_soc_collapse look-back (default 3600)
  SOC_COLLAPSE_SPAN_S          span a drop is measured over (default 120)
  SOC_COLLAPSE_DROP_PCT        drop in SoC points within that span that counts as a BMS
                                re-scale (default 4; size it against your battery, see the check)
  SOC_COLLAPSE_FLOOR_PCT       SoC below which the battery is clearly under its floor
                                (default SOLINTEG_SOC_FLOOR_PCT - 3)
  SOLINTEG_MODE_WRITE_BUDGET   check_mode_write_budget: once-a-day notice when the working mode
                               (50000, flash) changes more often than this today (default 10;
                               0 = off). Only while SOLINTEG_AUTO_EMULATION=1, as in the loop
  SOLINTEG_MODE_WRITE_BUDGET_SCOPE  "general" (default): count only changes INTO General; "all"
  INVERTER_DHCP_UNIT           systemd unit serving the inverter's DHCP lease, if you run one
                                (e.g. dnsmasq on the isolated link in deploy/network-isolation/).
                                Default empty = check_inverter_dhcp off
  SOLINTEG_HOST                the inverter's IP (from solinteg.env), used only to read its ARP
                                entry for the poller_stale diagnosis
"""
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

# Sibling modules (scripts/services/) — script dir is sys.path[0].
import common
import notify

log = logging.getLogger("solinteg.healthcheck")

DB_PATH = os.environ.get("TELEMETRY_DB_PATH", "/opt/solinteg/telemetry.db")
STATE_PATH = os.environ.get("HEALTHCHECK_STATE_PATH", "/opt/solinteg/healthcheck-state.json")
ALERT_COOLDOWN_S = int(os.environ.get("HEALTHCHECK_ALERT_COOLDOWN_S", "14400"))
# Per-key re-push interval for issues that cost nothing urgent. weather_stale: a multi-day
# station outage would otherwise re-push every 4 h while affecting no dispatch decision.
ALERT_COOLDOWN_BY_KEY = {"weather_stale": 7 * 86400}
# How long an issue must stay ABSENT before it counts as resolved. Must be comfortably longer
# than the gap between recurrences of a flapping fault, or the state entry gets dropped between
# blips and every blip reads as a brand-new issue (see the resolve sweep in main()). The default
# is sized against a fault recurring every few hours; a fault quieter than this is genuinely
# worth an all-clear.
RESOLVE_QUIET_S = int(os.environ.get("HEALTHCHECK_RESOLVE_QUIET_S", "10800"))
POLLER_STALE_S = int(os.environ.get("POLLER_STALE_S", "300"))
WEATHER_STALE_S = int(os.environ.get("WEATHER_STALE_S", "43200"))
CONTROL_ERROR_WINDOW_S = int(os.environ.get("CONTROL_ERROR_WINDOW_S", "900"))
# Second-weather-tier liveness probe (check_weather_fallback_dead). Daily, not tighter: the rot
# it catches lasts weeks, while each probe makes thredds.met.no subset a multi-GB NetCDF
# server-side, and MET Norway's terms ask clients to be gentle.
WEATHER_FALLBACK_PROBE_INTERVAL_H = float(os.environ.get("WEATHER_FALLBACK_PROBE_INTERVAL_H", "24"))
# Faster cadence used only while the last probe FAILED — see weather_fallback_probe_due(). Kept
# under ALERT_COOLDOWN_S (4h default) on purpose, so a transient miss gets re-tested and has a
# chance to clear before the next repeat push, rather than nagging on a verdict that is already
# stale by the time it re-fires.
WEATHER_FALLBACK_PROBE_RETRY_INTERVAL_H = float(
    os.environ.get("WEATHER_FALLBACK_PROBE_RETRY_INTERVAL_H", "2"))
WEATHER_FALLBACK_URL = os.environ.get(
    "WEATHER_FALLBACK_URL", "http://localhost:3000/api/weather-fallback-check")
WEATHER_FALLBACK_TIMEOUT_S = float(os.environ.get("WEATHER_FALLBACK_TIMEOUT_S", "120"))
DISK_FREE_MIN_PCT = float(os.environ.get("DISK_FREE_MIN_PCT", "10"))
PLAN_GRACE_AFTER_MIDNIGHT_S = int(os.environ.get("PLAN_GRACE_AFTER_MIDNIGHT_S", "1800"))
# How far into the plan's own horizon to judge the solar source. Slots past the weather
# horizon are legitimately climatological, so only the near term says anything about health.
# 24 slots = 6 h.
SOLAR_SOURCE_LOOKAHEAD_SLOTS = int(os.environ.get("SOLAR_SOURCE_LOOKAHEAD_SLOTS", "24"))
# Only judge a run that is actually current; an old one means a different check's problem.
# Newest plan older than this = the web app/timers have stopped producing plans. dispatch_loop
# idles on a plan older than DISPATCH_MAX_PLAN_AGE_S (45 min); this alerts a little later.
PLAN_STALE_ALERT_S = int(os.environ.get("PLAN_STALE_ALERT_S", "3600"))
SOLAR_SOURCE_MAX_RUN_AGE_S = int(os.environ.get("SOLAR_SOURCE_MAX_RUN_AGE_S", "3600"))
# Mirrors lib/solar-forecast-cache.ts's own CACHE_PATH default — same file, read from the other
# side. healthcheck.py runs as the app's own service user, so this needs no elevated access.
SOLAR_FORECAST_CACHE_PATH = os.environ.get(
    "SOLAR_FORECAST_CACHE_PATH", "/opt/solinteg/solar-forecast-cache.json")
# How far the persisted-forecast tier's fetchedAt may lag a run that just used a live forecast
# before the WRITE path itself counts as broken, not merely between renders. Wide enough that
# a normal plan-refresh cadence is nowhere near it; tight enough to catch the fault in a couple
# of hours rather than waiting out the full SOLAR_FORECAST_CACHE_MAX_AGE_H (default 8h) before
# anything downstream would even notice the file was stale.
SOLAR_CACHE_WRITE_LAG_MAX_S = int(os.environ.get("SOLAR_CACHE_WRITE_LAG_MAX_S", "7200"))
INVERTER_DHCP_UNIT = os.environ.get("INVERTER_DHCP_UNIT", "")
INVERTER_HOST = os.environ.get("SOLINTEG_HOST", "")
ARP_TABLE_PATH = Path("/proc/net/arp")
# check_meter_phase_dead: look-back window, the flow another phase must carry for a sample to
# count, and the share of those samples a phase must read EXACTLY 0 to be called dead...
METER_PHASE_WINDOW_S = int(os.environ.get("METER_PHASE_WINDOW_S", "21600"))
METER_PHASE_BUSY_W = int(os.environ.get("METER_PHASE_BUSY_W", "100"))
METER_PHASE_DEAD_SHARE = float(os.environ.get("METER_PHASE_DEAD_SHARE", "0.95"))
# ...and the fewest qualifying samples it will judge on (180 = one hour at a 20 s poll), so a
# window that is mostly empty (just after a poller restart, or the deploy that adds the columns)
# can't page on a handful of rows.
METER_PHASE_MIN_SAMPLES = int(os.environ.get("METER_PHASE_MIN_SAMPLES", "180"))
# check_soc_collapse: look-back window, the drop (percentage points) below the highest SoC of
# the preceding SOC_COLLAPSE_SPAN_S that counts as a collapse, and the absolute SoC below which
# the battery is under its floor by more than drift (default: 3 points under the inverter_control
# floor, SOLINTEG_SOC_FLOOR_PCT). See the check's docstring for how to size the drop.
SOC_COLLAPSE_WINDOW_S = int(os.environ.get("SOC_COLLAPSE_WINDOW_S", "3600"))
SOC_COLLAPSE_SPAN_S = int(os.environ.get("SOC_COLLAPSE_SPAN_S", "120"))
SOC_COLLAPSE_DROP_PCT = float(os.environ.get("SOC_COLLAPSE_DROP_PCT", "4"))
SOC_COLLAPSE_FLOOR_PCT = float(os.environ.get(
    "SOC_COLLAPSE_FLOOR_PCT", str(float(os.environ.get("SOLINTEG_SOC_FLOOR_PCT", "8")) - 3)))
# check_mode_write_budget: same env vars and defaults as dispatch_loop.py's budget. Only alerts
# once emulation executes ("1"): in "shadow"/"0" the loop still switches modes freely by design,
# and a daily push about it would be noise.
MODE_WRITE_BUDGET = int(os.environ.get("SOLINTEG_MODE_WRITE_BUDGET", "10"))
AUTO_EMULATION = os.environ.get("SOLINTEG_AUTO_EMULATION", "shadow")
# "general": count only changes INTO General (0x101); EMS-mode values (0x301-0x303) are not
# stored in flash (Solinteg support). "all": every change. Same as dispatch_loop's scope.
MODE_WRITE_BUDGET_SCOPE = os.environ.get("SOLINTEG_MODE_WRITE_BUDGET_SCOPE", "general")
ORACLE_REVIEW_MIN_DAYS = int(os.environ.get("ORACLE_REVIEW_MIN_DAYS", "16"))
# Default 0 = OFF, deliberately: this is a "go run this probe" nag, and the question it scouts
# for has already been answered once on the reference deployment (see MODBUS.md). Opt in by
# setting a PV floor in W if you want to verify the register behaviour on your OWN unit.
PROBE_READY_MIN_PV_W = float(os.environ.get("PROBE_READY_MIN_PV_W", "0"))
PROBE_READY_WINDOW_S = int(os.environ.get("PROBE_READY_WINDOW_S", "600"))
PROBE_READY_MAX_PV_SWING = float(os.environ.get("PROBE_READY_MAX_PV_SWING", "0.25"))
PROBE_READY_MIN_SURPLUS_W = float(os.environ.get("PROBE_READY_MIN_SURPLUS_W", "2000"))
PROBE_READY_MAX_SOC_PCT = float(os.environ.get("PROBE_READY_MAX_SOC_PCT", "85"))
# Enough samples in the window to trust min/max. A 10 s poller fills a 600 s window with 60 —
# require half, so a briefly degraded poller can't produce a confident verdict from four rows.
PROBE_READY_MIN_SAMPLES = int(os.environ.get("PROBE_READY_MIN_SAMPLES", "30"))

# State keys with this prefix are one-shot notices: sent once, then remembered forever —
# excluded from both the cooldown re-alert path and the "resolved" sweep in main().
ONESHOT_PREFIX = "oneshot:"

# State keys with this prefix are a check's own bookkeeping, not an issue: no last_seen, no
# alert history, and MUST survive the resolve sweep (which would otherwise delete them as
# malformed entries — and a deleted entry here means a rate limiter that resets every 5 min).
PROBE_PREFIX = "probe:"

UTC = timezone.utc
STOCKHOLM = ZoneInfo("Europe/Stockholm")


def stockholm_date(now: datetime) -> str:
    return now.astimezone(STOCKHOLM).strftime("%Y-%m-%d")


def safe_scalar(con: sqlite3.Connection, sql: str, params=()):
    """First column of the first row, or None on no rows OR any query error — a table that
    doesn't exist yet (a service that has never started successfully never creates it) is
    treated the same as 'no data', not a healthcheck crash."""
    try:
        row = con.execute(sql, params).fetchone()
        return row[0] if row else None
    except sqlite3.Error:
        return None


def safe_row(con: sqlite3.Connection, sql: str, params=()):
    """The whole first row, or None on no rows OR any query error — safe_scalar's sibling for
    checks that need more than one column and must not crash on a not-yet-created table."""
    try:
        return con.execute(sql, params).fetchone()
    except sqlite3.Error:
        return None


def check_poller_stale(con: sqlite3.Connection, now: datetime):
    latest = safe_scalar(con, "SELECT MAX(timestamp) FROM readings")
    if latest is None:
        return ("poller_no_data", notify.PRIORITY_HIGH, "Solinteg: no inverter readings yet",
                "The readings table is empty — has solinteg-poller ever run successfully?")
    age = (now - datetime.fromisoformat(latest)).total_seconds()
    if age > POLLER_STALE_S:
        return ("poller_stale", notify.PRIORITY_HIGH, "Solinteg: inverter poller looks dead",
                f"Last reading was {age:.0f}s ago (expected every 30s). "
                f"{inverter_link_hint()}")
    return None


def inverter_link_hint(host: str = INVERTER_HOST, arp_path: Path = ARP_TABLE_PATH,
                       dhcp_unit: str = INVERTER_DHCP_UNIT) -> str:
    """Where to look first when readings stop: the network or the poller. Reads the kernel's ARP
    entry for the inverter, which the poller's own connect attempts keep fresh, so this sends no
    traffic. Not a ping: the sandboxed unit (NoNewPrivileges) can't ping on a default Ubuntu
    box. Not a TCP probe of :502 either: the dongle takes one Modbus connection at a time. On the
    reference deployment the old "check solinteg-poller" message pointed the wrong way for 4 h
    while the real fault was the DHCP server not handing the dongle a lease."""
    generic = "Check solinteg-poller on the NUC."
    if not host:
        return generic
    try:
        lines = arp_path.read_text().splitlines()[1:]
    except OSError:
        return generic
    for line in lines:
        fields = line.split()
        if len(fields) >= 4 and fields[0] == host:
            # Flags 0x2 = ATF_COM, a resolved entry; anything else is incomplete or failed.
            if int(fields[2], 16) & 0x2:
                return (f"The inverter ({host}) is on the link (ARP resolved), so look at "
                        f"solinteg-poller / the Modbus side.")
            break
    first = (f"`systemctl status {dhcp_unit}` (it hands the dongle its lease)" if dhcp_unit
             else "its DHCP lease on your router")
    return (f"The inverter ({host}) is NOT on the link (no resolved ARP entry): check {first}, "
            f"then the cable and the dongle, before the poller.")


def check_inverter_dhcp(unit: str = INVERTER_DHCP_UNIT):
    """The DHCP server for the inverter's link is not running. Opt-in (INVERTER_DHCP_UNIT), for
    setups where this box serves the lease, like deploy/network-isolation/. HIGH: the dongle is
    DHCP-only, so the link dies at its next lease renewal or reboot, taking Modbus and all
    control with it. On the reference deployment a package (ubuntu-fan, pulled in by docker.io)
    added a dnsmasq.d file with `bind-interfaces`, which conflicts with `bind-dynamic`; the
    running dnsmasq didn't care, and the next reboot left it failed. Alerting on the unit's
    state catches that before the lease expires, not after."""
    if not unit:
        return None
    try:
        result = subprocess.run(["systemctl", "is-active", unit],
                                capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None  # no systemd here (dev box, tests): not this check's question
    state = result.stdout.strip() or "unknown"
    if state == "active":
        return None
    return ("inverter_dhcp_down", notify.PRIORITY_HIGH,
            f"Solinteg: inverter DHCP ({unit}) is down",
            f"{unit} is '{state}'. The inverter dongle gets its address from it, so Modbus "
            f"stops at the next lease renewal or dongle reboot if it isn't already. On the NUC: "
            f"`journalctl -u {unit} -b` for the reason (one known cause: a conflicting "
            f"bind-interfaces in /etc/dnsmasq.d/), fix it, then `sudo systemctl restart {unit}`.",
            state)


def check_weather_stale(con: sqlite3.Connection, now: datetime):
    # Keyed on the last row WITH a value, not the last row: the Ecowitt cloud has been seen
    # posting fresh observation times with every field NaN (stored NULL) for hours, which a plain
    # MAX(timestamp) would count as recovered.
    latest = safe_scalar(con, "SELECT MAX(timestamp) FROM weather WHERE temp_c IS NOT NULL")
    if latest is None:
        if safe_scalar(con, "SELECT MAX(timestamp) FROM weather") is not None:
            return ("weather_stale", notify.PRIORITY_LOW, "Solinteg: weather data is stale",
                    "The weather table has rows but none with a temperature. Check the Ecowitt "
                    "outdoor sensor and solinteg-weather.")
        return ("weather_no_data", notify.PRIORITY_LOW, "Solinteg: no weather data yet",
                "The weather table is empty — has solinteg-weather ever run successfully?")
    age = (now - datetime.fromisoformat(latest)).total_seconds()
    if age > WEATHER_STALE_S:
        return ("weather_stale", notify.PRIORITY_LOW, "Solinteg: weather data is stale",
                f"No weather station reading for {age / 3600:.1f} h. Battery planning is "
                f"unaffected (it uses the Open-Meteo forecast); only the load forecast's "
                f"cold-snap scaling, a 14-day station mean, has a gap. Check the Ecowitt "
                f"outdoor sensor's batteries/range. Repeats weekly while it lasts.")
    return None


def check_solar_source_degraded(con: sqlite3.Connection, now: datetime):
    """Is the plan still being made from real weather?

    The dispatcher has three solar tiers: Open-Meteo, MET Norway's Thredds server direct (when
    SOLAR_FORECAST_MODEL is metno_nordic), and a forecast persisted from an earlier success
    (lib/solar-forecast-cache.ts). Only when all of them are unavailable does it fall back to
    seasonal-average climatology — a decades-long monthly mean.

    This check exists because that degradation is otherwise invisible. On the reference
    deployment the direct MET Norway tier turned out to have been returning 400 for weeks (raw
    brackets in the OPeNDAP query) and nothing noticed, because a fallback that only runs when
    the primary fails has no liveness signal of its own. The manual review that would have
    caught it existed, and had not been run in six weeks.

    Why climatology is worth an alert rather than a shrug: it is an AVERAGE day, and days are
    not average. Measured on that deployment over 26 late-summer days, mean daily error was
    13.3 kWh against the live forecast's 8.0 — only 1.7x worse, which is the wrong way to read
    it. On unremarkable days it was near-exact; on a heavily overcast day it said 47.3 kWh where
    10.1 arrived. About one day in six was off by 20 kWh or more, and all of those were dark
    days — exactly when a plan needs to buy overnight and hold charge instead of banking on a
    refill that never comes.

    Reported as one issue with a fingerprint, so a slide from 'stale' to 'typical' breaks
    through the cooldown instead of looking like the same ongoing problem.
    """
    row = safe_row(con, "SELECT logged_at, inputs_json FROM optimizer_runs "
                        "ORDER BY logged_at DESC LIMIT 1")
    if row is None:
        return None  # no plan at all is check_todays_plan's business, not this one
    logged_at, inputs_json = row
    try:
        age = (now - datetime.fromisoformat(logged_at)).total_seconds()
    except (TypeError, ValueError):
        return None
    if age > SOLAR_SOURCE_MAX_RUN_AGE_S:
        return None  # a stale plan is check_todays_plan's stale_plan alert; don't double-report it here
    try:
        slots = json.loads(inputs_json)[:SOLAR_SOURCE_LOOKAHEAD_SLOTS]
    except (ValueError, TypeError):
        return None
    if not slots:
        return None

    sources = [s.get("solarSource") for s in slots if isinstance(s, dict)]
    if not sources:
        return None
    # Judge on the majority rather than any single slot: one 'typical' at the horizon edge is
    # normal bookkeeping, a near-term run made mostly of them is the dispatcher flying blind.
    typical = sources.count("typical")
    stale = sources.count("stale")
    hours = len(sources) / 4

    if typical > len(sources) / 2:
        return ("solar_source_climatology", notify.PRIORITY_HIGH,
                "Solinteg: planning from climatology, not weather",
                f"{typical}/{len(sources)} of the next {hours:.0f}h of plan slots are using the "
                f"seasonal-average solar profile — every live tier and the persisted last-good "
                f"forecast are unavailable. The plan is being made from a decades-long monthly "
                f"mean, which is near-exact on an average day and badly wrong on a dark one. "
                f"Check the web service log for 'falling back to seasonal-average'.", "typical")

    if stale > len(sources) / 2:
        return ("solar_source_climatology", notify.PRIORITY_LOW,
                "Solinteg: solar forecast is running off the persisted copy",
                f"{stale}/{len(sources)} of the next {hours:.0f}h of plan slots come from the "
                f"last-good forecast on disk — the live weather sources are down, but the saved "
                f"forecast is still fresh enough to plan on, so this is the fallback working "
                f"rather than failing. It expires (see SOLAR_FORECAST_CACHE_MAX_AGE_H), and "
                f"climatology is next. Worth a look before then.", "stale")

    return None


def check_solar_cache_write_broken(con: sqlite3.Connection, now: datetime):
    """Is the persisted-forecast tier's WRITE path actually still working?

    lib/plan.ts calls saveSolarForecast() every time a live forecast (tier 1 or 2) succeeds —
    which is most renders — so solar-forecast-cache.json's fetchedAt should track the newest
    optimizer_runs row to within one plan-refresh cycle. This exists for the same reason
    check_weather_fallback_dead does, one tier further down the same chain: the file is only
    ever READ when both live tiers are already down, which is rare, so a broken WRITE (a
    permission error, a full disk, a future refactor that stops calling saveSolarForecast) could
    sit invisible for weeks — the exact shape that let tier 2 die silently on the reference
    deployment.

    Deliberately does NOT fire just because the file is old. If both live tiers are legitimately
    down the file SHOULD stop updating (there is nothing new to persist), and
    check_solar_source_degraded's 'stale' branch already reports that correctly as the fallback
    working, not failing. This only fires when the LATEST run says a live forecast just
    succeeded (solarSource == 'forecast') but the persisted copy was not refreshed to match —
    a combination only possible if the write path itself is broken.
    """
    row = safe_row(con, "SELECT logged_at, inputs_json FROM optimizer_runs "
                        "ORDER BY logged_at DESC LIMIT 1")
    if row is None:
        return None  # no plan at all is check_todays_plan's business, not this one
    logged_at, inputs_json = row
    try:
        run_time = datetime.fromisoformat(logged_at)
        age = (now - run_time).total_seconds()
    except (TypeError, ValueError):
        return None
    if age > SOLAR_SOURCE_MAX_RUN_AGE_S:
        return None  # a stale plan is check_todays_plan's stale_plan alert; don't double-report it here
    try:
        slots = json.loads(inputs_json)[:1]
    except (ValueError, TypeError):
        return None
    if not slots or not isinstance(slots[0], dict) or slots[0].get("solarSource") != "forecast":
        return None  # only meaningful right after a live tier just succeeded

    try:
        with open(SOLAR_FORECAST_CACHE_PATH, encoding="utf-8") as f:
            snapshot = json.load(f)
        fetched_at = datetime.fromisoformat(snapshot["fetchedAt"])
        lag_s = (run_time - fetched_at).total_seconds()
    except (OSError, ValueError, KeyError, TypeError):
        return ("solar_cache_write_broken", notify.PRIORITY_LOW,
                "Solinteg: persisted-forecast safety net is not being written",
                f"The latest plan used a live solar forecast, but the persisted last-good copy "
                f"at {SOLAR_FORECAST_CACHE_PATH} is missing or unreadable. Tier 3 of the solar "
                f"fallback chain has silently lost its data — check the web service log for "
                f"'saveSolarForecast failed'.", "missing")

    if lag_s > SOLAR_CACHE_WRITE_LAG_MAX_S:
        return ("solar_cache_write_broken", notify.PRIORITY_LOW,
                "Solinteg: persisted-forecast safety net is going stale",
                f"The latest plan used a live solar forecast, but the persisted copy on disk is "
                f"{lag_s / 3600:.1f}h older than it — the write path may be broken even though "
                f"live forecasts are flowing normally. Same failure class as tier 2 dying "
                f"silently, one tier further down the chain.", "stale_write")
    return None


def probe_weather_fallback():
    """Exercise the second weather tier through the web app. -> (verdict, detail).

    Never raises. verdict is one of:
      'ok'           the tier answered with real data
      'failed'       it was exercised and could not deliver (detail says why)
      'unreachable'  the local web app never answered, so NOTHING was exercised

    The three-way split is what the rate limiter needs: 'failed' means a request did reach
    met.no and today's budget is spent, while 'unreachable' means it never left the box, so
    retrying on the next tick costs nobody anything — and a web app that is actually down is
    check_todays_plan's alert, not this one's. Reporting it here would blame the wrong
    component for a failure the tier had no part in.
    """
    req = urllib.request.Request(WEATHER_FALLBACK_URL, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=WEATHER_FALLBACK_TIMEOUT_S) as res:
            body = json.loads(res.read().decode("utf-8", "replace"))
        return "ok", f"run {body.get('run')}, {body.get('hours')} forecast hours"
    except urllib.error.HTTPError as exc:
        # The route answers 503 + {ok:false,error} when the tier itself failed. Anything else
        # is still a real finding, and 404 in particular is worth recognising: it means this
        # check is running against a web app that predates the route.
        detail = f"HTTP {exc.code}"
        try:
            detail = json.loads(exc.read().decode("utf-8", "replace")).get("error") or detail
        except (ValueError, OSError):
            pass
        return "failed", detail
    except (urllib.error.URLError, OSError) as exc:
        # URLError carries the underlying socket error in .reason; a bare OSError can also
        # reach here from the read. A timeout counts as a real probe: the route fired, so the
        # upstream request went out, and "did not answer inside the budget" is a verdict on the
        # tier. Everything else here happened before anything was sent.
        reason = getattr(exc, "reason", exc)
        if isinstance(exc, TimeoutError) or isinstance(reason, TimeoutError):
            return "failed", f"no answer within {WEATHER_FALLBACK_TIMEOUT_S:.0f}s"
        return "unreachable", f"{type(reason).__name__}: {reason}"
    except ValueError as exc:
        return "failed", f"unparseable response: {exc}"
    except Exception as exc:  # noqa: BLE001 — deliberate, see below
        # Last resort, and the one broad except in this file. Every other check reaches the
        # outside world only through safe_scalar/safe_row, which swallow their own errors,
        # because an exception escaping a check would abort main() before it sends ANY alert —
        # a broken smoke detector reads exactly like no fire. This one makes an HTTP request,
        # and urllib's error surface is not fully OSError: http.client raises
        # BadStatusLine/IncompleteRead off HTTPException, which is a plain Exception. Reported
        # rather than hidden, and it counts as a probe so an unexpected-but-persistent fault
        # cannot become a 5-minute retry loop.
        return "failed", f"unexpected {type(exc).__name__}: {exc}"


def weather_fallback_probe_due(entry: dict, now: datetime) -> bool:
    """`entry` is the verdict from the last COMPLETED probe (see check_weather_fallback_dead) —
    its own 'ok' decides which cadence applies to the NEXT one. A failed verdict switches to the
    short retry interval so a transient miss (met.no slow for one call, not actually down) gets
    re-tested — and can clear itself — well before the next alert-cooldown push would otherwise
    repeat a verdict nobody has re-checked in a day."""
    last = entry.get("last_probe")
    if not last:
        return True
    try:
        elapsed = (now - datetime.fromisoformat(last)).total_seconds()
    except (TypeError, ValueError):
        return True  # malformed timestamp — probe now and overwrite it
    interval_h = (WEATHER_FALLBACK_PROBE_RETRY_INTERVAL_H if entry.get("ok") is False
                  else WEATHER_FALLBACK_PROBE_INTERVAL_H)
    return elapsed >= interval_h * 3600


def check_weather_fallback_dead(state: dict, now: datetime):
    """Is the second weather tier alive? Asked on purpose, not only when it is needed.

    Every other check here reads telemetry that something else already produced. This one has
    to generate its own signal, because the thing it watches is only ever used when the primary
    source fails — roughly one day in ten on the reference deployment — and is therefore capable
    of being broken for weeks without a trace. That is not hypothetical: the Thredds fetch there
    was returning 400 on every run for an unknown period (raw OPeNDAP brackets), invisible until
    the one morning it was needed, and even then it degraded quietly to climatology.
    check_solar_source_degraded() only fires once ALL the live tiers are down, so it cannot see a
    single dead tier — by the time it speaks, the redundancy is already gone.

    Unlike the probe, the JUDGEMENT runs every tick, off the remembered verdict. That is
    deliberate: reporting the issue only on the ~1 run in 288 that actually probes would leave
    it absent for hours in between, the resolve sweep would declare it fixed after
    RESOLVE_QUIET_S, and the next day's probe would push it as brand new — the exact
    alert-flapping this file's dedup rules exist to prevent. Remembering the verdict makes a
    dead tier one standing issue under the normal cooldown, and it stops being reported the
    moment a probe succeeds.

    Note what this does NOT cover: if healthcheck.py itself stops running, nothing here (or
    anywhere) notices. That is true of every alert in this file, not a gap specific to the
    probe — see deploy/README.md's dead-man's switch for the box-level answer.

    Only meaningful when the Thredds tier exists at all (SOLAR_FORECAST_MODEL='metno_nordic');
    on any other model the route reports the tier as failing, so set
    WEATHER_FALLBACK_PROBE_INTERVAL_H=0 there.

    PRIORITY_LOW on purpose. The chain still has the persisted last-good forecast and then
    climatology beneath this tier, so a dead tier 2 is a loss of depth, not a live outage —
    the same reasoning as check_weather_stale.

    While the last probe failed, weather_fallback_probe_due() switches to the shorter
    WEATHER_FALLBACK_PROBE_RETRY_INTERVAL_H cadence instead of waiting out the full daily
    interval. That matters in practice: most failures here are met.no being slow on one
    particular call, not an actual outage, and without a faster retry the FIRST alert would be
    correct but every repeat until tomorrow's probe would be nagging about a verdict nobody had
    re-checked in the meantime. The retry gives a transient miss a chance to clear itself — and
    send the ✅ resolved notice — well inside one cooldown window, while a verdict that keeps
    failing on retry still alerts on the normal schedule.
    """
    if WEATHER_FALLBACK_PROBE_INTERVAL_H <= 0:
        return None

    key = PROBE_PREFIX + "weather_fallback"
    prior = state.get(key) or {}
    if weather_fallback_probe_due(prior, now):
        # Stamped BEFORE the request, not after: if this run is killed mid-flight, or the probe
        # is cut off by its own timeout, the day's budget still counts as spent. Retrying every
        # 5 minutes against a server that subsets a multi-GB NetCDF per call is the one outcome
        # worth engineering against.
        entry = dict(prior, last_probe=now.isoformat())
        state[key] = entry
        verdict, detail = probe_weather_fallback()
        if verdict == "unreachable":
            if prior:
                state[key] = prior
            else:
                state.pop(key, None)
            log.info("weather fallback probe skipped, web app unreachable: %s", detail)
        elif verdict == "ok":
            entry.update(ok=True, last_ok=now.isoformat())
            entry.pop("error", None)
            log.info("weather fallback probe ok: %s", detail)
        else:
            entry.update(ok=False, error=detail)
            log.warning("weather fallback probe failed: %s", detail)

    current = state.get(key) or {}
    if current.get("ok") is not False:
        return None

    detail = current.get("error") or "unknown error"
    last_ok = current.get("last_ok")
    worked = (f"It last answered at {last_ok}."
              if last_ok else "It has not answered once since this check was deployed.")
    if "404" in detail:
        # Worth saying out loud rather than leaving as a bare status: a 404 is the probe
        # ENDPOINT missing, not the weather tier failing, and the two want different actions.
        # The likely cause is a half-finished deploy — healthcheck.py updated, the web app not
        # rebuilt — which is a confusing thing to be woken by if the alert only says "dead".
        worked += (" A 404 is this route missing rather than the tier failing — check that the "
                   "web app was rebuilt and restarted by the last deploy.")
    return ("weather_fallback_dead", notify.PRIORITY_LOW,
            "Solinteg: the second weather source is dead",
            f"The MET Norway Thredds fallback (tier 2 of the solar/temperature chain) failed "
            f"its liveness probe: {detail}. {worked} Nothing is broken right now — Open-Meteo "
            f"is still serving the plan, and beneath this tier sit the persisted last-good "
            f"forecast and then climatology — but the redundancy is gone until it is fixed, "
            f"and a dead tier here is invisible on every other day. Reproduce with: curl -s "
            f"localhost:3000/api/weather-fallback-check. See lib/metno-thredds.ts.",
            # Fingerprint = the error text itself. Its shape is stable (the fetch's own
            # "met.no thredds fetch failed: <status>"), and the distinction it carries is the
            # one worth breaking the cooldown for: a 400 is a bug on this side, while a timeout
            # or a 5xx is met.no having a bad day.
            detail)


def check_meter_phase_dead(con: sqlite3.Connection, now: datetime):
    """Is one of the grid meter's three CTs disconnected?

    On the reference deployment, phase L3's CT sat disconnected for six weeks after
    installation (a wiring fault) and nothing noticed. It cost money, not just data: the
    inverter's self-use regulation balances the METER to zero, so with L3 invisible it balanced
    L1+L2 and bought everything on L3 from the grid with a full battery. It only surfaced months
    later against the utility's billing meter. With only the total stored, a repeat (a CT clamp
    working loose) would be silent again, and would quietly corrupt house_load_w, the live load
    profile and every plan built on it.

    The signature is unambiguous: a dead CT reads EXACTLY 0 W while the other phases carry real
    flow. A healthy phase reads near zero often (self-use holds the meter around zero), so the
    test is "exactly 0 in >= 95% of the samples where another phase carries > 100 W", and only
    once such samples fill at least half the window and number at least an hour's worth.
    Backtested on that deployment's 5-minute per-phase history: it fired on every one of the
    fault days, always on L3, and never on the ~200 good days after the fix.

    What it can NOT see: a uniform scale error. After L3 was reconnected, all three phases read
    ~30% low for weeks more (a second wiring fault) with a perfectly normal per-phase split. Only
    an independent instrument catches that: compare against the utility meter now and then.

    Rows from before the per-phase columns existed are NULL and are skipped, not read as 0.
    """
    since = (now - timedelta(seconds=METER_PHASE_WINDOW_S)).isoformat()
    try:
        rows = con.execute(
            "SELECT meter_l1_w, meter_l2_w, meter_l3_w FROM readings WHERE timestamp >= ? "
            "AND meter_l1_w IS NOT NULL AND meter_l2_w IS NOT NULL AND meter_l3_w IS NOT NULL",
            (since,),
        ).fetchall()
    except sqlite3.Error:
        return None  # column not there yet (poller not restarted since the migration)
    if not rows:
        return None
    dead = []
    for k in range(3):
        busy = [r for r in rows if max(abs(r[j]) for j in range(3) if j != k) > METER_PHASE_BUSY_W]
        if len(busy) < max(len(rows) / 2, METER_PHASE_MIN_SAMPLES):
            continue  # too little flow on the other phases (or too little data) to judge
        zero = sum(1 for r in busy if r[k] == 0)
        if zero >= METER_PHASE_DEAD_SHARE * len(busy):
            dead.append((f"L{k + 1}", zero, len(busy)))
    if not dead:
        return None
    names = ", ".join(name for name, _, _ in dead)
    detail = "; ".join(f"{name} read exactly 0 W in {z} of {n} samples while another phase "
                       f"carried > {METER_PHASE_BUSY_W} W" for name, z, n in dead)
    return ("meter_phase_dead", notify.PRIORITY_HIGH,
            f"Solinteg: grid meter phase {names} looks disconnected",
            f"Over the last {METER_PHASE_WINDOW_S // 3600} h: {detail}. A dead CT makes the "
            f"inverter's self-use blind to that phase (its load is bought from the grid even with "
            f"a full battery) and corrupts house_load_w. Check the meter's CT clamps and wiring.",
            "dead_" + "+".join(name for name, _, _ in dead))


def check_soc_collapse(con: sqlite3.Connection, now: datetime):
    """Did the BMS just re-scale its SoC estimate down, or has the battery fallen well below
    its floor?

    On the reference deployment (LFP pack), during a forced discharge at a displayed ~9 %, the
    BMS cut the discharge to 0 W and walked SoC down to ~0 % over about 100 s. The pack was
    really empty while the estimate still said ~9 % (coulomb-count drift, which an LFP BMS can
    only correct at the low or high knee because the voltage curve is flat in between). The
    inverter's own on-grid floor (52503) then grid-charged it at ~5 kW back to the floor.
    Harmless once, but nothing noticed. A repeat is the signal that matters, above all one soon
    after a 100 % charge, which points at cell imbalance rather than drift. Cell voltages are not
    exposed over Modbus on every BMS, so this telemetry signature may be the only early warning.

    Two signatures, each against the poller's readings:
      - collapse: a sample at least SOC_COLLAPSE_DROP_PCT points below the highest SoC of the
        preceding SOC_COLLAPSE_SPAN_S. Size it against physics: your fastest real discharge
        moves SoC by (max battery power / capacity) per hour. On the reference pack (11 kW,
        25.6 kWh) that is ~1.4 points per 120 s, so the default of 4 is ~2.8x anything the
        battery can do on its own. A smaller pack or a faster inverter needs a higher value.
        Comparing against the window max rather than the previous sample matters: a second
        writer briefly interleaving rows a couple of points apart fires a step-wise test.
      - below_floor: SoC under SOC_COLLAPSE_FLOOR_PCT (default 3 points under the floor).
    Backtested over four months of the reference deployment's readings: both fired on the one
    real event only.
    """
    since = now - timedelta(seconds=SOC_COLLAPSE_WINDOW_S)
    try:
        rows = con.execute(
            "SELECT timestamp, soc_pct FROM readings WHERE timestamp >= ? AND timestamp <= ? "
            "AND soc_pct IS NOT NULL ORDER BY timestamp",
            ((since - timedelta(seconds=SOC_COLLAPSE_SPAN_S)).isoformat(), now.isoformat()),
        ).fetchall()
    except sqlite3.Error:
        return None
    parsed = [(datetime.fromisoformat(ts), soc) for ts, soc in rows]
    worst = None  # (drop, from_soc, to_soc, at)
    lowest = None  # (soc, at)
    for i, (t, soc) in enumerate(parsed):
        if t < since:
            continue  # lead-in rows only feed the span max below
        if lowest is None or soc < lowest[0]:
            lowest = (soc, t)
        prior = [s for pt, s in parsed[:i] if (t - pt).total_seconds() <= SOC_COLLAPSE_SPAN_S]
        if prior:
            peak = max(prior)
            if worst is None or peak - soc > worst[0]:
                worst = (peak - soc, peak, soc, t)
    local = lambda t: t.astimezone(STOCKHOLM).strftime("%H:%M")
    if worst is not None and worst[0] >= SOC_COLLAPSE_DROP_PCT:
        drop, peak, soc, at = worst
        return ("soc_collapse", notify.PRIORITY_HIGH,
                f"Solinteg: battery SoC dropped {drop:.1f} points in under "
                f"{SOC_COLLAPSE_SPAN_S // 60} min",
                f"At {local(at)} SoC went from {peak:.1f} % to {soc:.1f} %, faster than the battery "
                f"can discharge. Most likely the BMS correcting its estimate: the pack was emptier "
                f"than reported. Once is drift. A repeat soon after a 100 % charge suggests cell "
                f"imbalance, so ask your installer or the battery vendor for cell data. Expect "
                f"the inverter to grid-charge back to its floor.",
                "collapse")
    if lowest is not None and lowest[0] < SOC_COLLAPSE_FLOOR_PCT:
        soc, at = lowest
        return ("soc_collapse", notify.PRIORITY_HIGH,
                f"Solinteg: battery SoC at {soc:.1f} %, well below the floor",
                f"Lowest reading in the last {SOC_COLLAPSE_WINDOW_S // 60} min: {soc:.1f} % at "
                f"{local(at)}. Either the BMS re-scaled its estimate or the inverter's own floor "
                f"(52502/52503) isn't holding. Check what 52503 reads.",
                "below_floor")
    return None


def check_mode_write_budget(con: sqlite3.Connection, now: datetime):
    """Has the inverter's working mode (50000, flash-backed) changed more than the daily budget
    today?

    Counted from the poller's readback in `readings`, independently of dispatch_loop's own
    mode_writes counter, so it also catches what that counter cannot see: watchdog reverts,
    manual changes in the inverter's app, the inverter changing mode by itself, and a bug in the
    budget logic. Solinteg recommends <= 10 writes/day (MODBUS.md). Before the budget existed
    this would have fired nearly every day on the reference deployment (~37/day). The breakdown by
    source from mode_writes, when that table exists, says which path spent the writes.

    A once-per-day notice (one-shot keyed by the Stockholm date), not a standing issue: the
    count runs from midnight, so once over it stays over until midnight, and the 4-h cooldown
    re-push plus the "resolved" notice would add nothing new.
    """
    if MODE_WRITE_BUDGET <= 0 or AUTO_EMULATION != "1":
        return None
    local = now.astimezone(STOCKHOLM)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)
    try:
        modes = [m for (m,) in con.execute(
            "SELECT work_mode_raw FROM readings WHERE timestamp >= ? AND timestamp <= ? "
            "AND work_mode_raw IS NOT NULL ORDER BY timestamp",
            (midnight.isoformat(), now.isoformat())).fetchall()]
    except sqlite3.Error:
        return None
    general_only = MODE_WRITE_BUDGET_SCOPE != "all"
    changes = sum(1 for a, b in zip(modes, modes[1:])
                  if a != b and (not general_only or b == 0x101))
    if changes <= MODE_WRITE_BUDGET:
        return None
    try:
        by_source = con.execute(
            "SELECT source, COUNT(*) FROM mode_writes WHERE timestamp >= ?"
            + (" AND mode = 257" if general_only else "")
            + " GROUP BY source ORDER BY COUNT(*) DESC", (midnight.isoformat(),)).fetchall()
        sources = ", ".join(f"{s} {n}" for s, n in by_source) or "none recorded by the loop"
    except sqlite3.Error:
        sources = "mode_writes table missing"
    return (ONESHOT_PREFIX + "mode_write_budget:" + local.date().isoformat(),
            f"Solinteg: working mode changed {changes} times today"
            + (" into General" if general_only else "") + f" (budget {MODE_WRITE_BUDGET})",
            f"Register 50000 is stored in flash and Solinteg recommends at most "
            f"{MODE_WRITE_BUDGET} writes a day. Counted from the inverter's own readback since "
            f"midnight: {changes}. Loop-recorded writes by source: {sources}. More changes than "
            f"recorded writes means something outside the loop (watchdog, the inverter app, the "
            f"inverter itself) is switching modes. (Sent at most once a day.)")


def check_todays_plan(con: sqlite3.Connection, today: str, now: datetime):
    # Both rows only exist once the FIRST dashboard render after Stockholm midnight has
    # logged the new day's snapshot + plan (solinteg-telemetry.timer runs a few minutes past
    # midnight for exactly this). Until then their absence is scheduling, not failure — this
    # alert used to false-fire around 00:05 depending on timer phase.
    local = now.astimezone(STOCKHOLM)
    seconds_into_day = local.hour * 3600 + local.minute * 60 + local.second
    if seconds_into_day < PLAN_GRACE_AFTER_MIDNIGHT_S:
        return None
    if safe_scalar(con, "SELECT 1 FROM price_snapshots WHERE date = ?", (today,)) is None:
        return ("no_price_snapshot_today", notify.PRIORITY_HIGH,
                "Solinteg: no prices logged today",
                f"No price_snapshots row for {today} — fetchPrices() has likely been failing "
                f"all day, or the dashboard/telemetry timer hasn't rendered since midnight. "
                f"Safe either way (the optimizer falls back to idle, not a stuck setpoint) "
                f"but the battery plan is empty until this recovers.")
    if safe_scalar(con, "SELECT 1 FROM optimizer_runs WHERE price_date = ? LIMIT 1", (today,)) is None:
        return ("no_optimizer_run_today", notify.PRIORITY_HIGH,
                "Solinteg: no battery plan today",
                f"No optimizer_runs row for {today} yet — check solinteg-web and the hourly "
                f"solinteg-telemetry timer.")
    newest = safe_scalar(con, "SELECT MAX(logged_at) FROM optimizer_runs WHERE price_date = ?", (today,))
    try:
        age = (now - datetime.fromisoformat(newest)).total_seconds()
    except (TypeError, ValueError):
        return None
    if age > PLAN_STALE_ALERT_S:
        return ("stale_plan", notify.PRIORITY_HIGH,
                "Solinteg: battery plan has stopped updating",
                f"The newest plan for {today} is {age / 60:.0f} min old. The dispatch loop has "
                f"stopped acting on it (it idles in self-use past 45 min), so this costs "
                f"arbitrage, not safety. Check solinteg-web and its timers.")
    return None


def wrote_nothing(detail: str | None) -> bool:
    """True when an error_revert_failed row provably left the inverter untouched.

    `detail` is built as f"{apply_exc} | revert also failed: {revert_exc}" (dispatch_loop.py).
    Only the FIRST half decides whether anything reached the inverter: force_charge/
    force_discharge open the Modbus connection on their first read (soc_pct()), and
    return_to_auto on its first write — so if the apply failed to CONNECT, no register was
    written and there was never a half-applied state to revert. "revert also failed" is then
    technically true and materially misleading.

    Anything else (notably "No response received after 3 retries") can have died mid-sequence
    with a write already in flight, which is the case that genuinely warrants waking someone.

    Deliberately classifies on the apply half alone: a write that timed out and whose REVERT
    then hit a connect failure is still unconfirmed, and matching "connect failed" anywhere in
    the string would wrongly downgrade exactly that case.

    On the reference install this split mattered a lot — over one 60-day window, 13 of 15
    error_revert_failed rows were connect failures and 12 of 15 self-healed within one loop
    tick, so every one of them had been raising an urgent alert for a transient that fixed
    itself. Check your own distribution before assuming the same ratio.
    """
    marker = "| revert also failed:"
    if not detail or marker not in detail:
        # dispatch_loop always writes both halves for this outcome. A row that isn't that
        # shape is one we cannot reason about, so it does NOT get the downgrade — without
        # this guard a detail containing "connect failed" anywhere would silently qualify.
        return False
    return "connect failed" in detail.split(marker, 1)[0]


def check_control_errors(con: sqlite3.Connection, now: datetime):
    since = (now - timedelta(seconds=CONTROL_ERROR_WINDOW_S)).isoformat()
    try:
        rows = con.execute(
            "SELECT outcome, detail FROM control_actions "
            "WHERE timestamp >= ? AND outcome IN ('error_reverted', 'error_revert_failed')",
            (since,),
        ).fetchall()
    except sqlite3.Error:
        return None
    if not rows:
        return None

    reverted = sum(1 for o, _ in rows if o == "error_reverted")
    failed = [d for o, d in rows if o == "error_revert_failed"]
    unconfirmed = [d for d in failed if not wrote_nothing(d)]
    benign = len(failed) - len(unconfirmed)

    parts = []
    if reverted:
        parts.append(f"error_reverted x{reverted}")
    if benign:
        parts.append(f"error_revert_failed x{benign} (connect failed — nothing written)")
    if unconfirmed:
        parts.append(f"error_revert_failed x{len(unconfirmed)} (state UNCONFIRMED)")

    # URGENT is reserved for a revert that failed after something may already have been
    # written. A failed connect cannot leave a half-applied setpoint, and those self-heal on
    # the next tick — alerting URGENT on them is what makes the one real case get ignored.
    # They still alert, just at the same level as error_reverted.
    if unconfirmed:
        severity = notify.PRIORITY_URGENT
        tail = ("The UNCONFIRMED rows mean a write may have landed and the revert did not — "
                "check the inverter's actual working mode directly.")
    else:
        # Must stay true for connect-failed rows, error_reverted rows, and a mix of both.
        # An earlier version said "no write reached the inverter", which is right for a failed
        # connect but FALSE for error_reverted — there the apply failed and the revert
        # succeeded, so a write may well have landed and then been cleanly undone.
        severity = notify.PRIORITY_HIGH
        tail = ("None of these left the inverter in an unconfirmed state — a failed connect "
                "writes nothing, and a successful revert restores auto. They normally clear on "
                "the next tick; persistent or lengthening runs point at the Modbus link/dongle, "
                "not at dispatch.")
    # Fingerprint = which SEVERITY CLASS this run found, never how many and never which of the
    # two equally-benign outcomes. `reverted` and `benign` are deliberately ONE token
    # ("benign_errors"): both leave the inverter in a known-good state (see `tail` above), and
    # only `unconfirmed` is the transition that must break through the cooldown. Treating them as
    # separate tokens re-classified on the ordinary mix of failure TYPES shifting run to run —
    # nothing about actual severity changing — which drowned the one transition that matters in
    # alert noise. Counts must still stay out of it for the same reason as always: with "x3" vs
    # "x4" in the fingerprint every blip would re-classify and the de-duplication would achieve
    # nothing.
    fingerprint = "+".join(
        k for k, present in (("benign_errors", reverted or benign),
                             ("unconfirmed", bool(unconfirmed))) if present
    )
    return ("control_errors", severity, "Solinteg: dispatch loop hit errors",
            f"In the last {CONTROL_ERROR_WINDOW_S // 60} min: {', '.join(parts)}. {tail} "
            f"See control_actions.detail.", fingerprint)


def check_disk_space(path: str = "/"):
    total, _used, free = shutil.disk_usage(path)
    free_pct = free / total * 100
    if free_pct < DISK_FREE_MIN_PCT:
        return ("disk_low", notify.PRIORITY_HIGH, "Solinteg: NUC disk space low",
                f"Only {free_pct:.1f}% free on {path} ({free / 1e9:.1f} GB) - telemetry.db "
                f"writes and the nightly backup will start failing at 0%. Check journal "
                f"growth (journalctl --disk-usage) and /opt/solinteg/backups.")
    return None


# Unit files are installed by hand (`sudo cp deploy/<unit> /etc/systemd/system/` + daemon-reload,
# deploy/README.md) because that step needs root, and deploy/to-nuc.sh only ships the app tree.
# So a unit-file change ships in the app tree and then silently never takes effect until someone
# remembers the copy. This compares the two.
UNIT_SOURCE_DIR = Path(__file__).resolve().parents[2] / "deploy"
UNIT_INSTALL_DIR = Path(os.environ.get("HEALTHCHECK_UNIT_INSTALL_DIR", "/etc/systemd/system"))


def check_unit_file_drift(source_dir: Path = UNIT_SOURCE_DIR, install_dir: Path = UNIT_INSTALL_DIR):
    """A deployed deploy/solinteg-*.service|.timer that differs from (or is missing in) the
    installed copy. LOW priority: nothing is broken yet — the OLD unit is still running — but a
    change someone shipped is not in force. Line endings are normalised so a CRLF checkout can't
    false-alarm. Fingerprinted on the set of files, so a newly drifted file re-alerts."""
    if not source_dir.is_dir():
        return None  # not running from a deployed tree (dev box, tests elsewhere)
    differs, missing = [], []
    for src in sorted(source_dir.glob("solinteg-*.service")) + sorted(source_dir.glob("solinteg-*.timer")):
        dst = install_dir / src.name
        try:
            installed = dst.read_bytes()
        except FileNotFoundError:
            missing.append(src.name)
            continue
        except OSError:
            continue  # unreadable: not this check's question
        if src.read_bytes().replace(b"\r\n", b"\n") != installed.replace(b"\r\n", b"\n"):
            differs.append(src.name)
    if not differs and not missing:
        return None
    parts = []
    if differs:
        parts.append(f"differ from the installed copy: {', '.join(differs)}")
    if missing:
        parts.append(f"are not installed: {', '.join(missing)}")
    return ("unit_file_drift", notify.PRIORITY_LOW, "Solinteg: unit file not installed",
            f"Deployed unit files {'; '.join(parts)}. A deploy doesn't install unit files, so "
            f"the change is not in force. On the NUC: sudo cp /opt/solinteg/app/deploy/<unit> "
            f"/etc/systemd/system/ && sudo systemctl daemon-reload && restart the unit.",
            "+".join(differs) + "|" + "+".join(missing))


def oracle_review_ready(con: sqlite3.Connection):
    """One-shot notice: judging the oracle's regret numbers needs a body of scored days
    before medians mean anything — page once when that body exists, instead of relying on
    someone remembering to check. status='ok' only: shadow/degraded days don't measure
    live decision quality. Returns (key, title, message) or None."""
    if ORACLE_REVIEW_MIN_DAYS <= 0:
        return None
    n = safe_scalar(con, "SELECT COUNT(*) FROM oracle_daily WHERE status = 'ok'")
    if n is None or n < ORACLE_REVIEW_MIN_DAYS:
        return None
    return (ONESHOT_PREFIX + "oracle_review_ready",
            "Solinteg: oracle review data is ready",
            f"oracle_daily now has {n} fully-armed ('ok') days — enough to judge median "
            f"regret rather than single-day noise. Worth reviewing how dispatch is doing "
            f"against the hindsight oracle.")


def probe_conditions_ready(con: sqlite3.Connection, now: datetime):
    """Daily notice: live conditions suit `scripts/tools/probe_50209_pv_only.py` right now.

    OFF by default (PROBE_READY_MIN_PV_W=0) — opt in with a PV floor in W. Why you might: that
    probe writes an ASYMMETRIC cap, which nothing in normal operation ever does, and it is the
    only way to know whether YOUR unit enforces 50208/50209 the way the reference deployment's
    does. Worth enabling if you intend to build a battery-freeze/hold action. Not worth it
    otherwise — the PV-only-charge idea it originally scouted for turned out not to be worth
    building on any unit (MODBUS.md has the reasoning).

    The hard part isn't running the probe, it's catching a window: it needs steady sun, real
    surplus, and SoC headroom, all at once, and those come and go. Hence a notice rather than
    a checklist item. What it checks over the trailing PROBE_READY_WINDOW_S:

      pv floor      min(pv) over the window >= PROBE_READY_MIN_PV_W — MIN, not average: the
                    point is that the floor never dropped, which an average hides.
      stability     (max-min)/max <= PROBE_READY_MAX_PV_SWING across the window. Broken cloud
                    can hold a high MEAN while swinging wildly; only this catches that, and a
                    probe run through passing cloud produces a confidently wrong answer.
      surplus       avg(pv) - avg(house_load) >= PROBE_READY_MIN_SURPLUS_W, so the battery has
                    something to charge from and the blocked/unblocked contrast is visible.
      soc headroom  latest SoC <= PROBE_READY_MAX_SOC_PCT — force_charge bails at the SoC
                    ceiling, so the sunniest day is not automatically the best one.

    Plus two things that make the probe impossible rather than merely unclean: the dispatch
    loop actively forcing a charge/discharge (the probe would fight it, or interrupt a
    revenue-earning sell), and control being disarmed (writes short-circuit, so the probe
    would silently measure nothing). `armed` is read off the latest control_actions row since
    it is not stored anywhere else.

    Keyed per local date so it fires at most once a day and retries tomorrow if missed —
    deliberately NOT a true once-ever one-shot (conditions come and go, and a missed ping
    shouldn't burn the opportunity) and deliberately not an `issues`-style check either, since
    that path would emit a "resolved" notice every time a cloud passed.
    """
    if PROBE_READY_MIN_PV_W <= 0:
        return None

    row = con.execute(
        """
        SELECT COUNT(*), MIN(pv_w), MAX(pv_w), AVG(pv_w), AVG(house_load_w)
        FROM readings
        WHERE timestamp >= ? AND pv_w IS NOT NULL AND house_load_w IS NOT NULL
        """,
        ((now - timedelta(seconds=PROBE_READY_WINDOW_S)).isoformat(),),
    ).fetchone()
    if row is None:
        return None
    n, pv_min, pv_max, pv_avg, house_avg = row
    if not n or n < PROBE_READY_MIN_SAMPLES or pv_max is None or pv_max <= 0:
        return None

    if pv_min < PROBE_READY_MIN_PV_W:
        return None
    if (pv_max - pv_min) / pv_max > PROBE_READY_MAX_PV_SWING:
        return None
    surplus = pv_avg - house_avg
    if surplus < PROBE_READY_MIN_SURPLUS_W:
        return None

    soc = safe_scalar(con, "SELECT soc_pct FROM readings ORDER BY timestamp DESC LIMIT 1")
    if soc is None or soc > PROBE_READY_MAX_SOC_PCT:
        return None

    # Latest dispatch decision: skip while it is actively forcing, or while disarmed.
    last = con.execute(
        "SELECT planned_action, outcome, armed FROM control_actions ORDER BY timestamp DESC LIMIT 1"
    ).fetchone()
    if last is None:
        return None
    planned_action, outcome, armed = last
    if not armed:
        return None
    if planned_action in ("charge", "discharge", "hold") and outcome == "applied":
        return None

    return (ONESHOT_PREFIX + "probe_ready:" + stockholm_date(now),
            "Solinteg: good window for the PV-only-charge probe",
            f"Steady sun right now — PV {pv_min:.0f}-{pv_max:.0f} W over the last "
            f"{PROBE_READY_WINDOW_S // 60} min, {surplus:.0f} W surplus above house load, "
            f"SoC {soc:.0f}%, no forced charge/discharge running. Good conditions for "
            f"scripts/tools/probe_50209_pv_only.py (MODBUS.md: 50208/50209 polarity and the "
            f"write-order rule). Takes about 15 minutes and writes to the inverter — read the "
            f"script's docstring first.")


def guarded(name: str, fn):
    """Run one check; a check that raises becomes its own HIGH issue instead of taking the
    whole run down. The checks used to run as one list, so a single bad row or schema surprise
    in any check silenced every alert for as long as it lasted. Fingerprinted on the exception
    type, so a different crash re-alerts inside the cooldown."""
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001 — the point is to survive any check's failure
        log.exception("check %s crashed", name)
        return (f"check_crashed:{name}", notify.PRIORITY_HIGH,
                f"Solinteg: healthcheck {name} crashed",
                f"{type(exc).__name__}: {str(exc)[:300]}. The other checks still ran; this one "
                f"is not watching anything until it is fixed (journalctl -u solinteg-healthcheck).",
                type(exc).__name__)


def run_checks(con: sqlite3.Connection, now: datetime):
    today = stockholm_date(now)
    checks = [
        ("poller_stale", lambda: check_poller_stale(con, now)),
        ("inverter_dhcp", check_inverter_dhcp),
        ("weather_stale", lambda: check_weather_stale(con, now)),
        ("todays_plan", lambda: check_todays_plan(con, today, now)),
        ("solar_source_degraded", lambda: check_solar_source_degraded(con, now)),
        ("solar_cache_write_broken", lambda: check_solar_cache_write_broken(con, now)),
        ("control_errors", lambda: check_control_errors(con, now)),
        ("meter_phase_dead", lambda: check_meter_phase_dead(con, now)),
        ("soc_collapse", lambda: check_soc_collapse(con, now)),
        ("disk_space", check_disk_space),
        ("unit_file_drift", check_unit_file_drift),
    ]
    results = [c for c in (guarded(name, fn) for name, fn in checks) if c is not None]
    crashed = [c for c in results if c[0].startswith("check_crashed:")]
    if len(crashed) <= 1:
        return results
    # Several at once usually share one cause (an unreadable DB): one push, not a dozen.
    names = [c[0].split(":", 1)[1] for c in crashed]
    merged = ("check_crashed", notify.PRIORITY_HIGH,
              f"Solinteg: {len(crashed)} healthchecks crashed",
              f"{', '.join(names)}. First: {crashed[0][3]}",
              "+".join(sorted({c[4] for c in crashed})))
    return [c for c in results if c not in crashed] + [merged]


def load_state() -> dict:
    return common.read_json(STATE_PATH) or {}


def save_state(state: dict) -> None:
    common.write_json_atomic(STATE_PATH, state)


def should_alert(prior, fingerprint: str, now: datetime, cooldown_s: int | None = None):
    """Does this occurrence of an already-known issue warrant another push? -> (bool, reason).

    Three ways through, in priority order:

    1. **Nothing on record** — the issue is new (or its quiet period fully elapsed and the
       resolve sweep dropped it). Always alert.
    2. **The classification changed.** `fingerprint` describes WHAT was found, not how much, so a
       benign-connect-failure run followed by a `state UNCONFIRMED` run alerts immediately even
       inside the cooldown. Without this, edge-triggering would let the one case that matters be
       swallowed by an ongoing benign condition — which is exactly what check_control_errors'
       severity split exists to prevent. A prior entry with NO recorded fingerprint (a state file
       written by an older version) is not treated as a change, so upgrading doesn't manufacture
       one spurious push per standing issue.
    3. **The cooldown elapsed** while the issue is still present. This is what stops a slow
       degradation from going silent after one push: a condition that never clears still reports
       every ALERT_COOLDOWN_S. Edge-triggering ALONE would announce a degrading link once and
       never mention that the rate had quadrupled over the following days.

    Otherwise: suppressed. Combined with the resolve hysteresis in main(), a condition that blips
    every few hours costs ONE push per cooldown window instead of a push plus a "resolved" notice
    per blip.
    """
    if not prior or not prior.get("last_alert"):
        return True, "new"
    was = prior.get("fingerprint")
    if was is not None and was != fingerprint:
        return True, f"reclassified {was} -> {fingerprint}"
    quiet = (now - datetime.fromisoformat(prior["last_alert"])).total_seconds()
    if quiet >= (ALERT_COOLDOWN_S if cooldown_s is None else cooldown_s):
        return True, f"still unresolved after {quiet / 3600:.1f} h"
    return False, f"last alerted {prior['last_alert']}"


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    now = datetime.now(UTC)

    state = load_state()

    try:
        con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
        con.execute("PRAGMA busy_timeout=5000")
    except sqlite3.Error as exc:
        # Used to `return 1` with no push: every check depends on this file, so this is the
        # case where silence costs the most. Goes through the normal dedup.
        log.error("cannot open telemetry.db read-only: %s", exc)
        con = None
        issues = [("db_unreadable", notify.PRIORITY_HIGH, "Solinteg: telemetry.db unreadable",
                   f"The healthcheck cannot open {DB_PATH} read-only ({exc}), so none of its "
                   f"checks ran.")]
        oneshots = []

    if con is not None:
        try:
            issues = run_checks(con, now)
            oneshots = [n for n in (guarded("oracle_review_ready", lambda: oracle_review_ready(con)),
                                    guarded("probe_conditions_ready", lambda: probe_conditions_ready(con, now)),
                                    guarded("mode_write_budget", lambda: check_mode_write_budget(con, now)))
                        if n is not None]
            # guarded() turns a crash into a 5-tuple issue; one-shots are 3-tuples.
            issues += [n for n in oneshots if len(n) == 5]
            oneshots = [n for n in oneshots if len(n) == 3]
        finally:
            con.close()

    # Not part of run_checks(): this one reads no telemetry at all — it generates its own
    # signal — so it needs the state file both to rate-limit itself and to remember the last
    # verdict across the runs it does not probe on. Hence load_state() moving above the DB
    # checks, which is also why it is passed the same dict the alerting loop below consumes.
    fallback = guarded("weather_fallback_dead", lambda: check_weather_fallback_dead(state, now))
    if fallback is not None:
        issues.append(fallback)

    seen_keys = set()
    for issue in issues:
        key, severity, title, message = issue[:4]
        # A check may declare a fingerprint: the CLASSIFICATION of what it found, as opposed to
        # how much of it there was. Defaults to the severity, so any check whose severity moves
        # breaks through the cooldown without having to opt in. See should_alert().
        fingerprint = issue[4] if len(issue) > 4 else str(severity)
        seen_keys.add(key)
        prior = state.get(key)
        alert, reason = should_alert(prior, fingerprint, now, ALERT_COOLDOWN_BY_KEY.get(key))
        delivered = False
        if alert:
            delivered = notify.send(title, message, priority=severity)
            log.warning("%s (%s%s): %s", key, reason, "" if delivered else ", push FAILED", message)
        else:
            log.info("%s still present (suppressed, %s)", key, reason)
        # last_seen advances either way — it is what the resolve sweep below measures quiet
        # time against, and a suppressed run is still an occurrence. last_alert moves only on a
        # CONFIRMED push: a failed one must retry next run, not sit out the cooldown.
        state[key] = {
            "last_alert": now.isoformat() if delivered else (prior or {}).get("last_alert"),
            "last_seen": now.isoformat(),
            "fingerprint": fingerprint,
        }

    # One-shot notices: sent at most once ever. Only recorded on a CONFIRMED publish, so a
    # failed send retries on the next run instead of silently marking itself done.
    for key, title, message in oneshots:
        if key not in state:
            if notify.send(title, message, priority=notify.PRIORITY_DEFAULT,
                           tags=["chart_with_upwards_trend"]):
                state[key] = {"sent": now.isoformat()}
                log.info("one-shot notice sent: %s", key)

    # Anything previously flagged but absent for a full quiet period has resolved. One-shot keys
    # are milestones, not issues — they never "resolve" and must survive here forever.
    #
    # The quiet period is the other half of the de-duplication (see should_alert()). Declaring
    # "resolved" after a single clean run is what made an INTERMITTENT fault behave like a stream
    # of unrelated new ones: the key was deleted, so the next occurrence hours later took the
    # "new" path and pushed again, and the cooldown never got to do its job. Keeping the entry
    # alive through the quiet window means a recurrence is recognised as the same standing issue.
    # Cost: a genuinely-fixed issue's ✅ arrives up to RESOLVE_QUIET_S late. Worth it — a
    # premature all-clear on a flapping fault is the more misleading of the two.
    for key, entry in list(state.items()):
        if key.startswith((ONESHOT_PREFIX, PROBE_PREFIX)) or key in seen_keys:
            continue
        last_seen = entry.get("last_seen") or entry.get("last_alert")
        if last_seen is None:  # malformed entry — don't wedge on it
            del state[key]
            continue
        quiet_s = (now - datetime.fromisoformat(last_seen)).total_seconds()
        if quiet_s >= RESOLVE_QUIET_S:
            notify.send(f"Solinteg: resolved — {key}",
                        f"This issue has not recurred for {quiet_s / 3600:.1f} h.",
                        priority=notify.PRIORITY_DEFAULT, tags=["white_check_mark"])
            del state[key]
        else:
            log.info("%s absent for %.0f min — holding before declaring it resolved",
                     key, quiet_s / 60)

    save_state(state)
    if issues:
        log.warning("%d issue(s) detected", len(issues))
    else:
        log.info("all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
