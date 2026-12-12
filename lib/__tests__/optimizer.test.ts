import { describe, it, expect } from 'vitest';
import {
  optimizeDispatch,
  evaluateDispatch,
  refundEarnedOre,
  refundAttribution,
  BATTERY_KWH,
  GRID_KW,
  BATTERY_MAX_KW,
  BATTERY_MIN_SOC_KWH,
} from '../optimizer';
import { BATTERY_RT_EFF, BATTERY_WEAR_COST_ORE_PER_KWH, energyTaxRefundOre } from '../constants';
import type { OptimizerSlot } from '../optimizer';

const SLOT_MAX_KWH = Math.min(GRID_KW, BATTERY_MAX_KW) / 4; // 2.75 kWh/slot
const MIN_SOC = BATTERY_MIN_SOC_KWH; // operational floor (8% = 2.048 kWh)

function makeSlot(
  hour: number,
  quarter: number,
  overrides: Partial<Omit<OptimizerSlot, 'startTime'>> = {},
): OptimizerSlot {
  const h = String(hour).padStart(2, '0');
  const m = String(quarter * 15).padStart(2, '0');
  return {
    startTime: `2026-06-28T${h}:${m}:00`,
    buyPrice: 150,
    sellPrice: 80,
    solarKwh: 0,
    ...overrides,
  };
}

/** Build a 96-slot day with uniform prices and no solar */
function uniformDay(buyPrice: number, sellPrice: number): OptimizerSlot[] {
  return Array.from({ length: 96 }, (_, i) =>
    makeSlot(Math.floor(i / 4), i % 4, { buyPrice, sellPrice }),
  );
}

