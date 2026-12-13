// ---- Networking ----

/** Abort an upstream fetch (elprisetjustnu, Open-Meteo) that hangs instead of erroring quickly,
 *  so a slow/unresponsive API can't stall a page render indefinitely. */
export const FETCH_TIMEOUT_MS = 10_000;

// ---- Env-var overrides ----
// Every constant below that varies by contract/site/bidding-zone (not by hardware model) can be
// overridden via the same env file the Python side reads (deploy/solinteg.env.example) — read
// once at module load, same pattern as TELEMETRY_DB_PATH/INVERTER_DATA_PATH elsewhere in the app.
// Falls back to the owner's own measured values, which stay the effective defaults either way.

function numEnv(name: string, fallback: number): number {
  const raw = process.env[name];
  if (raw === undefined || raw === '') return fallback;
  const parsed = Number(raw);
  return Number.isFinite(parsed) ? parsed : fallback;
}

// ---- Pricing ----

/** Buy-side charge before the first dated step below: skatt & överföringsavgift (öre/kWh, incl.
 *  VAT). Never applied to sell prices. Env: SKATT_OVERFORING_ORE (a national tax + a DSO-specific
 *  grid fee, lumped together); an explicit env value overrides every date (flat).
 *  2026: energiskatt 36.0 × 1.25 = 45.00 + Ellevio överföring 26.00 = 71.00. */
export const SKATT_OVERFÖRING = numEnv('SKATT_OVERFORING_ORE', 71);

/**
 * Dated steps of the same charge, keyed on the SLOT's own date (naive Stockholm-local
 * 'YYYY-MM-DD'), like SUPPLIER_SURCHARGE_ORE_FROM. Dated rather than one constant because it is
 * added when a price is READ (economics, oracle, chart): changing a single constant re-costed
 * every kWh ever imported. Both parts usually move on 1 January.
 */
export const SKATT_OVERFORING_ORE_FROM: ReadonlyArray<readonly [string, number]> = [
  // Energiskatt 36.2 (SFS 2026:1859, decided 2026-11-05) × 1.25 = 45.25, plus Ellevio's
  // överföringsavgift 27.20 incl. VAT (all säkring tariffs, from 2027-01-01).
  ['2027-01-01', 72.45],
];

/** Skatt & överföring (öre/kWh incl. VAT) for a slot starting at this naive Stockholm-local time
 *  (or a bare 'YYYY-MM-DD'). */
export function skattOverforingOre(startTime: string): number {
  const env = process.env.SKATT_OVERFORING_ORE;
  if (env !== undefined && env !== '') return SKATT_OVERFÖRING;
  const day = startTime.slice(0, 10);
  let ore = SKATT_OVERFÖRING;
  for (const [from, value] of SKATT_OVERFORING_ORE_FROM) if (day >= from) ore = value;
  return ore;
}

/** The flat SKATT_OVERFORING_ORE env override, or null when unset (the dated table applies).
 *  For server components to hand to client code, which cannot see the env (lib/chart-utils.ts). */
export function skattOverforingEnvOverride(): number | null {
  const env = process.env.SKATT_OVERFORING_ORE;
  return env !== undefined && env !== '' ? SKATT_OVERFÖRING : null;
}

/** Swedish VAT (moms) on the energy price. Env: VAT_RATE. */
export const VAT_RATE = numEnv('VAT_RATE', 0.25);

/**
 * Supplier add-on per kWh BEFORE VAT (öre/kWh): everything the supplier charges per kWh on top of
 * spot, read line by line from the owner's contracts (all quarter-hour priced):
 *  - Supplier A, first contract to 2026-10-31: rörlig kostnad 6.02 + påslag 6.00 − rabatt 6.00 =
 *    **6.02** (this default).
 *  - Supplier A, renewed contract 2026-11-01..11-22: rörlig kostnad 6.59 (invoiced; the contract
 *    quoted 6.02) + 6.00 − 5.00 = 7.59.
 *  - Supplier B (quarter-hour spot contract) from 2026-11-23: rörliga kostnader 4.45 (first
 *    invoice; the offer quoted an older month's 3.75; reset monthly) + påslag 7.00 at 100% rabatt
 *    for 12 months = 4.45, then 11.45. Update the rörliga figure only when an invoice moves it by
 *    ≥ 1 öre: it shifts every buy price equally, so it changes costs, not dispatch.
 * The dated steps are in SUPPLIER_SURCHARGE_ORE_FROM below.
 * Lesson from the reference deployment: read the full contract line by line (rörlig kostnad +
 * påslag − rabatt), never one quoted number — a fitted 11.5 and a misread 1.0 were both live once.
 * Monthly/annual fees are per month or year, not per kWh, so they never affect dispatch.
 * Set SUPPLIER_SURCHARGE_ORE for a different supplier.
 */
