import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { cacheLife } from 'next/cache';
import {
  stockholmParts,
  stockholmToUtc,
  computeMaxAge,
  currentSlotIndexInPrices,
  toSlot,
  fetchDay,
  fetchPrices,
  fetchPricesUncached,
  validateDay,
  stockholmMidnightUtc,
  SPOT_MIN_ORE,
  SPOT_MAX_ORE,
} from '../prices';

/** A complete, valid feed day: one slot per 15 min from that date's Stockholm midnight to the
 *  next (96, or 92/100 on the DST days). Times in UTC ("Z"); validateDay only parses them. */
function fullDay(date: string, sek: number | ((i: number) => number) = 0.5) {
  const [y, m, d] = date.split('-').map(Number);
  const start = stockholmMidnightUtc(y, m - 1, d).getTime();
  const next = new Date(Date.UTC(y, m - 1, d + 1));
  const end = stockholmMidnightUtc(next.getUTCFullYear(), next.getUTCMonth(), next.getUTCDate()).getTime();
  const out = [];
  for (let t = start, i = 0; t < end; t += 900_000, i++) {
    out.push({
      SEK_per_kWh: typeof sek === 'function' ? sek(i) : sek,
      time_start: new Date(t).toISOString(),
      time_end: new Date(t + 900_000).toISOString(),
    });
  }
  return out;
}
import {
  EXPORT_BONUS_ORE,
  SUPPLIER_SURCHARGE_ORE,
  VAT_RATE,
  supplierSurchargeOre,
  skattOverforingOre,
  exportBonusOre,
} from '../constants';

// cacheLife() only does anything inside Next's request/cache scope, but its ARGUMENTS are the
// whole subject of the fetchPrices suite below — mocking it is what makes them assertable.
vi.mock('next/cache', () => ({ cacheLife: vi.fn() }));

// ─── stockholmParts ───────────────────────────────────────────────────────────

describe('stockholmParts', () => {
  it('returns UTC+2 offset in summer (CEST)', () => {
    // 2026-06-15 08:00 UTC = 10:00 Stockholm (CEST = UTC+2)
    const { utcOffset, hour, dateStr } = stockholmParts(new Date('2026-06-15T08:00:00Z'));
    expect(utcOffset).toBe(2);
    expect(hour).toBe(10);
    expect(dateStr).toBe('2026-06-15');
  });

  it('returns UTC+1 offset in winter (CET)', () => {
    // 2026-01-15 09:00 UTC = 10:00 Stockholm (CET = UTC+1)
    const { utcOffset, hour, dateStr } = stockholmParts(new Date('2026-01-15T09:00:00Z'));
    expect(utcOffset).toBe(1);
    expect(hour).toBe(10);
    expect(dateStr).toBe('2026-01-15');
  });

  it('assigns the correct Stockholm date when UTC time is before midnight Stockholm', () => {
    // 2026-06-15 21:00 UTC = 23:00 Stockholm — still June 15
    const { dateStr, hour } = stockholmParts(new Date('2026-06-15T21:00:00Z'));
    expect(dateStr).toBe('2026-06-15');
    expect(hour).toBe(23);
  });

  it('rolls over to the next calendar date when UTC crosses Stockholm midnight', () => {
    // 2026-06-15 22:01 UTC = 00:01 Stockholm on June 16
    const { dateStr, hour } = stockholmParts(new Date('2026-06-15T22:01:00Z'));
    expect(dateStr).toBe('2026-06-16');
    expect(hour).toBe(0);
  });

  it('returns a zero-padded dateStr for single-digit months and days', () => {
    // 2026-03-05 11:00 UTC = 12:00 Stockholm (CET still in early March)
    const { dateStr } = stockholmParts(new Date('2026-03-05T11:00:00Z'));
    expect(dateStr).toBe('2026-03-05');
  });
});

// ─── stockholmToUtc ───────────────────────────────────────────────────────────

