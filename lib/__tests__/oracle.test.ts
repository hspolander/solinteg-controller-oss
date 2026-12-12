import { describe, it, expect } from 'vitest';
import {
  bucketActuals,
  socAtInstant,
  socSeries,
  armedStats,
  baselineCashOre,
  toOptimizerSlots,
  computeOracleDay,
  windowEnergyBalance,
  selfUseTrajectory,
} from '../oracle';
import type { OracleReadingRow, ArmedEventRow, OracleDayInputs } from '../oracle';
import { BATTERY_KWH, BATTERY_MIN_SOC_KWH, GRID_KW, BATTERY_MAX_KW } from '../optimizer';
import type { DispatchSlot } from '../optimizer';
import { BATTERY_RT_EFF, SKATT_OVERFÖRING } from '../constants';
import type { PriceSlot } from '../prices';

const SLOT_MS = 900_000;
const SLOT_MAX_KWH = Math.min(GRID_KW, BATTERY_MAX_KW) / 4;
const MIN_SOC = BATTERY_MIN_SOC_KWH;
const ONE_WAY_EFF = Math.sqrt(BATTERY_RT_EFF);

// Stockholm midnight of 2026-06-29 (CEST, UTC+2). The oracle's bucketing runs on elapsed ms
// from this instant — the naive startTime strings below are labels/day-filters only.
const DAY_MS = Date.UTC(2026, 5, 28, 22, 0, 0);

const iso = (ms: number) => new Date(ms).toISOString();

function priceDay(dateStr: string, slotCount: number, buy: number | ((i: number) => number), sell: number | ((i: number) => number)): PriceSlot[] {
  return Array.from({ length: slotCount }, (_, i) => {
    const h = String(Math.floor((i * 15) / 60) % 24).padStart(2, '0');
    const m = String((i * 15) % 60).padStart(2, '0');
    const buyV = typeof buy === 'function' ? buy(i) : buy;
    const sellV = typeof sell === 'function' ? sell(i) : sell;
    return {
      startTime: `${dateStr}T${h}:${m}:00`,
      endTime: `${dateStr}T${h}:${m}:00`,
      price: sellV, // sell price (spot + nätnytta), as prices.ts folds it
      priceIncludingTaxAndSurcharge: buyV - SKATT_OVERFÖRING, // so buyPrice comes out as exactly buyV
    };
  });
}

/** Readings every 5 min with constant values (enough samples for full slot coverage). */
function constantReadings(
  startMs: number,
  hours: number,
  v: { pv_w?: number; house_load_w?: number; soc_kwh?: number; grid_w?: number },
): OracleReadingRow[] {
  const out: OracleReadingRow[] = [];
  for (let t = startMs; t < startMs + hours * 3_600_000; t += 300_000) {
    out.push({
      timestamp: iso(t),
      pv_w: v.pv_w ?? 0,
      house_load_w: v.house_load_w ?? 0,
      soc_kwh: v.soc_kwh ?? 10,
      grid_w: v.grid_w ?? 0,
    });
  }
  return out;
}

function armedAllDay(dayStartMs: number, armed: 0 | 1): ArmedEventRow[] {
  return Array.from({ length: 288 }, (_, i) => ({
    timestamp: iso(dayStartMs + i * 300_000),
    armed,
    outcome: 'applied',
  }));
}

