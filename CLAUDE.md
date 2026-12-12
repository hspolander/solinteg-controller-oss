@AGENTS.md
@DOMAIN.md

## Architecture

### Data flow

```
elprisetjustnu.se SE3  Open Meteo (SOLAR_FORECAST_MODEL, Open Meteo (daily temp)
                        default metno_nordic)
       │                        │                          │
 lib/prices.ts           lib/forecast.ts            lib/forecast.ts
 fetchPrices()           fetchSolarForecast()       fetchDailyMeanTemp()
 [today+tomorrow spot,   [cached 1 h / 8 h — a regional model (see           [cached 1 h / 8 h]
  cached to next release] constants.ts) is hourly-only; its value is
                          repeated over its 4 slots (label shifted back 1h
                          first — Open-Meteo's label is the average of the
                          PRECEDING interval, fixed 2026-07-20).
                          SOLAR_FORECAST_MODEL='' reverts to the default
                          minutely_15 blend (same shift, at 15-min
                          granularity). On an Open-Meteo error with the
                          metno_nordic model, falls to lib/metno-thredds.ts
                          (direct MET Norway fetch) before climatology.]
       │                        │                          │
       │                        │                          ▼
       │                        │                    lib/load.ts
       │                        │                    dailyLoadKwh / slotConsumptionKwh
       │                        │                    [baseline + slope·HDD; measured hourShareByMonth]
       │                        │                    [superseded per render by the live trailing
       │                        │                     per-hour profile when telemetry has ≥5 days:
       │                        │                     telemetry.ts readTrailingLoadProfile →
       │                        │                     slotConsumptionFromLive (HDD-ratio scaled),
       │                        │                     loadSource 'live'; static model = fallback]
       │                        │                          │
       └──────────┬─────────────┴──────────────────────────┘
                  ▼
           lib/pipeline.ts
           buildSolarProfiles()   ←─ lib/solar.ts       (GHI W/m² → kWh via array model, calibrated)
           buildOptimizerSlots()  ←─ lib/slot-utils.ts  (slotIndex, timezone offset)
                  │                   lib/load.ts        (per-slot consumptionKwh)
                  ▼
           lib/optimizer.ts
           optimizeDispatch()
           [net-load aware DP over discretised SoC (193 levels, backward
            cost-to-go pass, terminal value 0); RT_EFF from lib/constants.ts (√η per leg);
            grid cap from lib/constants.ts; wear cost on |ΔSoC|; plans against
            load × LOAD_FORECAST_MARGIN (1.15) so the trajectory keeps
            slack for load-forecast error — logged inputs stay honest,
            oracle calls without the factor (see constants.ts rationale)]
                  │
                  ▼
           app/page.tsx  (server component — fetches, assembles, passes props)
                  │                   └─→ lib/telemetry/  (best-effort: logs price curve
                  │                       + optimizer run to telemetry.db; no-op unless
                  ▼                       TELEMETRY_DB_PATH set — off in dev/build/tests)
     app/components/PriceChart.tsx   (rendering only — data wiring + composition; each visual
                                 layer is a component under app/components/price-chart/,
                                 drawn in z-order: bands → axes → series → overlay →
                                 tooltip. All take one `frame` prop, the projection
                                 built by price-chart/frame.ts)
     app/components/useChartData.ts  (React memos → lib/chart-utils.ts)
     lib/chart-utils.ts              (pure: buildActionBands, buildChartData, …)
```

Plan-vs-actual hover reconciliation (added 2026-07-19): `lib/actual-flows.ts` attributes the
poller's raw `readings` (pv_w/house_load_w/battery_w) into the same flow shape as the
optimizer's planned `DispatchSlot` (mirroring `computeFlows`'s solar-then-battery-then-grid
priority, no efficiency conversion needed since battery_w is already-real power). `buildChartData`
merges this alongside the plan so `ChartPoint.actual` and a hovered zone's measured total
(`sumActualForBand`) sit next to the planned one, plus a `control_actions` intervention note —
zones themselves stay planned and are never redrawn from actuals; a zone pill only gains a ⚠
once it has FULLY elapsed with complete reading coverage and diverges past both an absolute and
a relative threshold (`isBandDivergent`).