export const SUPPLIER_SURCHARGE_ORE = numEnv('SUPPLIER_SURCHARGE_ORE', 6.02);

/**
 * Contract changes by the effective date of the SLOT (naive Stockholm-local 'YYYY-MM-DD'), öre/kWh
 * before VAT; each applies from its date on. An explicit SUPPLIER_SURCHARGE_ORE env value overrides
 * every date. "Rörliga kostnader" move monthly at both suppliers: check them on the invoices.
 */
export const SUPPLIER_SURCHARGE_ORE_FROM: ReadonlyArray<readonly [string, number]> = [
  ['2026-11-01', 7.59], // supplier A renewed: rörlig 6.59 (invoiced) + påslag 6.00 − rabatt 5.00
  ['2026-11-23', 4.45], // supplier B: rörliga kostnader 4.45 (invoiced), påslag 100% rabatt 12 months
  ['2027-11-23', 11.45], // supplier B after the rabatt: 4.45 + 7.00 påslag
];

/** The supplier påslag (öre/kWh before VAT) for a slot starting at this naive Stockholm-local time. */
export function supplierSurchargeOre(startTime: string): number {
  const env = process.env.SUPPLIER_SURCHARGE_ORE;
  if (env !== undefined && env !== '') return SUPPLIER_SURCHARGE_ORE;
  const day = startTime.slice(0, 10);
  let ore = SUPPLIER_SURCHARGE_ORE;
  for (const [from, value] of SUPPLIER_SURCHARGE_ORE_FROM) if (day >= from) ore = value;
  return ore;
}

/**
 * Per-kWh compensation received for exporting to the grid, ON TOP OF the raw spot price
 * (öre/kWh) — the grid-benefit / nätnytta payment. Folded into the sell price at fetch time, so
 * every consumer (optimizer, economics, chart) values an exported kWh at `spot + this`.
 * Measured by the owner at 5.10 öre/kWh net; env EXPORT_BONUS_ORE if the contract changes (some
 * grid companies pay 0 or a %-based bonus instead of a flat rate — this formula assumes flat).
 */
export const EXPORT_BONUS_ORE = numEnv('EXPORT_BONUS_ORE', 5.1);

/**
 * The SUPPLIER's own payment per exported kWh on top of spot (öre/kWh; no VAT on a private
 * micro-producer's sale), dated by the slot like SUPPLIER_SURCHARGE_ORE_FROM; 0 before the first
 * entry (supplier A paid spot, assumed). Supplier B from 2026-11-23: quarter-hour spot after a
 * deduction for the month's trading costs + påslag 10.00 öre for 12 months. The trading-cost
 * deduction is NOT stated in the offer, so it isn't modelled: read it off the first producer
 * statement and subtract it here.
 */
export const SUPPLIER_EXPORT_BONUS_ORE_FROM: ReadonlyArray<readonly [string, number]> = [
  ['2026-11-23', 10.0], // supplier B production påslag, 12 months
  ['2027-11-23', 0], // påslag period ends
];

/** Total per-kWh payment on top of spot for an export in this slot: Ellevio's nätnytta plus the
 *  supplier's own production bonus in force that day. An explicit EXPORT_BONUS_ORE env value
 *  overrides every date (flat). */
export function exportBonusOre(startTime: string): number {
  const env = process.env.EXPORT_BONUS_ORE;
  if (env !== undefined && env !== '') return EXPORT_BONUS_ORE;
  const day = startTime.slice(0, 10);
  let supplier = 0;
  for (const [from, value] of SUPPLIER_EXPORT_BONUS_ORE_FROM) if (day >= from) supplier = value;
  return EXPORT_BONUS_ORE + supplier;
}

/** Bidding zone for spot prices — Gothenburg is in SE3. Env: PRICE_ZONE, any of SE1-SE4 (the
 *  elprisetjustnu.se feed already serves all four the same way; nothing else needs to change to
 *  move zones). Falls back to SE3 on an unrecognised value rather than silently 404ing later. */