describe('bucketActuals', () => {
  it('averages readings into elapsed-time slots', () => {
    const readings = constantReadings(DAY_MS, 24, { pv_w: 4000, house_load_w: 800, grid_w: 2000 });
    const a = bucketActuals(readings, DAY_MS, 96);
    expect(a.solarKwh).toHaveLength(96);
    expect(a.solarKwh[0]).toBeCloseTo(1.0, 6); // 4000 W × 0.25 h
    expect(a.loadKwh[50]).toBeCloseTo(0.2, 6);
    expect(a.exportKwh[10]).toBeCloseTo(0.5, 6); // grid_w +2000 = export
    expect(a.importKwh[10]).toBeCloseTo(0, 6);
    expect(a.coverage).toBe(1);
  });

  it('splits a slot that both imported and exported instead of netting it', () => {
    const readings: OracleReadingRow[] = [
      { timestamp: iso(DAY_MS + 0), pv_w: 0, house_load_w: 0, soc_kwh: 10, grid_w: 2000 },
      { timestamp: iso(DAY_MS + 450_000), pv_w: 0, house_load_w: 0, soc_kwh: 10, grid_w: -2000 },
    ];
    const a = bucketActuals(readings, DAY_MS, 1);
    expect(a.exportKwh[0]).toBeCloseTo(0.25, 6); // mean of (2000, 0) → 1000 W × 0.25 h
    expect(a.importKwh[0]).toBeCloseTo(0.25, 6);
  });

  it('interpolates short gaps, zero-fills long ones, and reports coverage', () => {
    let readings = constantReadings(DAY_MS, 24, { pv_w: 4000, house_load_w: 800 });
    const inGap = (t: string, fromSlot: number, toSlot: number) => {
      const ms = Date.parse(t) - DAY_MS;
      return ms >= fromSlot * SLOT_MS && ms < toSlot * SLOT_MS;
    };
    readings = readings.filter(
      (r) => !inGap(r.timestamp, 10, 12) && !inGap(r.timestamp, 40, 47), // 2-slot and 7-slot gaps
    );
    const a = bucketActuals(readings, DAY_MS, 96);
    expect(a.solarKwh[10]).toBeCloseTo(1.0, 6); // interpolated between equal neighbours
    expect(a.solarKwh[43]).toBe(0); // beyond MAX_INTERP_SLOTS → zero-filled
    expect(a.coverage).toBeCloseTo((96 - 9) / 96, 6);
    expect(a.interpolatedSlots).toBe(4); // 2 slots × (solar + load)
    expect(a.zeroFilledSlots).toBe(14); // 7 slots × (solar + load)
  });

  it('handles a 92-slot DST spring-forward day by elapsed time', () => {
    // 2026-03-29: Stockholm midnight is UTC+1; the day is 23 h long → 92 slots.
    const dstDay = Date.UTC(2026, 2, 28, 23, 0, 0);
    const readings = constantReadings(dstDay, 23, { pv_w: 4000 });
    const a = bucketActuals(readings, dstDay, 92);
    expect(a.coverage).toBe(1);
    expect(a.solarKwh.every((k) => Math.abs(k - 1.0) < 1e-6)).toBe(true);
  });
});

