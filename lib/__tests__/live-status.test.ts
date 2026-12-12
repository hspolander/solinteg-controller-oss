import { describe, it, expect } from 'vitest';
import { liveStatus, STALE_AFTER_MS } from '../live-status';

// Review 6.3: the header used to say "uppdaterad nyss" whatever happened.
describe('liveStatus', () => {
  const renderedAt = '2026-12-12T13:05:00.000Z'; // 14:05 Stockholm (CET)
  const renderedMs = Date.parse(renderedAt);

  it('shows the render time in Stockholm local time', () => {
    expect(liveStatus(renderedAt, renderedMs + 60_000)).toEqual({ stale: false, text: 'Live · uppdaterad 14:05' });
  });

  it('never claims staleness before the client clock is known', () => {
    expect(liveStatus(renderedAt, null).stale).toBe(false);
  });

  it('turns stale only past the threshold', () => {
    expect(liveStatus(renderedAt, renderedMs + STALE_AFTER_MS).stale).toBe(false);
    expect(liveStatus(renderedAt, renderedMs + STALE_AFTER_MS + 1)).toEqual({
      stale: true,
      text: 'Inaktuell · senast uppdaterad 14:05',
    });
  });
});