const VALID_PRICE_ZONES = ['SE1', 'SE2', 'SE3', 'SE4'] as const;
export type PriceZone = (typeof VALID_PRICE_ZONES)[number];
function isPriceZone(v: string): v is PriceZone {
  return (VALID_PRICE_ZONES as readonly string[]).includes(v);
}
const rawPriceZone = process.env.PRICE_ZONE;
export const PRICE_ZONE: PriceZone =
  rawPriceZone && isPriceZone(rawPriceZone) ? rawPriceZone : 'SE3';

// ---- Battery: Enershare Energy-Core 25.6 kWh ----

// One real source of truth per value, not per-language literals cross-checked after the fact:
// TS and the Python control scripts (dispatch_loop.py, modbus_poller.py, inverter_control.py)
// read the SAME env var names, with matching hardcoded fallback defaults so an install that
// never sets them (like this one) behaves identically to before this change. Two of these
// (BATTERY_MAX_KW, GRID_KW below) share their env var with values Python already reads in
// Watts (added 2026-07-10, day 2) rather than introducing a second, kW-named var for the same
// physical fact — that would just recreate the two-independently-settable-copies problem this
// is meant to close. lib/__tests__/constants-cross-language.test.ts still guards the one thing
// that genuinely can't be shared across languages: the two hardcoded fallback defaults
// themselves silently drifting apart.
export const BATTERY_KWH = numEnv('SOLINTEG_BATTERY_KWH', 25.6); // usable capacity (kWh)
export const BATTERY_MAX_KW = numEnv('SOLINTEG_BATTERY_MAX_W', 15360) / 1000; // max charge/discharge rate (kW) — env is in W, Python's native unit
// Round-trip efficiency (datasheet: ≥96%). Measured 0.939 on this site (2026-07..10, incl. standby),
// but planning with the measured value replayed slightly WORSE in every season (2026-10-07, see
// winter-policy-replay.ts's header) — 0.96 offsets the plan's other conservative biases. Kept on purpose.
export const BATTERY_RT_EFF = numEnv('SOLINTEG_BATTERY_RT_EFF', 0.96);
// The measured round trip itself — used where the battery's REAL losses are what counts: the
// energy-tax refund bookkeeping (Skatteverket refunds nothing for storage losses), same value as
// scripts/tools/battery-tax-refund.py's ETA_RT.
export const MEASURED_RT_EFF = 0.939;

const SOC_FLOOR_PCT = numEnv('SOLINTEG_SOC_FLOOR_PCT', 8);
export const BATTERY_MIN_SOC_KWH = BATTERY_KWH * (SOC_FLOOR_PCT / 100); // operational floor (2.048 kWh at 8%)

/**
 * Robust-planning margin on the load forecast inside the DP (dimensionless factor ≥ 1;
 * 1 disables). The optimizer PLANS against consumptionKwh × this factor — the logged
 * telemetry inputs keep the honest, unmargined forecast (see lib/plan.ts).
 *
 * Why: the DP trusts its point forecasts completely, so its optimum routinely kisses the
 * SoC floor at exactly the moment committed load ends (e.g. sunrise) — zero slack. A load
 * forecast that runs even 10-20% hot then forces grid imports at exactly the hours the
 * plan judged most expensive (that's WHY the battery was scheduled to carry the night).
 * Measured 2026-07-18: a ~25%-low overnight load model turned a planned 0.15 kWh import
 * into 2.18 kWh bought at 170-220 öre. Planning against pessimistic load keeps the plan
 * feasible in the bad case; when load comes in at forecast, the unspent margin is simply
 * re-optimized away by the next replan (hourly + triggered), costing only öre-scale spread
 * timing and ~2 öre/kWh wear. The asymmetry that justifies it: holding 1 kWh too much
 * costs the small evening/next-day sell-price difference, running 1 kWh short costs the
 * full buy-sell spread at the night's worst prices. Price-certain arbitrage (sell high
 * evening, rebuy cheap night) is NOT distorted — prices carry no margin, the DP just
 * plans to rebuy the margin too. Env: SOLINTEG_LOAD_FORECAST_MARGIN.
 */
export const LOAD_FORECAST_MARGIN = numEnv('SOLINTEG_LOAD_FORECAST_MARGIN', 1.15);