describe('windowEnergyBalance', () => {
  // 4 slots (1 h). Helper: constant-rate actuals with a straight-line SoC ramp.
  const actuals = (pv: number, load: number, imp: number, exp: number) => ({
    solarKwh: [pv / 4, pv / 4, pv / 4, pv / 4],
    loadKwh: [load / 4, load / 4, load / 4, load / 4],
    importKwh: [imp / 4, imp / 4, imp / 4, imp / 4],
    exportKwh: [exp / 4, exp / 4, exp / 4, exp / 4],
    coverage: 1,
    interpolatedSlots: 0,
    zeroFilledSlots: 0,
  });
  const socRamp = (from: number, to: number) =>
    Array.from({ length: 5 }, (_, i) => ({ t: DAY_MS + i * SLOT_MS, soc: from + ((to - from) * i) / 4 }));

  it('closes a pure DC→AC loss into the solar derate (battery idle)', () => {
    // pv 10 in, only 9.7 reached the AC bus: load 4 + export 5.7, SoC flat → residual 0.3.
    const b = windowEnergyBalance(actuals(10, 4, 0, 5.7), socRamp(10, 10), DAY_MS, 4);
    expect(b.residualKwh).toBeCloseTo(0.3, 6);
    expect(b.modeledBatteryLossKwh).toBeCloseTo(0, 6);
    expect(b.unmodeledLossKwh).toBeCloseTo(0.3, 6);
    expect(b.solarDerate).toBeCloseTo(1 - 0.3 / 10, 6);
  });

  it('a residual explained by modeled battery losses leaves solar untouched', () => {
    // Charge 2.45 kWh into the pack from solar at the modeled η: AC side spends 2.45/η = 2.5.
    // pv 10 → load 4 + export 3.5 + charge 2.5(AC), ΔSoC +2.45 → residual = 0.05 = modeled loss.
    const b = windowEnergyBalance(actuals(10, 4, 0, 3.5), socRamp(10, 12.45), DAY_MS, 4);
    expect(b.residualKwh).toBeCloseTo(0.05, 3);
    expect(b.modeledBatteryLossKwh).toBeCloseTo(2.45 * (1 / ONE_WAY_EFF - 1), 3);
    expect(b.unmodeledLossKwh as number).toBeCloseTo(0, 2);
    expect(b.solarDerate).toBeGreaterThan(0.999);
  });

  it('never inflates solar on a negative residual, and floors a broken day at 0.9', () => {
    // Negative residual (SoC estimator drift): more energy showed up than pv+imp provided.
    const neg = windowEnergyBalance(actuals(10, 4, 0, 7), socRamp(10, 10), DAY_MS, 4);
    expect(neg.residualKwh).toBeCloseTo(-1, 6);
    expect(neg.solarDerate).toBe(1);
    // Absurd residual (broken data): clamp at the floor rather than absorbing it.
    const broken = windowEnergyBalance(actuals(10, 4, 0, 1), socRamp(10, 12), DAY_MS, 4);
    expect(broken.solarDerate).toBe(0.9);
  });

  it('reports whether the closure actually closed', () => {
    // Healthy: the whole unmodeled residual fits inside the derate, so nothing is left over.
    const ok = windowEnergyBalance(actuals(10, 4, 0, 5.7), socRamp(10, 10), DAY_MS, 4);
    expect(ok.derateClamped).toBe(false);
    expect(ok.closureSkippedLowPv).toBe(false);
    expect(ok.unclosedLossKwh as number).toBeCloseTo(0, 6);

    // Clamped: residual 3 kWh on 10 kWh pv wants a 0.70 derate; the floor absorbs only 1 kWh
    // of it, so ~1.96 kWh is still unexplained and the day is scored on an open balance.
    const clamped = windowEnergyBalance(actuals(10, 4, 0, 1), socRamp(10, 12), DAY_MS, 4);
    expect(clamped.solarDerate).toBe(0.9);
    expect(clamped.derateClamped).toBe(true);
    expect(clamped.closureSkippedLowPv).toBe(false);
    expect(clamped.unclosedLossKwh as number).toBeCloseTo(
      (clamped.unmodeledLossKwh as number) - 0.1 * 10,
      6,
    );

    // Below BALANCE_MIN_PV_KWH nothing is attempted, so all of it is unclosed — and that is a
    // different cause from the clamp, which is why the two flags are separate.
    const lowPv = windowEnergyBalance(actuals(0.5, 4, 4, 0), socRamp(10, 10), DAY_MS, 4);
    expect(lowPv.solarDerate).toBe(1);
    expect(lowPv.derateClamped).toBe(false);
    expect(lowPv.closureSkippedLowPv).toBe(true);
    expect(lowPv.unclosedLossKwh as number).toBeCloseTo(0.5, 6);
  });

  it('books the leftover as constant load up to 3 kWh/day, and flags what exceeds it', () => {
    // Dull hour: pv 0.5, load 4, import 3.6, SoC flat → residual 0.1, no derate attempted.
    // 0.1 kWh in 1 h is under the 0.125 kWh/h ceiling, so all of it is booked as load.
    const dull = windowEnergyBalance(actuals(0.5, 4, 3.6, 0), socRamp(10, 10), DAY_MS, 4);
    expect(dull.closureSkippedLowPv).toBe(true);
    expect(dull.unclosedLossKwh as number).toBeCloseTo(0.1, 6);
    expect(dull.lossAsLoadKwh).toBeCloseTo(0.1, 6);
    expect(dull.lossLoadClamped).toBe(false);
    expect(dull.openLossKwh as number).toBeCloseTo(0, 6);

    // Broken-data-sized leftover (~1.96 kWh in one hour): only the ceiling is booked.
    const broken = windowEnergyBalance(actuals(10, 4, 0, 1), socRamp(10, 12), DAY_MS, 4);
    expect(broken.lossAsLoadKwh).toBeCloseTo(0.125, 6);
    expect(broken.lossLoadClamped).toBe(true);
    expect(broken.openLossKwh as number).toBeCloseTo((broken.unclosedLossKwh as number) - 0.125, 6);

    // A healthy sunny window needs no second stage.
    const ok = windowEnergyBalance(actuals(10, 4, 0, 5.7), socRamp(10, 10), DAY_MS, 4);
    expect(ok.lossAsLoadKwh).toBe(0);
    expect(ok.lossLoadClamped).toBe(false);

    // No SoC anchors: nothing measured, nothing booked.
    const noSoc = windowEnergyBalance(actuals(0.5, 4, 3.6, 0), [], DAY_MS, 4);
    expect(noSoc.lossAsLoadKwh).toBe(0);
    expect(noSoc.openLossKwh).toBeNull();
  });

  it('skips sun-free windows and windows without SoC anchors', () => {
    const dark = windowEnergyBalance(actuals(0.5, 4, 4, 0), socRamp(10, 10), DAY_MS, 4);
    expect(dark.solarDerate).toBe(1); // pv below BALANCE_MIN_PV_KWH — nothing to scale
    const noSoc = windowEnergyBalance(actuals(10, 4, 0, 5.7), [], DAY_MS, 4);
    expect(noSoc.residualKwh).toBeNull();
    expect(noSoc.solarDerate).toBe(1);
  });
});

