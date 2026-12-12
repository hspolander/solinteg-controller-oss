import { describe, it, expect } from 'vitest';
import { vetSolarForecast, MAX_SOLAR_SLOT_KWH } from '../solar-forecast-check';
import { slotIndex, slotSolarKwh } from '../slot-utils';

// Both live forecast tiers took any HTTP 200 at face value. On 08-16
// five plans carried a 0.0 kWh 'forecast' across the next day's whole 10-15 window (36 kWh
// actual), and that zero day could become the last-good cache for 8 h.

/** A plausible day: a bell from 06:00 to 20:00 peaking at 2 kWh/slot. */
function sunnyDay(): number[] {
  return Array.from({ length: 96 }, (_, i) => {
    const h = i / 4;
    return h < 6 || h >= 20 ? 0 : Math.round(2 * Math.sin(((h - 6) / 14) * Math.PI) * 100) / 100;
  });
}

// 08:00 Stockholm (CEST) on 2026-08-16: today's noon is still ahead.
const MORNING = new Date('2026-08-16T06:00:00Z');
// 16:30 Stockholm: today's noon has passed; tomorrow's is ahead (the 08-16 incident time).
const AFTERNOON = new Date('2026-08-16T14:30:00Z');

describe('vetSolarForecast', () => {
  it('passes a plausible two-day forecast through unchanged', () => {
    const f = { '2026-08-16': sunnyDay(), '2026-08-17': sunnyDay() };
    expect(vetSolarForecast(f, MORNING)).toEqual(f);
  });

  it('rejects the 08-16 shape: tomorrow exactly zero across noon', () => {
    const tomorrow = sunnyDay().map((v, i) => (i >= slotIndex(10, 0) && i < slotIndex(15, 0) ? 0 : v));
    expect(() => vetSolarForecast({ '2026-08-16': sunnyDay(), '2026-08-17': tomorrow }, AFTERNOON))
      .toThrow(/2026-08-17: exactly 0 kWh across 11:00-13:00/);
  });

  it('does not judge a noon window that is already in the past', () => {
    const today = sunnyDay().map((v, i) => (i < slotIndex(14, 0) ? 0 : v)); // e.g. Thredds run start
    expect(() => vetSolarForecast({ '2026-08-16': today, '2026-08-17': sunnyDay() }, AFTERNOON)).not.toThrow();
  });

  it('accepts a dark December day that is small but not zero', () => {
    const dim = Array.from({ length: 96 }, (_, i) => (i >= slotIndex(9, 0) && i < slotIndex(15, 0) ? 0.03 : 0));
    expect(() => vetSolarForecast({ '2026-12-12': dim }, new Date('2026-12-12T07:00:00Z'))).not.toThrow();
  });

  it('rejects a value no array here can produce (a unit error)', () => {
    const day = sunnyDay();
    day[50] = 250; // W/m² passed through unconverted
    expect(() => vetSolarForecast({ '2026-08-17': day }, AFTERNOON)).toThrow(/is outside \[0, /);
    expect(MAX_SOLAR_SLOT_KWH).toBeCloseTo(14.06 * 0.25 * 1.2, 1); // the reference SOLAR_ARRAYS
  });

  it('rejects a clearly negative value but clamps a rounding-level one', () => {
    const tiny = sunnyDay();
    tiny[30] = -0.01;
    expect(vetSolarForecast({ '2026-08-17': tiny }, AFTERNOON)['2026-08-17'][30]).toBe(0);
    const bad = sunnyDay();
    bad[30] = -1;
    expect(() => vetSolarForecast({ '2026-08-17': bad }, AFTERNOON)).toThrow(/outside/);
  });

  it('zeroes missing PAST slots and keeps missing FUTURE ones as NaN for the per-slot fallback', () => {
    const today = sunnyDay();
    today[slotIndex(7, 0)] = NaN; // past at 16:30
    today[slotIndex(18, 0)] = NaN; // future
    const out = vetSolarForecast({ '2026-08-16': today, '2026-08-17': sunnyDay() }, AFTERNOON);
    expect(out['2026-08-16'][slotIndex(7, 0)]).toBe(0);
    expect(out['2026-08-16'][slotIndex(18, 0)]).toBeNaN();
  });

  it('treats null (as JSON decodes NaN) the same as NaN', () => {
    const day = sunnyDay() as (number | null)[];
    day[slotIndex(18, 0)] = null;
    const out = vetSolarForecast({ '2026-08-16': day as number[], '2026-08-17': sunnyDay() }, AFTERNOON);
    expect(out['2026-08-16'][slotIndex(18, 0)]).toBeNaN();
  });

  it('rejects a response with no usable value for any coming slot', () => {
    const empty = new Array(96).fill(NaN);
    expect(() => vetSolarForecast({ '2026-08-16': empty, '2026-08-17': empty }, AFTERNOON))
      .toThrow(/no usable value/);
  });

  it('rejects a date with the wrong slot count', () => {
    expect(() => vetSolarForecast({ '2026-08-17': sunnyDay().slice(0, 95) }, AFTERNOON)).toThrow(/95 slots/);
  });
});

describe('slotSolarKwh with a missing forecast value', () => {
  it('falls back to climatology and says so, instead of reporting a NaN forecast', () => {
    const forecast = { '2026-08-17': sunnyDay() };
    forecast['2026-08-17'][slotIndex(12, 0)] = NaN;
    const profiles = { 8: Array.from({ length: 24 }, () => 4) };
    expect(slotSolarKwh('2026-08-17T12:00:00', forecast, profiles)).toEqual({ kwh: 1, source: 'typical' });
    expect(slotSolarKwh('2026-08-17T13:00:00', forecast, profiles).source).toBe('forecast');
  });
});