/**
 * Risk-aware planning knob 1 of 2: deferral bias on the battery's grid-facing actions
 * (öre per kWh per hour of earliness; 0 disables). Inside the DP, a grid-funded battery
 * charge or a battery-to-grid sell scheduled at slot i is surcharged
 * `rate × hoursUntilHorizonEnd(i)` öre/kWh, so among near-equal-price slots the action
 * lands as LATE as physically possible (throughput caps still force multi-slot actions to
 * start early enough). Planning-only: the surcharge shapes the backward pass, never the
 * emitted flows, the logged inputs, or the hindsight oracle (which must not carry it —
 * deferral has no value in hindsight, and it would poison the regret-≥0 invariant).
 *
 * Why: the DP trusts its point forecasts, so information has no value to it — it buys in
 * the literally-cheapest slot even when a slot 5 h later costs 0.6 öre more. But plans
 * recompute hourly (+ drift-triggered replans), so a deferred action gets re-decided with
 * fresher solar/load reality, and a buy that turned out redundant is simply cancelled;
 * an executed one is sunk. Measured 2026-07-19: an 8 kWh grid-buy at 85.6-86.2 öre for an
 * evening sell (planned upside ≈ 0.8 kr) executed from 09:45 on a "6 kWh solar" forecast
 * day that actually delivered 3-5× that — battery full by 14:30 on sun alone, ≈ 6 kr lost.
 * Buying at 15:00 instead would have cost 5 öre more in spread and been cancelled by the
 * replans entirely. Sells get the same bias with a stronger rationale: a sold kWh can only
 * be re-acquired at sell + ~75-80 öre (moms + skatt/överföring wedge), so a sale is the
 * most irreversible action the system takes — at near-equal prices, later strictly
 * dominates (energy still sellable, and it can cover a surprise load at full buy-price
 * value). The linear ramp is deliberately unbounded across the horizon; the sacrifice cap
 * below is what keeps a genuinely-better early price from being deferred over.
 * Env: SOLINTEG_DEFERRAL_RATE_ORE.
 */
export const DEFERRAL_RATE_ORE_PER_KWH_HOUR = numEnv('SOLINTEG_DEFERRAL_RATE_ORE', 0.4);

/**
 * Hard cap (öre, whole-plan total) on the real value the deferral bias may give up.
 * optimizeDispatch runs the DP twice when deferral is on — with and without the bias —
 * prices both trajectories at TRUE prices (evaluateDispatch), and keeps the deferred plan
 * only if it costs at most this much. So "prefer later" can never silently trade away more
 * than ~0.5 kr per plan: a sell peak tonight that genuinely beats tomorrow's by 10+ öre/kWh
 * stays tonight (10 öre × a battery-scale sell blows this cap), while an
 * evening-vs-next-morning sell at a few öre difference defers. All-or-nothing by design:
 * a plan mixing good deferrals with one expensive one falls back entirely — safety first
 * at öre-scale stakes. Env: SOLINTEG_DEFERRAL_MAX_SACRIFICE_ORE.
 */
export const MAX_DEFERRAL_SACRIFICE_ORE = numEnv('SOLINTEG_DEFERRAL_MAX_SACRIFICE_ORE', 50);

/**
 * Risk-aware planning knob 2 of 2: uncertainty premium on grid-funded battery charging
 * (öre/kWh at full scale; 0 disables), scaled per decision by how redundant the buy could
 * turn out: `premium × min(1, futureRawForecastSolar / batteryHeadroom)`. RAW forecast solar,
 * not load-netted surplus: the premium prices forecast ERROR, which scales with how much solar
 * is still in play — the 2026-07-19 forecast netted to zero surplus (6 kWh solar vs ~12 kWh
 * load) yet actual delivery filled the battery by 14:30. When the remaining day's forecast
 * solar alone could (nearly) fill the battery's headroom,
 * a grid-buy to fill that same headroom is exactly the trade that a modest solar
 * over-delivery turns into a pure loss — the DP should demand a spread that pays for that
 * risk, not take any thin positive edge. Winter nights (no future solar) scale to zero, so
 * genuine overnight arbitrage is untouched; a modest-solar shoulder day scales in between.
 * Sized so the 2026-07-19 incident is killed: ratio was 6.0/7.6 ≈ 0.79 → ≈16 öre premium
 * vs the trade's ~11-15 öre post-cost margin. 20 was a placed estimate, not a fit. On the
 * reference deployment a refit (a replay of ~two years of archived forecasts plus live
 * forecast-vs-actual fits) put it at 10: cheaper than 20 in every season, with a thinner bad-day
 * tail than going lower. Refit yours from your own forecast-vs-actual telemetry. Like the
 * deferral bias and LOAD_FORECAST_MARGIN, planning-only: never in logged inputs or the
 * hindsight oracle. Env: SOLINTEG_SOLAR_RISK_PREMIUM_ORE.
 */