describe('optimizeDispatch', () => {
  // ── Shape & hard constraints ──────────────────────────────────────────────
  it('returns empty array for empty input', () => {
    expect(optimizeDispatch([])).toEqual([]);
  });

  it('returns same number of slots as input', () => {
    expect(optimizeDispatch(uniformDay(150, 80))).toHaveLength(96);
  });

  it('socAfter is always within [MIN_SOC, BATTERY_KWH]', () => {
    const result = optimizeDispatch(uniformDay(100, 120), BATTERY_KWH / 2);
    result.forEach(({ socAfter }) => {
      expect(socAfter).toBeGreaterThanOrEqual(MIN_SOC - 0.001);
      expect(socAfter).toBeLessThanOrEqual(BATTERY_KWH + 0.001);
    });
  });

  it('never drains SoC below MIN_SOC', () => {
    const result = optimizeDispatch(uniformDay(100, 200), MIN_SOC);
    result.forEach(({ socAfter }) => expect(socAfter).toBeGreaterThanOrEqual(MIN_SOC - 0.001));
  });

  it('|gridKwh| never exceeds SLOT_MAX_KWH per slot', () => {
    const result = optimizeDispatch(uniformDay(100, 150), BATTERY_KWH / 2);
    result.forEach(({ gridKwh }) => expect(Math.abs(gridKwh)).toBeLessThanOrEqual(SLOT_MAX_KWH + 0.001));
  });

  it('respects SoC and grid bounds with mixed solar + consumption', () => {
    const slots = [
      ...Array.from({ length: 48 }, (_, i) =>
        makeSlot(Math.floor(i / 4), i % 4, { buyPrice: 50, sellPrice: 80, consumptionKwh: 0.8, solarKwh: i % 8 === 0 ? 3 : 0 }),
      ),
      ...Array.from({ length: 48 }, (_, i) =>
        makeSlot(Math.floor((i + 48) / 4), (i + 48) % 4, { buyPrice: 300, sellPrice: 120, consumptionKwh: 1.2 }),
      ),
    ];
    optimizeDispatch(slots, BATTERY_KWH / 2).forEach(({ socAfter, gridKwh }) => {
      expect(socAfter).toBeGreaterThanOrEqual(MIN_SOC - 0.001);
      expect(socAfter).toBeLessThanOrEqual(BATTERY_KWH + 0.001);
      expect(Math.abs(gridKwh)).toBeLessThanOrEqual(SLOT_MAX_KWH + 0.001);
    });
  });

  // ── Arbitrage (sell to grid) ──────────────────────────────────────────────
  it('discharges to sell when the sell price beats the future rebuy cost', () => {
    const slots = [
      makeSlot(6, 0, { sellPrice: 200, buyPrice: 300 }),
      makeSlot(6, 1, { sellPrice: 200, buyPrice: 300 }),
      makeSlot(12, 0, { sellPrice: 20, buyPrice: 100 }),
    ];
    const result = optimizeDispatch(slots, BATTERY_KWH);
    expect(result.slice(0, 2).some((s) => s.action === 'discharge')).toBe(true);
  });

  it('charges from grid when arbitrage is viable, in the cheapest hours', () => {
    const slots = [
      ...Array.from({ length: 24 }, (_, i) => makeSlot(Math.floor(i / 4), i % 4, { buyPrice: 50, sellPrice: 80 })),
      ...Array.from({ length: 72 }, (_, i) => makeSlot(Math.floor((i + 24) / 4), (i + 24) % 4, { buyPrice: 180, sellPrice: 200 })),
    ];
    const result = optimizeDispatch(slots, 0);
    expect(result.slice(0, 24).some((s) => s.action === 'charge')).toBe(true);
  });

  it('does not charge from grid when arbitrage is not viable (sell never beats buy)', () => {
    const result = optimizeDispatch(uniformDay(100, 50), 0);
    result.forEach(({ action }) => expect(action).not.toBe('charge'));
  });

  it('grid-charges in the cheapest hour, not the earliest, before a sell peak', () => {
    // Only ~one slot of energy is needed for the single sell peak, so it should pick the
    // cheapest night hour (50) and skip the pricier earlier ones (80/70/60).
    const night = [
      makeSlot(0, 0, { buyPrice: 80, sellPrice: 10 }),
      makeSlot(0, 1, { buyPrice: 70, sellPrice: 10 }),
      makeSlot(0, 2, { buyPrice: 60, sellPrice: 10 }),
      makeSlot(0, 3, { buyPrice: 50, sellPrice: 10 }),
    ];
    const peak = [makeSlot(1, 0, { buyPrice: 10, sellPrice: 300 })];
    const result = optimizeDispatch([...night, ...peak], MIN_SOC); // empty; must buy to sell at the peak
    expect(result[3].action).toBe('charge'); // buys the cheapest hour (50)
    expect(result[0].action).not.toBe('charge'); // skips the priciest hour (80)
  });

  // ── Order & quantity awareness (the bug this replaced the greedy for) ──────
  it('reserves energy to cover a dearer future load rather than selling it cheaply now', () => {
    // ~2 kWh usable. Could sell at 130 now, but slot 1 needs 2 kWh at buy 300. Selling now then
    // importing at 300 is a loss — hold it to cover the 300. (Fails on the old order-blind greedy.)
    const slots = [
      makeSlot(20, 0, { consumptionKwh: 0, buyPrice: 160, sellPrice: 130 }),
      makeSlot(21, 0, { consumptionKwh: 2.0, buyPrice: 300, sellPrice: 10 }),
      makeSlot(22, 0, { consumptionKwh: 0, buyPrice: 50, sellPrice: 10 }),
    ];
    const result = optimizeDispatch(slots, MIN_SOC + 2.0);
    expect(result[0].gridKwh).toBeGreaterThanOrEqual(-0.05); // does not sell/export at slot 0
    expect(result[1].gridKwh).toBeLessThan(1.5); // the 2 kWh load is largely covered from battery
  });

  it('exports surplus at a high sell price while reserving only what a dear load needs', () => {
    // Full battery, high sell now (200), a small dear deficit later. It should cover that load AND
    // export the surplus now — not hoard the whole battery for a 0.5 kWh future need.
    const slots = [
      makeSlot(18, 0, { consumptionKwh: 0.5, buyPrice: 120, sellPrice: 200 }),
      makeSlot(20, 0, { consumptionKwh: 0.5, buyPrice: 400, sellPrice: 10 }),
    ];
    const result = optimizeDispatch(slots, BATTERY_KWH);
    expect(result[0].gridKwh).toBeLessThan(-1); // exports surplus at the 200 sell price
    expect(result[1].gridKwh).toBeLessThanOrEqual(0.05); // still covers the 400 deficit from battery
  });

  // ── Net-load (self-consumption) ───────────────────────────────────────────
  it('load-shifts: charges during cheap hours, discharges to cover load during the expensive peak', () => {
    const cheap = Array.from({ length: 48 }, (_, i) =>
      makeSlot(Math.floor(i / 4), i % 4, { buyPrice: 50, sellPrice: 10, consumptionKwh: 1.0 }),
    );
    const dear = Array.from({ length: 48 }, (_, i) =>
      makeSlot(Math.floor((i + 48) / 4), (i + 48) % 4, { buyPrice: 300, sellPrice: 10, consumptionKwh: 1.0 }),
    );
    const result = optimizeDispatch([...cheap, ...dear], 0);
    expect(result.slice(0, 48).some((s) => s.action === 'charge')).toBe(true);
    expect(result.slice(48).some((s) => s.action === 'discharge')).toBe(true);
  });

  it('discharges at a meaningful rate — a full-power discharge slot moves SoC by ~SLOT_MAX', () => {
    // A single very expensive load slot the battery must fully serve: SoC should drop by close to
    // the slot's throughput cap (≈10.7% of capacity), not a tiny fraction. Guards the "super low
    // discharge rate" symptom.
    const slots = [
      makeSlot(20, 0, { consumptionKwh: 5.0, solarKwh: 0, buyPrice: 400, sellPrice: 10 }),
      makeSlot(21, 0, { consumptionKwh: 0, solarKwh: 0, buyPrice: 40, sellPrice: 10 }),
    ];
    const result = optimizeDispatch(slots, BATTERY_KWH);
    const drop = BATTERY_KWH - result[0].socAfter;
    expect(drop).toBeGreaterThan(SLOT_MAX_KWH * 0.9); // ~full-power discharge, several % of the pack
  });

  it('covers load from the battery on the priciest deficit slot instead of importing', () => {
    const slots = [
      makeSlot(18, 0, { buyPrice: 300, sellPrice: 10, consumptionKwh: 2.0 }),
      makeSlot(2, 0, { buyPrice: 50, sellPrice: 10, consumptionKwh: 0 }),
    ];
    const result = optimizeDispatch(slots, BATTERY_KWH);
    expect(result[0].action).toBe('discharge');
    expect(result[0].gridKwh).toBeLessThanOrEqual(0.05); // load met by battery, not imported at 300
  });

  it('serves load from solar before importing, and stores the surplus', () => {
    const slots = [
      makeSlot(12, 0, { solarKwh: 2.0, consumptionKwh: 0.5, sellPrice: 5, buyPrice: 300 }),
      makeSlot(13, 0, { solarKwh: 0, consumptionKwh: 0, sellPrice: 150, buyPrice: 300 }),
    ];
    const result = optimizeDispatch(slots, MIN_SOC);
    expect(result[0].gridKwh).toBeLessThanOrEqual(0.01); // solar covers the load → ~no import
    expect(result[0].socAfter).toBeGreaterThan(MIN_SOC + 1.0); // 1.5 kWh surplus stored
  });

  // ── Solar interaction ─────────────────────────────────────────────────────
  it('stores solar to sell later rather than dumping it at a low price now', () => {
    const slots = [
      makeSlot(6, 0, { solarKwh: 2.0, sellPrice: 5, buyPrice: 300 }),
      makeSlot(14, 0, { solarKwh: 0, sellPrice: 150, buyPrice: 300 }),
      makeSlot(15, 0, { solarKwh: 0, sellPrice: 150, buyPrice: 300 }),
    ];
    const result = optimizeDispatch(slots, MIN_SOC);
    expect(result[0].socAfter).toBeGreaterThan(MIN_SOC + 1.0); // stored, not dumped at sell 5
  });

  it('exports solar surplus when the battery is full', () => {
    const slots = [
      makeSlot(10, 0, { solarKwh: 2.0, sellPrice: 80, buyPrice: 300 }),
      makeSlot(14, 0, { solarKwh: 0, sellPrice: 100, buyPrice: 300 }),
    ];
    const result = optimizeDispatch(slots, BATTERY_KWH);
    expect(result[0].solarExportKwh).toBeCloseTo(2.0, 1); // can't store → solar exported
  });

  it('caps solar export at SLOT_MAX_KWH', () => {
    const result = optimizeDispatch([makeSlot(12, 0, { solarKwh: 5.0, sellPrice: 80, buyPrice: 200 })], BATTERY_KWH);
    expect(result[0].solarExportKwh).toBeLessThanOrEqual(SLOT_MAX_KWH + 0.001);
  });

  it('does NOT grid-charge overnight when solar will refill for a load-only evening', () => {
    // Cheap night, big solar by day, expensive-to-BUY but low-to-SELL evening (no sell arbitrage).
    // Free solar refills the battery to cover the evening load, so buying overnight is pointless.
    const night = Array.from({ length: 20 }, (_, i) =>
      makeSlot(Math.floor(i / 4), i % 4, { buyPrice: 50, sellPrice: 10, solarKwh: 0, consumptionKwh: 0.3 }),
    );
    const day = Array.from({ length: 40 }, (_, i) =>
      makeSlot(Math.floor((i + 20) / 4), (i + 20) % 4, { buyPrice: 80, sellPrice: 10, solarKwh: 3.0, consumptionKwh: 0.3 }),
    );
    const evening = Array.from({ length: 36 }, (_, i) =>
      makeSlot(Math.floor((i + 60) / 4), (i + 60) % 4, { buyPrice: 250, sellPrice: 10, solarKwh: 0, consumptionKwh: 0.5 }),
    );
    const result = optimizeDispatch([...night, ...day, ...evening], 5);
    expect(result.slice(0, 20).some((s) => s.action === 'charge')).toBe(false);
  });

  it('still grid-charges overnight on a low-solar day (solar cannot refill)', () => {
    const night = Array.from({ length: 20 }, (_, i) =>
      makeSlot(Math.floor(i / 4), i % 4, { buyPrice: 50, sellPrice: 40, solarKwh: 0, consumptionKwh: 0.5 }),
    );
    const evening = Array.from({ length: 76 }, (_, i) =>
      makeSlot(Math.floor((i + 20) / 4), (i + 20) % 4, { buyPrice: 250, sellPrice: 40, solarKwh: 0, consumptionKwh: 0.5 }),
    );
    const result = optimizeDispatch([...night, ...evening], 2);
    expect(result.slice(0, 20).some((s) => s.action === 'charge')).toBe(true);
  });

  // ── Negative prices ───────────────────────────────────────────────────────
  // Exporting at a negative sell price is a real cost (you pay to export), captured directly by
  // the DP's cost term `-gridExport * sellPrice` (which becomes positive when sellPrice < 0).
  // These lock in that the optimizer never treats a negative-price export as free or beneficial.

  it('stores solar surplus in the battery instead of exporting it at a negative price', () => {
    const slots = [
      makeSlot(12, 0, { solarKwh: 2.0, consumptionKwh: 0, sellPrice: -50, buyPrice: 200 }),
      makeSlot(13, 0, { solarKwh: 0, consumptionKwh: 0, sellPrice: 80, buyPrice: 200 }),
    ];
    const result = optimizeDispatch(slots, MIN_SOC); // plenty of room to store it
    expect(result[0].solarExportKwh).toBeCloseTo(0, 1); // not dumped to the grid at a loss
    expect(result[0].socAfter).toBeGreaterThan(MIN_SOC + 1.5); // stored instead
  });

  it('never discharges to export purely for arbitrage when the sell price is negative', () => {
    // Full battery, negative sell all day, no load: exporting would only cost money, never help.
    const result = optimizeDispatch(uniformDay(60, -50), BATTERY_KWH);
    result.forEach(({ gridKwh }) => expect(gridKwh).toBeGreaterThanOrEqual(-0.01)); // no net export
  });

  it('does not grid-charge when the sell price is negative (no arbitrage to capture)', () => {
    const result = optimizeDispatch(uniformDay(60, -50), MIN_SOC);
    result.forEach(({ action }) => expect(action).not.toBe('charge'));
  });

  it('curtailment gap: still forced to export at a loss if the battery is already full and cannot absorb more solar', () => {
    // Documents a real hardware/control limitation: the software has no lever to curtail PV
    // production, so once the battery has zero headroom, unstoppable solar surplus goes to the
    // grid regardless of price. Not a bug — there is no software-only alternative today.
    const result = optimizeDispatch(
      [makeSlot(12, 0, { solarKwh: 5.0, consumptionKwh: 0, sellPrice: -50, buyPrice: 200 })],
      BATTERY_KWH, // already full — no room to store any of the surplus
    );
    expect(result[0].solarExportKwh).toBeGreaterThan(0);
  });

  // ── Idle vs auto-charge (fixed 2026-07-03) ──────────────────────────────────
  // 'idle' used to be modeled as "SoC holds steady, 100% of solar surplus exported" — wrong,
  // because a real hybrid inverter left on auto/self-use always charges the battery from
  // surplus before exporting it. These lock in that an idle slot's socAfter now reflects that
  // free auto-charge, distinguishing it from an actively-forced 'charge' (which means MORE than
  // solar alone provides, e.g. grid-funded).

  it('an idle slot still charges the battery from solar surplus instead of exporting all of it', () => {
    // A later high-price slot gives a clear, unambiguous reason to hold what auto-charges in —
    // without it, flat pricing (or a battery already near-empty/-full) makes "top up now, sell
    // whenever" and "sell immediately" cost-equivalent, which tests two different behaviors at
    // once (auto-charging AND the separate, pre-existing "spend down by the terminal slot"
    // policy) instead of isolating just the auto-charge fix.
    //
    // Two things need to stay true for this to isolate ONLY the auto-charge behavior:
    //  - Net solar surplus stays well under SLOT_MAX_KWH (2.75) per slot AND in total, so the
    //    single high-price slot can actually sell everything accumulated — otherwise the model
    //    correctly (not a bug) dumps the un-sellable excess early rather than waste it at the
    //    terminal slot's zero leftover-SoC value, which is a real behavior but not this one.
    //  - buyPrice stays above the round-trip breakeven for the future sell price (~sellPrice ×
    //    0.96, minus wear — here 200 × 0.96 ≈ 192, so buyPrice must clear roughly 187) —
    //    otherwise grid-funded arbitrage charging becomes genuinely worth it on its own, which
    //    would correctly show up as an ACTIVE 'charge' rather than the free 'idle' this test
    //    means to isolate.
    const slots = [
      ...Array.from({ length: 2 }, (_, i) =>
        makeSlot(12, i, { solarKwh: 1.0, consumptionKwh: 0.2, sellPrice: 25, buyPrice: 250 }),
      ),
      makeSlot(18, 0, { solarKwh: 0, consumptionKwh: 0, sellPrice: 200, buyPrice: 300 }),
    ];
    const result = optimizeDispatch(slots, MIN_SOC);
    expect(result[0].action).toBe('idle');
    expect(result[1].action).toBe('idle');
    expect(result[0].socAfter).toBeGreaterThan(MIN_SOC + 0.5); // real auto-charge, not flat
    expect(result[1].socAfter).toBeGreaterThan(result[0].socAfter + 0.5); // keeps climbing
  });

  it('an idle slot only exports the residual after auto-charging, not the full solar surplus', () => {
    const result = optimizeDispatch(
      [makeSlot(12, 0, { solarKwh: 2.0, consumptionKwh: 0.2, sellPrice: 25, buyPrice: 110 })],
      MIN_SOC,
    );
    expect(result[0].action).toBe('idle');
    // solarRem here is 1.8 kWh; auto-charging consumes most of it, so export should be far
    // below the full 1.8 kWh the old (buggy) model would have shown.
    expect(result[0].solarExportKwh).toBeLessThan(0.2);
  });

  it('idle auto-charge still respects the per-slot throughput cap when solar exceeds it', () => {
    const result = optimizeDispatch(
      [makeSlot(12, 0, { solarKwh: 10.0, consumptionKwh: 0, sellPrice: 25, buyPrice: 110 })],
      MIN_SOC, // plenty of headroom — the binding limit here is SLOT_MAX_KWH, not capacity
    );
    expect(result[0].action).toBe('idle');
    expect(result[0].socAfter - MIN_SOC).toBeLessThanOrEqual(SLOT_MAX_KWH + 0.01);
    expect(result[0].solarExportKwh).toBeGreaterThan(0); // the excess beyond the cap is exported
  });

  it('idle auto-charge stops at full capacity instead of overshooting it', () => {
    // Negative sell price (same trick as the existing "curtailment gap" test above) removes any
    // incentive to discharge — exporting would cost money — isolating just "does the free
    // auto-charge stop exactly at capacity" from the near-full battery's much larger unrelated
    // question of whether to liquidate its existing charge (which, started already near-full,
    // holds far more energy than any single slot could ever sell anyway; see SLOT_MAX_KWH).
    const result = optimizeDispatch(
      [makeSlot(12, 0, { solarKwh: 2.0, consumptionKwh: 0, sellPrice: -50, buyPrice: 200 })],
      BATTERY_KWH - 0.1, // almost full — headroom is the binding limit, not SLOT_MAX_KWH
    );
    expect(result[0].action).toBe('idle');
    expect(result[0].socAfter).toBeCloseTo(BATTERY_KWH, 2);
  });

  it('still labels it "charge" (not idle) when it is worth actively importing MORE than solar alone provides', () => {
    // A steep future price spike makes it worth grid-charging beyond what free solar gives —
    // this must still show up as an active 'charge' (dispatch_loop.py needs to know to force it).
    const slots = [
      makeSlot(6, 0, { solarKwh: 0.5, consumptionKwh: 0, sellPrice: 10, buyPrice: 20 }), // cheap grid too
      makeSlot(20, 0, { solarKwh: 0, consumptionKwh: 0, sellPrice: 300, buyPrice: 300 }), // huge spike
    ];
    const result = optimizeDispatch(slots, MIN_SOC);
    expect(result[0].action).toBe('charge');
    expect(result[0].gridKwh).toBeGreaterThan(0); // real grid import, beyond free solar
  });

  it('discharge still overrides auto-charging — forced discharge does not also soak up solar', () => {
    // High load, no better use for solar than covering it directly and exporting the rest — the
    // model should not simultaneously claim a 'discharge' AND a hidden auto-charge in the same slot.
    const slots = [
      makeSlot(18, 0, { solarKwh: 1.0, consumptionKwh: 4.0, sellPrice: 100, buyPrice: 300 }),
      makeSlot(19, 0, { solarKwh: 0, consumptionKwh: 0, sellPrice: 10, buyPrice: 300 }),
    ];
    const result = optimizeDispatch(slots, BATTERY_KWH * 0.9);
    expect(result[0].action).toBe('discharge');
    expect(result[0].socAfter).toBeLessThan(BATTERY_KWH * 0.9);
  });
});

