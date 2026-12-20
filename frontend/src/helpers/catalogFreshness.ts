import type { CatalogSource } from 'cutopia-types';

import { getMMMDDYY } from './getTime';

/** The refresh runs daily; allow a missed run before warning users. */
export const CATALOG_STALE_AFTER = 48 * 3600 * 1000;

/**
 * Tell users when schedules may be out of date, and why, so they confirm
 * times and venues on CUSIS instead of trusting an old snapshot.
 */
export const getCatalogFreshnessNotice = (
  checkedAt: number,
  source?: CatalogSource | null,
  now = Date.now()
) => {
  const sourceDown = source?.status === 'unavailable';
  if (!checkedAt || (!sourceDown && now - checkedAt < CATALOG_STALE_AFTER))
    return null;
  const synced = `Course schedules were last synced on ${getMMMDDYY(
    checkedAt
  )}.`;
  const reason = sourceDown
    ? " CUHK's public timetable is currently unavailable, so times, venues or sections may have changed since."
    : ' Times, venues or sections may have changed since.';
  return `${synced}${reason} Please confirm on CUSIS before registering.`;
};