describe('stockholmToUtc', () => {
  it('subtracts CEST offset (2 h) to get UTC', () => {
    // Stockholm 14:00 CEST (utcOffset=2) → UTC 12:00
    const result = stockholmToUtc(2026, 5, 15, 2, 14, 0); // month0=5 = June
    expect(result.toISOString()).toBe('2026-06-15T12:00:00.000Z');
  });

  it('subtracts CET offset (1 h) to get UTC', () => {
    // Stockholm 14:00 CET (utcOffset=1) → UTC 13:00
    const result = stockholmToUtc(2026, 0, 15, 1, 14, 0); // month0=0 = January
    expect(result.toISOString()).toBe('2026-01-15T13:00:00.000Z');
  });

  it('handles h=24 overflow — midnight rolls to the next day', () => {
    // Stockholm midnight (h=24) on June 15 = UTC 22:00 on June 15 (CEST)
    const result = stockholmToUtc(2026, 5, 15, 2, 24, 0);
    expect(result.toISOString()).toBe('2026-06-15T22:00:00.000Z');
  });

  it('includes minutes correctly', () => {
    // Stockholm 13:05 CEST → UTC 11:05
    const result = stockholmToUtc(2026, 5, 15, 2, 13, 5);
    expect(result.toISOString()).toBe('2026-06-15T11:05:00.000Z');
  });
});

// ─── computeMaxAge ────────────────────────────────────────────────────────────

describe('computeMaxAge', () => {
  it('returns seconds until midnight when tomorrow prices are available', () => {
    // now = 22:00 UTC = midnight Stockholm (CEST), so midnight is at 22:00 UTC
    // Let's use 20:00 UTC = 22:00 Stockholm — 2 hours until Stockholm midnight
    const now = new Date('2026-06-15T20:00:00Z'); // Stockholm 22:00
    const parts = stockholmParts(now);
    const maxAge = computeMaxAge(true, now, parts);
    // midnight Stockholm = 22:00 UTC, which is now + 2h = 7200 s
    expect(maxAge).toBeCloseTo(7200, -2); // within ~100s tolerance
  });

  it('returns seconds until 13:05 when no tomorrow prices and hour < 13', () => {
    // Stockholm 10:00 (UTC 08:00 in CEST) — before the 13:05 release time
    const now = new Date('2026-06-15T08:00:00Z'); // Stockholm 10:00
    const parts = stockholmParts(now);
    const maxAge = computeMaxAge(false, now, parts);
    // 13:05 Stockholm = 11:05 UTC → 3h05m = 11100 s from 08:00 UTC
    expect(maxAge).toBeCloseTo(11100, -2);
  });

  it('re-checks every 3 minutes when no tomorrow prices and hour >= 13', () => {
    // Stockholm 15:00 — prices should have been released but are still missing
    const now = new Date('2026-06-15T13:00:00Z'); // Stockholm 15:00
    const parts = stockholmParts(now);
    const maxAge = computeMaxAge(false, now, parts);
    expect(maxAge).toBe(3 * 60);
  });

  it('caps the post-release re-check well under the 2 min replan debounce it feeds', () => {
    // The awaiting_tomorrow trigger (dispatch_loop.py, REPLAN_DEBOUNCE_S = 120) is only useful if
    // a re-ask can actually reach the feed reasonably soon. Guards against quietly widening this
    // back out to something that makes the trigger a no-op again.
    const parts = stockholmParts(new Date('2026-06-15T13:00:00Z'));
    expect(computeMaxAge(false, new Date('2026-06-15T13:00:00Z'), parts)).toBeLessThanOrEqual(5 * 60);
  });

  it('never returns less than 60 seconds', () => {
    // One second before midnight — should clamp to at least 60
    const now = new Date('2026-06-15T21:59:59Z'); // Stockholm 23:59:59
    const parts = stockholmParts(now);
    const maxAge = computeMaxAge(true, now, parts);
    expect(maxAge).toBeGreaterThanOrEqual(60);
  });
});

// ─── currentSlotIndexInPrices ─────────────────────────────────────────────────

