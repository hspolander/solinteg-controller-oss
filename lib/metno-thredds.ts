import { cacheLife } from 'next/cache';
import { ghiToKwh } from './solar';
import { slotIndex } from './slot-utils';
import { solarCalibrationByMonth } from './consumption-data';
import { SITE_LATITUDE, SITE_LONGITUDE } from './constants';

// Second-tier fallback for fetchSolarForecast/fetchDailyMeanTemp (lib/forecast.ts): when
// Open-Meteo itself errors (a transient 502/503/timeout, not a sustained model outage), fetch the same MET Nordic model straight
// from MET Norway's own Thredds server instead of giving up straight to seasonal-average
// climatology. Only meaningful when SOLAR_FORECAST_MODEL is 'metno_nordic' (see DOMAIN.md §5) —
// this fetches that exact model by a different transport, not a substitute for whatever else you
// configured, so the caller (lib/plan.ts) only reaches for it in that case.
//
// api.met.no's friendly Locationforecast API doesn't carry solar radiation at all (checked
// 2026-07-20 against its own docs/FAQ) — the raw MET Nordic shortwave-radiation grid only
// exists on thredds.met.no as gridded NetCDF, hence this being a direct OPeNDAP point-query
// rather than a simple second JSON endpoint.
//
// RELIABILITY-only, not an accuracy-equivalent alternative: backtested 2026-07-25 against the
// site's own station over 2026-07-01..07-25, TWO ways (scripts/tools/compare-thredds-
// fallback.mjs - a naive single-run version and a corrected multi-run-stitched version that
// fairly matches Open-Meteo's own reconstruction method). Both agree: this direct fetch's
// simple nearest-grid-cell lookup measures MAE ~103 W/m2 vs. Open-Meteo's ~78 (+~30% worse),
// losing head-to-head ~32% of shared daylight hours, consistently across sky conditions - not
// a lead-time artifact. Keep this as a fallback for when Open-Meteo is unreachable, not as
// something to promote to primary or blend in - the two paths are not equivalent in accuracy,
// only in nominal model choice. Likely fixable (untested) via bilinear/area-weighted grid
// interpolation instead of nearest-cell, if ever worth the effort.
//
// Grid: 1km Lambert Conformal Conic, tangent at 63°N, central meridian 15°E
// (+proj=lcc +lat_0=63 +lon_0=15 +lat_1=63 +lat_2=63 +R=6371000) — read live from the dataset's
// own .das 2026-07-20, not documented anywhere as a stable public contract, so this is pinned to
// what was observed, not derived from a spec. Grid origin/spacing (x0, y0, cell size, 1796x2321
// extent) likewise read from the x/y coordinate arrays themselves. Covers Norway/Sweden/Denmark/
// Finland only (same domain as metno_nordic itself) — outside that, see the bounds check below.
const LCC_LAT0 = (63 * Math.PI) / 180;
const LCC_LON0 = (15 * Math.PI) / 180;
const LCC_R = 6371000;
const GRID_X0 = -897442.2;
const GRID_Y0 = -1104322.0;
const GRID_CELL_M = 1000;
const GRID_NX = 1796;
const GRID_NY = 2321;

// Lambert Conformal Conic forward projection (tangent case, since lat_1 = lat_2 = lat_0 here) —
// Snyder's formulas. Returns the nearest grid cell to SITE_LATITUDE/SITE_LONGITUDE, or null if
// that falls outside the grid's 1796x2321 extent (i.e. your site isn't in the Nordic domain
// metno_nordic covers — see DOMAIN.md §5). Verified live 2026-07-20 that an in-domain cell's own
// lat/lon (fetched back from the dataset) lands within ~400m of the site, well inside 1 cell.
function siteGridIndex(): { ix: number; iy: number } | null {
  const lat = (SITE_LATITUDE * Math.PI) / 180;
  const lon = (SITE_LONGITUDE * Math.PI) / 180;
  const n = Math.sin(LCC_LAT0);
  const F = (Math.cos(LCC_LAT0) * Math.tan(Math.PI / 4 + LCC_LAT0 / 2) ** n) / n;
  const rho0 = (LCC_R * F) / Math.tan(Math.PI / 4 + LCC_LAT0 / 2) ** n;
  const rho = (LCC_R * F) / Math.tan(Math.PI / 4 + lat / 2) ** n;
  const theta = n * (lon - LCC_LON0);
  const x = rho * Math.sin(theta);
  const y = rho0 - rho * Math.cos(theta);
  const ix = Math.round((x - GRID_X0) / GRID_CELL_M);
  const iy = Math.round((y - GRID_Y0) / GRID_CELL_M);
  if (ix < 0 || ix >= GRID_NX || iy < 0 || iy >= GRID_NY) return null;
  return { ix, iy };
}

