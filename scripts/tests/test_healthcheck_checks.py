"""Tests for scripts/services/healthcheck.py's alert checks.

Why this file exists (added 2026-08-10): healthcheck.py is what NOTICES when everything else
breaks, and most of its `check_*` functions had no coverage at all — only check_control_errors was
exercised (test_healthcheck.py).

That is the worst shape a gap can have here. A wrong comparison in check_poller_stale means the
poller can die and no alert fires, and the absence of an alert is indistinguishable from health
— a broken smoke detector reads exactly like no fire. It matters more than usual for an unattended
deployment, where these pushes are the only thing watching.

Each check is a pure decision over (connection, injected now), so the interesting cases are
cheap: the threshold either side, the empty-table case, and the missing-table case (a service
that has never started successfully never creates its table, and that must not crash the
healthcheck run that would have reported it).

Run: py -m unittest scripts.tests.test_healthcheck_checks -v   (from the repo root)
     or: py -m unittest discover -s scripts/tests
"""
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "services"))

import healthcheck as hc  # noqa: E402
import notify  # noqa: E402

UTC = timezone.utc
NOW = datetime(2026, 8, 10, 12, 0, 0, tzinfo=UTC)

# Alert-tuple shape: (key, priority, title, body).
KEY, PRIORITY = 0, 1


def con_with(*tables: str) -> sqlite3.Connection:
    """An in-memory db holding only the named tables — anything else is genuinely ABSENT, which
    is the real state on a box where that service has never run."""
    con = sqlite3.connect(":memory:")
    schema = {
        "readings": "CREATE TABLE readings (timestamp TEXT, pv_w REAL)",
        "weather": "CREATE TABLE weather (timestamp TEXT, temp_c REAL)",
        "price_snapshots": "CREATE TABLE price_snapshots (date TEXT, logged_at TEXT)",
        "optimizer_runs": "CREATE TABLE optimizer_runs (price_date TEXT, logged_at TEXT)",
    }
    for t in tables:
        con.execute(schema[t])
    return con


def ago(seconds: float) -> str:
    return (NOW - timedelta(seconds=seconds)).isoformat()


class SafeScalarTests(unittest.TestCase):
    """The shared guard every staleness check leans on."""

    def test_returns_none_for_a_missing_table_rather_than_raising(self):
        # This is what lets a healthcheck run survive a service that has never started. If it
        # raised, the run would die and report nothing — including the problems it CAN see.
        self.assertIsNone(hc.safe_scalar(con_with(), "SELECT MAX(timestamp) FROM readings"))

    def test_returns_none_for_an_empty_table(self):
        self.assertIsNone(hc.safe_scalar(con_with("readings"), "SELECT MAX(timestamp) FROM readings"))

    def test_returns_the_value_when_there_is_one(self):
        con = con_with("readings")
        con.execute("INSERT INTO readings VALUES (?, 0)", (ago(10),))
        self.assertEqual(hc.safe_scalar(con, "SELECT MAX(timestamp) FROM readings"), ago(10))