describe('currentSlotIndexInPrices', () => {
  it('returns 0 at the very start of today', () => {
    // 2026-06-15 00:00 Stockholm = 2026-06-14 22:00 UTC (CEST)
    const now = new Date('2026-06-14T22:00:00Z');
    expect(currentSlotIndexInPrices('2026-06-15', now)).toBe(0);
  });

  it('returns the mid-day index matching hour*4 + quarter', () => {
    // 2026-06-15 11:37 Stockholm (CEST, UTC+2) → slot 46 (11*4 + floor(37/15)=2)
    const now = new Date('2026-06-15T09:37:00Z');
    expect(currentSlotIndexInPrices('2026-06-15', now)).toBe(46);
  });

  it('returns 95 for the last slot of the day', () => {
    // 2026-06-15 23:50 Stockholm → slot 95 (23*4 + 3)
    const now = new Date('2026-06-15T21:50:00Z');
    expect(currentSlotIndexInPrices('2026-06-15', now)).toBe(95);
  });

  it('rolls into the tomorrow half of the array (index >= 96) once past midnight', () => {
    // 2026-06-16 00:10 Stockholm — one day after todayDateStr, slot 0 of that day
    const now = new Date('2026-06-15T22:10:00Z');
    expect(currentSlotIndexInPrices('2026-06-15', now)).toBe(96);
  });

  it('returns a negative index when now is before todayDateStr (stale cache/clock skew)', () => {
    const now = new Date('2026-06-13T22:10:00Z'); // Stockholm 2026-06-14 00:10
    expect(currentSlotIndexInPrices('2026-06-15', now)).toBeLessThan(0);
  });

  it('handles the winter UTC+1 offset correctly', () => {
    // 2026-01-15 10:00 Stockholm (CET, UTC+1) → slot 40 (10*4 + 0)
    const now = new Date('2026-01-15T09:00:00Z');
    expect(currentSlotIndexInPrices('2026-01-15', now)).toBe(40);
  });

  // DST-transition days: the feed really returns 92 slots (spring) / 100 slots (fall),
  // verified against elprisetjustnu for 2026-03-29 and 2025-10-26. Wall-clock
  // hour*4 + quarter math is off by ±4 array positions after the 02:00/03:00 gap —
  // these pin the elapsed-time behavior that matches the actual array layout.

  it('indexes correctly after the spring-forward gap (92-slot day)', () => {
    // 2026-03-29: 02:00→03:00 CET skipped. 04:00 CEST = 02:00 UTC; midnight was
    // 2026-03-28T23:00Z (CET), so 3 elapsed hours → slot 12 (wall-clock math said 16).
    const now = new Date('2026-03-29T02:00:00Z');
    expect(currentSlotIndexInPrices('2026-03-29', now)).toBe(12);
  });

  it('rolls into tomorrow at index 92 after a spring-forward day', () => {
    // 2026-03-30 00:00 CEST = 2026-03-29T22:00Z; the 29th had 23 h = 92 slots.
    const now = new Date('2026-03-29T22:00:00Z');
    expect(currentSlotIndexInPrices('2026-03-29', now)).toBe(92);
  });

  it('indexes both occurrences of the repeated hour on the fall-back day (100-slot day)', () => {
    // 2026-10-25: 03:00 CEST → 02:00 CET, so 02:xx occurs twice. Midnight was
    // 2026-10-24T22:00Z (CEST). First 02:30 (CEST) = 00:30Z → slot 10;
    // second 02:30 (CET) = 01:30Z → slot 14. Naive wall-clock math maps both to 10.
    expect(currentSlotIndexInPrices('2026-10-25', new Date('2026-10-25T00:30:00Z'))).toBe(10);
    expect(currentSlotIndexInPrices('2026-10-25', new Date('2026-10-25T01:30:00Z'))).toBe(14);
  });

  it('indexes correctly for the rest of a fall-back day and rolls over at 100', () => {
    // 04:00 CET = 03:00Z → 5 elapsed hours → slot 20 (wall-clock math said 16);
    // next midnight (2026-10-25 24:00 CET = 23:00Z) → slot 100, the 25 h day's length.
    expect(currentSlotIndexInPrices('2026-10-25', new Date('2026-10-25T03:00:00Z'))).toBe(20);
    expect(currentSlotIndexInPrices('2026-10-25', new Date('2026-10-25T23:00:00Z'))).toBe(100);
  });
});

// ─── toSlot — the two pricing formulas ────────────────────────────────────────
//
// DOMAIN.md is the spec here: sell = spot + EXPORT_BONUS_ORE, buy = (spot + SUPPLIER_SURCHARGE)
// × (1 + VAT). The surcharge and VAT were fitted against a real supplier invoice to a 0.00 öre
// residual over 96 slots, so these are measured constants, not guesses — and every kr the
// optimizer, economics and oracle report is denominated in their output.

