'use client';

import { useState, type ReactNode } from 'react';
import type { EconSummary, EconTotals } from '@/lib/economics';
import type { OracleMonthRow } from '@/lib/telemetry';

function kr(n: number, digits = 0): string {
  return new Intl.NumberFormat('sv-SE', {
    style: 'currency',
    currency: 'SEK',
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  }).format(n);
}

function fmtKwh(n: number): string {
  return `${n.toFixed(1)} kWh`;
}

const UP_ARROW = 'M12 20 V7 M6.5 12.5 L12 7 L17.5 12.5';
const DOWN_ARROW = 'M12 4 V17 M6.5 11.5 L12 17 L17.5 11.5';

const MONTH_FMT = new Intl.DateTimeFormat('sv-SE', { month: 'long', year: 'numeric', timeZone: 'UTC' });

/** "2026-10" → "Oktober 2026". */
function monthLabel(ym: string): string {
  const s = MONTH_FMT.format(new Date(`${ym}-15T12:00:00Z`));
  return s.charAt(0).toUpperCase() + s.slice(1);
}

function StepButton({ dir, disabled, onClick }: { dir: 'prev' | 'next'; disabled: boolean; onClick: () => void }) {
  return (
    <button
      type="button"
      aria-label={dir === 'prev' ? 'Föregående månad' : 'Nästa månad'}
      disabled={disabled}
      onClick={onClick}
      className="flex h-5 w-5 items-center justify-center rounded-md text-[13px] font-bold leading-none"
      style={{
        background: 'var(--track-bg)',
        color: 'var(--text-muted)',
        opacity: disabled ? 0.35 : 1,
        cursor: disabled ? 'default' : 'pointer',
      }}
    >
      {dir === 'prev' ? '‹' : '›'}
    </button>
  );
}

function signedKr(n: number): string {
  return `${n > 0.5 ? '+' : n < -0.5 ? '−' : ''}${kr(Math.abs(n))}`;
}

/**
 * The month tile's Facit lines, anchored on the tile's own netto so all three numbers read on
 * one scale: best possible = netto + Σregret; without control = meter netto − Σ(achieved −
 * self-use). The refund is dropped from the latter because self-use never sells grid energy
 * back, so it earns none. The oracle sums cover only scored days (it lags two days, and skips
 * unscorable ones) while netto covers every day with data — hence the day count shown.
 */
function FacitRows({ totals, days, facit }: { totals: EconTotals; days: number; facit: OracleMonthRow }) {
  const best = totals.netKr + totals.refundKr + facit.regretOre / 100;
  const selfUse = facit.selfUseDays === facit.scoredDays ? totals.netKr - facit.controlGainOre / 100 : null;
  const row = (label: string, value: number, title: string) => (
    <div className="flex items-center gap-1.5" title={title}>
      <span className="text-[10.5px] font-semibold" style={{ color: 'var(--text-muted)' }}>
        {label}
      </span>
      <span className="ml-auto text-[10.5px] font-bold">{signedKr(value)}</span>
    </div>
  );
  return (
    <div className="mt-1 flex flex-col gap-1.5 border-t pt-1.5" style={{ borderColor: 'var(--divider)' }}>
      {row('Bästa möjliga', best, 'Facit: vad perfekt styrning med facit i hand hade gett samma månad.')}
      {selfUse !== null &&
        row('Utan styrning', selfUse, 'Facit: växelriktarens eget självförbrukningsläge hela månaden, samma sol och förbrukning.')}
      <span className="text-[9.5px] font-semibold" style={{ color: 'var(--text-muted)' }}>
        Facit för {facit.scoredDays} av {days} dagar
      </span>
    </div>
  );
}