describe('socAtInstant', () => {
  const pts = [
    { t: DAY_MS, soc: 10 },
    { t: DAY_MS + 600_000, soc: 12 },
  ];
  it('interpolates between surrounding readings', () => {
    expect(socAtInstant(pts, DAY_MS + 300_000)).toEqual({ soc: 11, spanMs: 600_000 });
  });
  it('accepts a nearby reading off the ends but rejects a distant one', () => {
    expect(socAtInstant(pts, DAY_MS + 600_000 + 10 * 60_000)?.soc).toBe(12);
    expect(socAtInstant(pts, DAY_MS + 600_000 + 16 * 60_000)).toBeNull();
  });
  it('socSeries keeps only non-null soc readings', () => {
    const rows: OracleReadingRow[] = [
      { timestamp: iso(DAY_MS), pv_w: 0, house_load_w: 0, soc_kwh: 9, grid_w: 0 },
      { timestamp: iso(DAY_MS + 1000), pv_w: 0, house_load_w: 0, soc_kwh: null, grid_w: 0 },
    ];
    expect(socSeries(rows)).toEqual([{ t: DAY_MS, soc: 9 }]);
  });
});

describe('armedStats', () => {
  it('time-weights armed coverage and caps silent stretches', () => {
    const events: ArmedEventRow[] = [
      { timestamp: iso(DAY_MS), armed: 1, outcome: 'applied' },
      { timestamp: iso(DAY_MS + 300_000), armed: 1, outcome: 'applied' },
      // then silence: the second row's coverage is capped at 20 min, not "until midnight"
    ];
    const s = armedStats(events, DAY_MS, DAY_MS + 86_400_000);
    expect(s.fraction).toBeCloseTo((300_000 + 1_200_000) / 86_400_000, 9);
  });

  it('covers the whole gap of the loop\'s 15-min idle logging cadence', () => {
    // Idle stretches only log on slot change (~900 s apart, measured p90 903 s); the cap must
    // bridge those fully or an armed idle day scores ~0.85 instead of 1 (found on real data).
    const events: ArmedEventRow[] = Array.from({ length: 96 }, (_, i) => ({
      timestamp: iso(DAY_MS + i * 900_000),
      armed: 1,
      outcome: 'applied',
    }));
    const s = armedStats(events, DAY_MS, DAY_MS + 86_400_000);
    expect(s.fraction).toBeGreaterThan(0.999);
  });

  it('credits the day-start minutes from a pre-midnight row (route fetches one cap of lead-in)', () => {
    const events: ArmedEventRow[] = [
      { timestamp: iso(DAY_MS - 300_000), armed: 1, outcome: 'applied' }, // 23:55 the night before
      ...Array.from({ length: 96 }, (_, i) => ({
        timestamp: iso(DAY_MS + 600_000 + i * 900_000),
        armed: 1 as const,
        outcome: 'applied',
      })),
    ];
    const s = armedStats(events, DAY_MS, DAY_MS + 86_400_000);
    expect(s.fraction).toBeGreaterThan(0.999);
  });
  it('counts error_revert_failed and treats pre-first-row time as not armed', () => {
    const events: ArmedEventRow[] = [
      { timestamp: iso(DAY_MS + 43_200_000), armed: 0, outcome: 'error_revert_failed' },
    ];
    const s = armedStats(events, DAY_MS, DAY_MS + 86_400_000);
    expect(s.fraction).toBe(0);
    expect(s.revertFailedCount).toBe(1);
  });
  it('a fully-armed day of 5-min rows scores ~1', () => {
    const s = armedStats(armedAllDay(DAY_MS, 1), DAY_MS, DAY_MS + 86_400_000);
    expect(s.fraction).toBeGreaterThan(0.999);
  });
});

describe('baselineCashOre', () => {
  it('prices deficit at buy, surplus at sell, and curtails above the grid cap', () => {
    const slots = toOptimizerSlots(priceDay('2026-06-29', 3, 200, (i) => (i === 2 ? -10 : 50)), {
      solarKwh: [0, 3.5, 3.5],
      loadKwh: [0.4, 0.5, 0.5],
      importKwh: [],
      exportKwh: [],
      coverage: 1,
      interpolatedSlots: 0,
      zeroFilledSlots: 0,
    });
    // slot 0: deficit 0.4 × 200 = −80
    // slot 1: surplus 3.0 → capped at 2.75 × 50 = +137.5
    // slot 2: surplus capped 2.75 × −10 = −27.5 (negative price export is a real cost)
    expect(baselineCashOre(slots)).toBeCloseTo(-80 + 137.5 - 27.5, 6);
  });
});