const slot = (sekPerKwh: number) =>
  toSlot({
    SEK_per_kWh: sekPerKwh,
    time_start: '2026-08-09T14:00:00+02:00',
    time_end: '2026-08-09T14:15:00+02:00',
  } as Parameters<typeof toSlot>[0]);

describe('toSlot', () => {
  it('converts SEK/kWh to öre/kWh', () => {
    // 0.85 SEK/kWh = 85 öre spot; sell adds the flat export compensation on top.
    expect(slot(0.85).price).toBeCloseTo(85 + EXPORT_BONUS_ORE, 2);
  });

  it('reconstructs the buy price as (spot + surcharge) x (1 + VAT)', () => {
    // toSlot rounds to 2 dp, so compare against the same rounding (115.025 → 115.03 at 7.02).
    const expected = Math.round((85 + SUPPLIER_SURCHARGE_ORE) * (1 + VAT_RATE) * 100) / 100;
    expect(slot(0.85).priceIncludingTaxAndSurcharge).toBeCloseTo(expected, 2);
  });

  it('never puts VAT or the surcharge on the sell price', () => {
    // The single most consequential rule in DOMAIN.md: an exported kWh earns spot + nätnytta,
    // full stop. Folding tax in here would inflate every sell decision the DP makes.
    const s = slot(1.0);
    expect(s.price).toBeCloseTo(100 + EXPORT_BONUS_ORE, 2);
    expect(s.price).toBeLessThan(s.priceIncludingTaxAndSurcharge);
  });

  it('handles a negative spot price without losing the sign', () => {
    // Negative spot happens on windy low-demand days, and the DP is expected to exploit it.
    const s = slot(-0.15);
    expect(s.price).toBeCloseTo(-15 + EXPORT_BONUS_ORE, 2);
    expect(s.priceIncludingTaxAndSurcharge).toBeCloseTo((-15 + SUPPLIER_SURCHARGE_ORE) * (1 + VAT_RATE), 2);
  });

  it("follows the owner's supplier contracts, keyed on each slot's own date", () => {
    // Supplier A (to 2026-10-31) 6.02; renewed (11-01..11-22) 7.59 (invoiced); supplier B from
    // 11-23: rörliga kostnader 4.45 (invoiced) + 0 påslag for 12 months, then +7.00 → 11.45. A price
    // fetched a day early keeps its own day's contract.
    const at = (start: string) =>
      toSlot({ SEK_per_kWh: 1.0, time_start: start, time_end: start } as Parameters<typeof toSlot>[0]);
    const buy = (addOn: number) => Math.round((100 + addOn) * 1.25 * 100) / 100;
    expect(at('2026-10-31T23:45:00+01:00').priceIncludingTaxAndSurcharge).toBeCloseTo(buy(6.02), 2);
    expect(at('2026-11-01T00:00:00+01:00').priceIncludingTaxAndSurcharge).toBeCloseTo(buy(7.59), 2);
    expect(at('2026-11-22T23:45:00+01:00').priceIncludingTaxAndSurcharge).toBeCloseTo(buy(7.59), 2);
    expect(at('2026-11-23T00:00:00+01:00').priceIncludingTaxAndSurcharge).toBeCloseTo(buy(4.45), 2);
    expect(at('2027-11-23T00:00:00+01:00').priceIncludingTaxAndSurcharge).toBeCloseTo(buy(11.45), 2);
    expect(supplierSurchargeOre('2026-08-09T14:00:00')).toBe(6.02);
  });

  it('dates skatt & överföring by the slot, 71 through 2026 and 72.45 from 2027; an env value is flat', () => {
    expect(skattOverforingOre('2026-12-31T23:45:00')).toBe(71);
    expect(skattOverforingOre('2027-01-01T00:00:00')).toBe(72.45);
    expect(skattOverforingOre('2027-01-01')).toBe(72.45); // a bare date works too (oracle params)
    vi.stubEnv('SKATT_OVERFORING_ORE', '71');
    try {
      expect(skattOverforingOre('2027-06-01T12:00:00')).toBe(71);
    } finally {
      vi.unstubAllEnvs();
    }
  });

  it('adds the supplier export bonus to the sell price only while it applies (supplier B, 12 months)', () => {
    // Sell = spot + Ellevio nätnytta 5.10, plus supplier B's production påslag 10.00 from
    // 2026-11-23 for 12 months. No VAT on either side of a private micro-producer's sale.
    const at = (start: string) =>
      toSlot({ SEK_per_kWh: 1.0, time_start: start, time_end: start } as Parameters<typeof toSlot>[0]);
    expect(at('2026-11-22T23:45:00+01:00').price).toBeCloseTo(100 + 5.1, 2);
    expect(at('2026-11-23T00:00:00+01:00').price).toBeCloseTo(100 + 5.1 + 10.0, 2);
    expect(at('2027-11-23T00:00:00+01:00').price).toBeCloseTo(100 + 5.1, 2);
    expect(exportBonusOre('2026-08-09T14:00:00')).toBe(EXPORT_BONUS_ORE);
  });

  it('handles a zero spot price', () => {
    expect(slot(0).price).toBeCloseTo(EXPORT_BONUS_ORE, 2);
  });

  it('rounds to two decimals rather than carrying float noise', () => {
    // Unrounded these carry ~17 digits into telemetry payloads; see logOptimizerRun's own
    // rounding for the same reason.
    const s = slot(0.123456789);
    expect(s.price).toBe(Math.round(s.price * 100) / 100);
    expect(s.priceIncludingTaxAndSurcharge).toBe(Math.round(s.priceIncludingTaxAndSurcharge * 100) / 100);
  });

  it('strips the UTC offset, leaving naive Stockholm local time', () => {
    // The whole codebase keys slots on this naive form (see CLAUDE.md's key invariants);
    // leaving the "+02:00" on would break every map lookup that joins on startTime.
    const s = slot(0.85);
    expect(s.startTime).toBe('2026-08-09T14:00:00');
    expect(s.endTime).toBe('2026-08-09T14:15:00');
    expect(s.startTime).not.toContain('+');
  });
});

