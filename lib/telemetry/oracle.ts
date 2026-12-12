/**
 * Hindsight-oracle wiring: everything app/api/oracle/route.ts needs to score a day
 * (lib/oracle.ts computes; this module reads the inputs and upserts the result into
 * `oracle_daily`) plus the summary rows the dashboard's Facit card reads back
 * (lib/oracle-card.ts).
 */
import { getDb, readOrFallback } from './core';
import type { PriceSlot } from '../prices';
import type { OracleReadingRow, ArmedEventRow, OracleDayRow, ShadowScore } from '../oracle';
import { SHADOW_SCORE_VERSION } from '../oracle';

/**
 * One scored day from oracle_daily, as the dashboard's Facit card consumes it
 * (lib/oracle-card.ts). Money fields are öre; regret splits can be NULL when the
 * terminal-constrained DP was infeasible for that day (see deploy/schema.sql).
 */
export interface OracleDaySummaryRow {
  date: string; // Stockholm day D
  status: string; // 'ok' | 'shadow' | 'degraded' | 'skipped_no_readings'
  armedFraction: number | null;
  regretOre: number | null;
  regretIntradayOre: number | null;
  regretCarryOre: number | null;
  achievedTotalOre: number | null;
  oracleTotalOre: number | null;
  baselineNetOre: number | null;
  // Shadow score of the Solinteg optimizer's own day-ahead plan (persisted inside
  // diagnostics_json by the nightly shadow sweep — see app/api/oracle/route.ts). shadowScored
  // is the backfill sentinel: true iff the stored blob's shadowVersion matches
  // SHADOW_SCORE_VERSION, so pre-sweep rows (no blob), pre-versioning rows, and rows scored
  // under an older arithmetic all read false and get re-scored once. Optional so existing
  // plain-row constructors (tests, fixtures) stay valid — every row readRecentOracleDays
  // returns has them set.
  shadowScored?: boolean;
  shadowDayAheadRegretOre?: number | null;
  shadowDayAheadTotalOre?: number | null;
}

/**
 * Per-month oracle sums for the Elhandel card's month tile. Only per-day DIFFERENCES are summed:
 * each day's totals carry a continuation credit for D+1, so summing the totals themselves
 * would count every boundary twice, while the differences (regret, achieved − self-use) are
 * additive day by day. Every scored status counts (Henrik's call, 2026-11-01); unscorable days
 * (NULL regret) are left out and show up as a lower `scoredDays`.
 */
export interface OracleMonthRow {
  month: string; // "YYYY-MM"
  scoredDays: number;
  regretOre: number; // Σ oracle − achieved
  selfUseDays: number; // days that also carry a self-use counterfactual
  controlGainOre: number; // Σ achieved − self-use, over those days
}

export function readOracleMonths(): OracleMonthRow[] {
  // Spread into plain objects: node:sqlite rows have a null prototype, which React refuses to
  // pass from a server component to a client one (it took the whole dashboard down 2026-11-01).
  return readOrFallback([] as OracleMonthRow[], (handle) =>
    (handle
      .prepare(
        `SELECT substr(date, 1, 7) AS month,
                COUNT(*) AS scoredDays,
                SUM(regret_ore) AS regretOre,
                COUNT(selfuse_total_ore) AS selfUseDays,
                COALESCE(SUM(achieved_total_ore - selfuse_total_ore), 0) AS controlGainOre
         FROM oracle_daily WHERE regret_ore IS NOT NULL
         GROUP BY month ORDER BY month`,
      )
      .all() as unknown as OracleMonthRow[]).map((r) => ({ ...r })),
  );
}

/**
 * The last `limit` scored days from oracle_daily, oldest first (most recent last) —
 * feeds the dashboard's Facit card. All statuses are returned (the card renders
 * non-'ok' days muted rather than hiding them); returns [] if the table doesn't
 * exist yet (first sweep hasn't run) or telemetry is off.
 */