describe('selfUseTrajectory', () => {
  const actuals = (solarKwh: number[], loadKwh: number[]) => ({
    solarKwh,
    loadKwh,
    importKwh: [],
    exportKwh: [],
    coverage: 1,
    interpolatedSlots: 0,
    zeroFilledSlots: 0,
  });

  it('charges only from surplus solar and discharges only into the house deficit', () => {
    const slots = toOptimizerSlots(priceDay('2026-06-29', 3, 200, 50), actuals([0, 2, 0.2], [0.5, 0.5, 1.2]));
    const t = selfUseTrajectory(slots, 5);
    expect(t[0].socAfter).toBeCloseTo(5 - 0.5 / ONE_WAY_EFF, 6); // deficit drawn from battery
    expect(t[1].socAfter).toBeCloseTo(t[0].socAfter + 1.5 * ONE_WAY_EFF, 6); // surplus stored
    expect(t[2].socAfter).toBeCloseTo(t[1].socAfter - 1.0 / ONE_WAY_EFF, 6); // never more than the deficit
  });

  it('stops at the floor and at capacity, and never pulls an out-of-range start into range', () => {
    const slots = toOptimizerSlots(priceDay('2026-06-29', 2, 200, 50), actuals([0, 0], [2, 2]));
    expect(selfUseTrajectory(slots, MIN_SOC + 0.5).map((s) => s.socAfter)).toEqual([MIN_SOC, MIN_SOC]);
    expect(selfUseTrajectory(slots, MIN_SOC - 1)[1].socAfter).toBe(MIN_SOC - 1);
    const sunny = toOptimizerSlots(priceDay('2026-06-29', 1, 200, 50), actuals([3], [0]));
    expect(selfUseTrajectory(sunny, BATTERY_KWH - 0.1)[0].socAfter).toBe(BATTERY_KWH);
  });
});

// ── Full-day scoring ──────────────────────────────────────────────────────────────────────────

/**
 * Simulate a plain self-use ("auto mode") day at slot level and emit consistent readings:
 * solar serves load, surplus charges the battery (then exports), deficit discharges it (then
 * imports). This is a feasible trajectory under the DP's exact physics, so every regret the
 * oracle reports against it must be ≥ 0 up to SoC-grid snapping.
 */
function simulateSelfUse(
  dayStartMs: number,
  solarKwh: number[],
  loadKwh: number[],
  startSoc: number,
): { readings: OracleReadingRow[]; cashOre: (buy: number[], sell: number[]) => number; socEnd: number } {
  const n = solarKwh.length;
  let soc = startSoc;
  const imp: number[] = [];
  const exp: number[] = [];
  const socAt: number[] = [soc];
  for (let i = 0; i < n; i++) {
    const surplus = solarKwh[i] - loadKwh[i];
    if (surplus >= 0) {
      const stored = Math.min(surplus, SLOT_MAX_KWH, (BATTERY_KWH - soc) / ONE_WAY_EFF);
      soc += stored * ONE_WAY_EFF;
      imp.push(0);
      exp.push(Math.min(surplus - stored, SLOT_MAX_KWH));
    } else {
      const need = -surplus;
      const delivered = Math.min(need, SLOT_MAX_KWH, (soc - MIN_SOC) * ONE_WAY_EFF);
      soc -= delivered / ONE_WAY_EFF;
      imp.push(need - delivered);
      exp.push(0);
    }
    socAt.push(soc);
  }
  const readings: OracleReadingRow[] = [];
  for (let i = 0; i < n; i++) {
    for (let k = 0; k < 3; k++) {
      const t = dayStartMs + i * SLOT_MS + k * 300_000;
      const frac = (k * 300_000 + 150_000) / SLOT_MS;
      readings.push({
        timestamp: iso(t),
        pv_w: (solarKwh[i] / 0.25) * 1000,
        house_load_w: (loadKwh[i] / 0.25) * 1000,
        soc_kwh: socAt[i] + (socAt[i + 1] - socAt[i]) * frac,
        grid_w: ((exp[i] - imp[i]) / 0.25) * 1000, // +export/−import
      });
    }
  }
  // Anchor the exact boundary SoC values so interpolation lands on the simulated states.
  readings.push({ timestamp: iso(dayStartMs), pv_w: null, house_load_w: null, soc_kwh: socAt[0], grid_w: null });
  readings.push({ timestamp: iso(dayStartMs + n * SLOT_MS - 1), pv_w: null, house_load_w: null, soc_kwh: soc, grid_w: null });
  readings.sort((a, b) => a.timestamp.localeCompare(b.timestamp));
  return {
    readings,
    cashOre: (buy, sell) => imp.reduce((acc, v, i) => acc + exp[i] * sell[i] - v * buy[i], 0),
    socEnd: soc,
  };
}

function makeInputs(overrides: Partial<OracleDayInputs> = {}): OracleDayInputs {
  const priceSlotsD = priceDay('2026-06-29', 96, 200, 1);
  const priceSlotsCont = priceDay('2026-06-30', 96, 200, 1);
  const readings = constantReadings(DAY_MS, 48, { house_load_w: 1600, grid_w: -1600, soc_kwh: 10 });
  return {
    date: '2026-06-29',
    dayStartMs: DAY_MS,
    priceSlotsD,
    priceSlotsCont,
    readings,
    armedEvents: armedAllDay(DAY_MS, 1),
    achievedCashOre: -(0.4 * 96 * 200), // imported the whole load at 200 öre
    ...overrides,
  };
}

