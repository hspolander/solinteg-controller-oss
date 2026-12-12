/**
 * Price curves + poller-reading telemetry: the `price_snapshots`, `readings`, and `weather`
 * tables.
 *
 * Joining optimizer_runs (forecast, see ./dispatch.ts) against `readings` (actual) by
 * timestamp is the forecast-vs-actual feedback loop described in DESIGN-reserve.md.
 */
import { getDb, readOrFallback } from './core';
import { stockholmParts, stockholmMidnightUtc } from '../prices';
import type { PriceData } from '../prices';
import type { TrailingLoadProfile } from '../load';
import type { FlowReading } from '../actual-flows';
import {
  computeDailyEconomics,
  mergeDailyEconomics,
  priceSlotsToMap,
  stockholmDateOf,
  stockholmSlotKey,
  type EconReading,
  type EconTotals,
  type PriceLookup,
} from '../economics';
import type { PriceSlot } from '../prices';
import { exportBonusOre } from '../constants';

/**
 * Record the price curve as the optimizer saw it. Upsert keyed on date: the last write
 * of the day wins, so the post-13:00 snapshot (today + tomorrow) supersedes the morning's
 * today-only one.
 */
export function logPriceSnapshot(data: PriceData): void {
  const handle = getDb();
  if (!handle) return;
  try {
    handle
      .prepare(
        `INSERT INTO price_snapshots (date, logged_at, has_tomorrow, prices_json)
         VALUES (?, ?, ?, ?)
         ON CONFLICT(date) DO UPDATE SET
           logged_at = excluded.logged_at,
           has_tomorrow = excluded.has_tomorrow,
           prices_json = excluded.prices_json`,
      )
      .run(
        data.today,
        new Date().toISOString(),
        data.hasTomorrow ? 1 : 0,
        JSON.stringify(data.prices),
      );
  } catch (err) {
    // Best-effort (a telemetry failure must never break the page), but silently swallowing
    // this previously hid a real bug: this write failed for ~7 hours overnight 2026-07-02/03
    // while logOptimizerRun kept succeeding every hour on the same data, and there was no way
    // to tell why. Logged now so a recurrence shows up in journalctl instead of vanishing.
    console.error('logPriceSnapshot failed:', err);
  }
}

/**
 * One Stockholm date's price slots as an earlier fetch logged them, or null. Fallback for
 * fetchPricesUncached when the feed is down. A date's slots can sit in two rows:
 * its own (logged that day) and the previous day's (logged after the ~13:00 release, as
 * "tomorrow"). Each row is taken whole and never merged, because the fall-back DST day has two
 * slots per naive 02:xx startTime and a merge by key would collapse them. The caller checks the
 * slot count.
 */
export function readLoggedPriceDay(dateStr: string): PriceSlot[] | null {
  return readOrFallback<PriceSlot[] | null>(null, (handle) => {
    const [y, m, d] = dateStr.split('-').map(Number);
    const prevStr = new Date(Date.UTC(y, m - 1, d - 1)).toISOString().slice(0, 10);
    const rows = handle
      .prepare('SELECT date, prices_json FROM price_snapshots WHERE date IN (?, ?)')
      .all(dateStr, prevStr) as { date: string; prices_json: string }[];
    // Own row first: it was logged later, so it is the newest copy of that day.
    rows.sort((a, b) => (a.date === dateStr ? -1 : 0) - (b.date === dateStr ? -1 : 0));
    for (const row of rows) {
      const slots = (JSON.parse(row.prices_json) as PriceSlot[]).filter((s) =>
        s.startTime.startsWith(dateStr),
      );
      if (slots.length > 0) return slots;
    }
    return null;
  });
}

/**
 * Poller readings, oldest first, optionally restricted to a UTC timestamp range
 * (sinceIso inclusive, beforeIso exclusive — both compared as ISO strings, which sort
 * chronologically for the poller's UTC timestamps). Returns [] if telemetry is off or the
 * `readings` table doesn't exist yet (the poller creates it on its first successful poll).
 */
