# Daily course catalog

The data repository runs `workflow.yml` daily at 04:23 Hong Kong time. Automatic
recovery runs are scheduled for 10:53, 16:53 and 22:53 HKT. They skip the crawl
when the published manifest confirms a full crawl within the last 24 hours.
Manual runs are also supported. Application code and the scraper are pinned to
reviewed revisions. GitHub concurrency serializes runs, and two crawler workers
fetch subjects over HTTPS with timeouts and retries.

## Crawl load

The official catalog is public but captcha-gated, so the crawler stays light
enough not to invite a tougher captcha, a firewall or a login wall:

- **Pacing.** Requests from all workers are spaced at least 0.3 seconds apart
  (`--request-interval`), about three a second. Responses 429, 502, 503 and
  504 are retried with backoff, honouring `Retry-After` up to 60 seconds.
- **Schedules daily, outcome pages weekly.** Every run reads every course's
  class schedule, so add/drop changes appear the next day. A course's separate
  "Course Outcome" page (learning outcomes, syllabus, readings, assessments)
  changes rarely: each subject refreshes those pages on one fixed day of the
  week, picked by a hash of its code, and other days keep the last published
  values. New courses, and courses without outcome fields yet, always fetch
  the page. Dispatch with `all_outcomes` (`--all-outcomes`) to refresh every
  outcome page at once, for example after the registry updates syllabi.

A daily run sends roughly 13,000 requests (down from about 21,000) and takes
about an hour. `last-update.json` reports `outcomeRefresh`: the subjects that
refreshed outcome pages and the courses that kept earlier values.

The publisher uses GitHub OIDC and a role limited to the catalog bucket. No Atlas,
SMTP or application deployment credentials are needed. Checkpoints are private
under `checkpoints/<run-id>/`; only `published/` is accessible through CloudFront.
Scheduled runs on the same Hong Kong date share a checkpoint group. Use the
group shown in the refresh log as `resume_run` to resume manually. A checkpoint
must match the scraper, term and baseline versions, be newer than the previous
full crawl, and be less than 24 hours old. An incomplete crawl never advances
the manifest. When a run resumes, `checkedAt` reflects when its oldest subject
was checked. S3 expires checkpoint files after 14 days.

Every successful crawl validates directory membership, historical identifiers and
instructors, indexes, meeting arrays and unexpected offering reductions. Errors
prevent promotion. Content-addressed objects are uploaded first, an immutable
manifest second, then a conditional write promotes `manifest.json`. An unchanged
catalog only advances its check timestamp. Daily updates never deploy the app.

Browser and backend caches pin a manifest version. Public objects are immutable;
the current manifest has a 60-second CDN TTL. The browser checks again on focus
and every five minutes while visible. Saved timetables are not overwritten.
Course links use `/course?courseId=...`, which can display newly discovered courses
without generating another static page. Existing static URLs remain supported.

## Operations and cost

