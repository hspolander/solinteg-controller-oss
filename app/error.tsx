'use client'; // Error boundaries must be Client Components

import { useEffect } from 'react';

// Review 6.4: without this, a client render throw unmounted the whole page — AutoRefresh with
// it — so a tab left open stayed blank until someone reloaded by hand. This keeps retrying on
// its own (once a minute while the tab is visible): retry() re-fetches and re-renders the page,
// which is what a transient failure (NUC restarting mid-deploy, one bad render) needs.
const RETRY_MS = 60_000;

export default function Error({ error, retry }: { error: unknown; retry: () => void }) {
  useEffect(() => {
    console.error(error);
  }, [error]);

  useEffect(() => {
    const id = setInterval(() => {
      if (document.visibilityState === 'visible') retry();
    }, RETRY_MS);
    return () => clearInterval(id);
  }, [retry]);

  return (
    <div className="mx-auto max-w-[720px] px-5 pt-[26px]" style={{ fontFamily: 'var(--font-body)' }}>
      <section className="card-surface p-5">
        <h2 className="text-[15px] font-bold" style={{ fontFamily: 'var(--font-heading)' }}>
          Sidan kunde inte visas
        </h2>
        <p className="mt-1 text-sm" style={{ color: 'var(--text-muted)' }}>
          Något gick fel när instrumentpanelen ritades. Batteristyrningen påverkas inte — den
          körs separat på NUC:en. Sidan försöker igen varje minut.
        </p>
        <button
          type="button"
          onClick={() => retry()}
          className="mt-3 rounded-lg px-3 py-1.5 text-sm font-medium"
          style={{ background: 'var(--node-bg)', color: 'var(--text-muted)' }}
        >
          Försök igen
        </button>
      </section>
    </div>
  );
}