// ── Oracle support: evaluateDispatch + terminal constraint (added for lib/oracle.ts) ─────────

/** A price/solar/load-varied two-day horizon rich enough that dispatch actually matters. */
function variedDay(dayOffset: number): OptimizerSlot[] {
  return Array.from({ length: 96 }, (_, i) => {
    const hour = Math.floor(i / 4);
    const solar = hour >= 8 && hour < 18 ? 1.5 * Math.sin((Math.PI * (hour - 8)) / 10) : 0;
    return makeSlot(hour, i % 4, {
      buyPrice: 100 + 80 * Math.sin((2 * Math.PI * (i + dayOffset * 17)) / 96) + (dayOffset ? 30 : 0),
      sellPrice: 30 + 60 * Math.sin((2 * Math.PI * (i + 30 + dayOffset * 17)) / 96) + (dayOffset ? 20 : 0),
      solarKwh: Math.max(0, solar),
      consumptionKwh: 0.3 + (hour >= 17 && hour < 22 ? 0.4 : 0),
    });
  });
}

describe('evaluateDispatch', () => {
  it('values a hand-checkable single discharge-to-load slot correctly', () => {
    // 2 kWh load, no solar, dear buy price, sell price BELOW the ~2.4 öre/kWh wear breakeven so
    // discharging beyond the load to export is a loss (with sell above breakeven the optimum
    // really is to keep discharging to the throughput cap — worth knowing, not what's tested
    // here). Optimal is then to cover (essentially) the whole load; the ~0.12 kWh SoC grid means
    // delivered energy can over/undershoot by up to one step, so assertions allow that quantum.
    const slots = [makeSlot(19, 0, { consumptionKwh: 2.0, solarKwh: 0, buyPrice: 300, sellPrice: 1 })];
    const dispatch = optimizeDispatch(slots, 10);
    const evald = evaluateDispatch(slots, dispatch, 10);
    const dSoc = 10 - dispatch[0].socAfter;
    const delivered = dSoc * Math.sqrt(BATTERY_RT_EFF);
    const step = (BATTERY_KWH - MIN_SOC) / 192;
    expect(Math.abs(delivered - 2.0)).toBeLessThanOrEqual(step + 1e-9); // covers the load ± one grid step
    // Cash is the priced residual of that quantisation: an import residual costs ×300, an
    // export residual earns ×1 — either way bounded by one step's worth of energy.
    expect(evald.cashOre).toBeGreaterThanOrEqual(-step * 300 - 1e-9);
    expect(evald.cashOre).toBeLessThanOrEqual(step * 1 + 1e-9);
    expect(evald.wearOre).toBeCloseTo(dSoc * BATTERY_WEAR_COST_ORE_PER_KWH, 1);
    expect(evald.valueOre).toBeCloseTo(evald.cashOre - evald.wearOre, 6);
  });

  it('the DP optimum evaluates ≥ any other feasible trajectory over the same slots', () => {
    // Feasible alternatives generated by optimizing against DIFFERENT prices but the same
    // solar/load — same physics, same natural auto-charge floor, so they are valid trajectories
    // for the real slots. None may beat the real optimum on the real slots.
    const slots = variedDay(0);
    const startSoc = 8;
    const optimal = evaluateDispatch(slots, optimizeDispatch(slots, startSoc), startSoc);
    const distortions: ((s: OptimizerSlot) => OptimizerSlot)[] = [
      (s) => ({ ...s, buyPrice: 100, sellPrice: 50 }), // flat prices
      (s) => ({ ...s, buyPrice: s.sellPrice + 60, sellPrice: Math.max(0, s.buyPrice - 100) }), // scrambled
      (s) => ({ ...s, buyPrice: 400 - s.buyPrice / 2, sellPrice: s.sellPrice / 2 }), // inverted
    ];
    for (const distort of distortions) {
      const alt = optimizeDispatch(slots.map(distort), startSoc);
      const altValue = evaluateDispatch(slots, alt, startSoc).valueOre;
      expect(altValue).toBeLessThanOrEqual(optimal.valueOre + 0.01);
    }
  });
});