class CheckPollerStaleTests(unittest.TestCase):
    """The most consequential check in the file: every other number in the system derives from
    `readings`, so a dead poller silently freezes the whole dataset."""

    def test_no_table_at_all_reports_never_ran(self):
        alert = hc.check_poller_stale(con_with(), NOW)
        self.assertEqual(alert[KEY], "poller_no_data")
        self.assertEqual(alert[PRIORITY], notify.PRIORITY_HIGH)

    def test_empty_table_reports_never_ran(self):
        alert = hc.check_poller_stale(con_with("readings"), NOW)
        self.assertEqual(alert[KEY], "poller_no_data")

    def test_a_fresh_reading_is_silent(self):
        con = con_with("readings")
        con.execute("INSERT INTO readings VALUES (?, 0)", (ago(30),))
        self.assertIsNone(hc.check_poller_stale(con, NOW))

    def test_just_inside_the_threshold_is_silent(self):
        con = con_with("readings")
        con.execute("INSERT INTO readings VALUES (?, 0)", (ago(hc.POLLER_STALE_S - 1),))
        self.assertIsNone(hc.check_poller_stale(con, NOW))

    def test_exactly_at_the_threshold_is_silent(self):
        # The comparison is `>`, not `>=` — pinned so a later tightening is a deliberate choice.
        con = con_with("readings")
        con.execute("INSERT INTO readings VALUES (?, 0)", (ago(hc.POLLER_STALE_S),))
        self.assertIsNone(hc.check_poller_stale(con, NOW))

    def test_past_the_threshold_alerts_high(self):
        con = con_with("readings")
        con.execute("INSERT INTO readings VALUES (?, 0)", (ago(hc.POLLER_STALE_S + 1),))
        alert = hc.check_poller_stale(con, NOW)
        self.assertEqual(alert[KEY], "poller_stale")
        self.assertEqual(alert[PRIORITY], notify.PRIORITY_HIGH)

    def test_uses_the_NEWEST_reading_not_the_oldest(self):
        # MAX(timestamp), not MIN — reading the wrong end means a long-running poller looks dead
        # forever from its first row.
        con = con_with("readings")
        con.execute("INSERT INTO readings VALUES (?, 0)", (ago(99_999),))
        con.execute("INSERT INTO readings VALUES (?, 0)", (ago(10),))
        self.assertIsNone(hc.check_poller_stale(con, NOW))


class CheckWeatherStaleTests(unittest.TestCase):
    """Same shape as the poller check but deliberately LOW priority — the solar forecast falls
    back to climatology, so this costs accuracy, not money or safety."""

    def test_no_data_is_low_priority(self):
        alert = hc.check_weather_stale(con_with("weather"), NOW)
        self.assertEqual(alert[KEY], "weather_no_data")
        self.assertEqual(alert[PRIORITY], notify.PRIORITY_LOW)

    def test_fresh_is_silent(self):
        con = con_with("weather")
        con.execute("INSERT INTO weather VALUES (?, 18.0)", (ago(60),))
        self.assertIsNone(hc.check_weather_stale(con, NOW))

    def test_stale_alerts_low_not_high(self):
        con = con_with("weather")
        con.execute("INSERT INTO weather VALUES (?, 18.0)", (ago(hc.WEATHER_STALE_S + 1),))
        alert = hc.check_weather_stale(con, NOW)
        self.assertEqual(alert[KEY], "weather_stale")
        self.assertEqual(alert[PRIORITY], notify.PRIORITY_LOW)

    def test_fresh_rows_with_empty_values_count_as_stale(self):
        """A station can come back posting rows with every value NaN (stored as NULL) for hours.
        Keying on MAX(timestamp) would clear the alert the moment those rows start."""
        con = con_with("weather")
        con.execute("INSERT INTO weather VALUES (?, 18.0)", (ago(hc.WEATHER_STALE_S + 1),))
        con.execute("INSERT INTO weather VALUES (?, NULL)", (ago(60),))
        alert = hc.check_weather_stale(con, NOW)
        self.assertEqual(alert[KEY], "weather_stale")

    def test_its_threshold_is_looser_than_the_pollers(self):
        # Weather polls every 60 s but only matters hourly; sharing POLLER_STALE_S would alert
        # on every transient cloud-API hiccup.
        self.assertGreater(hc.WEATHER_STALE_S, hc.POLLER_STALE_S)