// Deliberately its own constant, not the shared FETCH_TIMEOUT_MS (tuned for Open-Meteo's fast
// JSON responses): a single OPeNDAP point query here measured ~3.5s over plain curl against
// metpplatest (2026-09-22, the full 44-hour/2-variable production query, no server load spike
// involved) — this endpoint subsets a live NetCDF file server-side per request rather than
// serving from a fast path, so a short timeout would make the fallback itself flaky on exactly
// the days it's needed. Kept well above the observed time rather than tightened to it.
const THREDDS_FETCH_TIMEOUT_MS = 25_000;

// Identifies this client per MET Norway's ToS (a missing/generic UA gets throttled or blocked,
// not just frowned upon — see api.met.no/doc/TermsOfService). Points at the project repo rather
// than a personal contact since this same default runs on every self-hoster's install.
const THREDDS_USER_AGENT = 'solinteg-controller/1.0 (+https://github.com/hspolander/solinteg-controller-oss)';
const SHORTWAVE_VAR = 'integral_of_surface_downwelling_shortwave_flux_in_air_wrt_time';
const TEMP_VAR = 'air_temperature_2m';
// This only needs ~2 days ahead (matching Open-Meteo's forecast_days=2); every metpplatest run
// observed 2026-09-22 carried 59 forecast hours, so 44 stays well under that with margin.
const FORECAST_HOURS = 44;
// How many HOURLY runs to walk back if the latest expected one isn't published/reachable yet.
// metpplatest publishes roughly on the hour (observed 2026-09-22: a run's own `history`
// attribute was timestamped ~26 min after its nominal hour) — walking back a few hours covers a
// slow publish without hardcoding the exact lag. 4 attempts means "up to ~4h behind wall-clock".
const RUN_LOOKBACK_ATTEMPTS = 4;

// metpplatest, not metpparchive: metpparchive (yyyy/mm/dd/-nested, 6-hourly runs) started
// 404ing on its whole catalog path, confirmed live 2026-09-22 across every date tried, including
// a run that had served fine the day before. It looks like a rolling-retention archive that a
// just-issued run hadn't been populated into yet, not a "latest" mirror, so a client that only
// ever wants the newest run was never well served by it. metpplatest is what MET Norway actually
// publishes near-real-time runs to — same underlying MEPS model and same 1km LCC grid (confirmed
// live 2026-09-22 by reading its own .das/.dds back), just a flat directory of hourly-named
// files instead of metpparchive's dated 6-hourly ones. No dated subdirectory here on purpose;
// metpplatest doesn't have one.
function runFileUrl(runTime: Date): string {
  const yyyy = runTime.getUTCFullYear();
  const mm = String(runTime.getUTCMonth() + 1).padStart(2, '0');
  const dd = String(runTime.getUTCDate()).padStart(2, '0');
  const hh = String(runTime.getUTCHours()).padStart(2, '0');
  return (
    `https://thredds.met.no/thredds/dodsC/metpplatest/` +
    `met_forecast_1_0km_nordic_${yyyy}${mm}${dd}T${hh}Z.nc`
  );
}

// Most recent hour boundary at or before `from` — metpplatest publishes (roughly) hourly.
function latestRunBoundary(from: Date): Date {
  const d = new Date(from);
  d.setUTCMinutes(0, 0, 0);
  return d;
}

