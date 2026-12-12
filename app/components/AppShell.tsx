import { stockholmDateOf } from '@/lib/economics';
import AutoRefresh from '@/app/components/AutoRefresh';
import LiveStatusLine from '@/app/components/LiveStatusLine';

/** renderedAt: when this server render ran (ISO) — the header shows it and turns amber once it is old. */
export default function AppShell({ children, renderedAt }: { children: React.ReactNode; renderedAt: string }) {
  const today = stockholmDateOf(renderedAt);

  return (
    <div
      className="mx-auto flex max-w-[1720px] flex-col gap-[18px] px-4 pt-[26px] pb-[30px] min-[480px]:px-5 min-[768px]:px-[30px]"
      style={{ fontFamily: 'var(--font-body)' }}
    >
      {/* Keeps the server props (chart/plan/SoC overlay) from freezing at load time —
          the header below shows when that last succeeded (lib/live-status.ts). */}
      <AutoRefresh />
      {/* Slimmed header (title text dropped) — just a small house-icon mark next to the
          live-status line, no more two-line title/subtitle stack. */}
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div className="flex items-center gap-2.5">
          <div
            className="flex h-7 w-7 items-center justify-center rounded-lg"
            style={{ background: 'var(--node-bg)', boxShadow: '0 10px 22px -12px rgba(60,80,120,.35)' }}
          >
            <svg viewBox="0 0 100 100" style={{ width: 16, height: 16, color: 'var(--logo-color)' }}>
              <polygon points="50,14 87,45 13,45" fill="currentColor" />
              <rect x="20" y="43" width="60" height="45" rx="8" fill="currentColor" />
              <rect x="42" y="60" width="16" height="28" rx="3" fill="var(--node-bg)" />
            </svg>
          </div>
          <LiveStatusLine renderedAt={renderedAt} today={today} />
        </div>
      </div>

      {children}
    </div>
  );
}