export const SOLAR_RISK_PREMIUM_ORE_PER_KWH = numEnv('SOLINTEG_SOLAR_RISK_PREMIUM_ORE', 10);

/**
 * Survival form of the solar-risk premium (optimizeDispatch's opts.solarRiskSurvival): charge
 * the premium only on the part of a grid buy still in the battery when the next solar arrives,
 * after self-use has drawn the forecast house deficit out of it. The plain form charges every
 * bought kWh, so a winter night buy that the heat pump uses up before dawn pays a premium
 * against tomorrow's solar it can never overlap with. Daytime buys are priced exactly as
 * before; a summer night buy (little night load, so it survives to sunrise) keeps the full
 * premium, which is the case the premium exists for.
 *
 * ON by default. On the reference deployment, a replay of roughly two years of pre-battery
 * days, planned on archived weather forecasts across all seasons, found the survival form
 * cheaper than the plain one in winter and spring/autumn and identical in summer. Dropping the
 * premium entirely was cheaper still on average but gave up the summer protection against
 * solar over-delivery after a night buy. Env: SOLINTEG_SOLAR_RISK_SURVIVAL=0 for the plain form.
 */
export const SOLAR_RISK_SURVIVAL = (process.env.SOLINTEG_SOLAR_RISK_SURVIVAL ?? '1') === '1';

/**
 * Need-window form of the deferral bias (optimizeDispatch's opts.deferralUntilNeeded): a
 * grid-funded charge's earliness is measured to when the bought energy would be NEEDED (the
 * first slot where the forecast house deficit since the buy exceeds what the battery already
 * holds above the floor), not to the horizon end. The slope that makes the planner prefer the
 * later of near-equal slots is unchanged; what goes is the LEVEL, which on a long plan reaches
 * many öre/kWh and taxed buys that cannot be deferred at all (a winter night buy feeding the
 * heat pump within the hour paid as if it could wait until tomorrow night). A morning buy for
 * an evening sell on a solar day is not needed until evening, so it keeps its protection.
 * Sells keep the full ramp.
 *
 * ON by default. On the reference deployment's archived-forecast replay it was cheaper than
 * the plain ramp in winter, about even otherwise, and kept the summer protection that dropping
 * the bias entirely gave up. Env: SOLINTEG_DEFERRAL_UNTIL_NEEDED=0 for the plain ramp.
 */
export const DEFERRAL_UNTIL_NEEDED = (process.env.SOLINTEG_DEFERRAL_UNTIL_NEEDED ?? '1') === '1';

/**
 * Swedish battery energy-tax refund (Skatteverket refund type 739, "Inmatad el efter lagring",
 * from 2026-01-01): the energy tax paid on grid electricity is refunded when that electricity
 * is stored in a battery and fed back to the grid. Excl. VAT, storage losses not refundable,
 * solar-origin energy earns nothing. Claimed per calendar year.
 *
 * öre per exported kWh, by calendar year of the export. 2026: 36.0 öre (Skatteverket "Skatt
 * på el"). A LATER year with no entry carries the latest known rate forward, so refund-aware
 * planning keeps working each 1 January without a code change: the rate moves a little each
 * year with indexation, so last year's figure is near-exact, while 0 would switch the feature
 * off. Add the confirmed rate when it is published to stay exact. Years before the first entry
 * earn nothing (the refund did not exist). Outside Sweden, without a refund claim, or if the
 * rule is ever repealed, set SOLINTEG_REFUND_CREDIT=0.
 */
export const ENERGY_TAX_REFUND_ORE_BY_YEAR: Record<number, number> = { 2026: 36.0, 2027: 36.2 }; // 2027: SFS 2026:1859