describe('optimizeDispatch with endSoc (terminal constraint)', () => {
  it('ends within one discretisation step of the requested SoC', () => {
    const slots = variedDay(0);
    const step = (BATTERY_KWH - MIN_SOC) / 192;
    for (const target of [MIN_SOC + 1, 12, 20]) {
      const result = optimizeDispatch(slots, 10, { endSoc: target });
      expect(Math.abs(result[result.length - 1].socAfter - target)).toBeLessThanOrEqual(2 * step + 1e-9);
    }
  });

  it('constrained value never exceeds the unconstrained optimum', () => {
    const slots = variedDay(0);
    const startSoc = 10;
    const free = evaluateDispatch(slots, optimizeDispatch(slots, startSoc), startSoc).valueOre;
    for (const target of [MIN_SOC + 0.5, 8, 15, 22]) {
      const constrained = optimizeDispatch(slots, startSoc, { endSoc: target });
      const value = evaluateDispatch(slots, constrained, startSoc).valueOre;
      expect(value).toBeLessThanOrEqual(free + 0.01);
    }
  });

  it('holding the start SoC is always reachable and sacrifices little vs unconstrained', () => {
    // endSoc = startSoc is the trivially feasible "do nothing different at the boundary" case;
    // it must never throw regardless of prices.
    const slots = variedDay(1);
    expect(() => optimizeDispatch(slots, 14, { endSoc: 14 })).not.toThrow();
  });

  it('throws when the target is physically unreachable in the given slots', () => {
    // One slot can move SoC by at most SLOT_MAX_KWH/√η ≈ 2.8 kWh — full from the floor is fantasy.
    const slots = [makeSlot(12, 0, {})];
    expect(() => optimizeDispatch(slots, MIN_SOC, { endSoc: BATTERY_KWH })).toThrow(/unreachable/);
  });

  it('clamps a target below the discharge floor up to the floor instead of violating it', () => {
    const slots = variedDay(0).slice(0, 8);
    const result = optimizeDispatch(slots, MIN_SOC + 3, { endSoc: 0 });
    const last = result[result.length - 1].socAfter;
    expect(last).toBeGreaterThanOrEqual(MIN_SOC - 0.001);
    expect(last).toBeLessThanOrEqual(MIN_SOC + 0.3); // still drains as close to the floor as allowed
  });
});

