# Domain Knowledge — solinteg-controller

## Electricity pricing

Spot prices come from **elprisetjustnu.se** (raw Nord Pool day-ahead, zone **SE3**, 15-min slots,
excl VAT). It publishes tomorrow's prices reliably ~13:00 CET — it replaced the supplier's own price feed,
which lagged by hours. `lib/prices.ts` derives two fields per slot:

| Field | Meaning |
|---|---|
| `price` | **Sell price** (öre/kWh) — raw spot **+ nätnytta** (`EXPORT_BONUS_ORE`, 5.10) **+ the supplier's production bonus in force that day** (`exportBonusOre`) |
| `priceIncludingTaxAndSurcharge` | `(spot + add-on) × 1.25` — supplier add-on per kWh (`supplierSurchargeOre`), then moms 25% |

The supplier terms change by date and are keyed on each SLOT's own date (tables in
`lib/constants.ts`). The defaults are the reference deployment's contracts:

| Slots from | Buy add-on (before VAT) | Supplier export bonus |
|---|---|---|
| (start) | 6.02 | 0 |
| 2026-11-01 | 7.59 | 0 |
| 2026-11-23 | 4.45 | +10.00 |
| 2027-11-23 | 11.45 | 0 |

"Rörliga kostnader" are typically reset monthly, so check the add-on against your invoices: on the
reference deployment both suppliers' first invoices billed more than the contract quoted (6.59 vs
6.02, 4.45 vs 3.75). Fees
per month or year never affect dispatch. Setting `SUPPLIER_SURCHARGE_ORE` or `EXPORT_BONUS_ORE`
replaces the corresponding table with one flat value, which is what a different contract needs.
A **monthly-average** price contract would break the planner's buy-side arbitrage entirely; the
model assumes a quarter-hour (or hourly) spot price.

### When buying (consuming from grid)
Full consumer price = `priceIncludingTaxAndSurcharge` + skatt & överföringsavgift incl. VAT, dated
by the slot (`SKATT_OVERFORING_ORE_FROM`):

| Slots from | Energiskatt × 1.25 | Överföring (reference DSO) | Total öre/kWh |
|---|---|---|---|
| (start) | 36.0 → 45.00 | 26.00 | 71.00 |
| 2027-01-01 | 36.2 → 45.25 (SFS 2026:1859) | 27.20 | 72.45 |