/**
 * Refund-aware planning (optimizeDispatch's opts.refundCreditOre): the plan prices grid
 * charging at the full energy tax, so a night buy re-sold before sunrise looks ~36 öre/kWh
 * worse than it is. When on, lib/plan.ts lets the optimizer try a second plan with the refund
 * credited on battery exports in no-solar slots only (so solar-origin sales are never
 * rewarded, and every credited kWh is easy to document: grid meter exporting with PV at zero),
 * scores both plans on true cash plus the refund each would actually earn, and keeps the
 * credited one only if it really wins.
 *
 * ON by default. On the reference deployment's archived-forecast replay it gained a little in
 * every season (most in spring/autumn) with cash unchanged: the gain is the refund itself,
 * which only materialises if the yearly refund claim is filed. Env: SOLINTEG_REFUND_CREDIT=0
 * to disable.
 */
export const REFUND_CREDIT_ENABLED = (process.env.SOLINTEG_REFUND_CREDIT ?? '1') === '1';

/**
 * Högkostnadsskydd for el (consumer support, 2026): Försäkringskassan pays back
 * CONSUMER_SUBSIDY_SHARE × (the elområde's monthly average spot − CONSUMER_SUBSIDY_THRESHOLD_ORE)
 * per kWh BOUGHT from the grid (never per kWh sold), in months whose average exceeds the
 * threshold. Planning-only (lib/consumer-subsidy.ts, applied in lib/plan.ts; never in logged
 * inputs or the oracle): the planner sees a lower buy price in that month, so it sells more battery
 * energy into peaks when that pays. Off unless SOLINTEG_CONSUMER_SUBSIDY_MONTH names the month
 * ('2026-12'); slots outside it are never credited, so it switches itself off at month end.
 * Opt-in rather than a kill switch (unlike the surcharges above): an empty month means off.
 *
 * The credited buy prices reach the whole optimizer call, so the deferral guard's sacrifice check
 * and the refund keep/reject comparison also score plans with the credit counted as cash. That is
 * deliberate: the credit is an expected payment, and scoring at uncredited prices would make the
 * refund comparison reject exactly the extra cycling the credit exists to allow. The logged inputs
 * and the oracle keep TRUE prices.
 *
 * There is no per-day cap on cycling (the DP has no throughput constraint). What bounds it is the
 * cautious projection (ASSUMED_REST below), the MAX_ORE ceiling, and the wear cost every leg pays.
 * UNRESOLVED (2026-12): whether "förbrukade kilowattimmar" is gross grid withdrawal or net of
 * export (if net, the extra round trips are a small loss), and whether Försäkringskassan treats
 * cycling as abuse. Check both before turning it on.
 */
export function consumerSubsidyMonth(): string {
  // Read per call, not at module load, so a test can set it per case without re-importing.
  return process.env.SOLINTEG_CONSUMER_SUBSIDY_MONTH ?? '';
}
export const CONSUMER_SUBSIDY_THRESHOLD_ORE = 150;
export const CONSUMER_SUBSIDY_SHARE = 0.9;
/** What the month's not-yet-published slots are ASSUMED to average (öre spot). Kept below the
 *  threshold (an env value at or above it is clamped to threshold − 1), so the credit only grows as
 *  the real average gets locked in: with 10 of 31 days known at 183 öre it projects 140 (no
 *  credit); 24 of 31 days at 185 projects 170 (18 öre). */
export const CONSUMER_SUBSIDY_ASSUMED_REST_ORE = Math.min(
  numEnv('SOLINTEG_CONSUMER_SUBSIDY_REST_ORE', 120),
  CONSUMER_SUBSIDY_THRESHOLD_ORE - 1,
);
/** Ceiling on the credit (öre/kWh): caps how much cheaper a grid kWh can look, whatever the
 *  projection says. It limits the incentive to cycle, not the amount of cycling. 0 turns it off. */
export const CONSUMER_SUBSIDY_MAX_ORE = numEnv('SOLINTEG_CONSUMER_SUBSIDY_MAX_ORE', 50);
/** Quarter-hour slots in a normal (non-DST-change) day. */
export const SLOTS_PER_DAY = 96;

/** The refund (öre/kWh) an export starting at this naive Stockholm-local slot time earns: that
 *  year's rate, else the latest earlier year's (carried forward), else 0 before the refund began. */
export function energyTaxRefundOre(startTime: string): number {
  const year = +startTime.slice(0, 4);
  const known = Object.keys(ENERGY_TAX_REFUND_ORE_BY_YEAR).map(Number).filter((y) => y <= year);
  return known.length ? ENERGY_TAX_REFUND_ORE_BY_YEAR[Math.max(...known)] : 0;
}