// ─── fetchDay — "no prices yet" vs "prices are zero" ──────────────────────────

describe('fetchDay', () => {
  afterEach(() => vi.unstubAllGlobals());

  const ok = (body: unknown) =>
    vi.fn(async (_url: string) => new Response(JSON.stringify(body), { status: 200 }));

  it('requests the documented URL shape for the configured zone', async () => {
    const f = ok([{ SEK_per_kWh: 0.5, time_start: '2026-08-09T00:00:00+02:00', time_end: '2026-08-09T00:15:00+02:00' }]);
    vi.stubGlobal('fetch', f);
    await fetchDay('2026-08-09');
    expect(f.mock.calls[0][0]).toContain('/2026/08-09_');
  });

  it('maps every returned slot', async () => {
    vi.stubGlobal('fetch', ok(fullDay('2026-08-09', (i) => (i === 1 ? 0.6 : 0.5))));
    const slots = await fetchDay('2026-08-09');
    expect(slots).toHaveLength(96);
    expect(slots![1].price).toBeCloseTo(60 + EXPORT_BONUS_ORE, 2);
  });

  // 2026-11-11 review: a malformed day must behave like "not published" (today -> no plan,
  // dispatch idles; tomorrow -> hasTomorrow false), never reach the optimizer.
  it('returns null for a truncated day', async () => {
    vi.stubGlobal('fetch', ok(fullDay('2026-08-09').slice(0, 95)));
    await expect(fetchDay('2026-08-09')).resolves.toBeNull();
  });

  it('returns null for a day with a non-finite price', async () => {
    vi.stubGlobal('fetch', ok(fullDay('2026-08-09', (i) => (i === 40 ? (null as unknown as number) : 0.5))));
    await expect(fetchDay('2026-08-09')).resolves.toBeNull();
  });

  it('returns null on 404 — tomorrow before the ~13:00 release', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('', { status: 404 })));
    await expect(fetchDay('2026-08-10')).resolves.toBeNull();
  });

  it('returns null on any non-ok status rather than throwing', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('', { status: 500 })));
    await expect(fetchDay('2026-08-10')).resolves.toBeNull();
  });

  it('returns null for an empty array, not an empty day', async () => {
    // An empty day would flow downstream as "prices exist and they are all zero", which the
    // optimizer would happily arbitrage against. Null makes the caller fail loudly instead.
    vi.stubGlobal('fetch', ok([]));
    await expect(fetchDay('2026-08-10')).resolves.toBeNull();
  });

  it('returns null when the body is not an array', async () => {
    vi.stubGlobal('fetch', ok({ error: 'nope' }));
    await expect(fetchDay('2026-08-10')).resolves.toBeNull();
  });
});

