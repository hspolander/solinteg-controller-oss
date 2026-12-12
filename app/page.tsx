import PriceChart from '@/app/components/PriceChart';
import { producePlan } from '@/lib/plan';
import {
  readDailyEconomics,
  readTodaySocHistory,
  readTodayFlowRows,
  readPastDispatchSlots,
  readRecentControlActions,
  readControlActionsForDay,
  readRecentOracleDays,
  readOracleMonths,
  readLatestWeather,
} from '@/lib/telemetry';
import { buildDispatchCardData } from '@/lib/dispatch-card';
import { buildOracleCardData } from '@/lib/oracle-card';
import { buildWeatherCardData } from '@/lib/weather-card';
import { fetchCurrentHourGhiForecast, fetchDailyMeanTemp } from '@/lib/forecast';
import { buildActualSocByTime } from '@/lib/chart-utils';
import { buildActualFlowsByTime } from '@/lib/actual-flows';
import { summarize, stockholmDateOf } from '@/lib/economics';
import { BATTERY_KWH, BATTERY_MIN_SOC_KWH, skattOverforingEnvOverride } from '@/lib/constants';
import AppShell from '@/app/components/AppShell';
import EarningsCard from '@/app/components/EarningsCard';
import LiveInverterPanel from '@/app/components/LiveInverterPanel';
import OracleCard from '@/app/components/OracleCard';
import WeatherCard from '@/app/components/WeatherCard';
import type { EconSummary } from '@/lib/economics';
import type { DispatchSlot } from '@/lib/optimizer';
import type { ActualSlotFlows } from '@/lib/actual-flows';
import type { WeatherCardData } from '@/lib/weather-card';