export function readReadings(sinceIso?: string, beforeIso?: string): EconReading[] {
  // Falls back to [] when the table is absent (poller never ran) or unreadable.
  return readOrFallback([] as EconReading[], (handle) => {
    const where: string[] = [];
    const params: string[] = [];
    if (sinceIso) {
      where.push('timestamp >= ?');
      params.push(sinceIso);
    }
    if (beforeIso) {
      where.push('timestamp < ?');
      params.push(beforeIso);
    }
    const sql =
      'SELECT timestamp, grid_w, battery_w, soc_pct FROM readings' +
      (where.length ? ` WHERE ${where.join(' AND ')}` : '') +
      ' ORDER BY timestamp';
    return handle.prepare(sql).all(...params) as unknown as EconReading[];
  });
}

// buildPriceLookup parses every logged snapshot's JSON (one row per day, ~20 kB each), which
// grows without bound. A day's prices never change once published (day-ahead market), so the
// parsed map is cached and only rebuilt when the newest snapshot's identity changes: a new
// date (first render after midnight, or a late first snapshot after a prices outage) or its
// has_tomorrow flip (the ~13:00 release adding tomorrow's slots).
let priceLookupCache: PriceLookup | null = null;
let priceLookupKey: string | null = null;

/** A price lookup over all logged snapshots: UTC instant → that 15-min slot's buy/sell price. */
export function buildPriceLookup(): PriceLookup {
  return readOrFallback<PriceLookup>(() => null, (handle) => {
    const newest = handle
      .prepare('SELECT date, has_tomorrow FROM price_snapshots ORDER BY date DESC LIMIT 1')
      .get() as { date: string; has_tomorrow: number } | undefined;
    const key = newest ? `${newest.date}:${newest.has_tomorrow}` : 'empty';
    if (priceLookupCache && key === priceLookupKey) return priceLookupCache;

    const rows = handle.prepare('SELECT prices_json FROM price_snapshots').all() as {
      prices_json: string;
    }[];
    const map = priceSlotsToMap(rows.flatMap((r) => JSON.parse(r.prices_json) as PriceSlot[]));
    priceLookupCache = (timestampUtc: string) => map.get(stockholmSlotKey(timestampUtc)) ?? null;
    priceLookupKey = key;
    return priceLookupCache;
  });
}

// Per-day economics for fully elapsed Stockholm days, cached per process. Readings are
// append-only with now-timestamps and past days' prices are fixed, so days before today
// never change — recomputing them on every render made rendering O(all readings ever)
// (~1M rows/year at one reading per 30 s). The cache is rebuilt once per Stockholm day
// (and on process restart); per render only today's readings are read.
let frozenDaily: Map<string, EconTotals> | null = null;
let frozenBoundaryIso: string | null = null;
let frozenForDate: string | null = null;
let frozenRefundPoolKwh = 0; // the refund's grid-origin pool at the boundary, for the live pass

/**
 * Daily buy/sell economics over all logged readings, split at (approximately) today's
 * Stockholm midnight: everything before it comes from the per-day cache above, only
 * readings after it are read and valued per call. The boundary is real Stockholm midnight
 * (stockholmMidnightUtc), also on the DST days; days are bucketed by true Stockholm date in
 * both passes anyway and a date landing in both is summed by mergeDailyEconomics. The one reading straddling
 * the boundary is valued at defaultIntervalMs instead of its real successor gap (≤60 s
 * of one reading per day — noise).
 */
export function readDailyEconomics(now: Date = new Date()): Map<string, EconTotals> {
  return readOrFallback(new Map<string, EconTotals>(), () => {
    const today = stockholmDateOf(now.toISOString());
    if (frozenDaily === null || frozenForDate !== today) {
      const p = stockholmParts(now);
      const boundary = stockholmMidnightUtc(p.year, p.month0, p.day).toISOString();
      const pool = { kwh: 0 };
      frozenDaily = computeDailyEconomics(readReadings(undefined, boundary), buildPriceLookup(), { refundPool: pool });
      frozenRefundPoolKwh = pool.kwh;
      frozenBoundaryIso = boundary;
      frozenForDate = today;
    }
    const live = computeDailyEconomics(readReadings(frozenBoundaryIso!), buildPriceLookup(), {
      refundPool: { kwh: frozenRefundPoolKwh },
    });
    return mergeDailyEconomics(frozenDaily, live);
  });
}