// The OPeNDAP ASCII response repeats each requested Grid variable as a
// "<var>.<var>[N][1][1]" block followed by "[i][0], value" lines — parse just that value
// column for the given variable name (skipping the trailing time/y/x coordinate-map blocks
// the server always appends, which use a different header).
function extractSeries(text: string, varName: string): number[] {
  const lines = text.split('\n');
  const header = `${varName}.${varName}[`;
  const startIdx = lines.findIndex((l) => l.startsWith(header));
  if (startIdx === -1) throw new Error(`met.no thredds: response missing ${varName}`);
  const values: number[] = [];
  for (let i = startIdx + 1; i < lines.length; i++) {
    const m = lines[i].match(/^\[\d+\]\[0\], (.+)$/);
    if (!m) break;
    values.push(parseFloat(m[1]));
  }
  return values;
}

async function fetchPointSeries(
  runTime: Date,
  ix: number,
  iy: number,
): Promise<{ shortwaveCumulative: number[]; tempKelvin: number[] }> {
  const range = `0:1:${FORECAST_HOURS - 1}`;
  // The subset brackets MUST be percent-encoded. thredds.met.no is fronted by Tomcat, which
  // rejects a raw `[`/`]` anywhere in the request target with a 400 "Invalid character found in
  // the request target ... The valid characters are defined in RFC 7230 and RFC 3986". That
  // enforcement arrived after this client was first written against the service in July 2026.
  // The failure mode is worth understanding before you touch this: every run in the walk-back
  // 400s identically and instantly, and fetchLatestRun throws the OLDEST attempt's error, so the
  // log names a run from RUN_LOOKBACK_ATTEMPTS hours earlier and reads like "met.no has not
  // published yet" rather than like a bug here. Since this whole path only runs when the primary
  // source has already failed, a break here can sit unnoticed until the day you actually need it.
  const selector = (v: string) => `${v}%5B${range}%5D%5B${iy}%5D%5B${ix}%5D`;
  const url = `${runFileUrl(runTime)}.ascii?${selector(SHORTWAVE_VAR)},${selector(TEMP_VAR)}`;
  const res = await fetch(url, {
    headers: { 'User-Agent': THREDDS_USER_AGENT },
    signal: AbortSignal.timeout(THREDDS_FETCH_TIMEOUT_MS),
  });
  if (!res.ok) throw new Error(`met.no thredds fetch failed: ${res.status}`);
  const text = await res.text();
  return {
    shortwaveCumulative: extractSeries(text, SHORTWAVE_VAR),
    tempKelvin: extractSeries(text, TEMP_VAR),
  };
}

async function fetchLatestRun(): Promise<{
  runTime: Date;
  shortwaveCumulative: number[];
  tempKelvin: number[];
}> {
  const grid = siteGridIndex();
  if (!grid) {
    throw new Error(
      'met.no thredds: SITE_LATITUDE/SITE_LONGITUDE fall outside the MET Nordic grid ' +
        '(Norway/Sweden/Denmark/Finland only) — see DOMAIN.md §5',
    );
  }
  const { ix, iy } = grid;
  let runTime = latestRunBoundary(new Date());
  let lastErr: unknown;
  for (let attempt = 0; attempt < RUN_LOOKBACK_ATTEMPTS; attempt++) {
    try {
      const { shortwaveCumulative, tempKelvin } = await fetchPointSeries(runTime, ix, iy);
      return { runTime, shortwaveCumulative, tempKelvin };
    } catch (err) {
      lastErr = err;
      runTime = new Date(runTime.getTime() - 3600 * 1000);
    }
  }
  throw lastErr instanceof Error ? lastErr : new Error('met.no thredds: all recent runs failed');
}

async function fetchMetNordicDirect() {
  'use cache';
  // Same cache window as fetchSolarForecast/fetchDailyMeanTemp (lib/forecast.ts) — this is
  // only ever reached when Open-Meteo has already failed, so there's no reason to refresh it
  // any more eagerly than the primary source.
  cacheLife({ revalidate: 3600, expire: 8 * 3600 });
  return fetchLatestRun();
}

