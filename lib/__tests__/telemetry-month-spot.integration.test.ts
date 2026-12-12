import { describe, it, expect, beforeAll, afterAll } from 'vitest';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { rmSync } from 'node:fs';
import type { PriceSlot } from '../prices';

// Unique temp DB wired via env before the telemetry module loads (it reads the path once).
// Timestamped for the same reason as telemetry-economics.integration.test.ts.
const DB_PATH = join(tmpdir(), `telemetry-month-spot-test-${process.pid}-${Date.now()}.db`);
process.env.TELEMETRY_DB_PATH = DB_PATH;
delete process.env.EXPORT_BONUS_ORE; // dated export bonus, not the flat override

let telemetry: typeof import('../telemetry');

// Stored `price` is the SELL price: spot + 5.10 nätnytta (+10 supplier bonus from 2026-11-23).
const slot = (startTime: string, price: number): PriceSlot => ({
  startTime,
  endTime: startTime,
  price,
  priceIncludingTaxAndSurcharge: 0,
});
const snapshot = (today: string, prices: PriceSlot[]) =>
  telemetry.logPriceSnapshot({
    today,
    tomorrow: '',
    hasTomorrow: true,
    maxForMonth: 0,
    minForMonth: 0,
    maxAge: 60,
    prices,
  });

beforeAll(async () => {
  telemetry = await import('../telemetry');
  // Each snapshot row holds today + tomorrow, so neighbouring rows overlap by a day.
  snapshot('2026-11-30', [slot('2026-11-30T23:45:00', 115.1), slot('2026-12-01T00:00:00', 215.1)]);
  snapshot('2026-12-01', [slot('2026-12-01T00:00:00', 215.1), slot('2026-12-02T00:00:00', 115.1)]);
  snapshot('2026-12-31', [slot('2026-12-31T23:45:00', 315.1), slot('2027-01-01T00:00:00', 415.1)]);
});

afterAll(() => {
  for (const suffix of ['', '-wal', '-shm']) {
    try {
      rmSync(DB_PATH + suffix);
    } catch {
      /* ignore */
    }
  }
});

describe('readMonthSpotOre', () => {
  it('returns each month slot once, as spot (export bonus removed), and nothing outside the month', () => {
    const spot = telemetry.readMonthSpotOre('2026-12').sort((a, b) => a - b);
    expect(spot).toHaveLength(3); // 12-01 00:00 stored twice, counted once; 11-30 and 01-01 dropped
    expect(spot[0]).toBeCloseTo(100, 6);
    expect(spot[1]).toBeCloseTo(200, 6);
    expect(spot[2]).toBeCloseTo(300, 6);
  });

  it('merges live slots, which win over a stored slot at the same time', () => {
    const spot = telemetry
      .readMonthSpotOre('2026-12', [slot('2026-12-01T00:00:00', 255.1), slot('2026-12-10T12:00:00', 65.1)])
      .sort((a, b) => a - b);
    expect(spot).toHaveLength(4);
    expect(spot.map((v) => Math.round(v * 10) / 10)).toEqual([50, 100, 240, 300]);
  });

  it('uses the bonus in force on each slot\'s own date (no supplier bonus before 2026-11-23)', () => {
    snapshot('2026-11-01', [slot('2026-11-01T00:00:00', 75.1)]);
    expect(telemetry.readMonthSpotOre('2026-11').find((v) => Math.abs(v - 70) < 1e-6)).toBeDefined();
  });
});

// The fallback when the price feed is down. A date sits in its own row
// and in the previous day's ("tomorrow") row; rows are taken whole, never merged, so the
// fall-back DST day's two 02:xx slots per naive startTime survive.
describe('readLoggedPriceDay', () => {
  it("finds a date in the previous day's row when it has no row of its own", () => {
    const slots = telemetry.readLoggedPriceDay('2026-12-02');
    expect(slots?.map((s) => s.startTime)).toEqual(['2026-12-02T00:00:00']);
  });

  it("prefers the date's own row, the newer copy", () => {
    snapshot('2027-02-01', [slot('2027-02-01T00:00:00', 10), slot('2027-02-02T00:00:00', 99)]);
    snapshot('2027-02-02', [slot('2027-02-02T00:00:00', 20)]);
    expect(telemetry.readLoggedPriceDay('2027-02-02')?.map((s) => s.price)).toEqual([20]);
  });

  it('keeps duplicate naive startTimes (the fall-back DST day) rather than collapsing them', () => {
    snapshot('2026-10-25', [slot('2026-10-25T02:00:00', 1), slot('2026-10-25T02:00:00', 2)]);
    expect(telemetry.readLoggedPriceDay('2026-10-25')).toHaveLength(2);
  });

  it('returns null for a date nobody logged', () => {
    expect(telemetry.readLoggedPriceDay('2026-06-15')).toBeNull();
  });
});
