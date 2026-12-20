import {
  CATALOG_STALE_AFTER,
  getCatalogFreshnessNotice,
} from './catalogFreshness';

const now = Date.parse('2026-12-20T08:00:00Z');
const outage = {
  status: 'unavailable' as const,
  reason: 'unreachable' as const,
  since: '2026-12-05T02:00:00Z',
  lastAttemptAt: '2026-12-20T07:00:00Z',
};

describe('Catalog freshness notice', () => {
  it('stays quiet for a recent crawl and before the manifest loads', () => {
    expect(getCatalogFreshnessNotice(now - 3600 * 1000, null, now)).toBeNull();
    expect(getCatalogFreshnessNotice(0, outage, now)).toBeNull();
  });

  it('asks users to confirm on CUSIS once data is stale', () => {
    const notice = getCatalogFreshnessNotice(
      now - CATALOG_STALE_AFTER - 1,
      null,
      now
    );
    expect(notice).toMatch(/last synced on/);
    expect(notice).toMatch(/confirm on CUSIS/);
    expect(notice).not.toMatch(/unavailable/);
  });

  it('explains an official source outage even before the data is two days old', () => {
    const notice = getCatalogFreshnessNotice(now - 3600 * 1000, outage, now);
    expect(notice).toMatch(/public timetable is currently unavailable/);
  });
});
