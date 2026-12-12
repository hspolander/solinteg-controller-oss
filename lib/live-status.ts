// Header status line. The header used to read "Live · uppdaterad nyss" whatever
// happened, so a failed router.refresh() left an old plan under a "just updated" label.
// AutoRefresh re-renders every 5 min while the tab is visible; past STALE_AFTER_MS at least one
// refresh has failed (or the tab was just woken and its refresh is in flight).
export const STALE_AFTER_MS = 10 * 60_000;

const hhmm = new Intl.DateTimeFormat('sv-SE', {
  timeZone: 'Europe/Stockholm',
  hour: '2-digit',
  minute: '2-digit',
  hour12: false,
});

export interface LiveStatus {
  stale: boolean;
  text: string;
}

/** `nowMs` null = not yet known (server render, before hydration): never claims staleness. */
export function liveStatus(renderedAtIso: string, nowMs: number | null): LiveStatus {
  const renderedMs = Date.parse(renderedAtIso);
  const time = hhmm.format(new Date(renderedMs));
  const stale = nowMs != null && nowMs - renderedMs > STALE_AFTER_MS;
  return stale
    ? { stale, text: `Inaktuell · senast uppdaterad ${time}` }
    : { stale, text: `Live · uppdaterad ${time}` };
}