/**
 * Today's poller readings (Stockholm calendar day), timestamp + soc_pct only — the raw
 * material for the chart's "actual" SoC line. Bounded to today for the same reason
 * readDailyEconomics bounds its live pass: readings are append-only, so an unbounded scan
 * grows without limit as the deployment ages.
 */
export function readTodaySocHistory(now: Date = new Date()): { timestamp: string; soc_pct: number }[] {
  // Falls back to [] when the table is absent (poller never ran) or unreadable.
  return readOrFallback([] as { timestamp: string; soc_pct: number }[], (handle) => {
    const p = stockholmParts(now);
    const boundary = stockholmMidnightUtc(p.year, p.month0, p.day).toISOString();
    return handle
      .prepare('SELECT timestamp, soc_pct FROM readings WHERE timestamp >= ? ORDER BY timestamp')
      .all(boundary) as unknown as { timestamp: string; soc_pct: number }[];
  });
}

/**
 * Today's poller readings (Stockholm calendar day), the three fields the chart's plan-vs-actual
 * flow attribution needs (lib/actual-flows.ts) — timestamp, pv_w, house_load_w, battery_w. Same
 * day-boundary pattern as readTodaySocHistory above.
 */
export function readTodayFlowRows(now: Date = new Date()): FlowReading[] {
  // Falls back to [] when the table is absent (poller never ran) or unreadable.
  return readOrFallback([] as FlowReading[], (handle) => {
    const p = stockholmParts(now);
    const boundary = stockholmMidnightUtc(p.year, p.month0, p.day).toISOString();
    return handle
      .prepare(
        'SELECT timestamp, pv_w, house_load_w, battery_w FROM readings WHERE timestamp >= ? ORDER BY timestamp',
      )
      .all(boundary) as unknown as FlowReading[];
  });
}

export interface LatestWeather {
  timestamp: string;
  temp_c: number | null;
  solar_wm2: number | null;
  humidity_pct: number | null;
  wind_ms: number | null;
  rain_day_mm: number | null;
}

/**
 * Most recent weather-station reading (display-only — see app/components/WeatherCard.tsx).
 * The station's irradiance is NOT wired into the optimizer; the solar forecast comes from
 * Open-Meteo (lib/forecast.ts). This only reads the station for the dashboard, so a missing or
 * miscalibrated station degrades the display and nothing else. Returns null when telemetry is
 * off, the weather table doesn't exist yet (the weather poller never polled successfully), or
 * it is empty.
 */
export function readLatestWeather(): LatestWeather | null {
  // Falls back to null when the table is absent (weather poller never ran) or unreadable.
  return readOrFallback<LatestWeather | null>(null, (handle) => {
    const row = handle
      .prepare(
        'SELECT timestamp, temp_c, solar_wm2, humidity_pct, wind_ms, rain_day_mm FROM weather ORDER BY timestamp DESC LIMIT 1',
      )
      .get() as LatestWeather | undefined;
    return row ?? null;
  });
}

// The trailing load profile scans `days` worth of readings (~120k rows at the 10 s cadence),
// so it is cached per Stockholm day per process — the window boundary only moves daily and
// the profile is a multi-day mean, so intra-day staleness is noise. Same pattern (and reason)
// as readDailyEconomics' frozenDaily above.
let loadProfileCache: TrailingLoadProfile | null = null;
let loadProfileKey: string | null = null;