Both usually change on 1 January: add a row before then (energy tax from the budget, your grid
company's price list). `SKATT_OVERFORING_ORE` set in the env replaces the table with a flat value.
The rate is dated rather than one constant because it is added at read time: a single constant
would reprice all history when it changes.

### When selling (export to grid)
You receive the raw spot **plus a flat grid-export compensation** (nätnytta, `EXPORT_BONUS_ORE`
= 5.10 öre/kWh), **plus the supplier's own production bonus** while one applies
(`SUPPLIER_EXPORT_BONUS_ORE_FROM`), per exported kWh regardless of source (solar or battery). It
is folded into `price` at fetch time, so the optimizer, economics, and chart all value an exported
kWh at that figure. Moms, the supplier surcharge, skatt, and överföring are **never** part of the
sell price.

### Chart display
The chart shows both real prices at once — a **Köp** line (full consumer buy price) and a **Sälj**
line (spot + nätnytta) — no toggles.

---

## Solar installation

**Location:** Göteborg archipelago, Sweden — approx. 57.64°N, 11.78°E (fuzzed to ~1 km; see
your own `SITE_LATITUDE`/`SITE_LONGITUDE` env vars to set your real coordinates)

**Three arrays — 38 × 370 W panels, 14.06 kWp nameplate:**

| Array | Panels | kWp  | Tilt | Azimuth | Facing    |
|-------|--------|------|------|---------|-----------|
| A     | 20     | 7.40 | 27°  | 123°    | Southeast |
| B     | 15     | 5.55 | 18°  | 303°    | Northwest |
| C     | 3      | 1.11 | 18°  | 214°    | Southwest |

### Production model

Estimated production uses a performance ratio (PR) per array that accounts for the difference between Global Horizontal Irradiance (GHI, measured on a flat surface) and actual panel output including tilt, orientation, inverter losses, and shading:

```
kWh = GHI_kWh_per_m2 × kWp × performanceRatio
```

Performance ratios:
- Array A (SE 123°, 27°): **0.77** — morning peak, good all-day summer output
- Array B (NW 303°, 18°): **0.58** — afternoon/evening only; heavy annual penalty due to north component; near-zero production October–February
- Array C (SW 214°, 18°): **0.72** — afternoon contributor, small capacity

Combined system PR ≈ 0.68 (weighted by kWp).

### Solar data source

Historical hourly GHI (W/m²) and sunshine duration from SMHI station **Göteborg Sol** (station 71415), 1983–2026, quality code G (validated). Processed into monthly averages stored in `lib/irradiance-data.ts`.

**Important:** SMHI times are UTC. Price slot times from elprisetjustnu.se are Stockholm local time. Conversion: UTC hour = Stockholm hour − 2 (April–October, CEST) or − 1 (November–March, CET). This is a month-level approximation, not the real rule (DST actually flips on the last Sunday of March and October) — it's wrong for the boundary week in late March and late October. Fine for eyeballing, but don't hand-apply it in an offline comparison script for those weeks; use a real TZ-aware conversion instead.
(The app itself *does* use this month-level rule — `stockholmUtcOffset` in `lib/slot-utils.ts` —
deliberately, and only on the typical-profile *fallback* path, where a one-hour mis-mapping
during the two DST boundary weeks is noise relative to climatology's own error. Don't "fix" it
to a real TZ conversion without checking `slot-utils.test.ts` first.)

### Seasonal patterns

| Month | Typical daily kWh | Notes |
|-------|-------------------|-------|
| Jun–Jul | 45–55 kWh | Peak; Array B contributes meaningfully in long evenings |
| Apr–May, Aug–Sep | 25–40 kWh | Shoulder season |
| Oct, Mar | 8–15 kWh | Low sun angle, Array B ≈ 0 |
| Nov–Feb | 1–5 kWh | Near-zero; dark months in Gothenburg |

---

## Adapting to a new site

Everything above this line describes one specific installation (Göteborg, Solinteg
MHT-20K-40, this owner's panels/contract). A new adopter needs to replace four generated data
sources, in this order — each script depends on the previous one's output, so running them out
of order produces numbers that don't mean anything:

1. **`scripts/tools/process-smhi-data.ts <csv>`** — historical hourly GHI for your own location →
   `lib/irradiance-data.ts`'s `avgGhiByMonthHour`. Source doesn't have to be SMHI specifically;
   any station-level or reanalysis GHI archive with enough history works, as long as you can get
   it into the same CSV shape this script expects (see its own header comment).
2. **`scripts/tools/build-load-model.mjs`** — reads `solar-data/*.csv` (your own household's daily
   consumption export) + Open-Meteo Archive temperatures for your coordinates → `HDD_T_BASE_C`,
   `LOAD_SLOPE_KWH_PER_HDD`, `hddNormalByMonth` in `lib/consumption-data.ts`. Needs network
   access (Open-Meteo Archive) and at least a full year of your own consumption history to fit
   anything meaningful — a partial year will fit, just less reliably.
3. **`scripts/tools/process-inverter-data.ts <csv>`** — the same (or a matching) CSV export →
   `avgDailyProductionByMonth` / `avgDailyConsumptionByMonth` in `lib/consumption-data.ts`.
4. **`scripts/tools/build-solar-calibration.ts`** — run AFTER steps 1 and 3 both reflect your own
   site: divides your measured production (step 3) by the raw GHI-model estimate (step 1, run
   through `lib/solar.ts`'s `ghiToKwh()` and your own `SOLAR_ARRAYS` in `lib/constants.ts`) →
   `solarCalibrationByMonth`.

**If you're standing this up for the first time with zero production history:** skip step 4 and
ship `solarCalibrationByMonth` as twelve `1.0`s (no correction) rather than guessing — the
GHI model will then systematically underestimate (this owner's installation runs +13% to +43%
low, worst in spring/fall, per the table above), which is a known, bounded, self-correcting gap:
regenerate step 3 and re-run step 4 once you have a real season or two of your own data, per the
same "fitted models need your own history, not a portable default" reasoning `SOLAR_ARRAYS`'s
`performanceRatio` field already carries (see `lib/constants.ts`). The same applies to
`avgDailyConsumptionByMonth`/the HDD regression in step 2 — there's no honest universal default
for another household's consumption shape or heating behavior, only your own measured history.

**The static load shape also goes stale for the ORIGINAL household** (measured 2026-07-18: the
2022-fitted July hour shape ran ~25% low overnight against the live house): once the telemetry
poller has ≥5 days of readings, the per-hour consumption forecast switches automatically to a
trailing 14-day measured profile (`readTrailingLoadProfile` in `lib/telemetry/readings.ts`, loadSource
`'live'`), with the fitted model above supplying only the cold-snap adjustment ratio and the
fallback. So steps 2-3's fitted load values matter most for a fresh install's first weeks and
for winter weather sensitivity — not for steady-state accuracy. See DESIGN-reserve.md §9.

**5. Solar forecast source (`SOLAR_FORECAST_MODEL` in `lib/constants.ts`).** This install
defaults to Open-Meteo's `metno_nordic` model, backtested (`scripts/tools/compare-metno-solar.mjs`)
against its own station history to beat the default `best_match` blend by 14% MAE, especially on
morning forecasts. `metno_nordic` only covers Norway/Sweden/Denmark/Finland — **if you're
elsewhere, this default doesn't transfer.** Once you have a few months of your own measured
irradiance (the same CSV the calibration steps above use), run the same backtest script against
whichever regional models Open-Meteo exposes for your area (its model list is at
open-meteo.com/en/docs) and set `SOLAR_FORECAST_MODEL` to whichever wins, or `''` to keep the
default blend if none does.

If `SOLAR_FORECAST_MODEL` is `metno_nordic` and Open-Meteo itself errors (not just a bad
forecast — an actual fetch failure), `lib/metno-thredds.ts` fetches the same model straight from
MET Norway's own Thredds server as a second-tier fallback before giving up to seasonal-average
climatology. This only ever mirrors `metno_nordic` by a different transport, so it's skipped for
any other model choice, and it no-ops (fails fast, one attempt, not a hung retry loop) if
`SITE_LATITUDE`/`SITE_LONGITUDE` fall outside the Nordic grid.
