/** Set by the refresh job while the official source cannot be crawled. */
export type CatalogSource = {
  status: 'unavailable';
  reason: 'unreachable' | 'maintenance' | 'server-error' | 'blocked';
  since: string;
  lastAttemptAt: string;
};

export type CatalogManifest = {
  schemaVersion: 1;
  version: string;
  currentTerm: string;
  availableTerms: string[];
  publishedAt: string;
  checkedAt: string;
  source?: CatalogSource;
  subjects: Record<string, string>;
  resources: {
    courseList: string;
    instructors: string;
    faculties: string;
    courseIds: string;
  };
};