describe('optimizeDispatch loadFactor (robust-planning margin)', () => {
  // The 2026-07-18 failure shape: an evening sell opportunity, then a long no-solar night of
  // committed load with every buy price ABOVE the evening sell price (rebuying a shortfall is
  // a guaranteed loss). A point-forecast optimum sells down to exactly floor + night load —
  // zero slack; the margin must make it sell LESS by about (factor−1) × night load.
  function eveningThenExpensiveNight(): OptimizerSlot[] {
    return [
      // 4 evening slots: the best sell price anywhere in the horizon
      ...Array.from({ length: 4 }, (_, i) => makeSlot(20, i % 4, { buyPrice: 190, sellPrice: 115 })),
      // 32 night slots (8 h): steady load, no solar, expensive buys, poor sells
      ...Array.from({ length: 32 }, (_, i) =>
        makeSlot(21 + Math.floor(i / 4), i % 4, {
          buyPrice: 185,
          sellPrice: 85,
          consumptionKwh: 0.15,
          solarKwh: 0,
        }),
      ),
    ];
  }

  const exportedKwh = (dispatch: ReturnType<typeof optimizeDispatch>) =>
    dispatch.reduce((sum, s) => sum + Math.max(0, -s.gridKwh), 0);

  it('loadFactor 1 (and omitted) reproduce the exact unmargined plan', () => {
    const slots = eveningThenExpensiveNight();
    const plain = optimizeDispatch(slots, 12);
    expect(optimizeDispatch(slots, 12, { loadFactor: 1 })).toEqual(plain);
  });

  it('keeps the night feasible when real load runs at the margin (the 2026-07-18 failure)', () => {
    // The margin's actual claim, simulated: real load comes in 15% above forecast, the
    // battery covers it (as the live-load tracking does) until the floor, the rest is
    // bought from the grid. The unmargined plan sold its slack in the evening and must
    // import ~1 kWh at night prices; the margined plan carried exactly enough. Asserting
    // on exported-kWh magnitudes instead would be flaky: per-slot SoC-grid rounding
    // (~0.12 kWh steps) accumulates over 32 constant-load slots and can add ~1 kWh of
    // benign undershoot/overshoot drift on top of the ~0.73 kWh theoretical hold-back.
    const slots = eveningThenExpensiveNight();
    const eff = Math.sqrt(BATTERY_RT_EFF);
    const simulateNightImports = (dispatch: ReturnType<typeof optimizeDispatch>) => {
      let soc = dispatch[3].socAfter; // SoC after the evening sale
      let imports = 0;
      for (let i = 4; i < dispatch.length; i++) {
        const realLoad = 0.15 * 1.15;
        const fromBattery = Math.min(realLoad / eff, Math.max(0, soc - MIN_SOC));
        soc -= fromBattery;
        imports += realLoad - fromBattery * eff;
      }
      return imports;
    };
    const imports1 = simulateNightImports(optimizeDispatch(slots, 12));
    const imports115 = simulateNightImports(optimizeDispatch(slots, 12, { loadFactor: 1.15 }));
    expect(imports1).toBeGreaterThan(0.5); // unmargined: real shortfall bought at night prices
    expect(imports115).toBeLessThan(0.2); // margined: the night stays self-covered
    // And the margin comes out of the evening sale, not out of thin air:
    const sold1 = exportedKwh(optimizeDispatch(slots, 12));
    const sold115 = exportedKwh(optimizeDispatch(slots, 12, { loadFactor: 1.15 }));
    expect(sold115).toBeLessThan(sold1);
  });

  it('margined plan still ends the night at the floor (margin is spent as planned load)', () => {
    const slots = eveningThenExpensiveNight();
    const result = optimizeDispatch(slots, 12, { loadFactor: 1.15 });
    expect(result[result.length - 1].socAfter).toBeLessThanOrEqual(MIN_SOC + 0.3);
  });

  it('does not distort price-certain arbitrage: still sells the evening peak and rebuys a cheap night', () => {
    // Sell 150 evening, buy 60 night — rebuying is profitable per kWh even after the margin,
    // so the margin must not stop the sale, it just makes the plan rebuy a bit more.
    const slots = [
      ...Array.from({ length: 4 }, (_, i) => makeSlot(20, i % 4, { buyPrice: 250, sellPrice: 150 })),
      ...Array.from({ length: 16 }, (_, i) =>
        makeSlot(21 + Math.floor(i / 4), i % 4, {
          buyPrice: 60,
          sellPrice: 20,
          consumptionKwh: 0.2,
          solarKwh: 0,
        }),
      ),
      // morning peak the rebuy serves
      ...Array.from({ length: 8 }, (_, i) =>
        makeSlot(25 + Math.floor(i / 4), i % 4, {
          buyPrice: 300,
          sellPrice: 180,
          consumptionKwh: 0.4,
          solarKwh: 0,
        }),
      ),
    ];
    const margined = optimizeDispatch(slots, 12, { loadFactor: 1.15 });
    const eveningExport = margined.slice(0, 4).reduce((s, r) => s + Math.max(0, -r.gridKwh), 0);
    const nightCharge = margined.slice(4, 20).some((r) => r.action === 'charge');
    expect(eveningExport).toBeGreaterThan(1); // the profitable sale still happens
    expect(nightCharge).toBe(true); // and the cheap-night rebuy covers the margined load
  });
});

describe('grid-flow attribution (chart decision zones read these — see lib/chart-utils.ts)', () => {
  // A varied scenario exercising all flow shapes: cheap night (grid charge + load), modest
  // solar day (solar charge, but too little to fill the battery — so the night grid-buy stays
  // optimal), expensive evening (discharge to load + sell peak). Solar is deliberately small:
  // with abundant solar the DP correctly refuses to grid-charge at all (storing free solar
  // dominates), and the buy leg would go unexercised.
  const scenario = (): OptimizerSlot[] => [
    ...Array.from({ length: 24 }, (_, i) =>
      makeSlot(Math.floor(i / 4), i % 4, { buyPrice: 30, sellPrice: 10, consumptionKwh: 0.4 }),
    ),
    ...Array.from({ length: 40 }, (_, i) =>
      makeSlot(6 + Math.floor(i / 4), i % 4, { buyPrice: 120, sellPrice: 50, solarKwh: 0.5, consumptionKwh: 0.3 }),
    ),
    ...Array.from({ length: 32 }, (_, i) =>
      makeSlot(16 + Math.floor(i / 4), i % 4, { buyPrice: 280, sellPrice: 170, consumptionKwh: 0.5 }),
    ),
  ];

  it('attribution fields are non-negative and mutually exclusive by direction', () => {
    const result = optimizeDispatch(scenario(), 12);
    for (const r of result) {
      expect(r.batteryToGridKwh).toBeGreaterThanOrEqual(0);
      expect(r.gridToBatteryKwh).toBeGreaterThanOrEqual(0);
      expect(r.batteryToLoadKwh).toBeGreaterThanOrEqual(0);
      expect(r.loadFromGridKwh).toBeGreaterThanOrEqual(0);
      // the battery cannot charge from and discharge to the grid in the same slot
      expect(Math.min(r.batteryToGridKwh, r.gridToBatteryKwh)).toBe(0);
      // battery output goes to load or grid, never both while charging
      if (r.gridToBatteryKwh > 0) expect(r.batteryToLoadKwh + r.batteryToGridKwh).toBe(0);
    }
  });

  it('attribution decomposes net gridKwh exactly: (gridToBattery + loadFromGrid) − (batteryToGrid + solarExport)', () => {
    const result = optimizeDispatch(scenario(), 12);
    for (const r of result) {
      const net = r.gridToBatteryKwh + r.loadFromGridKwh - r.batteryToGridKwh - r.solarExportKwh;
      expect(net).toBeCloseTo(r.gridKwh, 9);
    }
    // and the scenario actually exercised each flow at least once
    expect(result.some((r) => r.gridToBatteryKwh > 0.5)).toBe(true); // cheap-night grid charge
    expect(result.some((r) => r.batteryToGridKwh > 0.5)).toBe(true); // evening sell
    expect(result.some((r) => r.batteryToLoadKwh > 0.1)).toBe(true); // discharge to load
    expect(result.some((r) => r.loadFromGridKwh > 0.1)).toBe(true); // grid-covered load
  });
});