class CheckTodaysPlanTests(unittest.TestCase):
    """Guards the post-midnight grace window that this alert used to false-fire inside."""

    TODAY = "2026-08-10"

    def midnight_plus(self, seconds: int) -> datetime:
        """A UTC instant `seconds` into the Stockholm day — the check reasons in local time."""
        local_midnight = datetime(2026, 8, 10, 0, 0, 0, tzinfo=hc.STOCKHOLM)
        return (local_midnight + timedelta(seconds=seconds)).astimezone(UTC)

    def test_inside_the_grace_window_is_silent_even_with_nothing_logged(self):
        # The first render after midnight is what logs the day's snapshot+plan; before that
        # their absence is scheduling, not failure.
        con = con_with("price_snapshots", "optimizer_runs")
        now = self.midnight_plus(hc.PLAN_GRACE_AFTER_MIDNIGHT_S - 60)
        self.assertIsNone(hc.check_todays_plan(con, self.TODAY, now))

    def test_past_the_grace_window_with_no_snapshot_alerts(self):
        con = con_with("price_snapshots", "optimizer_runs")
        now = self.midnight_plus(hc.PLAN_GRACE_AFTER_MIDNIGHT_S + 60)
        alert = hc.check_todays_plan(con, self.TODAY, now)
        self.assertEqual(alert[KEY], "no_price_snapshot_today")

    def test_prices_logged_but_no_plan_alerts_separately(self):
        con = con_with("price_snapshots", "optimizer_runs")
        con.execute("INSERT INTO price_snapshots VALUES (?, ?)", (self.TODAY, ago(60)))
        now = self.midnight_plus(hc.PLAN_GRACE_AFTER_MIDNIGHT_S + 60)
        alert = hc.check_todays_plan(con, self.TODAY, now)
        self.assertEqual(alert[KEY], "no_optimizer_run_today")

    def test_both_present_is_silent(self):
        con = con_with("price_snapshots", "optimizer_runs")
        con.execute("INSERT INTO price_snapshots VALUES (?, ?)", (self.TODAY, ago(60)))
        con.execute("INSERT INTO optimizer_runs VALUES (?, ?)", (self.TODAY, ago(60)))
        now = self.midnight_plus(hc.PLAN_GRACE_AFTER_MIDNIGHT_S + 60)
        self.assertIsNone(hc.check_todays_plan(con, self.TODAY, now))

    def test_a_plan_that_stopped_updating_alerts(self):
        # Review 1.3: a row for today existing is not enough; the newest must be recent.
        con = con_with("price_snapshots", "optimizer_runs")
        now = self.midnight_plus(12 * 3600)
        con.execute("INSERT INTO price_snapshots VALUES (?, ?)", (self.TODAY, now.isoformat()))
        old = (now - timedelta(seconds=hc.PLAN_STALE_ALERT_S + 60)).isoformat()
        con.execute("INSERT INTO optimizer_runs VALUES (?, ?)", (self.TODAY, old))
        self.assertEqual(hc.check_todays_plan(con, self.TODAY, now)[KEY], "stale_plan")
        fresh = (now - timedelta(seconds=600)).isoformat()
        con.execute("INSERT INTO optimizer_runs VALUES (?, ?)", (self.TODAY, fresh))
        self.assertIsNone(hc.check_todays_plan(con, self.TODAY, now))

    def test_yesterdays_rows_do_not_satisfy_today(self):
        # Matching on date, not just "a row exists" — a stalled pipeline would otherwise look
        # healthy indefinitely off yesterday's plan.
        con = con_with("price_snapshots", "optimizer_runs")
        con.execute("INSERT INTO price_snapshots VALUES (?, ?)", ("2026-08-09", ago(90_000)))
        con.execute("INSERT INTO optimizer_runs VALUES (?, ?)", ("2026-08-09", ago(90_000)))
        now = self.midnight_plus(hc.PLAN_GRACE_AFTER_MIDNIGHT_S + 60)
        self.assertEqual(hc.check_todays_plan(con, self.TODAY, now)[KEY], "no_price_snapshot_today")

    def test_late_in_the_day_still_checks(self):
        con = con_with("price_snapshots", "optimizer_runs")
        now = self.midnight_plus(20 * 3600)
        self.assertIsNotNone(hc.check_todays_plan(con, self.TODAY, now))