describe('computeOracleDay', () => {
  it('flat prices + idle battery ⇒ ~zero regret (the continuation credit at work)', () => {
    // With flat prices the oracle drains the battery over the 48 h window (terminal value 0)
    // and contV credits the achieved side for holding the same energy — a day-only comparison
    // without the credit would report a phantom regret of ≈ (10 − floor) × 200 öre ≈ 16 kr.
    const row = computeOracleDay(makeInputs());
    expect(row.status).toBe('ok');
    expect(row.regretOre).not.toBeNull();
    expect(Math.abs(row.regretOre as number)).toBeLessThan(30); // < 0.3 kr on a ~150 kr day
    expect(row.regretIntradayOre as number).toBeGreaterThanOrEqual(-25);
    expect(row.regretCarryOre as number).toBeGreaterThanOrEqual(-25);
    // Decomposition is exact by construction, up to each part's own 0.1 öre storage rounding.
    expect(
      Math.abs((row.regretIntradayOre as number) + (row.regretCarryOre as number) - (row.regretOre as number)),
    ).toBeLessThanOrEqual(0.25);
  });

  it('a varied real-shaped day scored against a feasible self-use trajectory: all regrets ≥ ~0', () => {
    const buy = Array.from({ length: 96 }, (_, i) => 120 + 100 * Math.sin((2 * Math.PI * (i - 20)) / 96));
    const sell = buy.map((b) => b - 90);
    const solar = Array.from({ length: 96 }, (_, i) => {
      const h = i / 4;
      return h >= 7 && h < 19 ? 2.2 * Math.sin((Math.PI * (h - 7)) / 12) : 0;
    });
    const load = Array.from({ length: 96 }, (_, i) => 0.25 + (i >= 68 && i < 88 ? 0.45 : 0));
    const simD = simulateSelfUse(DAY_MS, solar, load, 9);
    const simCont = simulateSelfUse(DAY_MS + 96 * SLOT_MS, solar, load, simD.socEnd);
    const inputs = makeInputs({
      priceSlotsD: priceDay('2026-06-29', 96, (i) => buy[i], (i) => sell[i]),
      priceSlotsCont: priceDay('2026-06-30', 96, (i) => buy[i], (i) => sell[i]),
      readings: [...simD.readings, ...simCont.readings],
      achievedCashOre: simD.cashOre(buy, sell),
    });
    const row = computeOracleDay(inputs);
    expect(row.status).toBe('ok');
    // ≥ 0 up to SoC-grid snapping of the boundary states (~half a step × price ≈ 20 öre).
    expect(row.regretOre as number).toBeGreaterThanOrEqual(-25);
    expect(row.regretIntradayOre as number).toBeGreaterThanOrEqual(-25);
    expect(row.regretCarryOre as number).toBeGreaterThanOrEqual(-25);
    expect(
      Math.abs((row.regretIntradayOre as number) + (row.regretCarryOre as number) - (row.regretOre as number)),
    ).toBeLessThanOrEqual(0.25);
    // Self-use leaves real money on the table on a price-spread day; the oracle must find it.
    expect(row.regretOre as number).toBeGreaterThan(100);
    // The day WAS self-use, so the self-use counterfactual must reproduce the achieved value
    // (same physics, same continuation credit) — a controller gain of ≈ 0.
    expect(Math.abs((row.achievedTotalOre as number) - (row.selfUseTotalOre as number))).toBeLessThan(25);
    expect(row.selfUseEndSocKwh as number).toBeCloseTo(row.achievedEndSocKwh as number, 1);
    // The simulation books η-losses inside the battery, so the residual reflects only those.
    const balance = (row.diagnostics as { balance: { residualKwh: number } }).balance;
    expect(Math.abs(balance.residualKwh)).toBeLessThan(1.5);
    expect(row.oracleDispatchD).toHaveLength(96);
  });

  it('reports the model-vs-meter accounting gap, and it is ~0 on a physics-consistent day', () => {
    // simulateSelfUse books its cash from the same flows the DP's physics implies, so pricing
    // its trajectory on the MODEL's basis must reproduce the meter cash it hands in. A gap here
    // would mean the two sides of the regret comparison are drifting apart in accounting —
    // exactly what the diagnostic exists to catch. On a real install expect a systematically
    // positive gap instead (the model re-dispatches raw DC-side pv the meters never fully saw);
    // this test pins the arithmetic, not that any particular install nets to zero.
    const buy = Array.from({ length: 96 }, (_, i) => 120 + 100 * Math.sin((2 * Math.PI * (i - 20)) / 96));
    const sell = buy.map((b) => b - 90);
    const solar = Array.from({ length: 96 }, (_, i) => {
      const h = i / 4;
      return h >= 7 && h < 19 ? 2.2 * Math.sin((Math.PI * (h - 7)) / 12) : 0;
    });
    const load = Array.from({ length: 96 }, (_, i) => 0.25 + (i >= 68 && i < 88 ? 0.45 : 0));
    const simD = simulateSelfUse(DAY_MS, solar, load, 9);
    const simCont = simulateSelfUse(DAY_MS + 96 * SLOT_MS, solar, load, simD.socEnd);
    const row = computeOracleDay(
      makeInputs({
        priceSlotsD: priceDay('2026-06-29', 96, (i) => buy[i], (i) => sell[i]),
        priceSlotsCont: priceDay('2026-06-30', 96, (i) => buy[i], (i) => sell[i]),
        readings: [...simD.readings, ...simCont.readings],
        achievedCashOre: simD.cashOre(buy, sell),
      }),
    );
    const acc = (row.diagnostics as {
      accounting: { modelCashOre: number; meterCashOre: number; gapOre: number };
    }).accounting;
    expect(acc.meterCashOre).toBeCloseTo(simD.cashOre(buy, sell), 0);
    expect(acc.gapOre).toBeCloseTo(acc.modelCashOre - acc.meterCashOre, 0);
    // Slot-mean and boundary-interpolation noise only. A basis mismatch or a sign flip — the
    // failures this diagnostic exists to catch — would be kr-scale, not öre-scale.
    expect(Math.abs(acc.gapOre)).toBeLessThan(60);
  });

  it('a dark day\'s standby loss is paid on the model side too, so the accounting gap stays ~0', () => {
    // The Oct 2026 failure: no sun, battery idle, and the grid meter imports 50 W more than the
    // house-load register shows (inverter/BMS standby, 1.2 kWh/day). The meter paid for it; with
    // no pv to derate, the model side used to get it free — a gap of 1.2 kWh × 200 öre = 240 öre.
    const readings = constantReadings(DAY_MS, 48, { house_load_w: 1000, grid_w: -1050, soc_kwh: 10 });
    const row = computeOracleDay(
      makeInputs({ readings, achievedCashOre: -(1.05 * 24 * 200) }),
    );
    const d = row.diagnostics as {
      balance: { lossAsLoadKwh: number; openLossKwh: number; closureSkippedLowPv: boolean };
      accounting: { gapOre: number };
    };
    expect(d.balance.closureSkippedLowPv).toBe(true);
    expect(d.balance.lossAsLoadKwh).toBeCloseTo(1.2, 2);
    expect(d.balance.openLossKwh).toBeCloseTo(0, 3);
    expect(Math.abs(d.accounting.gapOre)).toBeLessThan(5);
    expect(row.params.lossAsLoadKwh).toBeCloseTo(1.2, 2);
    // Idle battery on flat prices: the standby is unavoidable for the oracle as well.
    expect(Math.abs(row.regretOre as number)).toBeLessThan(30);
  });

  it('flags a disarmed day as shadow, not ok', () => {
    const row = computeOracleDay(makeInputs({ armedEvents: armedAllDay(DAY_MS, 0) }));
    expect(row.status).toBe('shadow');
    expect(row.armedFraction).toBe(0);
    expect(row.regretOre).not.toBeNull(); // still scored — just not headline material
  });

  it('flags poor reading coverage as degraded', () => {
    const readings = constantReadings(DAY_MS, 48, { house_load_w: 1600, grid_w: -1600, soc_kwh: 10 }).filter(
      (r) => {
        const ms = Date.parse(r.timestamp) - DAY_MS;
        return ms < 20 * SLOT_MS || ms >= 40 * SLOT_MS; // 5-hour hole in day D
      },
    );
    const row = computeOracleDay(makeInputs({ readings }));
    expect(row.status).toBe('degraded');
    expect(row.readingCoverage as number).toBeLessThan(0.95);
  });

  it('records a day with no usable SoC anchor as skipped_no_readings', () => {
    const readings = constantReadings(DAY_MS + 4 * 3_600_000, 40, {
      house_load_w: 1600,
      grid_w: -1600,
      soc_kwh: 10,
    }); // nothing near day-D midnight
    const row = computeOracleDay(makeInputs({ readings }));
    expect(row.status).toBe('skipped_no_readings');
    expect(row.regretOre).toBeNull();
    expect(row.oracleTotalOre).toBeNull();
  });
});

