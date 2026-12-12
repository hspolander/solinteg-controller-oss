'use client';

import { useSyncExternalStore } from 'react';
import { liveStatus } from '@/lib/live-status';

// A 30-second clock: the snapshot is the current 30 s bucket, so it is stable between ticks
// (useSyncExternalStore needs that) and the server snapshot is null (no staleness claim before
// hydration).
const TICK_MS = 30_000;
const subscribe = (onChange: () => void) => {
  const id = setInterval(onChange, TICK_MS);
  return () => clearInterval(id);
};
const getSnapshot = () => Math.floor(Date.now() / TICK_MS) * TICK_MS;
const getServerSnapshot = () => null;

export default function LiveStatusLine({ renderedAt, today }: { renderedAt: string; today: string }) {
  const now = useSyncExternalStore(subscribe, getSnapshot, getServerSnapshot);
  const { stale, text } = liveStatus(renderedAt, now);
  const dot = stale ? 'var(--color-warning)' : 'var(--live-dot)';

  return (
    <div
      className="flex items-center gap-2 text-xs font-medium"
      style={{ color: stale ? 'var(--color-warning)' : 'var(--text-muted)' }}
    >
      <span className="relative h-[7px] w-[7px]">
        <span className="absolute inset-0 rounded-full" style={{ background: dot }} />
        {!stale && (
          <span className="absolute inset-0 animate-live-pulse rounded-full" style={{ background: dot }} />
        )}
      </span>
      {text} · {today}
    </div>
  );
}