export default async function Home() {
  const { data, solarProfiles, solarForecast, solarForecastFromDisk, dispatchSchedule, startSoc, socIsLive, inverterData } =
    await producePlan();
  // After producePlan: it calls connection(), and reading the clock before that fails the
  // prerender under cacheComponents (see CLAUDE.md, "The build is not redundant").
  const renderedAt = new Date().toISOString();

  // Earnings, computed from logged telemetry (best-effort; empty until the poller has data).
  // readDailyEconomics caches fully elapsed days, so this only scans today's readings.
  let earnings: EconSummary | null = null;
  try {
    const daily = readDailyEconomics();
    if (daily.size > 0) {
      earnings = summarize(daily, stockholmDateOf(new Date().toISOString()));
    }
  } catch {
    // non-fatal — page renders without the earnings panel
  }

  // Actual SoC history, for the chart's plan-vs-actual overlay (best-effort).
  let actualSocByTime: Record<string, number> = {};
  try {
    actualSocByTime = buildActualSocByTime(readTodaySocHistory());
  } catch {
    // non-fatal — chart renders without the "actual" SoC line
  }

  // Historical decision bands for today's already-elapsed slots — the live dispatchSchedule
  // above only covers what's left of the day from right now, so without this the chart's
  // buy/sell/hold zones vanish the moment they elapse (best-effort).
  let pastDispatchSlots: DispatchSlot[] = [];
  try {
    if (data) pastDispatchSlots = readPastDispatchSlots(data.today);
  } catch {
    // non-fatal — chart renders with only the forward-looking plan's zones
  }

  // Measured battery flows, for the chart hover's plan-vs-actual reconciliation (best-effort).
  let actualFlowsByTime: Record<string, ActualSlotFlows> = {};
  try {
    // react-hooks/purity flags Date.now() here because this file default-exports a component.
    // It is an async SERVER component whose whole job is to render "the dashboard as of now" —
    // the wall clock is a genuine input, not an accidental impurity, and it is what tells
    // buildActualFlowsByTime which slots have fully elapsed. The route is already dynamic
    // (Partial Prerender, ~15 min revalidate), so there is no cached-render hazard to avoid.
    // eslint-disable-next-line react-hooks/purity
    if (data) actualFlowsByTime = buildActualFlowsByTime(data.prices, data.today, readTodayFlowRows(), Date.now());
  } catch {
    // non-fatal — hover renders with planned quantities only, no "Verkligt" reconciliation
  }

  // control_actions guard interventions per slot, for the hover's "Ingrepp" line (best-effort).
  let interventionsByTime: Record<string, string[]> = {};
  try {
    if (data) interventionsByTime = readControlActionsForDay(data.today);
  } catch {
    // non-fatal — hover renders without intervention notes
  }

  // The dispatch loop's recent decisions, for the Dispatch card (best-effort; null
  // until it has logged at least one).
  const dispatchData = buildDispatchCardData(readRecentControlActions(), new Date());

  // Nightly hindsight-oracle scoring, for the Facit card (best-effort; null until the
  // first fully-armed day has been scored — see lib/oracle-card.ts).
  let oracleData = null;
  try {
    oracleData = buildOracleCardData(readRecentOracleDays());
  } catch (err) {
    console.error('buildOracleCardData failed, rendering without the Facit card data:', err);
  }

  // Live weather-station reading vs. today's Open-Meteo forecast, for the Väder card
  // (best-effort; purely informational — see lib/weather-card.ts's header for why this never
  // touches the optimizer). Renders its empty state with no station; a forecast fetch failure
  // degrades to showing the live reading alone.
  let weatherData: WeatherCardData | null = null;
  try {
    const today = stockholmDateOf(new Date().toISOString());
    const [ghiForecast, meanTemps] = await Promise.all([
      fetchCurrentHourGhiForecast(new Date()),
      fetchDailyMeanTemp().catch(() => ({}) as Record<string, number>),
    ]);
    weatherData = buildWeatherCardData(readLatestWeather(), ghiForecast, meanTemps[today] ?? null, new Date());
  } catch (err) {
    console.error('buildWeatherCardData failed, rendering without the Väder card:', err);
  }

  return (
    <AppShell renderedAt={renderedAt}>
      {/* 2026-07-03 v5 layout: same 2 rows × 3 columns as v4. Batterihälsa no longer exists as
          its own card — merged into PowerFlowCard/Systemstatus (see that component) — so
          columns 1-2/row 2 now hold only Elhandel, alone, full width, as a plain direct grid
          child (no wrapper needed anymore). Elpriser (columns 1-2, row 1) and the
          Dispatch+Systemstatus wrapper (column 3, spanning both rows — see
          LiveInverterPanel) are unchanged from v4. items-start (only needed once ≥1600px)
          stops row 1/2 from stretching to match each other's height. gap-y is tightened at
          the ≥1600px breakpoint only — that's where row 1 (Elpriser) sits directly above row
          2 (Elhandel); the narrow single-column stack keeps the wider gap-5 since Dispatch/
          Systemstatus sit between them there instead. */}
      {/* Row 3 (added 2026-07-11): Facit spans all three columns under everything — column 3's
          LiveInverterPanel still spans only rows 1-2, so the full width is free there. */}
      <div className="grid grid-cols-1 gap-x-5 gap-y-5 min-[1600px]:grid-cols-[minmax(640px,1fr)_380px_minmax(640px,1fr)] min-[1600px]:grid-rows-[auto_auto_auto_auto] min-[1600px]:items-start min-[1600px]:gap-y-2">
        {data ? (
          <PriceChart
            data={data}
            solarProfiles={solarProfiles}
            solarForecast={solarForecast}
            solarForecastFromDisk={solarForecastFromDisk}
            dispatchSchedule={dispatchSchedule}
            pastDispatchSlots={pastDispatchSlots}
            startSocKwh={startSoc}
            socIsLive={socIsLive}
            actualSocByTime={actualSocByTime}
            actualFlowsByTime={actualFlowsByTime}
            interventionsByTime={interventionsByTime}
            batteryKwh={BATTERY_KWH}
            skattOverforing={skattOverforingEnvOverride()}
            batteryFloorKwh={BATTERY_MIN_SOC_KWH}
          />
        ) : (
          <section className="card-surface box-border min-w-0 p-5 order-1 min-[1600px]:order-none min-[1600px]:[grid-column:1/span_2] min-[1600px]:[grid-row:1]">
            <h2 className="text-[15px] font-bold" style={{ fontFamily: 'var(--font-heading)' }}>
              Elpriser
            </h2>
            <p className="mt-1 text-sm" style={{ color: 'var(--text-muted)' }}>
              Kunde inte hämta elpriser just nu — graf och batteriplan saknas tills källan svarar
              igen. Systemstatus och elhandel visas ändå.
            </p>
          </section>
        )}
        <LiveInverterPanel initialData={inverterData} initialDispatchData={dispatchData} />
        <EarningsCard summary={earnings} facitMonths={readOracleMonths()} />
        <OracleCard data={oracleData} />
        {/* Row 4: Väder, full width, display-only — see WeatherCard.tsx. */}
        <WeatherCard data={weatherData} />
      </div>
    </AppShell>
  );
}