The full crawl takes longer than a single Lambda invocation and uses native OCR
dependencies. A scheduled standard GitHub runner keeps that work out of AWS
compute. GitHub's public-repository runners are
[free](https://docs.github.com/en/actions/concepts/billing-and-usage).
GitHub concurrency supplies the run lock; S3 subject checkpoints supply resume
state, so this job needs no database table or separate lock service.

The deployed CloudFront distribution uses the
[Free flat-rate plan](https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/flat-rate-pricing-plan.html),
currently including 1 million requests and 100 GB transfer monthly. AWS sends
usage notifications at 50%, 80% and 100%; exceeding the allowance can reduce
performance without an overage charge. S3 storage and requests, and existing
GraphQL usage, are separate from the CDN price. The approximately 31 MB catalog,
content deduplication and checkpoint expiration keep the new S3 footprint small;
check actual billing after the first month rather than assuming all AWS usage is
free. No paid CDN plan, scheduled Lambda or always-on server is provisioned.

For routine maintenance:

- Check the latest workflow result and `https://data.cutopia.app/manifest.json`.
  `checkedAt` advances after every successful full crawl, even with unchanged
  course content. GitHub may delay scheduled runs.
- If a run fails, inspect its logs. The next recovery window fills in missing
  subjects automatically. For an immediate retry, dispatch the workflow with
  the checkpoint group in `resume_run`.
- The default planning term follows the undergraduate registration policy below.
  `catalog-config.json` can impose an official `termNotBefore` release date or
  explicitly pin `currentTerm` during an exceptional registration arrangement.
  Keep the publisher commit pinned when changing application code.
- Application releases still use the normal deployment process. Daily data
  commits have no permission to deploy application code or change user records.

## Setup

Deploy `backend/catalog-storage.yaml` in Singapore and `backend/catalog-cdn.yaml`
in `us-east-1`. Both templates preserve the storage bucket on replacement/deletion;
the CDN uses a Free pricing subscription. Set `CATALOG_BUCKET` on the GraphQL
functions. The frontend defaults to `https://data.cutopia.app` and supports a
build-time `NEXT_PUBLIC_CATALOG_URL` override.

Install this workflow in `cutopia-labs/cuhk-course-data/.github/workflows/` and set:

- `CATALOG_UPDATER_REF`: immutable CUtopia commit containing this CLI.
- `CATALOG_PUBLISHER_ROLE`: role ARN from the storage stack.
- `CATALOG_BUCKET`: bucket name from the storage stack.

With no explicit `currentTerm` pin, the publisher chooses the default from
validated schedules using Hong Kong dates:

- July–October targets that academic year's Term 1; November–June targets Term 2.
  These are conservative planning windows, not assertions that registration is
  already open. They prevent preloaded next-year schedules from taking over.
- A target must have at least 500 offered courses across 30 subjects and at
  least 75% of the largest regular-semester course count up to that target.
  Sparse or incomplete schedules retain the previous default.
- `termNotBefore` can delay a specific semester until its verified official
  release date. For 2026–27 Term 2 this is 4 November 2026, per the
  [RES registration announcement](https://www.res.cuhk.edu.hk/undergraduate-students/information-for-current-students/course-selection-and-add-drop/course-registration-and-add-drop-for-the-second-term-2026-27/).
- Only undergraduate Term 1/Term 2 participate in automatic selection. Summer
  remains an explicit picker option when data exists. Programme-specific Term
  3/4, medical academic-year labels, and unknown labels such as Winter never
  become the default by string sorting.

The previous regular semester remains selectable. A user's explicit picker
choice survives a default change, and saved timetables are not rewritten.
The course-search availability flags are rebuilt for the selected default.
Every successful run commits its report, preserving an auditable freshness
history even when course content has not changed.

## Automated delivery checks

The daily job verifies its exact published version through the public CDN after
recording the crawl. CDN propagation is allowed up to seven attempts. A separate
`health-workflow.yml`, installed as `catalog-health.yml` in the data repository,
checks delivery every six hours, even if the crawler fails before publication.
It requires only public HTTP reads and GitHub `contents: read`; it uses no AWS
credentials, crawler dependencies, database writes or application deployments.

The check fails when the last **full crawl** is over 36 hours old (unless the
refresh job confirmed a source outage in that time; see below), browser CORS
fails (including conditional HTTP 304 cache revalidation), an immutable object has the wrong hash, sampled search availability differs
from schedules, or the version-pinned production API returns different course
sections. It samples five subjects including ACCT, CSCI, ECON, ENGG and MATH when
offered, plus an inactive course (preferably from AIST) whose API sections must
also be absent for the default semester. `publish_only` cannot disguise stale
data by changing `checkedAt`.
Failures appear as failed GitHub Actions runs; repository notification settings
control who receives GitHub's failure notifications. Delivery (CDN, CORS,
hashes, search and API) is verified on every run, even while data is stale.
Data commits, including the daily source-status record during an outage, keep
the public repository active and avoid GitHub's 60-day inactivity suspension.

Run the same read-only delivery check locally with `python tools/catalog/check.py`.

## Source outages

The crawler reads the subject list from the
[CUHK source](https://rgsntl.rgs.cuhk.edu.hk/aqs_prd_applx/Public/tt_dsp_crse_catalog.aspx)
first. That request is also the reachability probe: three attempts with
10-second connection timeouts and 15/30-second pauses, about a minute and a
quarter in total.

- **Source down** (connection failure or timeout, HTTP 5xx, 403/429, or the
  maintenance page): the run stops before crawling, validating or publishing.
  `refresh.py` exits with status 75, and the workflow ends green with a warning.
  The live manifest keeps its version, objects and `checkedAt` and gains
  `source: {status: "unavailable", reason, since, lastAttemptAt}`, which the
  health check uses to tell a known outage from a stalled pipeline. The app
  does not display it. `source-status.json` is committed to the data repository, and one issue labelled
  `catalog-source-outage` is opened (later runs update it rather than comment).
- **Source fails mid-crawl**: completed subjects stay in the checkpoint group
  for that Hong Kong date. A subject that keeps failing on network errors
  triggers a fresh probe. If the probe also fails, the run is recorded as an
  outage as above. If the source answers, it is a crawler fault and the run
  fails. Request errors that the scraper swallows while reading course details
  now cause the subject to be retried. If they persist while the source is up,
  the subject is saved as before and listed in `subjectsWithRequestErrors`.
- **Anything else** (moved page/404, missing subject list, parser or
  validation errors) fails the run loudly, because it needs a code change.
- **Recovery**: runs at 04:23, 10:53, 16:53 and 22:53 HKT keep probing. The
  first successful full crawl publishes a manifest without `source` and
  closes the issue.

The delivery health check passes with a warning while the stale snapshot is
explained by an outage that the refresh job confirmed within 36 hours. If the
refresh job itself stops running, the notice ages out and the check fails again.

If the source stays down, first check whether it is down for everyone. For
example, try it from several regions with an online TCP checker. CUHK
publishes the timetable inside CUSIS, which needs a login, so there is no
public mirror to switch to automatically. Options are to wait for the source,
to ask the Registry whether the public timetable has moved, or, if it is now
restricted to the campus network, to run this workflow on a self-hosted runner
inside that network.

Dispatch with `publish_only=true` to reapply the policy to the currently
published dataset without another crawl or app deployment. This refuses a stale
course checkout and preserves the last actual crawl's `checkedAt` timestamp.

## Run and test

```sh
python -m pip install -r tools/catalog/requirements.txt
python -m unittest discover -s tools/catalog -p 'test_*.py'
python tools/catalog/refresh.py --data-dir data --bucket BUCKET --run-id RUN_ID
```

To seed from an already validated dataset, add `--publish-only --current-term TERM`.
To roll back, read the desired immutable manifest under `published/manifests/`,
then replace the current manifest with a conditional write against its latest
ETag. Keep `version` and all referenced object keys intact. Update the CLI pin
only after tests pass. Inspect `last-update.json` for the last successful check;
the app keeps its last usable data during transient fetch failures.