class InverterLinkHintTests(unittest.TestCase):
    """The poller_stale body must point at the network when the inverter has dropped off the
    link, not at the poller."""

    HEADER = "IP address       HW type     Flags       HW address            Mask     Device\n"

    def arp(self, *rows: str) -> Path:
        tmp = tempfile.NamedTemporaryFile("w", suffix=".arp", delete=False)
        tmp.write(self.HEADER + "".join(r + "\n" for r in rows))
        tmp.close()
        self.addCleanup(Path(tmp.name).unlink)
        return Path(tmp.name)

    def test_resolved_entry_points_at_the_poller(self):
        path = self.arp("192.168.99.2     0x1         0x2         AA:BB:CC:DD:EE:FF     *        eth-inverter")
        self.assertIn("on the link", hc.inverter_link_hint("192.168.99.2", path))

    def test_incomplete_entry_points_at_the_dhcp_unit_when_one_is_configured(self):
        path = self.arp("192.168.99.2     0x1         0x0         00:00:00:00:00:00     *        eth-inverter")
        hint = hc.inverter_link_hint("192.168.99.2", path, "dnsmasq")
        self.assertIn("NOT on the link", hint)
        self.assertIn("systemctl status dnsmasq", hint)

    def test_incomplete_entry_without_a_dhcp_unit_points_at_the_router_lease(self):
        path = self.arp("192.168.99.2     0x1         0x0         00:00:00:00:00:00     *        eth-inverter")
        hint = hc.inverter_link_hint("192.168.99.2", path, "")
        self.assertIn("NOT on the link", hint)
        self.assertNotIn("systemctl", hint)

    def test_no_entry_at_all_points_at_the_network(self):
        path = self.arp("192.168.1.50     0x1         0x2         AA:BB:CC:DD:EE:01     *        eno1")
        self.assertIn("NOT on the link", hc.inverter_link_hint("192.168.99.2", path))

    def test_prefix_of_another_ip_does_not_match(self):
        path = self.arp("192.168.99.20    0x1         0x2         AA:BB:CC:DD:EE:02     *        eth-inverter")
        self.assertIn("NOT on the link", hc.inverter_link_hint("192.168.99.2", path))

    def test_no_host_or_unreadable_table_falls_back_to_generic(self):
        self.assertEqual(hc.inverter_link_hint("", Path("/nonexistent")), "Check solinteg-poller on the NUC.")
        self.assertEqual(hc.inverter_link_hint("192.168.99.2", Path("/nonexistent/arp")),
                         "Check solinteg-poller on the NUC.")


class CheckInverterDhcpTests(unittest.TestCase):
    """A DHCP-only dongle plus a dead DHCP server is a Modbus outage waiting for the next lease
    renewal or reboot."""

    def fake_state(self, stdout: str):
        return mock.patch.object(hc.subprocess, "run",
                                 return_value=subprocess.CompletedProcess([], 0, stdout=stdout, stderr=""))

    def test_off_by_default(self):
        self.assertEqual(hc.INVERTER_DHCP_UNIT, "")
        with mock.patch.object(hc.subprocess, "run") as run:
            self.assertIsNone(hc.check_inverter_dhcp(""))
            run.assert_not_called()

    def test_active_is_silent(self):
        with self.fake_state("active\n"):
            self.assertIsNone(hc.check_inverter_dhcp("dnsmasq"))

    def test_failed_alerts_high_fingerprinted_on_state(self):
        with self.fake_state("failed\n"):
            alert = hc.check_inverter_dhcp("dnsmasq")
        self.assertEqual(alert[KEY], "inverter_dhcp_down")
        self.assertEqual(alert[PRIORITY], notify.PRIORITY_HIGH)
        self.assertEqual(alert[4], "failed")

    def test_inactive_also_alerts(self):
        with self.fake_state("inactive\n"):
            self.assertIsNotNone(hc.check_inverter_dhcp("dnsmasq"))

    def test_no_systemctl_is_silent(self):
        with mock.patch.object(hc.subprocess, "run", side_effect=FileNotFoundError):
            self.assertIsNone(hc.check_inverter_dhcp("dnsmasq"))