describe('risk-aware planning (deferral bias + solar risk premium — the 2026-07-19 incident)', () => {
  const boughtKwh = (d: ReturnType<typeof optimizeDispatch>, from: number, to: number) =>
    d.slice(from, to).reduce((s, r) => s + r.gridToBatteryKwh, 0);
  const soldKwh = (d: ReturnType<typeof optimizeDispatch>, from: number, to: number) =>
    d.slice(from, to).reduce((s, r) => s + r.batteryToGridKwh, 0);

  // ── Deferral bias ─────────────────────────────────────────────────────────
  it('grid-buys land in the LATEST near-equal-price slots, not the literally cheapest early ones', () => {
    // The 2026-07-19 shape: a 6 h near-flat cheap window (prices creep up 0.05 öre/slot, so the
    // plain DP buys at the very start) before a sell peak. With the deferral bias (0.1 öre/slot
    // of earliness > the 0.05 öre/slot price creep) every buy must slide to the window's end,
    // where the next replan can still cancel it if solar over-delivers.
    const cheap = Array.from({ length: 24 }, (_, i) =>
      makeSlot(Math.floor(i / 4), i % 4, { buyPrice: 85 + i * 0.05, sellPrice: 10 }),
    );
    const peak = Array.from({ length: 4 }, (_, i) =>
      makeSlot(6, i, { buyPrice: 310, sellPrice: 300 }),
    );
    const slots = [...cheap, ...peak];
    const plain = optimizeDispatch(slots, MIN_SOC);
    const deferred = optimizeDispatch(slots, MIN_SOC, { deferralRateOrePerKwhHour: 0.4 });
    expect(boughtKwh(plain, 0, 6)).toBeGreaterThan(10); // plain: buys the cheapest = earliest slots
    expect(boughtKwh(deferred, 0, 12)).toBeLessThan(0.1); // deferred: nothing early…
    expect(boughtKwh(deferred, 18, 24)).toBeGreaterThan(10); // …everything at the window's end
    // and the deferral gave up only the öre-scale price creep, not the trade itself
    expect(soldKwh(deferred, 24, 28)).toBeGreaterThan(10);
  });

  it('need-window form keeps the 07-19 protection: a buy not needed until the sell still defers', () => {
    // No house load, so the bought energy is not needed before the peak: its window runs to the
    // horizon end exactly as in the plain form, and every buy still slides late.
    const cheap = Array.from({ length: 24 }, (_, i) =>
      makeSlot(Math.floor(i / 4), i % 4, { buyPrice: 85 + i * 0.05, sellPrice: 10 }),
    );
    const peak = Array.from({ length: 4 }, (_, i) => makeSlot(6, i, { buyPrice: 310, sellPrice: 300 }));
    const slots = [...cheap, ...peak];
    expect(
      optimizeDispatch(slots, MIN_SOC, { deferralRateOrePerKwhHour: 0.4, deferralUntilNeeded: true }),
    ).toEqual(optimizeDispatch(slots, MIN_SOC, { deferralRateOrePerKwhHour: 0.4 }));
  });

  it('need-window form drops the level that taxes a winter night buy feeding immediate load', () => {
    // A 36 h plan: the plain ramp charges a 00:00 buy 0.4 × ~36 h ≈ 14 öre/kWh, as if it could wait
    // until tomorrow night, though the heat pump (0.8 kWh/quarter) needs it within the hour.
    // That level kills a real 100 -> 114 öre night trade. With the window ending where the energy
    // is needed, the trade is back. The sacrifice cap is lifted to measure the bias itself.
    const night = Array.from({ length: 40 }, (_, i) =>
      makeSlot(Math.floor(i / 4), i % 4, { buyPrice: i < 8 ? 100 : 114, sellPrice: 5, consumptionKwh: 0.8 }),
    );
    const rest = Array.from({ length: 104 }, (_, i) =>
      makeSlot(10 + Math.floor(i / 4), i % 4, { buyPrice: 114, sellPrice: 5, consumptionKwh: 0.3 }),
    );
    const slots = [...night, ...rest];
    const uncapped = { maxDeferralSacrificeOre: Number.POSITIVE_INFINITY };
    const none = optimizeDispatch(slots, MIN_SOC);
    const plain = optimizeDispatch(slots, MIN_SOC, { deferralRateOrePerKwhHour: 0.4, ...uncapped });
    const needWindow = optimizeDispatch(slots, MIN_SOC, {
      deferralRateOrePerKwhHour: 0.4,
      deferralUntilNeeded: true,
      ...uncapped,
    });
    expect(boughtKwh(none, 0, 8)).toBeGreaterThan(5); // the trade exists
    expect(boughtKwh(plain, 0, 8)).toBeLessThan(boughtKwh(none, 0, 8) - 2); // plain level kills it
    expect(boughtKwh(needWindow, 0, 8)).toBeCloseTo(boughtKwh(none, 0, 8), 0);
  });

  it('sells defer from an evening peak to a near-equal next-morning peak (holds overnight)', () => {
    // A sold kWh can only be re-acquired ~75-80 öre dearer (moms + skatt/överföring), so among
    // near-equal sell prices later strictly dominates: the energy stays available overnight for
    // a surprise load, and the morning replan still gets to re-decide. 2 öre buys 12 h of that.
    const evening = Array.from({ length: 4 }, (_, i) =>
      makeSlot(20, i, { buyPrice: 300, sellPrice: 105 }),
    );
    const night = Array.from({ length: 48 }, (_, i) =>
      makeSlot(21 + Math.floor(i / 4), i % 4, { buyPrice: 300, sellPrice: 10 }),
    );
    const morning = Array.from({ length: 4 }, (_, i) =>
      makeSlot(33, i, { buyPrice: 300, sellPrice: 103 }),
    );
    const trailing = Array.from({ length: 4 }, (_, i) =>
      makeSlot(34, i, { buyPrice: 300, sellPrice: 10 }),
    );
    const slots = [...evening, ...night, ...morning, ...trailing];
    const plain = optimizeDispatch(slots, 10);
    const deferred = optimizeDispatch(slots, 10, { deferralRateOrePerKwhHour: 0.4 });
    expect(soldKwh(plain, 0, 4)).toBeGreaterThan(6); // plain: takes the 2 öre better evening
    expect(soldKwh(deferred, 0, 4)).toBeLessThan(0.1); // deferred: holds through the night…
    expect(soldKwh(deferred, 52, 56)).toBeGreaterThan(6); // …and sells the morning peak instead
  });

  it('sacrifice guard: a genuinely-better early peak is never deferred past the öre cap', () => {
    // Same shape but the morning is 10 öre WORSE and the rate is cranked high enough that the
    // biased pass alone would still flip to morning — the two-pass guard must catch that the
    // flip costs ~78 öre of real value (> 50 cap) and fall back to the undeferred plan.
    const evening = Array.from({ length: 4 }, (_, i) =>
      makeSlot(20, i, { buyPrice: 300, sellPrice: 105 }),
    );
    const night = Array.from({ length: 48 }, (_, i) =>
      makeSlot(21 + Math.floor(i / 4), i % 4, { buyPrice: 300, sellPrice: 10 }),
    );
    const morning = Array.from({ length: 4 }, (_, i) =>
      makeSlot(33, i, { buyPrice: 300, sellPrice: 95 }),
    );
    const trailing = Array.from({ length: 4 }, (_, i) =>
      makeSlot(34, i, { buyPrice: 300, sellPrice: 10 }),
    );
    const slots = [...evening, ...night, ...morning, ...trailing];
    const guarded = optimizeDispatch(slots, 10, { deferralRateOrePerKwhHour: 3 });
    expect(soldKwh(guarded, 0, 4)).toBeGreaterThan(6); // guard rejected the flip: evening sell stands
    // Prove the guard was the deciding mechanism: with a loosened cap the same rate flips.
    const loosened = optimizeDispatch(slots, 10, {
      deferralRateOrePerKwhHour: 3,
      maxDeferralSacrificeOre: 100,
    });
    expect(soldKwh(loosened, 52, 56)).toBeGreaterThan(6);
  });

  // ── Solar risk premium ────────────────────────────────────────────────────
  it('grid-buys wait out the forecast solar instead of pre-buying what it may still deliver', () => {
    // The incident's exact shape: thin-margin arbitrage (buy 86 → sell 98 evening ≈ +3.5 öre/kWh
    // after losses + wear) on a gloomy-forecast day whose 6 kWh of RAW forecast solar nets to
    // ZERO surplus against the concurrent load — so a surplus-based premium would see no risk
    // at all, yet a modest over-delivery creates real surplus from nothing (2026-07-19 delivered
    // 3-5× forecast and filled the battery by 14:30). While meaningful raw solar is still ahead
    // the premium (20 × suffixRawSolar/headroom) drowns the margin, so any buy may only happen
    // in the post-solar tail, where the premium decays to zero BECAUSE nothing can
    // surprise-refill the battery anymore — buying the true residual there is genuinely
    // low-risk, and exactly what a replan-aware system wants.
    const midday = Array.from({ length: 24 }, (_, i) =>
      makeSlot(10 + Math.floor(i / 4), i % 4, {
        buyPrice: 86,
        sellPrice: 6,
        solarKwh: 0.25,
        consumptionKwh: 0.25,
      }),
    );
    const evening = Array.from({ length: 12 }, (_, i) =>
      makeSlot(18 + Math.floor(i / 4), i % 4, { buyPrice: 190, sellPrice: 98 }),
    );
    const slots = [...midday, ...evening];
    const plain = optimizeDispatch(slots, 14);
    const withPremium = optimizeDispatch(slots, 14, { solarRiskPremiumOre: 20 });
    expect(boughtKwh(plain, 0, 24)).toBeGreaterThan(1); // the thin trade plain happily takes
    expect(boughtKwh(withPremium, 0, 12)).toBeLessThan(0.05); // premium: never ahead of the solar
    // the evening sell still happens — only the buy shrank/moved to the tail
    expect(soldKwh(withPremium, 24, 36)).toBeGreaterThan(5);
  });

  // ── Survival form of the premium (opts.solarRiskSurvival) ────────────────────────
  it('survival form leaves daytime buys exactly as the plain premium prices them', () => {
    // Every buy here sits in a solar slot whose successor also has solar: nothing can draw the
    // bought energy out before the sun it competes with, so the two forms must agree exactly.
    const midday = Array.from({ length: 24 }, (_, i) =>
      makeSlot(10 + Math.floor(i / 4), i % 4, {
        buyPrice: 86,
        sellPrice: 6,
        solarKwh: 0.25,
        consumptionKwh: 0.25,
      }),
    );
    const evening = Array.from({ length: 12 }, (_, i) =>
      makeSlot(18 + Math.floor(i / 4), i % 4, { buyPrice: 190, sellPrice: 98 }),
    );
    const slots = [...midday, ...evening];
    expect(optimizeDispatch(slots, 14, { solarRiskPremiumOre: 20, solarRiskSurvival: true })).toEqual(
      optimizeDispatch(slots, 14, { solarRiskPremiumOre: 20 }),
    );
  });

  // A night of cheap buying, then a modest solar morning (raw solar comparable to the battery's
  // headroom, so the premium bites), then a dear evening. Only the NIGHT LOAD differs between
  // the two cases below, and it alone decides whether a night buy can still be in the battery
  // when the sun arrives.
  const nightThenSolar = (nightLoadKwh: number) => {
    const night = Array.from({ length: 40 }, (_, i) =>
      makeSlot(Math.floor(i / 4), i % 4, {
        buyPrice: i < 8 ? 100 : 114,
        sellPrice: 5,
        consumptionKwh: nightLoadKwh,
      }),
    );
    const day = Array.from({ length: 24 }, (_, i) =>
      makeSlot(10 + Math.floor(i / 4), i % 4, {
        buyPrice: 114,
        sellPrice: 5,
        solarKwh: 0.5,
        consumptionKwh: 0.3,
      }),
    );
    const evening = Array.from({ length: 16 }, (_, i) =>
      makeSlot(16 + Math.floor(i / 4), i % 4, { buyPrice: 114, sellPrice: 5, consumptionKwh: 0.5 }),
    );
    return [...night, ...day, ...evening];
  };

  it('survival form drops the premium on a night buy the house draws back out before sunrise', () => {
    // Winter shape: 0.8 kWh per quarter overnight is ~29 kWh before the sun, more than the
    // whole battery. A 00:00-02:00 buy at 100 covering 114-öre night load cannot be made
    // redundant by the morning solar; the plain premium charges it anyway and kills the trade.
    const slots = nightThenSolar(0.8);
    const plainPremium = optimizeDispatch(slots, 3, { solarRiskPremiumOre: 20 });
    const survival = optimizeDispatch(slots, 3, { solarRiskPremiumOre: 20, solarRiskSurvival: true });
    const noPremium = optimizeDispatch(slots, 3);
    expect(boughtKwh(survival, 0, 8)).toBeGreaterThan(boughtKwh(plainPremium, 0, 8) + 1);
    expect(boughtKwh(survival, 0, 8)).toBeCloseTo(boughtKwh(noPremium, 0, 8), 1);
  });

  it('survival form keeps the premium on a night buy that would still be there at sunrise', () => {
    // Summer shape: almost no night load, so a night buy sits in the battery until the solar
    // arrives, exactly the 2026-07-19 risk the premium exists for. Both forms must hold back.
    const slots = nightThenSolar(0.02);
    const plainPremium = optimizeDispatch(slots, 3, { solarRiskPremiumOre: 20 });
    const survival = optimizeDispatch(slots, 3, { solarRiskPremiumOre: 20, solarRiskSurvival: true });
    expect(boughtKwh(optimizeDispatch(slots, 3), 0, 8)).toBeGreaterThan(0.5); // the trade exists
    expect(boughtKwh(survival, 0, 8)).toBeCloseTo(boughtKwh(plainPremium, 0, 8), 1);
  });

  it('premium leaves no-solar (winter night) arbitrage bit-identical to the plain optimum', () => {
    // suffixSolar ≡ 0 → the premium contributes exactly 0.0 öre to every transition.
    const night = Array.from({ length: 20 }, (_, i) =>
      makeSlot(Math.floor(i / 4), i % 4, { buyPrice: 50, sellPrice: 40, consumptionKwh: 0.5 }),
    );
    const evening = Array.from({ length: 76 }, (_, i) =>
      makeSlot(Math.floor((i + 20) / 4), (i + 20) % 4, { buyPrice: 250, sellPrice: 40, consumptionKwh: 0.5 }),
    );
    const slots = [...night, ...evening];
    const plain = optimizeDispatch(slots, 2);
    expect(optimizeDispatch(slots, 2, { solarRiskPremiumOre: 20 })).toEqual(plain);
    expect(plain.slice(0, 20).some((s) => s.action === 'charge')).toBe(true); // arbitrage intact
  });

  it('zero-valued knobs (and omitted) reproduce the exact plain plan', () => {
    const slots = uniformDay(100, 120);
    const plain = optimizeDispatch(slots, 12);
    expect(
      optimizeDispatch(slots, 12, { deferralRateOrePerKwhHour: 0, solarRiskPremiumOre: 0 }),
    ).toEqual(plain);
  });
});

