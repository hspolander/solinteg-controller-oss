import { stockholmParts } from './prices';
import { slotIndex } from './slot-utils';
import { SOLAR_ARRAYS } from './constants';

/**
 * Plausibility gate for a solar forecast before it reaches the planner or the last-good cache.
 * Both live tiers used to take any HTTP 200 at face value: Open-Meteo's
 * `null` irradiance became 0 kWh tagged 'forecast', a Thredds NaN reached the optimizer, and an
 * all-zero day could be saved as the last-good forecast for 8 h. Seen once on the NUC: 08-16,
 * 16:30-17:30, five plans planned the next day's 10-15 window at 0.0 kWh against 36 kWh actual.
 *
 * Throws (so plan.ts falls through to the next tier) when the forecast is implausible as a
 * whole. Missing values in single slots are not an error: those slots fall back to climatology
 * per slot in slotSolarKwh, honestly tagged 'typical'.
 */

/** No slot can exceed this: total nameplate kWp for 15 min, with 20% headroom for cloud-edge
 *  irradiance above 1000 W/m² and a generous calibration. Derived from SOLAR_ARRAYS so it scales
 *  with your own installation (the reference 14.06 kWp gives ~4.2 kWh; its measured peak is
 *  ~3.5). Above it is a unit or parsing error, not weather. */
export const MAX_SOLAR_SLOT_KWH =
  Math.round(SOLAR_ARRAYS.reduce((sum, a) => sum + a.kWp, 0) * 0.25 * 1.2 * 100) / 100;

/** A rounding-level negative (a cumulative-integral delta) is clamped to 0; a larger one is
 *  garbage. */
const NEGATIVE_TOLERANCE_KWH = 0.05;

/** 11:00-12:59 local. Even a dark December noon under thick cloud gives ~20 W/m² of diffuse
 *  light (≈0.06 kWh/slot here), so an exact zero across this whole window is a broken response,
 *  not weather. */
const NOON_FIRST = slotIndex(11, 0);
const NOON_LAST = slotIndex(12, 45);
const MIN_NOON_SLOTS_TO_JUDGE = 4;

/** Returns a cleaned copy: past non-finite slots become 0 (they never reach a plan), small
 *  negatives become 0, future non-finite slots are kept as NaN for the per-slot fallback. */
export function vetSolarForecast(
  forecast: Record<string, number[]>,
  now: Date = new Date(),
): Record<string, number[]> {
  const p = stockholmParts(now);
  const nowIdx = slotIndex(p.hour, p.minute);
  const isFuture = (date: string, idx: number) =>
    date > p.dateStr || (date === p.dateStr && idx >= nowIdx);

  const out: Record<string, number[]> = {};
  let futureFinite = 0;
  for (const [date, slots] of Object.entries(forecast)) {
    if (!Array.isArray(slots) || slots.length !== 96) {
      throw new Error(`solar forecast for ${date} has ${Array.isArray(slots) ? slots.length : 'no'} slots, expected 96`);
    }
    const clean = slots.map((v, idx) => {
      const n = typeof v === 'number' ? v : NaN;
      if (!Number.isFinite(n)) return isFuture(date, idx) ? NaN : 0;
      if (n > MAX_SOLAR_SLOT_KWH || n < -NEGATIVE_TOLERANCE_KWH) {
        throw new Error(`solar forecast ${date} slot ${idx}: ${n} kWh is outside [0, ${MAX_SOLAR_SLOT_KWH}]`);
      }
      if (isFuture(date, idx)) futureFinite++;
      return Math.max(0, n);
    });

    const noon: number[] = [];
    for (let idx = NOON_FIRST; idx <= NOON_LAST; idx++) {
      if (isFuture(date, idx) && Number.isFinite(clean[idx])) noon.push(clean[idx]);
    }
    if (noon.length >= MIN_NOON_SLOTS_TO_JUDGE && noon.every((v) => v === 0)) {
      throw new Error(`solar forecast ${date}: exactly 0 kWh across 11:00-13:00, not a real forecast`);
    }
    out[date] = clean;
  }
  if (futureFinite === 0) throw new Error('solar forecast has no usable value for any coming slot');
  return out;
}