describe('validateDay', () => {
  it('accepts a normal day and both DST days at their own lengths', () => {
    expect(fullDay('2026-08-09')).toHaveLength(96);
    expect(validateDay(fullDay('2026-08-09'), '2026-08-09')).toBeNull();
    expect(fullDay('2026-03-29')).toHaveLength(92);
    expect(validateDay(fullDay('2026-03-29'), '2026-03-29')).toBeNull();
    expect(fullDay('2026-10-25')).toHaveLength(100);
    expect(validateDay(fullDay('2026-10-25'), '2026-10-25')).toBeNull();
  });

  it('accepts a month-end summer day (next midnight rolls into the next month)', () => {
    expect(validateDay(fullDay('2026-07-31'), '2026-07-31')).toBeNull();
  });

  it('rejects 96 slots on a 92-slot DST day', () => {
    const wrong = fullDay('2026-08-09').map((s, i) => ({ ...s, time_start: new Date(stockholmMidnightUtc(2026, 2, 29).getTime() + i * 900_000).toISOString() }));
    expect(validateDay(wrong, '2026-03-29')).toMatch(/96 slots, expected 92/);
  });

  it('rejects hourly data (24 slots)', () => {
    expect(validateDay(fullDay('2026-08-09').slice(0, 24), '2026-08-09')).toMatch(/24 slots/);
  });

  it('rejects NaN, Infinity and a string price', () => {
    for (const bad of [NaN, Infinity, '0.5' as unknown as number]) {
      expect(validateDay(fullDay('2026-08-09', (i) => (i === 5 ? bad : 0.5)), '2026-08-09')).toMatch(/slot 5/);
    }
  });

  it('accepts the market-limit extremes and rejects beyond them', () => {
    expect(validateDay(fullDay('2026-08-09', SPOT_MAX_ORE / 100), '2026-08-09')).toBeNull();
    expect(validateDay(fullDay('2026-08-09', SPOT_MIN_ORE / 100), '2026-08-09')).toBeNull();
    // A SEK/kWh value delivered in öre (x100) is the unit error this exists for.
    expect(validateDay(fullDay('2026-08-09', (i) => (i === 7 ? 55 : 0.5)), '2026-08-09')).toMatch(/slot 7: 5500\.00 öre/);
    expect(validateDay(fullDay('2026-08-09', -6.5), '2026-08-09')).toMatch(/outside/);
  });

  it("rejects a day that isn't the requested date, and a gap or duplicate slot", () => {
    expect(validateDay(fullDay('2026-08-10'), '2026-08-09')).toMatch(/slot 0/);
    const dup = fullDay('2026-08-09');
    dup[50] = { ...dup[49] };
    expect(validateDay(dup, '2026-08-09')).toMatch(/slot 50/);
  });
});

// ─── fetchPrices — the cache window that decides how long a stale horizon is served ──────────

describe('fetchPrices cache lifetime', () => {
  // Pinned: fetchPrices reads new Date() to pick which two days to fetch, so the feed stub below
  // has to know which dates to answer for. 11:30 UTC = 13:30 Stockholm — inside the day-ahead
  // release window, which is exactly where the 2026-08-19 flip-flop lived.
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-08-19T11:30:00Z'));
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    vi.mocked(cacheLife).mockClear();
  });

  const day = (date: string) => fullDay(date);

  /** Today always resolves; tomorrow 404s before the release and resolves after it. */
  const feed = (withTomorrow: boolean) =>
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url.includes('08-19')) return new Response(JSON.stringify(day('2026-08-19')), { status: 200 });
      if (url.includes('08-20') && withTomorrow) {
        return new Response(JSON.stringify(day('2026-08-20')), { status: 200 });
      }
      return new Response('', { status: 404 });
    }));

  const lifetime = () =>
    // Through `unknown`: since next 16.4 the mocked signature's first overload takes a profile
    // name (string), but prices.ts passes the object form, which is what this reads back.
    vi.mocked(cacheLife).mock.calls[0][0] as unknown as { revalidate: number; expire: number };

  it('never lets expire outrun revalidate — no stale-while-revalidate window', async () => {
    // THE 2026-08-19 REGRESSION. expire was revalidate * 2, so for a whole second window after
    // maxAge elapsed Next kept serving the pre-release entry it had already superseded: the
    // dashboard flip-flopped between "Imorgons priser ej tillgängliga ännu" and the real chart,
    // and each stale render published another has_tomorrow=0 optimizer_runs row for
    // dispatch_loop.py's load_latest_plan to act on. maxAge means "seconds until this answer can
    // be wrong", so serving it past maxAge is serving a known-wrong answer.
    feed(false);
    const data = await fetchPrices();
    expect(data.hasTomorrow).toBe(false);
    const { revalidate, expire } = lifetime();
    expect(revalidate).toBe(3 * 60);
    expect(expire - revalidate).toBeLessThanOrEqual(1);
  });

  it('holds the same no-stale-window invariant once tomorrow HAS been released', async () => {
    // The released-horizon branch caches until Stockholm midnight, where the same doubling used
    // to let a finished day be served for hours into the next one.
    feed(true);
    const data = await fetchPrices();
    expect(data.hasTomorrow).toBe(true);
    const { revalidate, expire } = lifetime();
    expect(expire - revalidate).toBeLessThanOrEqual(1);
  });
});