// ---- Hold mode (opt-in, shadow-only — see lib/plan.ts's holdEnabled wiring) ----
// Gate parameters for the DP's 'hold' action: freeze SoC and export the solar surplus instead
// of storing it. Slot-unit conversions (kW → kWh/slot, hours → slots) happen at the use site
// in lib/optimizer.ts; the values here stay in natural units like everything else in this file.

/**
 * Gate 2: minimum gross PV (kW) for a slot to be hold-eligible — below this the surplus is
 * too small for exporting it to beat storing it once round-trip losses and wear are in.
 * Env: SOLINTEG_HOLD_MIN_PV_KW.
 */
export const HOLD_MIN_PV_KW = numEnv('SOLINTEG_HOLD_MIN_PV_KW', 3);

/**
 * Gates 1+3: look-ahead window (hours) for both the price-drop test (cheapest buy ahead)
 * and the refill guarantee (forecast solar available to re-fill what hold declines to store).
 * Env: SOLINTEG_HOLD_REFILL_WINDOW_H.
 */
export const HOLD_REFILL_WINDOW_H = numEnv('SOLINTEG_HOLD_REFILL_WINDOW_H', 12);

/**
 * Gate 3: refillable solar within the window must cover the battery's remaining headroom
 * times this margin (1.1 = full + 10 %) before hold may decline to store — the buffer absorbs
 * forecast optimism so hold can't strand the battery below full ahead of an expensive evening.
 * Env: SOLINTEG_HOLD_REFILL_MARGIN.
 */
export const HOLD_REFILL_MARGIN = numEnv('SOLINTEG_HOLD_REFILL_MARGIN', 1.1);

/**
 * Gate 1: sell price now must beat the cheapest buy price within the window by at least this
 * many öre before a slot is hold-eligible. 0 = any non-negative spread qualifies; raise it to
 * demand a real profit margin per exported kWh. Env: SOLINTEG_HOLD_PRICE_DROP_ORE.
 */
export const HOLD_PRICE_DROP_MARGIN_ORE = numEnv('SOLINTEG_HOLD_PRICE_DROP_ORE', 0);

/**
 * Trailing window (days) for the live per-hour load profile read from telemetry readings,
 * which replaces the static Ellevio-fitted hour shape whenever enough data exists (see
 * lib/telemetry/readings.ts readTrailingLoadProfile / lib/load.ts slotConsumptionFromLive). 0 disables
 * the live profile entirely (static model only). Env: SOLINTEG_LIVE_LOAD_DAYS.
 */
export const LIVE_LOAD_PROFILE_DAYS = numEnv('SOLINTEG_LIVE_LOAD_DAYS', 14);

// SoC ceiling: enforced entirely inside inverter_control.py's force_charge (refuses to charge
// past it rather than silently capping) — the DP optimizer does NOT model this today, it plans
// as if the full BATTERY_KWH were reachable. Exported here for documentation/future use (e.g. a
// dashboard "distance to safety ceiling" indicator), not yet wired into optimizer.ts/oracle.ts.
// Making the DP itself ceiling-aware would be a real behavior change — out of scope for this
// config-consolidation pass, which only touches how values are SOURCED, not what they do.
const SOC_CEILING_PCT = numEnv('SOLINTEG_SOC_CEILING_PCT', 98);
export const BATTERY_MAX_SOC_KWH = BATTERY_KWH * (SOC_CEILING_PCT / 100);

/**
 * Marginal wear cost per kWh of battery throughput (öre), charged on both charge and
 * discharge in the optimizer's cost function. LFP cells rated ~6000 cycles before
 * ~10-15% capacity fade — that's NOT end of life, the pack keeps working well past it —
 * so this deliberately prices only the fractional pack value at risk over the rated life,
 * not a full replacement write-off, spread over total lifetime throughput (charge +
 * discharge, hence the ×2). Kept small on purpose: it should discourage only genuinely
 * marginal cycling (a slot barely worth doing after round-trip losses), never real
 * arbitrage — a typical daily price spread is tens of öre, an order of magnitude more
 * than this. REPLACEMENT_COST_SEK should be what you paid for inverter+battery combined —
 * using the whole system cost (a battery-only sub-price usually isn't itemized) is
 * intentionally conservative, slightly overstating the true battery-only value. The default
 * below is just an illustrative round number, not any particular real installation's price.
 * Env: BATTERY_REPLACEMENT_COST_SEK — set this to your own purchase price.
 */