function Tile({
  label,
  totals,
  digits,
  nav,
  footer,
}: {
  label: string;
  totals: EconTotals;
  digits: number;
  nav?: ReactNode;
  footer?: ReactNode;
}) {
  // Net INCLUDING the estimated energy-tax refund: it is real money for the trades made, just
  // paid out per calendar year, and leaving it out made refund-earning trades read as losses.
  const net = totals.netKr + totals.refundKr;
  const fav = net > 0.005;
  const unfav = net < -0.005;
  const netColor = fav ? 'var(--econ-green)' : unfav ? 'var(--econ-red)' : 'var(--econ-gray)';
  const tint = fav
    ? 'color-mix(in srgb, var(--econ-green) 7%, transparent)'
    : unfav
      ? 'color-mix(in srgb, var(--econ-red) 7%, transparent)'
      : 'color-mix(in srgb, var(--econ-gray) 5%, transparent)';
  const caption = fav ? 'Nettoförsäljning' : unfav ? 'Nettoköp' : 'I balans';
  const sign = net > 0.005 ? '+' : net < -0.005 ? '−' : '';
  const total = totals.costKr + totals.incomeKr || 1;
  const spentW = (totals.costKr / total) * 100;
  const earnedW = (totals.incomeKr / total) * 100;

  return (
    <div
      className="flex min-w-0 flex-1 flex-col gap-1.5 rounded-2xl"
      style={{ background: tint, padding: '9px 12px 10px' }}
    >
      <div className="flex items-center gap-1.5">
        <span className="text-[10.5px] font-bold uppercase tracking-wide" style={{ color: 'var(--text-muted)' }}>
          {label}
        </span>
        {nav && <div className="ml-auto flex items-center gap-1">{nav}</div>}
      </div>

      {/* Net number + caption on one line (v5) — was stacked caption-above-number. */}
      <div className="flex items-baseline gap-1.5">
        <span className="text-[20px] font-bold leading-tight tracking-tight" style={{ fontFamily: 'var(--font-heading)', color: netColor }}>
          {sign}
          {kr(Math.abs(net), digits)}
        </span>
        <span className="text-[9px] font-bold" style={{ color: netColor }}>
          {caption}
        </span>
      </div>

      <div className="flex h-1 overflow-hidden rounded-full" style={{ background: 'var(--track-bg)' }}>
        <div style={{ width: `${spentW}%`, background: 'var(--econ-spent)' }} />
        <div style={{ width: `${earnedW}%`, background: 'var(--econ-earned)' }} />
      </div>

      <div className="mt-0.5 flex flex-col gap-1.5">
        <div className="flex items-center gap-1.5">
          <svg viewBox="0 0 24 24" style={{ width: 13, height: 13, color: 'var(--econ-spent)', flex: 'none' }}>
            <path d={DOWN_ARROW} fill="none" stroke="currentColor" strokeWidth={2.4} strokeLinecap="round" strokeLinejoin="round" />
          </svg>
          <span className="text-[10.5px] font-semibold" style={{ color: 'var(--text-muted)' }}>
            Köpt
          </span>
          <span className="ml-auto text-[10.5px] font-bold">{fmtKwh(totals.boughtKwh)}</span>
          <span className="text-[10px] font-semibold" style={{ color: 'var(--text-muted)' }}>
            · {kr(totals.costKr, digits)}
          </span>
        </div>
        <div className="flex items-center gap-1.5">
          <svg viewBox="0 0 24 24" style={{ width: 13, height: 13, color: 'var(--econ-earned)', flex: 'none' }}>
            <path d={UP_ARROW} fill="none" stroke="currentColor" strokeWidth={2.4} strokeLinecap="round" strokeLinejoin="round" />
          </svg>
          <span className="text-[10.5px] font-semibold" style={{ color: 'var(--text-muted)' }}>
            Sålt
          </span>
          <span className="ml-auto text-[10.5px] font-bold">{fmtKwh(totals.soldKwh)}</span>
          <span className="text-[10px] font-semibold" style={{ color: 'var(--text-muted)' }}>
            · {kr(totals.incomeKr, digits)}
          </span>
        </div>
        {totals.refundKwh > 0.005 && (
          <div className="flex items-center gap-1.5" title="Beräknad återbetalning av energiskatt på nätköpt el som lagrats i batteriet och sålts tillbaka. Söks per kalenderår.">
            <span className="text-center text-[11px] font-bold" style={{ width: 13, color: 'var(--econ-green)', flex: 'none' }}>
              ↩
            </span>
            <span className="text-[10.5px] font-semibold" style={{ color: 'var(--text-muted)' }}>
              Skatteåterb.
            </span>
            <span className="ml-auto text-[10.5px] font-bold">{fmtKwh(totals.refundKwh)}</span>
            <span className="text-[10px] font-semibold" style={{ color: 'var(--text-muted)' }}>
              · {kr(totals.refundKr, digits)}
            </span>
          </div>
        )}
        {footer}
      </div>
    </div>
  );
}