// ─── fetchPricesUncached — feed failures ─────────────
// One failed fetch of TOMORROW used to throw out of the whole read and discard today's good
// prices with it, so no plan at all; and today had no fallback to the day this box already
// fetched, validated and logged.
describe('fetchPricesUncached feed failures', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-08-19T15:00:00Z')); // 17:00 Stockholm, after the release
  });
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  const json = (body: unknown) => new Response(JSON.stringify(body), { status: 200 });
  const logged = (date: string) => fullDay(date).map(toSlot);

  it('treats a transport failure on tomorrow as "not published" and keeps today', async () => {
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url.includes('08-19')) return json(fullDay('2026-08-19'));
      throw new TypeError('fetch failed');
    }));
    const data = await fetchPricesUncached();
    expect(data.hasTomorrow).toBe(false);
    expect(data.prices).toHaveLength(96);
  });

  it('treats a non-JSON body on tomorrow the same way', async () => {
    vi.stubGlobal('fetch', vi.fn(async (url: string) =>
      url.includes('08-19') ? json(fullDay('2026-08-19')) : new Response('<html>502</html>', { status: 200 })));
    await expect(fetchPricesUncached()).resolves.toMatchObject({ hasTomorrow: false });
  });

  it('takes tomorrow from the log when its fetch fails after an earlier fetch logged it', async () => {
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url.includes('08-19')) return json(fullDay('2026-08-19'));
      throw new TypeError('fetch failed');
    }));
    const data = await fetchPricesUncached((d) => (d === '2026-08-20' ? logged(d) : null));
    expect(data.hasTomorrow).toBe(true);
    expect(data.prices).toHaveLength(192);
  });

  it('does NOT invent tomorrow from the log when the feed says it is not published', async () => {
    vi.stubGlobal('fetch', vi.fn(async (url: string) =>
      url.includes('08-19') ? json(fullDay('2026-08-19')) : new Response('', { status: 404 })));
    const data = await fetchPricesUncached(logged);
    expect(data.hasTomorrow).toBe(false);
  });

  it('falls back to the logged day when today cannot be fetched', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => { throw new TypeError('getaddrinfo EAI_AGAIN'); }));
    const data = await fetchPricesUncached(logged);
    expect(data.prices).toHaveLength(192); // today and tomorrow both from the log
    expect(data.prices[0].startTime).toBe(logged('2026-08-19')[0].startTime);
  });

  it('refuses a logged day with the wrong slot count, and throws as before', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('', { status: 500 })));
    await expect(fetchPricesUncached((d) => logged(d).slice(0, 95))).rejects.toThrow('No spot prices');
  });

  it('accepts a logged fall-back DST day at its own 100 slots', async () => {
    vi.setSystemTime(new Date('2026-10-25T10:00:00Z'));
    vi.stubGlobal('fetch', vi.fn(async () => { throw new TypeError('fetch failed'); }));
    const data = await fetchPricesUncached((d) => (d === '2026-10-25' ? logged(d) : null));
    expect(data.prices).toHaveLength(100);
  });
});