class CheckDiskSpaceTests(unittest.TestCase):
    """telemetry.db writes and the nightly backup both fail at 0%, so this is the one check
    about the box rather than the system running on it."""

    def fake_usage(self, free_pct: float):
        total = 100 * 10**9
        free = int(total * free_pct / 100)
        return mock.patch.object(hc.shutil, "disk_usage", return_value=(total, total - free, free))

    def test_plenty_of_space_is_silent(self):
        with self.fake_usage(50):
            self.assertIsNone(hc.check_disk_space("/"))

    def test_just_above_the_floor_is_silent(self):
        with self.fake_usage(hc.DISK_FREE_MIN_PCT + 1):
            self.assertIsNone(hc.check_disk_space("/"))

    def test_below_the_floor_alerts_high(self):
        with self.fake_usage(hc.DISK_FREE_MIN_PCT - 1):
            alert = hc.check_disk_space("/")
            self.assertEqual(alert[KEY], "disk_low")
            self.assertEqual(alert[PRIORITY], notify.PRIORITY_HIGH)

    def test_exactly_at_the_floor_is_silent(self):
        with self.fake_usage(hc.DISK_FREE_MIN_PCT):
            self.assertIsNone(hc.check_disk_space("/"))

    def test_the_body_reports_the_percentage_and_the_gigabytes(self):
        with self.fake_usage(2):
            body = hc.check_disk_space("/")[3]
            self.assertIn("2.0%", body)
            self.assertIn("GB", body)


class AlertKeysAreDistinctTests(unittest.TestCase):
    def test_no_two_checks_share_an_alert_key(self):
        # main() de-duplicates and tracks "resolved" per KEY, so two checks sharing one would
        # make each silence the other's alert.
        keys = [
            hc.check_poller_stale(con_with(), NOW)[KEY],
            hc.check_weather_stale(con_with("weather"), NOW)[KEY],
        ]
        keys.append(hc.check_todays_plan(
            con_with("price_snapshots", "optimizer_runs"), "2026-08-10",
            datetime(2026, 8, 10, 20, 0, 0, tzinfo=hc.STOCKHOLM).astimezone(UTC),
        )[KEY])
        with mock.patch.object(hc.shutil, "disk_usage", return_value=(100, 99, 1)):
            keys.append(hc.check_disk_space("/")[KEY])
        self.assertEqual(len(keys), len(set(keys)), keys)


class CheckMeterPhaseDeadTests(unittest.TestCase):
    """A disconnected CT is silent everywhere else: the total still looks plausible, and the
    inverter happily balances the phases it CAN see. An L3 CT sat dead for weeks on the
    reference install."""

    @staticmethod
    def db(rows, span_s=6 * 3600):
        """rows: list of (l1, l2, l3), spread evenly over the last span_s seconds."""
        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE readings (timestamp TEXT, meter_l1_w INTEGER, "
                    "meter_l2_w INTEGER, meter_l3_w INTEGER)")
        n = len(rows)
        con.executemany("INSERT INTO readings VALUES (?, ?, ?, ?)",
                        [(ago(span_s * (n - i) / (n + 1)), *r) for i, r in enumerate(rows)])
        return con

    def test_dead_l3_while_l1_l2_carry_load_fires_high_with_the_phase_in_the_fingerprint(self):
        # The real fault's signature: L1/L2 import, L3 exactly 0 throughout.
        issue = hc.check_meter_phase_dead(self.db([(-1700, -500, 0)] * 200), NOW)
        self.assertIsNotNone(issue)
        self.assertEqual(issue[KEY], "meter_phase_dead")
        self.assertEqual(issue[PRIORITY], notify.PRIORITY_HIGH)
        self.assertEqual(issue[4], "dead_L3")
        self.assertIn("L3", issue[2])

    def test_a_healthy_phase_that_often_sits_at_zero_does_not_fire(self):
        # Self-use holds the meter near zero, so a live phase reads exactly 0 a lot. Half the
        # time here; real good days showed up to ~50% near-zero. Must stay quiet.
        rows = [(-800, -600, 0) if i % 2 else (-800, -600, -300) for i in range(200)]
        self.assertIsNone(hc.check_meter_phase_dead(self.db(rows), NOW))

    def test_a_quiet_house_with_every_phase_near_zero_does_not_fire(self):
        # Battery covering the house overnight: nothing carries > 100 W, so "dead" and "idle"
        # are indistinguishable and the check must abstain rather than guess.
        self.assertIsNone(hc.check_meter_phase_dead(self.db([(-20, 10, 0)] * 200), NOW))

    def test_rows_from_before_the_columns_existed_are_not_read_as_zero(self):
        # History is NULL, not 0. Treating it as 0 would page "all phases dead" on deploy day.
        con = self.db([(None, None, None)] * 200)
        self.assertIsNone(hc.check_meter_phase_dead(con, NOW))

    def test_a_handful_of_rows_after_a_restart_is_not_enough_to_judge(self):
        # Minutes after the poller (re)starts, a brief exact-0 on one phase must not page.
        self.assertIsNone(hc.check_meter_phase_dead(self.db([(-1700, -500, 0)] * 20), NOW))

    def test_a_database_without_the_columns_yet_does_not_crash_the_run(self):
        self.assertIsNone(hc.check_meter_phase_dead(con_with("readings"), NOW))

    def test_only_the_window_counts(self):
        # A dead phase that was fixed more than a window ago is history, not an alert.
        con = self.db([(-1700, -500, 0)] * 200, span_s=24 * 3600)
        con.execute("DELETE FROM readings WHERE timestamp >= ?", (ago(hc.METER_PHASE_WINDOW_S),))
        con.executemany("INSERT INTO readings VALUES (?, ?, ?, ?)",
                        [(ago(60 * i + 30), -900, -700, -650) for i in range(100)])
        self.assertIsNone(hc.check_meter_phase_dead(con, NOW))