### Fixed dependencies — not pluggable, by design

This is not a generic battery-dispatch framework. It's built for one electricity market and one
inverter family, on purpose — see README.md's "Scope" section for why, and what "adapting to
your own site" actually means (mostly: your own physical constants and historical data, not a
different market or vendor):

- **Electricity market:** Swedish day-ahead spot via elprisetjustnu.se (Nord Pool SE1–SE4). The
  Stockholm-timezone handling and the feed's 92/100-slot DST-transition quirk (see "Key
  invariants" below) are structural, not swappable constants — `lib/prices.ts` is the
  Sweden/Nord-Pool adapter to replace if you're in a different market.
- **Inverter:** Solinteg "Integ M Series" (MHT-10/12/15/20K-40) via Modbus TCP — see MODBUS.md
  for the register map. Supporting another model in the same family needs no code changes
  beyond your own `SOLINTEG_BATTERY_MAX_W`/`SOLINTEG_GRID_CAP_W` env values; a different vendor
  is a from-scratch field-verification project (new register map, on-device sign/persistence
  probes), not a config change.

### Key invariants

- **Sell price** = the `price` field only — spot + `EXPORT_BONUS_ORE` (nätnytta) + the supplier's
  dated export bonus (`SUPPLIER_EXPORT_BONUS_ORE_FROM`), folded in at fetch time (see DOMAIN.md).
  Never add tax, surcharge, or grid fees on top of it.
- **Buy price** = `priceIncludingTaxAndSurcharge` + `skattOverforingOre(startTime)`: skatt &
  överföring dated by the slot (`SKATT_OVERFORING_ORE_FROM`; 71 öre through 2026, 72.45 from
  2027-01-01). Dated because it is added at read time: one constant would reprice all history
  when it changes. The chart gets `skattOverforingEnvOverride()` (null unless the env var is set).
- elprisetjustnu timestamps are Stockholm local with an offset; `prices.ts` strips it to naive
  **Stockholm local time**. Open Meteo is also Stockholm (`timezone=Europe/Stockholm`). Your own
  historical GHI data source's timezone may differ — check before wiring it into
  `lib/irradiance-data.ts`.
- **Prices** come from elprisetjustnu.se (raw Nord Pool spot); the tax-inclusive buy price is
  reconstructed as `(spot + supplierSurchargeOre(slot)) × (1 + VAT_RATE)`, and the sell price as
  `spot + exportBonusOre(slot)` — both dated tables in `lib/constants.ts`, each replaced by a
  flat value when its env var is set (see README.md).
- Prices are 15-min slots, nominally 96/day — but the two DST-transition days really arrive
  from the feed with **92 (spring) / 100 (fall) slots**, with the 02:xx hour absent or repeated.
  Positions in the loaded `prices` array must therefore be computed as *elapsed time* since the
  first slot (`currentSlotIndexInPrices` in `lib/prices.ts`, elapsed-15-min-slots since a real
  Stockholm-midnight UTC instant; `dispatch_loop.py`'s `slot_index_for_instant` is the Python
  half) — never as wall-clock `hour × 4 + floor(minute / 15)`, which drifts ±4 positions after
  the gap. The wall-clock formula (`slotIndex` in `lib/slot-utils.ts`, range 0–95) is still what
  keys the fixed 96-entry *typical-profile* arrays (forecast fallback), where a one-hour DST
  smear is noise; naive `startTime` strings also duplicate across the repeated fall-back hour,
  a known residual quirk in map-keyed lookups (economics/chart) worth ~öre once a year.
- **Optimizer = dynamic program, not per-slot rules.** `optimizeDispatch()` runs a DP over a
  discretised SoC trajectory (193 levels; backward cost-to-go pass with terminal value 0, then a
  forward walk from `startSoc`). There are no explicit look-ahead variables to grep for — the
  properties below are *emergent* from full-horizon optimality and are pinned as behaviour by
  `lib/__tests__/optimizer.test.ts`. Treat those tests as the spec when touching the optimizer.