const REPLACEMENT_COST_SEK = numEnv('BATTERY_REPLACEMENT_COST_SEK', 60_000);
const ASSUMED_CAPACITY_LOSS_AT_RATED_CYCLES = 0.125; // 12.5%, midpoint of ~10-15%
const RATED_CYCLES = 6000;
export const BATTERY_WEAR_COST_ORE_PER_KWH =
  (REPLACEMENT_COST_SEK * 100 * ASSUMED_CAPACITY_LOSS_AT_RATED_CYCLES) /
  (2 * RATED_CYCLES * BATTERY_KWH); // ≈2.3 öre/kWh leg, ≈4.7 öre per full round-tripped kWh

// ---- Grid: 3×16A fuses ----

export const GRID_KW = numEnv('SOLINTEG_GRID_CAP_W', 11_000) / 1000; // ~11 kW cap — binding constraint over battery's 15.36 kW; env is in W, Python's native unit

// ---- Site location: Göteborg archipelago ----
// The one real exported source of truth for these coordinates — previously just a comment here
// (not an export), while lib/forecast.ts and two offline scripts each independently hardcoded the
// same literal, an unforced 4-way duplication/drift risk with no functional reason behind it.
// Env: SITE_LATITUDE / SITE_LONGITUDE (decimal degrees).
export const SITE_LATITUDE = numEnv('SITE_LATITUDE', 57.64);
export const SITE_LONGITUDE = numEnv('SITE_LONGITUDE', 11.78);

/**
 * Open-Meteo `models=` value for the solar forecast (lib/forecast.ts), or '' for the
 * default best_match blend. Reference install (57.6°N, Nordic) backtested `metno_nordic`
 * against 4.3 months of its own measured GHI (scripts/tools/compare-metno-solar.mjs) and
 * found it 14% better MAE than best_match, particularly fixing a systematic morning
 * over-forecast — but this is a REGIONAL result: metno_nordic only covers
 * Norway/Sweden/Denmark/Finland, and Open-Meteo's dedicated regional models differ by
 * territory (e.g. its default blend already leans on ICON-D2 for Central Europe, HRRR for
 * the US). If you're outside the Nordics, don't assume this default transfers — run the
 * backtest script against your own station history and your region's candidate models
 * (Open-Meteo's model list: open-meteo.com/en/docs) before trusting either choice. Also
 * note: unlike best_match, none of the regional models expose a `minutely_15` variant, so
 * picking one switches the forecast to hourly (see forecast.ts's slot-filling comment).
 * Env: SOLAR_FORECAST_MODEL.
 */
export const SOLAR_FORECAST_MODEL = process.env.SOLAR_FORECAST_MODEL ?? 'metno_nordic';

// ---- Solar installation ----
// tiltDeg/azimuthDeg are informational only (not read by any formula — lib/solar.ts's
// ghiToKwh() only uses kWp and performanceRatio) — they document how performanceRatio was
// estimated for this array, and help a new adopter sanity-check their own numbers against
// their install docs. performanceRatio accounts for tilt, orientation, inverter losses, and
// shading relative to GHI; it's a semi-empirical derating estimate, not computed from
// tilt/azimuth by any formula here — a new adopter without production history yet should
// start around 0.7-0.8 for an unshaded south-facing array and expect to refine it later
// against real production data (see solarCalibrationByMonth's generator script,
// scripts/tools/process-inverter-data.ts, for the same kind of per-installation calibration).
//
// To adapt for a different site: replace this array with your own — kWp is nameplate power
// per string/array (from your panel spec sheet), tiltDeg/azimuthDeg from your install's own
// documentation (0° azimuth = north, 180° = south).
export interface SolarArray {
  label: string;
  kWp: number;
  tiltDeg: number;
  azimuthDeg: number;
  performanceRatio: number;
}

export const SOLAR_ARRAYS: SolarArray[] = [
  { label: 'A: SE, morning peak', kWp: 7.40, tiltDeg: 27, azimuthDeg: 123, performanceRatio: 0.77 },
  { label: 'B: NW, afternoon/evening (heavy azimuth penalty)', kWp: 5.55, tiltDeg: 18, azimuthDeg: 303, performanceRatio: 0.58 },
  { label: 'C: SW, afternoon contributor', kWp: 1.11, tiltDeg: 18, azimuthDeg: 214, performanceRatio: 0.72 },
];