describe('computeOracleDay — shadow scoring (day-ahead plan)', () => {
  /** Fabricated day-ahead plan slots: only socAfter is priced (evaluateDispatch recomputes the
   *  flows itself), the flow fields just satisfy the type honestly. */
  function shadowPlan(dateStr: string, socAfters: number[]): DispatchSlot[] {
    return socAfters.map((socAfter, i) => {
      const h = String(Math.floor((i * 15) / 60) % 24).padStart(2, '0');
      const m = String((i * 15) % 60).padStart(2, '0');
      return {
        startTime: `${dateStr}T${h}:${m}:00`,
        action: 'idle',
        gridKwh: 0,
        solarExportKwh: 0,
        batteryToGridKwh: 0,
        gridToBatteryKwh: 0,
        batteryToLoadKwh: 0,
        loadFromGridKwh: 0,
        socAfter,
      };
    });
  }
  const socFlat = (n: number, soc: number) => Array.from({ length: n }, () => soc);

  it('a plan replaying the achieved trajectory scores exactly the achieved total and regret', () => {
    // makeInputs' fixture holds SoC at a constant 10 kWh with zero solar, so the achieved side
    // (metered cash − wear) and the shadow side (evaluateDispatch over the socAfter chain)
    // describe the same physics — the two totals must coincide, and so must the regrets. This
    // pins the "directly comparable to achieved regret" promise, not just a plausible number.
    const row = computeOracleDay(makeInputs({ planDayAheadD: shadowPlan('2026-06-29', socFlat(96, 10)) }));
    expect(row.status).toBe('ok');
    const s = row.shadowDayAhead;
    expect(s).not.toBeNull();
    expect(s!.totalOre).toBeCloseTo(row.achievedTotalOre as number, 4);
    expect(s!.regretOre).toBeCloseTo(row.regretOre as number, 4);
    expect(s!.endSocKwh).toBeCloseTo(10, 3);
    expect(row.diagnostics.shadowDayAheadSkip).toBeUndefined();
  });

  it("the oracle's own day-D trajectory re-scored through the shadow path has ~zero regret", () => {
    // Upper-bound sanity on a real price-spread day: feeding the facit's own dispatch back in
    // as the "plan" must come out at (near-)zero shadow regret — day value + re-optimized
    // continuation from its end SoC reproduces the 48 h optimum by optimal substructure.
    const buy = Array.from({ length: 96 }, (_, i) => 120 + 100 * Math.sin((2 * Math.PI * (i - 20)) / 96));
    const sell = buy.map((b) => b - 90);
    const varied = {
      priceSlotsD: priceDay('2026-06-29', 96, (i: number) => buy[i], (i: number) => sell[i]),
      priceSlotsCont: priceDay('2026-06-30', 96, (i: number) => buy[i], (i: number) => sell[i]),
    };
    const first = computeOracleDay(makeInputs(varied));
    expect(first.status).toBe('ok');
    const row = computeOracleDay(makeInputs({ ...varied, planDayAheadD: first.oracleDispatchD }));
    expect(row.shadowDayAhead).not.toBeNull();
    // Same snapping tolerance as the suite's regret invariants.
    expect(Math.abs(row.shadowDayAhead!.regretOre)).toBeLessThanOrEqual(25);
    // And the achieved side left real money on the table, so the scorer separates the two.
    expect(row.regretOre as number).toBeGreaterThan(100);
  });

  it('a plan covering only part of day D is skipped, with the coverage recorded', () => {
    const row = computeOracleDay(makeInputs({ planDayAheadD: shadowPlan('2026-06-29', socFlat(40, 10)) }));
    expect(row.shadowDayAhead).toBeNull();
    expect(row.diagnostics.shadowDayAheadSkip).toBe('plan covered 40/96 day-D slots');
  });

  it('zero day-D coverage (a run exists but its horizon misses D) is recorded, not silent', () => {
    const row = computeOracleDay(makeInputs({ planDayAheadD: [] }));
    expect(row.shadowDayAhead).toBeNull();
    expect(row.diagnostics.shadowDayAheadSkip).toBe('plan covered 0/96 day-D slots');
  });

  it('shadow requested but no qualifying run found (null) is recorded, not silent', () => {
    const row = computeOracleDay(makeInputs({ planDayAheadD: null }));
    expect(row.shadowDayAhead).toBeNull();
    expect(row.diagnostics.shadowDayAheadSkip).toBe('no day-ahead run found before D midnight with D covered');
  });

  it('shadow not requested (undefined) leaves score and diagnostics untouched', () => {
    const row = computeOracleDay(makeInputs());
    expect(row.shadowDayAhead).toBeNull();
    expect(row.diagnostics.shadowDayAheadSkip).toBeUndefined();
  });
});