- It never discharges **to grid** unless selling now beats the worst-case cost of rebuying that
  energy later, after round-trip losses and wear (tests: "discharges to sell when the sell price
  beats the future rebuy cost"; "does not charge from grid when arbitrage is not viable").
- **Net load**: solar serves the house first, then charges the battery, then exports. The battery
  discharges **to load** on the priciest deficit slots and charges from cheap grid when that
  covers a pricier future deficit (test: "reserves energy to cover a dearer future load rather
  than selling it cheaply now"). `consumptionKwh` is optional on `OptimizerSlot` and defaults
  to 0, so zero-load callers keep the original arbitrage behaviour.
- **Net-consumer peak export**: in a net-consumer slot (evening, no solar), after covering load
  the battery can also export surplus to the grid, so stored energy can be sold into an evening
  price peak (test: "exports surplus at a high sell price while reserving only what a dear load
  needs").
- **Solar-aware charging**: the DP doesn't grid-charge when forecast solar still to come will
  refill the battery anyway — self-adjusting, no seasonal hardcoding (test: "does NOT grid-charge
  overnight when solar will refill for a load-only evening").
- **Cheapest-hours charging**: when a grid-buy is warranted it lands in the cheapest slots, not
  the earliest (test: "grid-charges in the cheapest hour, not the earliest, before a sell peak").
- **Risk-aware planning** (added 2026-07-19 after an ~8 kWh grid-buy executed at 09:45 for an
  evening sell on a "6 kWh solar" forecast day that delivered 3-5× that — battery full on sun
  alone by 14:30, ≈6 kr lost for a ≤1 kr planned upside): two planning-only surcharges in the DP,
  both opt-in via `optimizeDispatch` opts, set ONLY by `lib/plan.ts` for live plans — the
  hindsight oracle must never carry them (deferral/uncertainty are meaningless in hindsight and
  would poison the regret-≥0 invariant). (1) **Deferral bias**: grid-funded charges and
  battery-to-grid sells cost `rate × hours of earliness` extra öre/kWh, so among near-equal
  prices the action lands as late as possible and the hourly/triggered replans can still cancel
  it if reality diverges. By default a buy's earliness is measured to when its energy is NEEDED
  (need-window form, `DEFERRAL_UNTIL_NEEDED`), not to the horizon end, so a buy that cannot wait
  isn't taxed; sells keep the full ramp to horizon end. A two-pass guard prices both plans at TRUE prices and refuses to give
  up more than `MAX_DEFERRAL_SACRIFICE_ORE` (~0.5 kr) of real value, so a genuinely better early
  price is never deferred over (tests: "grid-buys land in the LATEST near-equal-price slots…",
  "sells defer from an evening peak…", "sacrifice guard…"). (2) **Solar risk premium**:
  grid-funded charging pays `premium × min(1, futureRawForecastSolar / batteryHeadroom)`
  öre/kWh (RAW forecast solar, not load-netted surplus — the premium prices forecast error,
  and the incident day's forecast netted to zero surplus yet filled the battery), so a
  thin-margin buy that a plausible solar over-delivery would make redundant
  doesn't happen until the solar is behind it — zero with no solar ahead (tests: "grid-buys
  wait out the forecast solar…", "premium leaves no-solar (winter night) arbitrage
  bit-identical…"). By default only the bought energy still in the battery when solar arrives
  pays it (survival form, `SOLAR_RISK_SURVIVAL`), so a night buy the house uses up before
  sunrise pays nothing. Constants + full rationale in
  `lib/constants.ts` (`DEFERRAL_RATE_ORE_PER_KWH_HOUR`, `DEFERRAL_UNTIL_NEEDED`,
  `MAX_DEFERRAL_SACRIFICE_ORE`, `SOLAR_RISK_PREMIUM_ORE_PER_KWH`, `SOLAR_RISK_SURVIVAL`); env
  kill switches set each to 0. What stays deliberately
  UNBIASED: load-covering discharges (their timing is dictated by the load), and no seasonal
  logic anywhere — winter night-buying and "don't sell what the night load needs" remain
  emergent from prices/solar exactly as before.
- **Hold** (`dispatch_loop.py`, opt-in via `SOLINTEG_HOLD_ENABLED=1`, off by default): an
  `idle` slot where the plan has grid covering the house is executed as a battery freeze (EMS
  BattCtrl at 0 W) instead of auto/self-use, which would spend the battery the plan meant to
  keep. Thresholds mirror `lib/chart-utils.ts`, so the dashboard's hold bands are exactly the
  executed holds; PV surplus and a minimum SoC fall back to auto. Verify the register behaviour
  on YOUR inverter first (MODBUS.md). `action-contract.test.ts` pins every action in TS and Python.
- **Refund-aware planning**: grid energy stored and fed back gets its energy tax refunded
  (Swedish refund type 739; 36 öre/kWh in 2026). `opts.refundCreditOre` (set only by
  `lib/plan.ts`, never the oracle) makes a second plan with that credit on exports in NO-solar
  slots only, and keeps it only if true cash + the refund it really earns (`refundEarnedOre`)
  beats the plain plan. Rate per calendar year in `ENERGY_TAX_REFUND_ORE_BY_YEAR`; a later year
  with no entry carries the latest rate forward (add the confirmed rate when published to stay
  exact). Kill switch
  `SOLINTEG_REFUND_CREDIT=0` (use it outside Sweden, or if you don't file the refund claim).
- **Högkostnadsskydd credit** (`lib/consumer-subsidy.ts`, `CONSUMER_SUBSIDY_*`): OPT-IN, off unless
  `SOLINTEG_CONSUMER_SUBSIDY_MONTH` names a month. That month's buy prices are lowered by the
  projected per-kWh payback (unknown days assumed below the threshold, capped at
  `CONSUMER_SUBSIDY_MAX_ORE`). Planning-only like the surcharges above: the deferral guard and the
  refund comparison see the credited buy prices, but logged inputs and the oracle stay true.
- **Working-mode write budget** (`dispatch_loop.py`, `SOLINTEG_AUTO_EMULATION`, default
  `shadow`): register 50000 is flash-backed and Solinteg recommends ≤ 10 writes/day. With
  emulation on (`1`), a short auto gap between EMS slots is run from EMS with a load-following
  setpoint instead of switching to General and back (`emulate` in control_actions). Every real
  50000 write is recorded in `mode_writes`; the healthcheck's `check_mode_write_budget` counts
  mode changes from readings independently.
- **Plan age guard**: the dispatch loop refuses a plan older than `DISPATCH_MAX_PLAN_AGE_S` (45
  min) or stamped in the future (bad clock), idles in auto and asks for a replan; the healthcheck
  pushes `stale_plan` after an hour.
- **Battery wear cost**: every kWh of battery throughput (charge or discharge) carries a small
  cost (`BATTERY_WEAR_COST_ORE_PER_KWH` in `lib/constants.ts`) so the DP won't cycle the battery
  for a gain smaller than its degradation cost. Deliberately gentle — sized off the *fractional*
  pack value at risk over its rated cycle life (LFP cells lose ~10-15% capacity by ~6000 cycles,
  they don't die), not a full replacement write-off — so it filters only genuinely marginal
  cycling, never real arbitrage.
- **Load model** (`lib/load.ts`, constants in `lib/consumption-data.ts`): daily load =
  `avgDailyConsumptionByMonth[m] + LOAD_SLOPE_KWH_PER_HDD · (HDD − hddNormalByMonth[m])`,
  `HDD = max(0, HDD_T_BASE_C − dailyMeanTemp)`. The monthly average is the level (captures
  non-temperature seasonality); temperature only adds a within-month heating term that
  self-zeroes in summer. These are all fitted to one household's own history — see DOMAIN.md's
  "Adapting to a new site" for how to regenerate them for yours. Intraday distribution uses
  **measured `hourShareByMonth`** (per-month hourly shares from the reference household's meter
  history — see `lib/load.ts`; regenerate yours with `scripts/tools/build-intraday-profile.py`):
  it replaced a uniform 1/96 split, which under-allocated winter load ~30-40% at exactly the
  morning/evening price peaks. Since 2026-07-18 the whole static shape is itself superseded at
  runtime by a **live trailing per-hour profile** from the telemetry readings
  (`readTrailingLoadProfile` in `lib/telemetry/readings.ts`, ≥5 days of data required, HDD-ratio scaled
  for weather; `loadSource: 'live'`) — fitted shapes go stale as the household changes (measured
  ~25% low overnight after 4 years on the reference install), so the fitted model is now the
  fallback and the cold-snap sensitivity term, not the steady-state forecast. The DP additionally
  plans against load × `LOAD_FORECAST_MARGIN` (1.15) — see DESIGN-reserve.md §9 for the incident
  that motivated both.

### Where constants live

All domain constants (hardware specs, pricing rules, solar arrays) are in **`lib/constants.ts`**,
each overridable via an env var with the reference deployment's own value as the default — see
README.md's "Configuration" section. Do not scatter magic numbers across other files.

### Test coverage

```
lib/__tests__/prices.test.ts      Stockholm time parsing, DST offsets, computeMaxAge branches,
                                  currentSlotIndexInPrices incl. the 92/100-slot DST-transition days
lib/__tests__/slot-utils.test.ts  slotIndex, utcOffset, slotSolarKwh fallback logic
lib/__tests__/solar.test.ts       ghiToKwh, getSolarProfileByMonth, estimateDailyKwh
lib/__tests__/pipeline.test.ts    buildSolarProfiles (month boundary), buildOptimizerSlots
lib/__tests__/optimizer.test.ts   dispatch logic, SoC bounds, round-trip cost guard, net-load shifting,
                                  evaluateDispatch (trajectory pricing) + endSoc terminal constraint
lib/__tests__/oracle.test.ts      hindsight-oracle scoring: elapsed-time bucketing (incl. 92-slot DST
                                  day), armed coverage, no-battery baseline, regret ≥ 0 invariants
lib/__tests__/load.test.ts        dailyLoadKwh (HDD adjust, summer self-zero, floor), slotConsumptionKwh
lib/__tests__/chart-utils.test.ts buildActionBands, buildChartData (price/dispatch/SoC mapping), xTicks, avg,
                                  sumActualForBand/isBandDivergent (plan-vs-actual reconciliation)
lib/__tests__/actual-flows.test.ts  attributeReadingFlows (solar/grid/mixed funding, discharge
                                  to load/export, clamps), bucketActualFlows (elapsed-time
                                  indexing, absent-slot null), actualFlowsByTime (in-progress
                                  slot exclusion, boundary inclusivity)
lib/__tests__/economics.test.ts   value-added vs no-battery, gap-capping, DST slot matching, roll-ups
lib/__tests__/telemetry-economics.integration.test.ts  real SQLite read → price lookup → value-added
lib/__tests__/telemetry-actual-flows.integration.test.ts  readTodayFlowRows day-boundary
                                  filtering, readControlActionsForDay dedup/date-scoping
lib/__tests__/telemetry-optimizer-run.test.ts  logOptimizerRun's socIsLive publish gate (fallback-SoC plans stay display-only)
lib/__tests__/inverter.test.ts    isValidInverterLiveData rejects malformed/missing-field live.json
lib/__tests__/constants-cross-language.test.ts  hardware constants stay in sync with the Python copies
lib/__tests__/optimizer-property.test.ts  property-based DP checks (optimality vs random trajectories,
                                  emission validity, endSoc mode) over seeded random scenarios
lib/__tests__/dispatch-card.test.ts  Dispatch-card view-model (tone, labels, reason/warning building)
lib/__tests__/oracle-card.test.ts    Facit-card view-model (ok-day selection, medians, trend rows)
lib/__tests__/weather-series.test.ts  /api/weather wire form: monthly solar calibration applied
                                  (and indexed by month0), null-irradiance skip, naive-stamp
                                  timestamps read as UTC
scripts/tests/                    Python service tests (stdlib unittest + a pymodbus fake — see
                                  scripts/tests/README.md): dispatch_loop slot indexing/drift
                                  interpolation/guards, inverter_control write ordering + fast
                                  path + SoC gates
```

Run `npm test` (vitest), `npm run test:py` (Python; on Windows use the `py` launcher in
place of `python3`) **and `npm run build`** before any change that touches lib/ or
scripts/services/.

**The build is not redundant with the tests.** This app runs with `cacheComponents` on, and a
whole class of error is invisible to vitest, typecheck and lint, surfacing only when Next
prerenders: reading the clock or fetching outside a cache scope or a `connection()` bail-out. On
the reference deployment that shipped once with every other gate green and failed at build with
"Error occurred prerendering page /". Treat it as non-negotiable for any change touching a
`use cache` directive.

### Data-processing scripts (offline, not part of the app build)

Onboarding order for a new site (see DOMAIN.md's "Adapting to a new site" for the full walkthrough):
process-smhi-data.ts → build-load-model.mjs → process-inverter-data.ts → build-solar-calibration.ts
(each depends on the previous one's output; run in this order, not standalone).

```
scripts/tools/process-smhi-data.ts        station GHI CSV → lib/irradiance-data.ts's avgGhiByMonthHour
scripts/tools/process-inverter-data.ts   monthly production/consumption averages from a combined CSV
scripts/tools/build-load-model.mjs        reads solar-data/*.csv + Open-Meteo Archive temps → HDD load-model
                                    constants (parses CSV directly; needs network)
scripts/tools/build-solar-calibration.ts  measured production ÷ raw GHI-model estimate → solarCalibrationByMonth
```

## Deployment & operations

See `README.md` for the quick-start and `deploy/README.md` for the full NUC/systemd setup guide.
Summary: the app + Python Modbus poller/dispatch loop run as systemd services on a dedicated
Linux box (not Vercel — this needs a persistent local process with LAN access to the inverter).
Nine systemd units (plus their timers), all reading `/opt/solinteg/solinteg.env` (mode 600,
holds secrets — never commit it) — see `deploy/README.md` for what each one does.

**Hardware gotchas (see MODBUS.md for the full register-level detail):**
- Inverter Modbus **unit/device id is 255 (0xFF)** on this inverter family, not 1.
- The inverter dongle accepts **one Modbus TCP connection at a time** — `dispatch_loop.py`
  connects only briefly (apply/re-assert, then closes) rather than holding a persistent
  connection like the poller does; see the module docstring for why a second brief connection
  is safe despite that limit.
- pymodbus **3.13** API: `read_holding_registers(addr, count=N, device_id=ID)` (not `slave=`).

**Safety model:** every register write is gated behind `SOLINTEG_CONTROL_ARMED` — unset, it's a
no-op (shadow mode: the dispatch loop computes and logs real decisions but never touches the
inverter). Set it only after you've independently verified your own inverter's sign convention
and setpoint persistence — see `scripts/tools/probe_50207_sign.py` / `scripts/tools/probe_setpoint_persistence.py`
and MODBUS.md. **Always re-verify the current armed state before assuming either way** — check
with `sudo solinteg-telemetry-ro armed` (passwordless once the read-only wrapper is installed,
deploy/README.md §10; `deploy/to-nuc.sh` runs it after every deploy), or
`journalctl -u solinteg-dispatch -n 5` (look for `ARMED=True/False` in the startup line).
Never `grep` the env file without `sudo` — a plain read fails permission-denied, which looks
identical to "unset" if you swallow stderr.

The loop refuses to grid-fund a solar-planned charge: before forcing a charge it compares the
plan's assumed funding against live solar surplus and falls back to auto when forcing would buy
more from the grid than planned (`DISPATCH_SOLAR_SHORTFALL_KWH`) — logged as
`skipped_solar_shortfall`. A persistent `decide()` failure keeps retrying the revert to auto
until one succeeds, then stops, so it can't repeatedly stomp a manually-set work mode; it alerts
once per streak. While DISARMED, the loop reads register 50000 once per start and forces General
only if the inverter was left in EMS BattCtrl by a previous ARMED run whose shutdown revert
failed (a hand-set mode on a never-armed install is left alone).

See MODBUS.md / DESIGN-reserve.md for the underlying register-level detail behind the control
loop described above.
