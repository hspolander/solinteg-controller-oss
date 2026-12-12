/**
 * Högkostnadsskydd planning credit (see CONSUMER_SUBSIDY_* in lib/constants.ts for the rule and
 * its open questions). Pure functions; lib/plan.ts feeds them the month's known spot prices.
 */
import {
  CONSUMER_SUBSIDY_THRESHOLD_ORE,
  CONSUMER_SUBSIDY_SHARE,
  CONSUMER_SUBSIDY_ASSUMED_REST_ORE,
  CONSUMER_SUBSIDY_MAX_ORE,
  SLOTS_PER_DAY,
} from './constants';
import type { OptimizerSlot } from './optimizer';

/** Quarter-hours in a 'YYYY-MM' month. Ignores DST (±4 slots in March/October: noise). */
export function slotsInMonth(month: string): number {
  const [y, m] = month.split('-').map(Number);
  return new Date(Date.UTC(y, m, 0)).getUTCDate() * SLOTS_PER_DAY;
}

/**
 * The month's average spot, projected: known quarter-hour spot prices plus the remaining slots at
 * `assumedRestOre`. Arithmetic over quarter-hours, which equals the hourly average; matched the
 * official SE3 November 2026 figure (185.2 vs 185.1).
 */
export function projectedMonthAvgOre(
  knownSpotOre: number[],
  month: string,
  assumedRestOre = CONSUMER_SUBSIDY_ASSUMED_REST_ORE,
): number {
  const total = slotsInMonth(month);
  const known = Math.min(knownSpotOre.length, total);
  const sum = knownSpotOre.slice(0, known).reduce((a, b) => a + b, 0);
  return (sum + (total - known) * assumedRestOre) / total;
}

/** Per-kWh credit on grid purchases for a projected monthly average: 0 at or below the threshold. */
export function subsidyCreditOre(projectedAvgOre: number, maxOre = CONSUMER_SUBSIDY_MAX_ORE): number {
  const raw = CONSUMER_SUBSIDY_SHARE * (projectedAvgOre - CONSUMER_SUBSIDY_THRESHOLD_ORE);
  return Math.max(0, Math.min(maxOre, raw));
}

/** Slots in `month` get their buy price lowered by `creditOre`; every other slot is returned as is. */
export function applySubsidyCredit(slots: OptimizerSlot[], month: string, creditOre: number): OptimizerSlot[] {
  if (!month || creditOre <= 0) return slots;
  return slots.map((s) => (s.startTime.startsWith(month) ? { ...s, buyPrice: s.buyPrice - creditOre } : s));
}