class SocCollapseTests(unittest.TestCase):
    """check_soc_collapse: a BMS re-scale must fire, real discharges and an interleaved-writer
    glitch must not."""

    @staticmethod
    def db(series):
        """series: (seconds_ago, soc_pct) pairs."""
        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE readings (timestamp TEXT, soc_pct REAL)")
        con.executemany("INSERT INTO readings VALUES (?, ?)", [(ago(s), soc) for s, soc in series])
        return con

    def test_a_bms_rescale_fires_as_a_collapse(self):
        # The reference deployment's real event: 20 s samples, 9.2 → 0.1 in ~100 s.
        socs = [9.6, 9.4, 9.2, 8.1, 6.3, 4.6, 2.8, 1.0, 0.1, 0.3, 0.4]
        issue = hc.check_soc_collapse(self.db([(600 - 20 * i, s) for i, s in enumerate(socs)]), NOW)
        self.assertIsNotNone(issue)
        self.assertEqual(issue[KEY], "soc_collapse")
        self.assertEqual(issue[PRIORITY], notify.PRIORITY_HIGH)
        self.assertEqual(issue[4], "collapse")
        self.assertIn("9.2", issue[3])

    def test_a_full_power_discharge_does_not_fire(self):
        # 11 kW on 25.6 kWh ≈ 0.72 points/min.
        series = [(3000 - 20 * i, 60 - 0.24 * i) for i in range(150)]
        self.assertIsNone(hc.check_soc_collapse(self.db(series), NOW))

    def test_an_interleaved_writer_glitch_does_not_fire(self):
        # Two writers ~2.5 points apart, alternating every few seconds.
        series = []
        for i in range(30):
            series.append((900 - 20 * i, 36.0 + 0.1 * i))
            series.append((892 - 20 * i, 38.5 + 0.1 * i))
        self.assertIsNone(hc.check_soc_collapse(self.db(series), NOW))

    def test_routine_lows_near_the_floor_do_not_fire(self):
        self.assertIsNone(hc.check_soc_collapse(self.db([(600 - 20 * i, 6.0) for i in range(30)]), NOW))

    def test_sitting_well_below_the_floor_fires_as_below_floor(self):
        series = [(1800 - 20 * i, 6.0 - 0.02 * i) for i in range(90)]
        issue = hc.check_soc_collapse(self.db(series), NOW)
        self.assertIsNotNone(issue)
        self.assertEqual(issue[4], "below_floor")

    def test_an_event_older_than_the_window_is_history(self):
        socs = [9.2, 8.1, 6.3, 4.6, 2.8, 1.0]
        old = [(hc.SOC_COLLAPSE_WINDOW_S + 600 - 20 * i, s) for i, s in enumerate(socs)]
        recent = [(600 - 20 * i, 30.0) for i in range(30)]
        self.assertIsNone(hc.check_soc_collapse(self.db(old + recent), NOW))

    def test_rows_after_now_are_ignored(self):
        socs = [9.2, 8.1, 6.3, 4.6, 2.8, 1.0]
        future = [(-600 - 20 * i, s) for i, s in enumerate(socs)]
        steady = [(600 - 20 * i, 30.0) for i in range(30)]
        self.assertIsNone(hc.check_soc_collapse(self.db(steady + future), NOW))

    def test_empty_or_missing_table_does_not_crash(self):
        self.assertIsNone(hc.check_soc_collapse(self.db([]), NOW))
        self.assertIsNone(hc.check_soc_collapse(sqlite3.connect(":memory:"), NOW))