describe('refund-aware planning (energy-tax refund on grid-charged energy fed back)', () => {
  const refund36 = () => 36;
  const bought = (d: ReturnType<typeof optimizeDispatch>) => d.reduce((s, r) => s + r.gridToBatteryKwh, 0);
  // The 2026-10-14 shape: a cheap night, a morning sell peak before sunrise. 157 -> 166 is under
  // the ~168 öre a re-sold kWh costs (losses + wear), so only the refund makes it worth doing.
  const nightThenMorningPeak = (solarAtPeak = 0): OptimizerSlot[] => [
    ...Array.from({ length: 16 }, (_, i) => makeSlot(2 + Math.floor(i / 4), i % 4, { buyPrice: 157, sellPrice: 62 })),
    ...Array.from({ length: 8 }, (_, i) =>
      makeSlot(7 + Math.floor(i / 4), i % 4, { buyPrice: 295, sellPrice: 166, solarKwh: solarAtPeak }),
    ),
  ];

  it('buys at night for a pre-sunrise sell that only the refund makes profitable', () => {
    const slots = nightThenMorningPeak();
    expect(bought(optimizeDispatch(slots, MIN_SOC))).toBeLessThan(0.1);
    const d = optimizeDispatch(slots, MIN_SOC, { refundCreditOre: refund36 });
    expect(bought(d)).toBeGreaterThan(10);
    const credit = slots.map(() => 36);
    expect(refundEarnedOre(d, credit, MIN_SOC)).toBeGreaterThan(300);
  });

  it('gives no credit to exports in slots with forecast solar (solar-origin sales earn nothing)', () => {
    const slots = nightThenMorningPeak(0.5);
    expect(optimizeDispatch(slots, MIN_SOC, { refundCreditOre: refund36 })).toEqual(optimizeDispatch(slots, MIN_SOC));
  });

  it('never credits selling energy that was already in the battery (unknown origin counts as solar)', () => {
    // Nothing cheap to buy: the only way to "earn" the credit would be selling the starting
    // energy harder, which the true-refund scoring rejects.
    const slots = Array.from({ length: 24 }, (_, i) =>
      makeSlot(Math.floor(i / 4), i % 4, { buyPrice: 300, sellPrice: i >= 16 ? 150 : 120, consumptionKwh: 0.3 }),
    );
    expect(optimizeDispatch(slots, 20, { refundCreditOre: refund36 })).toEqual(optimizeDispatch(slots, 20));
  });

  it('a later year without its own rate carries the latest known rate forward', () => {
    // The refund should keep working each new year with no code change. Planning on last year's
    // rate is near-exact; planning on 0 would switch the feature off every 1 January. (A refund
    // claim is computed with the actual rate anyway.)
    expect(energyTaxRefundOre('2026-12-31T23:45:00')).toBe(36);
    expect(energyTaxRefundOre('2027-01-01T00:00:00')).toBe(36.2); // the confirmed 2027 rate
    expect(energyTaxRefundOre('2031-06-01T03:00:00')).toBe(36.2); // carried forward from 2027
    const slots = nightThenMorningPeak().map((s) => ({ ...s, startTime: s.startTime.replace('2026', '2031') }));
    const d = optimizeDispatch(slots, MIN_SOC, { refundCreditOre: energyTaxRefundOre });
    expect(bought(d)).toBeGreaterThan(10); // the refund-only night buy still happens in 2031
    expect(d).toEqual(optimizeDispatch(slots, MIN_SOC, { refundCreditOre: () => 36.2 }));
  });

  it('before the refund existed (pre-2026) an export earns nothing', () => {
    expect(energyTaxRefundOre('2025-12-31T23:45:00')).toBe(0);
    expect(energyTaxRefundOre('2024-03-01T12:00:00')).toBe(0);
  });

  it('refundEarnedOre: losses are not refundable, and the house eats solar-origin energy first', () => {
    const eff = Math.sqrt(BATTERY_RT_EFF);
    const row = (g2b: number, b2g: number, socAfter: number) => ({
      startTime: '', action: 'idle' as const, gridKwh: 0, solarExportKwh: 0, batteryToGridKwh: b2g,
      gridToBatteryKwh: g2b, batteryToLoadKwh: 0, loadFromGridKwh: 0, socAfter,
    });
    // 10 kWh bought on top of 8 kWh (unknown origin), house takes 4, then everything left is sold
    const d = [row(10, 0, 8 + 10 * eff), row(0, 0, 4 + 10 * eff), row(0, 20, MIN_SOC)];
    expect(refundEarnedOre(d, [1, 1, 1], 8)).toBeCloseTo(10 * eff * eff, 6);
    // the house draining below the grid-origin pool cuts it
    const drained = [row(10, 0, 5 + 10 * eff), row(0, 0, MIN_SOC + 3), row(0, 20, MIN_SOC)];
    expect(refundEarnedOre(drained, [1, 1, 1], 5)).toBeCloseTo(3 * eff, 6);
  });

  it('refundAttribution: traces each refunded export back to the buys it came from', () => {
    const eff = Math.sqrt(BATTERY_RT_EFF);
    const row = (g2b: number, b2g: number, socAfter: number) => ({
      startTime: '', action: 'idle' as const, gridKwh: 0, solarExportKwh: 0, batteryToGridKwh: b2g,
      gridToBatteryKwh: g2b, batteryToLoadKwh: 0, loadFromGridKwh: 0, socAfter,
    });
    // two buys of 4 kWh, a credited sell of 5 kWh, then an uncredited sell of the rest
    const d = [
      row(4, 0, MIN_SOC + 4 * eff),
      row(4, 0, MIN_SOC + 8 * eff),
      row(0, 5, MIN_SOC + 8 * eff - 5 / eff),
      row(0, 3, MIN_SOC),
    ];
    const credit = [36, 36, 36, 0];
    const att = refundAttribution(d, credit, MIN_SOC);
    expect(att[2].exportKwh).toBeCloseTo(5, 6);
    expect(att[2].ore).toBeCloseTo(5 * 36, 6);
    expect(att[3].exportKwh).toBe(0); // an uncredited slot earns nothing
    expect(att[0].chargeKwh).toBeCloseTo(4, 6); // FIFO: the first buy is sold back in full
    expect(att[1].chargeKwh).toBeCloseTo(5 / eff / eff - 4, 6);
    expect(att.reduce((s, a) => s + a.ore, 0)).toBeCloseTo(refundEarnedOre(d, credit, MIN_SOC), 9);
  });

  it('annotates the plan with the refund it plans to earn, on both the buys and the sells', () => {
    const slots = nightThenMorningPeak(0);
    const d = optimizeDispatch(slots, MIN_SOC, { refundCreditOre: refund36 });
    const ore = d.reduce((s, x) => s + (x.refundOre ?? 0), 0);
    expect(ore).toBeGreaterThan(300);
    expect(ore).toBeCloseTo(refundEarnedOre(d, slots.map(() => 36), MIN_SOC), 0);
    expect(d.some((x) => (x.refundChargeKwh ?? 0) > 0)).toBe(true);
  });
});