export default function EarningsCard({
  summary,
  facitMonths = [],
}: {
  summary: EconSummary | null;
  facitMonths?: OracleMonthRow[];
}) {
  // Index into summary.months; null = follow the latest month (the current one, normally), so
  // an auto-refresh that adds a new month still lands on it unless the user has stepped back.
  const [picked, setPicked] = useState<number | null>(null);

  if (!summary || summary.allTime.readingCount === 0) {
    return (
      <div className="card-surface box-border min-w-0 p-5 order-4 min-[1600px]:order-none min-[1600px]:[grid-column:1/span_2] min-[1600px]:[grid-row:2]">
        <h2 className="text-[15px] font-bold" style={{ fontFamily: 'var(--font-heading)' }}>
          Elhandel
        </h2>
        <p className="mt-1 text-sm" style={{ color: 'var(--text-muted)' }}>
          Inväntar växelriktardata.
        </p>
      </div>
    );
  }

  const months = summary.months;
  const last = months.length - 1;
  const idx = picked === null ? last : Math.min(picked, last);
  const shown = months[idx];
  // summary.month is the CURRENT calendar month; if it has data it is also months' last entry.
  const isCurrent = !shown || (idx === last && summary.month.readingCount > 0);
  const monthTitle = isCurrent ? 'Denna månad' : monthLabel(shown.month);
  const monthTotals = isCurrent ? summary.month : shown.totals;
  const monthNav =
    months.length > 1 ? (
      <>
        <StepButton dir="prev" disabled={idx <= 0} onClick={() => setPicked(Math.max(0, idx - 1))} />
        <StepButton dir="next" disabled={idx >= last} onClick={() => setPicked(idx + 1 >= last ? null : idx + 1)} />
      </>
    ) : undefined;
  const facit = shown && facitMonths.find((f) => f.month === shown.month);
  const monthFacit =
    facit && facit.scoredDays > 0 ? <FacitRows totals={monthTotals} days={shown.days} facit={facit} /> : undefined;

  return (
    <div
      className="card-surface box-border flex min-w-0 flex-col order-4 min-[1600px]:order-none min-[1600px]:[grid-column:1/span_2] min-[1600px]:[grid-row:2]"
      style={{ padding: '15px 20px 13px' }}
    >
      <div className="mb-3.5 flex items-center justify-between">
        <div className="flex items-center gap-2.5">
          <div
            className="flex h-6 w-6 items-center justify-center rounded-lg text-[11px] font-bold tracking-wide"
            style={{ background: 'var(--badge-bg)', color: 'var(--badge-color)', fontFamily: 'var(--font-heading)' }}
          >
            kr
          </div>
          <div className="flex flex-col gap-px">
            <div className="text-[14px] font-bold leading-tight tracking-tight" style={{ fontFamily: 'var(--font-heading)' }}>
              Elhandel
            </div>
            <div className="text-[10.5px] font-medium" style={{ color: 'var(--text-muted)' }}>
              Resultat &amp; netto
            </div>
          </div>
        </div>
        <div className="text-[11px] font-semibold" style={{ color: 'var(--text-muted)' }}>
          {summary.days} {summary.days === 1 ? 'dag' : 'dagar'} data
        </div>
      </div>

      {/* @container: each Tile's content (a currency number plus an unbreakable single-word
          caption like "Nettoförsäljning") has a real minimum width that doesn't shrink to fit a
          phone-width card — stack the three vertically below the threshold instead of letting
          the row overflow the card. Keyed off this row's own rendered width (container query),
          not the viewport, since this card can be squeezed by layout as well as by screen size. */}
      <div className="@container">
        <div className="flex flex-col gap-2.5 @min-[600px]:flex-row @min-[600px]:items-stretch @min-[600px]:gap-3.5">
          <Tile label="Idag" totals={summary.today} digits={2} />
          <Tile label={monthTitle} totals={monthTotals} digits={0} nav={monthNav} footer={monthFacit} />
          <Tile label="Totalt" totals={summary.allTime} digits={0} />
        </div>
      </div>

      {/* Legend chips removed (v5) — the arrows + net-number color already make the color
          coding self-evident once the card has more horizontal room to read clearly. */}
      <div
        className="mt-3.5 border-t pt-2.5 text-[10.5px] font-semibold"
        style={{ borderColor: 'var(--divider)', color: 'var(--text-muted)' }}
      >
        Netto = intäkt (sålt) − kostnad (köpt) till periodens priser + beräknad skatteåterbetalning
        (energiskatt på nätköpt el som sålts tillbaka från batteriet, betalas ut per år).
      </div>
    </div>
  );
}