/**
 * Mean household consumption per local hour-of-day over the trailing `days` window, from the
 * poller's own readings — the live replacement for the static Ellevio-fitted hour shape (see
 * lib/load.ts slotConsumptionFromLive for why and how it's consumed). Aggregation happens in
 * SQL over UTC-hour buckets; each bucket is then mapped to its Stockholm local hour here, so
 * a DST transition inside the window lands every bucket in the right local bin instead of
 * being smeared by a fixed offset. Returns null — caller falls back to the static model —
 * when telemetry is off, or coverage is too thin to trust: fewer than `minDays` distinct
 * days, or any local hour entirely absent (a profile with holes would silently plan zero
 * load for that hour). trailingMeanTempC comes from the weather table over the same window
 * and is null-tolerant: without it the caller only loses winter cold-snap scaling, not the
 * profile itself.
 */
export function readTrailingLoadProfile(days = 14, minDays = 5): TrailingLoadProfile | null {
  if (days <= 0) return null;
  // Falls back to null when the readings table is absent (poller never ran) or unreadable.
  return readOrFallback<TrailingLoadProfile | null>(null, (handle) => {
    const now = new Date();
    const key = `${stockholmDateOf(now.toISOString())}:${days}`;
    if (loadProfileCache && key === loadProfileKey) return loadProfileCache;

    const sinceIso = new Date(now.getTime() - days * 86_400_000).toISOString();
    const buckets = handle
      .prepare(
        `SELECT strftime('%Y-%m-%dT%H', timestamp) AS bucket,
                AVG(house_load_w) AS avg_w, COUNT(*) AS n
         FROM readings
         WHERE timestamp >= ? AND house_load_w IS NOT NULL
         GROUP BY bucket`,
      )
      .all(sinceIso) as { bucket: string; avg_w: number; n: number }[];

    const sumW = new Array<number>(24).fill(0);
    const count = new Array<number>(24).fill(0);
    const localDays = new Set<string>();
    for (const b of buckets) {
      const p = stockholmParts(new Date(`${b.bucket}:00:00Z`));
      sumW[p.hour] += b.avg_w * b.n;
      count[p.hour] += b.n;
      localDays.add(p.dateStr);
    }
    if (localDays.size < minDays || count.some((n) => n === 0)) return null;

    // Mean W over an hour ≈ kWh in that hour (the poller's cadence is uniform within it).
    const hourKwh = sumW.map((s, h) => s / count[h] / 1000);

    let trailingMeanTempC: number | null = null;
    try {
      const t = handle
        .prepare('SELECT AVG(temp_c) AS mean_c FROM weather WHERE timestamp >= ?')
        .get(sinceIso) as { mean_c: number | null } | undefined;
      trailingMeanTempC = t?.mean_c ?? null;
    } catch {
      trailingMeanTempC = null; // weather table absent — profile still usable without scaling
    }

    loadProfileCache = { hourKwh, trailingMeanTempC, days: localDays.size };
    loadProfileKey = key;
    return loadProfileCache;
  });
}

/**
 * Every known spot price (öre, excl. VAT) for a 'YYYY-MM' month, one per quarter-hour: from
 * price_snapshots plus `extra` (the prices just fetched, in case the snapshot write lags).
 * Spot = the stored sell price minus exportBonusOre for that slot. Later snapshots win on
 * duplicates. [] off-NUC or when the table is absent, which makes the subsidy credit 0.
 */
export function readMonthSpotOre(month: string, extra: PriceSlot[] = []): number[] {
  const bySlot = new Map<string, number>();
  const add = (slot: PriceSlot) => {
    if (slot.startTime.startsWith(month)) bySlot.set(slot.startTime, slot.price - exportBonusOre(slot.startTime));
  };
  readOrFallback(null, (handle) => {
    const rows = handle
      .prepare('SELECT prices_json FROM price_snapshots WHERE date >= ? AND date <= ? ORDER BY date')
      .all(`${month}-01`, `${month}-31`) as { prices_json: string }[];
    for (const r of rows) for (const slot of JSON.parse(r.prices_json) as PriceSlot[]) add(slot);
    return null;
  });
  for (const slot of extra) add(slot);
  return [...bySlot.values()];
}