export function readRecentOracleDays(limit = 14): OracleDaySummaryRow[] {
  return readOrFallback([] as OracleDaySummaryRow[], (handle) => {
    const rows = handle
      .prepare(
        `SELECT date, status, armed_fraction, regret_ore, regret_intraday_ore,
                regret_carry_ore, achieved_total_ore, oracle_total_ore, baseline_net_ore,
                diagnostics_json
         FROM oracle_daily ORDER BY date DESC LIMIT ?`,
      )
      .all(limit) as {
      date: string;
      status: string;
      armed_fraction: number | null;
      regret_ore: number | null;
      regret_intraday_ore: number | null;
      regret_carry_ore: number | null;
      achieved_total_ore: number | null;
      oracle_total_ore: number | null;
      baseline_net_ore: number | null;
      diagnostics_json: string | null;
    }[];
    return rows
      .map((r) => {
        // The shadow score lives under diagnostics_json.shadow (folded in by the nightly
        // shadow sweep). shadowScored is true only for a parseable blob whose shadowVersion
        // matches — anything else (absent key, malformed blob, older version) reads false and
        // triggers a one-time re-score, whose write then replaces the blob with a current one
        // (so a malformed blob self-heals on the next sweep rather than recomputing forever).
        let shadow: { shadowVersion?: number; dayAhead?: ShadowScore | null } | null = null;
        try {
          const diag = JSON.parse(r.diagnostics_json ?? 'null');
          if (diag && typeof diag === 'object' && 'shadow' in diag) shadow = diag.shadow ?? null;
        } catch {
          /* leave shadow null */
        }
        // A version mismatch is treated as unscored THROUGHOUT: the sweep re-scores the row,
        // and until it has, the stale-arithmetic numbers are withheld rather than served.
        const scored = shadow?.shadowVersion === SHADOW_SCORE_VERSION;
        return {
          date: r.date,
          status: r.status,
          armedFraction: r.armed_fraction,
          regretOre: r.regret_ore,
          regretIntradayOre: r.regret_intraday_ore,
          regretCarryOre: r.regret_carry_ore,
          achievedTotalOre: r.achieved_total_ore,
          oracleTotalOre: r.oracle_total_ore,
          baselineNetOre: r.baseline_net_ore,
          shadowScored: scored,
          shadowDayAheadRegretOre: scored ? (shadow?.dayAhead?.regretOre ?? null) : null,
          shadowDayAheadTotalOre: scored ? (shadow?.dayAhead?.totalOre ?? null) : null,
        };
      })
      .reverse();
  });
}

/** Full poller rows for oracle scoring, oldest first, UTC ISO range [sinceIso, beforeIso).
 *  Falls back to [] when the readings table is absent (poller never ran) or unreadable. */
export function readOracleReadings(sinceIso: string, beforeIso: string): OracleReadingRow[] {
  return readOrFallback([] as OracleReadingRow[], (handle) =>
    handle
      .prepare(
        `SELECT timestamp, pv_w, house_load_w, soc_kwh, grid_w
         FROM readings WHERE timestamp >= ? AND timestamp < ? ORDER BY timestamp`,
      )
      .all(sinceIso, beforeIso) as unknown as OracleReadingRow[],
  );
}

/** One day's logged price curve; prices holds that day's slots + tomorrow's when has_tomorrow. */
export function readPriceSnapshot(date: string): { hasTomorrow: boolean; prices: PriceSlot[] } | null {
  return readOrFallback<{ hasTomorrow: boolean; prices: PriceSlot[] } | null>(null, (handle) => {
    const row = handle
      .prepare('SELECT has_tomorrow, prices_json FROM price_snapshots WHERE date = ?')
      .get(date) as { has_tomorrow: number; prices_json: string } | undefined;
    if (!row) return null;
    return { hasTomorrow: row.has_tomorrow === 1, prices: JSON.parse(row.prices_json) as PriceSlot[] };
  });
}

/** Dispatch-loop decisions (armed flag + outcome) in a UTC range, for armed-coverage scoring.
 *  Falls back to [] when the control_actions table is absent (loop never ran) or unreadable. */
export function readArmedEvents(sinceIso: string, beforeIso: string): ArmedEventRow[] {
  return readOrFallback([] as ArmedEventRow[], (handle) =>
    handle
      .prepare(
        `SELECT timestamp, armed, outcome
         FROM control_actions WHERE timestamp >= ? AND timestamp < ? ORDER BY timestamp`,
      )
      .all(sinceIso, beforeIso) as unknown as ArmedEventRow[],
  );
}

/** Dates that already have an oracle_daily row, within [sinceDate, beforeDate) — for the
 *  nightly sweep to skip. Statuses are returned so callers can distinguish a scored day from
 *  one recorded as unscorable. */
export function readOracleDates(sinceDate: string, beforeDate: string): Map<string, string> {
  return readOrFallback(new Map<string, string>(), (handle) => {
    const rows = handle
      .prepare('SELECT date, status FROM oracle_daily WHERE date >= ? AND date < ?')
      .all(sinceDate, beforeDate) as { date: string; status: string }[];
    return new Map(rows.map((r) => [r.date, r.status]));
  });
}

/** Scored days (non-NULL regret) still missing the self-use counterfactual — the rows scored
 *  before it existed — with the achieved total each was stored with. */