// Liveness probe for this whole tier, exercised on purpose by GET /api/weather-fallback-check
// (see healthcheck.py's check_weather_fallback_dead). Resolves to the run it reached; throws
// whatever fetchLatestRun threw.
//
// Deliberately NOT routed through fetchMetNordicDirect: that wrapper is `'use cache'`, so a
// probe through it could keep answering from an hours-old cached success while the live path
// fails — which is precisely what this exists to catch. It also must stay a *caller* of
// fetchLatestRun rather than building its own request: the breakage that motivated it was in
// the URL this module constructs (raw OPeNDAP brackets, see fetchPointSeries), so any probe
// with a URL of its own would have passed happily while the real tier was dead.
export async function probeMetNordicDirect(): Promise<{ runIso: string; hours: number }> {
  const { runTime, shortwaveCumulative } = await fetchLatestRun();
  return { runIso: runTime.toISOString(), hours: shortwaveCumulative.length };
}

// Converts a UTC instant to its Europe/Stockholm calendar date + wall-clock hour via Intl (not
// manual +1/+2 arithmetic, which gets the spring/autumn DST transitions wrong) — Intl's IANA tz
// data handles that correctly for free. If you've adapted SITE_LATITUDE/SITE_LONGITUDE outside
// Sweden but still within the Nordic grid, change this to your own local IANA zone.
function stockholmDateHour(utcMs: number): { date: string; hour: number } {
  const parts = Object.fromEntries(
    new Intl.DateTimeFormat('en-CA', {
      timeZone: 'Europe/Stockholm',
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      hour12: false,
    })
      .formatToParts(new Date(utcMs))
      .map((p) => [p.type, p.value]),
  );
  const hour = parseInt(parts.hour, 10) % 24; // ICU emits "24" for midnight with hour12:false
  return { date: `${parts.year}-${parts.month}-${parts.day}`, hour };
}

// Same shape/units as fetchSolarForecast: date → 96-element kWh-per-15-min-slot array. Unlike
// Open-Meteo's hourly labels, the raw MET Nordic series has no alignment ambiguity — index i is
// unambiguously the cumulative shortwave-radiation integral i hours after this run's own
// forecast_reference_time, so hour i's average is just the delta to i+1 divided by 3600s.
export async function fetchSolarForecastDirect(): Promise<Record<string, number[]>> {
  const { runTime, shortwaveCumulative } = await fetchMetNordicDirect();
  const result: Record<string, number[]> = {};
  for (let i = 0; i < shortwaveCumulative.length - 1; i++) {
    const hourStartUtcMs = runTime.getTime() + i * 3600_000;
    const avgWm2 = (shortwaveCumulative[i + 1] - shortwaveCumulative[i]) / 3600;
    const { date, hour } = stockholmDateHour(hourStartUtcMs);
    const month = parseInt(date.slice(5, 7), 10);
    const cal = solarCalibrationByMonth[month - 1];
    const kwhPerSlot = Math.round(((ghiToKwh(avgWm2) * cal) / 4) * 100) / 100;
    // NaN, not 0, for hours this run does not cover: a 0 read as a confident "dark" forecast.
    // vetSolarForecast zeroes the past ones and slotSolarKwh falls back per slot for the rest.
    if (!result[date]) result[date] = new Array(96).fill(NaN);
    for (let minute = 0; minute < 60; minute += 15) {
      result[date][slotIndex(hour, minute)] = kwhPerSlot;
    }
  }
  return result;
}

// Same shape as fetchDailyMeanTemp: date → forecast daily mean outdoor temperature (°C).
// air_temperature_2m is instantaneous per hour (not cumulative like shortwave), so this is a
// plain mean of the run's hourly readings that fall on each Stockholm calendar date.
export async function fetchDailyMeanTempDirect(): Promise<Record<string, number>> {
  const { runTime, tempKelvin } = await fetchMetNordicDirect();
  const byDate = new Map<string, { sum: number; n: number }>();
  for (let i = 0; i < tempKelvin.length; i++) {
    const { date } = stockholmDateHour(runTime.getTime() + i * 3600_000);
    const acc = byDate.get(date) ?? { sum: 0, n: 0 };
    acc.sum += tempKelvin[i] - 273.15;
    acc.n += 1;
    byDate.set(date, acc);
  }
  const result: Record<string, number> = {};
  for (const [date, { sum, n }] of byDate) result[date] = Math.round((sum / n) * 10) / 10;
  return result;
}
