import { describe, it, expect, beforeAll, afterAll } from 'vitest';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { rmSync } from 'node:fs';
import type { PriceSlot } from '../prices';

// Unique temp DB wired via env before the telemetry module loads (it reads the path once).
// Timestamped for the same reason as telemetry-economics.integration.test.ts.
const DB_PATH = join(tmpdir(), `telemetry-price-day-test-${process.pid}-${Date.now()}.db`);
process.env.TELEMETRY_DB_PATH = DB_PATH;

let telemetry: typeof import('../telemetry');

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
  snapshot('2026-12-01', [slot('2026-12-01T00:00:00', 215.1), slot('2026-12-02T00:00:00', 115.1)]);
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

// The fallback when the price feed is down (lib/prices.ts fetchPricesUncached). A date sits in
// its own row and in the previous day's ("tomorrow") row; rows are taken whole, never merged, so
// the fall-back DST day's two 02:xx slots per naive startTime survive.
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