class ModeWriteBudgetTests(unittest.TestCase):
    """check_mode_write_budget counts working-mode changes from the poller's readback since
    Stockholm midnight (NOW = 14:00 local, midnight = 22:00 UTC the day before)."""

    def setUp(self):
        # Most cases below pin the all-writes count; the general scope has its own tests.
        for name, value in (("AUTO_EMULATION", "1"), ("MODE_WRITE_BUDGET_SCOPE", "all")):
            patcher = mock.patch.object(hc, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_general_scope_counts_only_changes_into_general(self):
        with mock.patch.object(hc, "MODE_WRITE_BUDGET_SCOPE", "general"):
            # 11 changes in all, but only 5 of them into General (257): quiet.
            self.assertIsNone(hc.check_mode_write_budget(self.db([257, 771] * 6), NOW))
            # 11 changes into General (22 in all): alerts, and says what it counted.
            issue = hc.check_mode_write_budget(self.db([771, 257] * 11), NOW)
            self.assertIn("11 times today into General", issue[1])

    def test_quiet_while_emulation_is_only_in_shadow(self):
        with mock.patch.object(hc, "AUTO_EMULATION", "shadow"):
            self.assertIsNone(hc.check_mode_write_budget(self.db([257, 771] * 20), NOW))

    @staticmethod
    def db(modes, start_s_ago=3600, with_mode_writes=False):
        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE readings (timestamp TEXT, work_mode_raw INTEGER)")
        con.executemany("INSERT INTO readings VALUES (?, ?)",
                        [(ago(start_s_ago - 20 * i), m) for i, m in enumerate(modes)])
        if with_mode_writes:
            con.execute("CREATE TABLE mode_writes (timestamp TEXT, mode INTEGER, source TEXT)")
            con.executemany("INSERT INTO mode_writes VALUES (?, 771, ?)",
                            [(ago(100), "apply:charge"), (ago(90), "apply:charge"), (ago(80), "revert:shutdown")])
        return con

    def test_at_the_budget_is_quiet(self):
        modes = [257, 771] * 5 + [257]  # 10 changes
        self.assertIsNone(hc.check_mode_write_budget(self.db(modes), NOW))

    def test_over_the_budget_alerts_with_the_source_breakdown(self):
        modes = [257, 771] * 6  # 11 changes
        issue = hc.check_mode_write_budget(self.db(modes, with_mode_writes=True), NOW)
        # A one-shot (key, title, message), keyed by the Stockholm date: at most one push a day.
        self.assertEqual(issue[KEY], hc.ONESHOT_PREFIX + "mode_write_budget:"
                         + NOW.astimezone(hc.STOCKHOLM).date().isoformat())
        self.assertIn("11 times", issue[1])
        self.assertIn("apply:charge 2", issue[2])

    def test_changes_before_stockholm_midnight_do_not_count(self):
        # 15 h ago = 23:00 local yesterday: all of these flips belong to yesterday.
        modes = [257, 771] * 10
        self.assertIsNone(hc.check_mode_write_budget(self.db(modes, start_s_ago=15 * 3600), NOW))

    def test_missing_tables_do_not_crash(self):
        self.assertIsNone(hc.check_mode_write_budget(sqlite3.connect(":memory:"), NOW))
        issue = hc.check_mode_write_budget(self.db([257, 771] * 6), NOW)
        self.assertIn("mode_writes table missing", issue[2])

    def test_zero_budget_turns_it_off(self):
        with mock.patch.object(hc, "MODE_WRITE_BUDGET", 0):
            self.assertIsNone(hc.check_mode_write_budget(self.db([257, 771] * 20), NOW))


if __name__ == "__main__":
    unittest.main()


if __name__ == "__main__":
    unittest.main()