export function readOracleSelfUseGaps(): { date: string; achievedTotalOre: number }[] {
  return readOrFallback([] as { date: string; achievedTotalOre: number }[], (handle) =>
    handle
      .prepare(
        `SELECT date, achieved_total_ore AS achievedTotalOre FROM oracle_daily
         WHERE regret_ore IS NOT NULL AND achieved_total_ore IS NOT NULL AND selfuse_total_ore IS NULL
         ORDER BY date`,
      )
      .all() as unknown as { date: string; achievedTotalOre: number }[],
  );
}

/** Fill ONLY the self-use columns of an existing row, and only while they are still NULL, so
 *  this can never touch a row's scored figures or overwrite a full rescoring's own value. */
export function updateOracleSelfUse(date: string, selfUseTotalOre: number, selfUseEndSocKwh: number): boolean {
  const handle = getDb();
  if (!handle) return false;
  try {
    const res = handle
      .prepare(
        `UPDATE oracle_daily SET selfuse_total_ore = ?, selfuse_end_soc_kwh = ?
         WHERE date = ? AND selfuse_total_ore IS NULL`,
      )
      .run(selfUseTotalOre, selfUseEndSocKwh, date);
    return Number(res.changes) === 1;
  } catch (err) {
    console.error('updateOracleSelfUse failed:', err);
    return false;
  }
}

/** Upsert one scored day. Returns false when telemetry is off or the write failed. */
export function upsertOracleDaily(row: OracleDayRow): boolean {
  const handle = getDb();
  if (!handle) return false;
  try {
    handle
      .prepare(
        `INSERT INTO oracle_daily (
           date, computed_at, status, armed_fraction, reading_coverage,
           start_soc_kwh, achieved_end_soc_kwh, oracle_end_soc_kwh,
           baseline_net_ore, achieved_cash_ore, achieved_wear_ore,
           achieved_continuation_ore, achieved_total_ore,
           oracle_day_cash_ore, oracle_day_wear_ore, oracle_total_ore,
           regret_ore, regret_intraday_ore, regret_carry_ore,
           params_json, oracle_dispatch_json, diagnostics_json,
           selfuse_total_ore, selfuse_end_soc_kwh
         ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
         ON CONFLICT(date) DO UPDATE SET
           computed_at = excluded.computed_at,
           status = excluded.status,
           armed_fraction = excluded.armed_fraction,
           reading_coverage = excluded.reading_coverage,
           start_soc_kwh = excluded.start_soc_kwh,
           achieved_end_soc_kwh = excluded.achieved_end_soc_kwh,
           oracle_end_soc_kwh = excluded.oracle_end_soc_kwh,
           baseline_net_ore = excluded.baseline_net_ore,
           achieved_cash_ore = excluded.achieved_cash_ore,
           achieved_wear_ore = excluded.achieved_wear_ore,
           achieved_continuation_ore = excluded.achieved_continuation_ore,
           achieved_total_ore = excluded.achieved_total_ore,
           oracle_day_cash_ore = excluded.oracle_day_cash_ore,
           oracle_day_wear_ore = excluded.oracle_day_wear_ore,
           oracle_total_ore = excluded.oracle_total_ore,
           regret_ore = excluded.regret_ore,
           regret_intraday_ore = excluded.regret_intraday_ore,
           regret_carry_ore = excluded.regret_carry_ore,
           params_json = excluded.params_json,
           oracle_dispatch_json = excluded.oracle_dispatch_json,
           diagnostics_json = excluded.diagnostics_json,
           selfuse_total_ore = excluded.selfuse_total_ore,
           selfuse_end_soc_kwh = excluded.selfuse_end_soc_kwh`,
      )
      .run(
        row.date,
        new Date().toISOString(),
        row.status,
        row.armedFraction,
        row.readingCoverage,
        row.startSocKwh,
        row.achievedEndSocKwh,
        row.oracleEndSocKwh,
        row.baselineNetOre,
        row.achievedCashOre,
        row.achievedWearOre,
        row.achievedContinuationOre,
        row.achievedTotalOre,
        row.oracleDayCashOre,
        row.oracleDayWearOre,
        row.oracleTotalOre,
        row.regretOre,
        row.regretIntradayOre,
        row.regretCarryOre,
        JSON.stringify(row.params),
        row.oracleDispatchD ? JSON.stringify(row.oracleDispatchD) : null,
        JSON.stringify(row.diagnostics),
        row.selfUseTotalOre ?? null,
        row.selfUseEndSocKwh ?? null,
      );
    return true;
  } catch (err) {
    console.error('upsertOracleDaily failed:', err); // same visibility rule as readings.ts's logPriceSnapshot
    return false;
  }
}
