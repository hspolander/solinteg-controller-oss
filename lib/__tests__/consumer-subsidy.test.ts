import { describe, expect, it } from 'vitest';
import { applySubsidyCredit, projectedMonthAvgOre, slotsInMonth, subsidyCreditOre } from '../consumer-subsidy';
import type { OptimizerSlot } from '../optimizer';

describe('högkostnadsskydd credit', () => {
  it('counts the quarter-hours in a month', () => {
    expect(slotsInMonth('2026-12')).toBe(31 * 96);
    expect(slotsInMonth('2027-02')).toBe(28 * 96);
  });

  it('projects the unknown rest at the cautious assumption, so the credit grows as days lock in', () => {
    // 2026-12-10: 10 of 31 days known at ~183 öre -> 140 projected, no credit.
    const early = projectedMonthAvgOre(Array(10 * 96).fill(183.4), '2026-12', 120);
    expect(early).toBeCloseTo(140.45, 2);
    expect(subsidyCreditOre(early)).toBe(0);
    // 24 of 31 days at 185 -> 170.3 projected -> 18.3 öre.
    const late = projectedMonthAvgOre(Array(24 * 96).fill(185), '2026-12', 120);
    expect(subsidyCreditOre(late)).toBeCloseTo(18.3, 1);
  });

  it('pays 90% of the excess and is capped', () => {
    expect(subsidyCreditOre(185.2, 50)).toBeCloseTo(31.7, 1);
    expect(subsidyCreditOre(150, 50)).toBe(0);
    expect(subsidyCreditOre(400, 50)).toBe(50);
  });

  it('credits only slots inside the month, so it switches itself off at month end', () => {
    const slot = (startTime: string): OptimizerSlot => ({ startTime, buyPrice: 300, sellPrice: 200, solarKwh: 0 });
    const out = applySubsidyCredit([slot('2026-12-31T23:45:00'), slot('2027-01-01T00:00:00')], '2026-12', 30);
    expect(out.map((s) => s.buyPrice)).toEqual([270, 300]);
    const none = [slot('2026-12-31T23:45:00')];
    expect(applySubsidyCredit(none, '2026-12', 0)).toBe(none);
    expect(applySubsidyCredit(none, '', 30)).toBe(none);
  });
});
