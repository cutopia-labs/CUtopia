"""Refresh public course data and atomically publish a content-addressed catalog."""
import argparse
import concurrent.futures
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import threading
import time
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo


def iso(moment):
    return moment.astimezone(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()


def inspect(directory):
    courses = {}
    terms = {}
    sections = {}
    for file in sorted((Path(directory) / 'courses').glob('*.json')):
        if not re.fullmatch('[A-Z]{4}', file.stem):
            continue
        rows = json.loads(file.read_text())
        if not isinstance(rows, list):
            raise ValueError(f'Invalid subject: {file.stem}')
        for course in rows:
            course_id = file.stem + course['code']
            if course_id in courses or not course.get('title'):
                raise ValueError(f'Invalid or duplicate course: {course_id}')
            courses[course_id] = course
            for term, values in course.get('terms', {}).items():
                terms[term] = terms.get(term, 0) + 1
                for section in values.values():
                    sizes = [len(section[key]) for key in ('days', 'startTimes', 'endTimes', 'locations', 'instructors')]
                    if len(set(sizes)) != 1:
                        raise ValueError(f'Inconsistent meeting fields: {course_id}')
                    sections[term] = sections.get(term, 0) + 1
    if not courses:
        raise ValueError('Refusing to publish an empty catalog')
    return courses, terms, sections


def regular_term(term):
    match = re.fullmatch(r'(20\d{2})-(\d{2}) Term ([12])', term)
    if not match or int(match[2]) != (int(match[1]) + 1) % 100:
        return None
    return int(match[1]), int(match[3])


def select_term(directory, config, previous=None, today=None):
    """Choose the undergraduate planning window, never the largest term label."""
    courses, counts, _ = inspect(directory)
    today = today or datetime.now(ZoneInfo('Asia/Hong_Kong')).date()
    override = config.get('currentTerm')
    if override:
        if not regular_term(override) or not counts.get(override):
            raise ValueError('Default term override must be an offered undergraduate Term 1 or 2')
        return override, 'manual-override'
    # July opens planning for the next first term; November opens second-term
    # planning. Keep Term 2 through June, including its January add/drop period.
    year = today.year if today.month >= 7 else today.year - 1
    number = 2 if today.month >= 11 or today.month < 7 else 1
    target = f'{year}-{(year + 1) % 100:02d} Term {number}'
    reference = max((n for term, n in counts.items()
                     if regular_term(term) and regular_term(term) <= (year, number)), default=0)

    def ready(term):
        not_before = config.get('termNotBefore', {}).get(term)
        if not_before and today < date.fromisoformat(not_before):
            return False
        subjects = {cid[:4] for cid, c in courses.items() if c.get('terms', {}).get(term)}
        return counts.get(term, 0) >= max(500, reference * 0.75) and len(subjects) >= 30

    if ready(target):
        return target, 'registration-window-ready'
    # Sparse/early future schedules must not change the published default.
    if previous and regular_term(previous) and counts.get(previous):
        return previous, 'retain-default-until-ready'
    candidates = [term for term in counts
                  if regular_term(term) and regular_term(term) <= (year, number)
                  and ready(term)]
    if not candidates:
        raise ValueError('No sufficiently published undergraduate planning term')
    return max(candidates, key=regular_term), 'latest-ready-fallback'


def available_terms(directory, current_term):
    _, counts, _ = inspect(directory)
    year, _ = regular_term(current_term)
    others = [term for term, count in counts.items() if count and regular_term(term)
              and regular_term(term)[0] == year and term != current_term]
    summer = f'{year}-{(year + 1) % 100:02d} Summer Session'
    return [current_term, *sorted(others, key=regular_term, reverse=True),
            *([summer] if counts.get(summer) else [])]


def update_availability(directory, current_term):
    courses, _, _ = inspect(directory)
    path = Path(directory) / 'resources/course_list.json'
    listing = json.loads(path.read_text())
    for rows in listing.values():
        for row in rows:
            row.pop('o', None)
            if courses[row['c']].get('terms', {}).get(current_term):
                row['o'] = 1
    path.write_bytes(canonical(listing))


def venue_quality(courses, term):
    quality = dict(meetings=0, namedLocation=0, toBeAnnounced=0,
                   noRoomRequired=0, multiLocationSections=0)
    for course_id, course in courses.items():
        for name, section in course.get('terms', {}).get(term, {}).items():
            locations = section['locations']
            if not locations:
                raise ValueError(f'No meeting locations in {course_id} {name}')
            normalized = set()
            for location in locations:
                if (not isinstance(location, str) or not location.strip() or
                        re.search(r'[\x00-\x1f\x7f]|<[^>]+>|^\s*(?:null|undefined)\s*$',
                                  location, re.IGNORECASE)):
                    raise ValueError(f'Malformed meeting location in {course_id} {name}')
                value = ' '.join(location.split()).casefold()
                normalized.add(value)
                quality['meetings'] += 1
                if value == 'tba':
                    quality['toBeAnnounced'] += 1
                elif value == 'no room required':
                    quality['noRoomRequired'] += 1
                else:
                    quality['namedLocation'] += 1
            if len(normalized) > 1:
                quality['multiLocationSections'] += 1
    return quality


def require_published_courses(directory, previous):
    if previous is None:
        return
    subjects = {file.stem: f'objects/{hashlib.sha256(canonical(json.loads(file.read_text()))).hexdigest()}.json'
                for file in (Path(directory) / 'courses').glob('*.json')
                if re.fullmatch('[A-Z]{4}', file.stem)}
    if subjects != previous['subjects']:
        raise ValueError('Publish-only requires the currently published course data; update the data checkout first')


def validate(directory, baseline, current_term, previous_term=None):
    new, terms, sections = inspect(directory)
    old, old_terms, old_sections = inspect(baseline)
    if not set(old).issubset(new):
        raise ValueError('Historical course IDs were lost')
    active_terms = [current_term]
    if current_term.endswith('Term 1'):
        active_terms.append(current_term[:-1] + '2')
    if previous_term and previous_term[:7] == current_term[:7]:
        active_terms.append(previous_term)
    for term in active_terms:
        if terms.get(term, 0) < old_terms.get(term, 0) * 0.95:
            raise ValueError(f'Unexpected drop in offered courses: {term}')
        if sections.get(term, 0) < old_sections.get(term, 0) * 0.95:
            raise ValueError(f'Unexpected drop in class sections: {term}')
    resources = Path(directory) / 'resources'
    listing = json.loads((resources / 'course_list.json').read_text())
    if {course['c'] for rows in listing.values() for course in rows} != set(new):
        raise ValueError('Course search index disagrees with course files')
    index = json.loads((Path(directory) / 'derived/subject_course_names.json').read_text())
    if {subject + code for subject, codes in index.items() for code in codes} != set(new):
        raise ValueError('Course ID index disagrees with course files')
    old_instructors = set(json.loads((Path(baseline) / 'resources/instructors.json').read_text()))
    if not old_instructors.issubset(json.loads((resources / 'instructors.json').read_text())):
        raise ValueError('Historical instructors were lost')
    return {'courses': len(new), 'offeredCourses': terms, 'sections': sections,
            'venueQuality': venue_quality(new, current_term)}


def get_json(s3, bucket, key):
    try:
        response = s3.get_object(Bucket=bucket, Key=key)
        return json.loads(response['Body'].read()), response['ETag']
    except s3.exceptions.NoSuchKey:
        return None, None


def publish(s3, bucket, directory, current_term, previous, previous_etag, checked_at=None, source=None):
    def upload(value):
        body = canonical(value)
        digest = hashlib.sha256(body).hexdigest()
        key = f'objects/{digest}.json'
        try:
            s3.head_object(Bucket=bucket, Key='published/' + key)
        except Exception as error:
            if error.response['ResponseMetadata']['HTTPStatusCode'] != 404:
                raise
            s3.put_object(Bucket=bucket, Key='published/' + key, Body=body,
                          ContentType='application/json; charset=utf-8',
                          CacheControl='public,max-age=31536000,immutable',
                          Metadata={'sha256': digest})
        return key

    subjects = {file.stem: upload(json.loads(file.read_text()))
                for file in sorted((Path(directory) / 'courses').glob('*.json'))
                if re.fullmatch('[A-Z]{4}', file.stem)}
    files = {'courseList': 'resources/course_list.json', 'instructors': 'resources/instructors.json',
             'faculties': 'derived/faculty_subjects.json', 'courseIds': 'derived/subject_course_names.json'}
    resources = {name: upload(json.loads((Path(directory) / file).read_text())) for name, file in files.items()}
    available = available_terms(directory, current_term)
    content = {'schemaVersion': 1, 'currentTerm': current_term, 'availableTerms': available,
               'subjects': subjects, 'resources': resources}
    version = hashlib.sha256(canonical(content)).hexdigest()
    now = iso(datetime.now(timezone.utc))
    manifest = {**content, 'version': version, 'publishedAt': now, 'checkedAt': checked_at or now}
    if source:
        manifest['source'] = source
    changed = previous is None or previous['version'] != version
    if changed:
        s3.put_object(Bucket=bucket, Key=f'published/manifests/{version}.json',
                      Body=canonical(manifest), ContentType='application/json; charset=utf-8',
                      CacheControl='public,max-age=31536000,immutable')
    else:
        manifest['publishedAt'] = previous['publishedAt']
    # Conditional promotion prevents an older concurrent run replacing newer data.
    condition = {'IfMatch': previous_etag} if previous_etag else {'IfNoneMatch': '*'}
    s3.put_object(Bucket=bucket, Key='published/manifest.json', Body=canonical(manifest),
                  ContentType='application/json; charset=utf-8',
                  CacheControl='public,max-age=60,s-maxage=60', **condition)
    return manifest, changed


# EX_TEMPFAIL: the source is down, nothing was published, and a later run should retry.
EXIT_SOURCE_UNAVAILABLE = 75
SOURCE_REASONS = {
    'unreachable': 'cannot be reached',
    'maintenance': 'is under maintenance',
    'server-error': 'is returning server errors',
    'blocked': 'is refusing automated requests',
}


class SourceUnavailable(RuntimeError):
    """The official catalog is down. Keep the published snapshot and retry later."""

    def __init__(self, reason, cause=None):
        self.reason = reason
        self.cause = type(cause).__name__ if cause is not None else None
        super().__init__(f'Official catalog {SOURCE_REASONS[reason]}')


class UpstreamMaintenance(SourceUnavailable):
    def __init__(self):
        super().__init__('maintenance')


def source_failure(error):
    """Return a SourceUnavailable for an outage, or None for a crawler or parser fault."""
    import requests

    if isinstance(error, SourceUnavailable):
        return error
    if isinstance(error, (requests.ConnectionError, requests.Timeout)):
        return SourceUnavailable('unreachable', error)
    if isinstance(error, requests.HTTPError) and error.response is not None:
        if error.response.status_code >= 500:
            return SourceUnavailable('server-error', error)
        if error.response.status_code in (403, 429):
            return SourceUnavailable('blocked', error)
    return None


def load_subject_codes(session, url, delays=(0, 15, 30)):
    """Read the official subject list. This is also the reachability probe."""
    from bs4 import BeautifulSoup

    for attempt, wait_seconds in enumerate(delays, start=1):
        if wait_seconds:
            time.sleep(wait_seconds)
        try:
            with session.get(url) as response:
                soup = BeautifulSoup(response.text, 'html.parser')
            if soup.title and soup.title.get_text(strip=True).casefold() == 'system maintenance':
                raise UpstreamMaintenance()
            codes = list(dict.fromkeys(
                option['value'] for option in soup.select('#ddl_subject option')[1:] if option.get('value')
            ))
            if len(codes) < 100 or not all(re.fullmatch('[A-Z_]{4,12}', code) for code in codes):
                raise RuntimeError('Official catalog did not return a valid subject list')
            return codes
        except Exception as error:
            failure = source_failure(error)
            # A moved page (404) or other unexpected response needs a person, not a retry.
            if failure is None and not isinstance(error, RuntimeError):
                raise
            print(f'Subject index attempt {attempt}/{len(delays)}: {failure or error}',
                  file=sys.stderr, flush=True)
            if attempt == len(delays):
                if failure is not None and failure is not error:
                    raise failure from error
                raise


# Read from each course's separate "Course Outcome" page (cuscraper.OUTCOME_FIELDS).
OUTCOME_FIELDS = ('outcome', 'syllabus', 'required_readings', 'recommended_readings', 'assessments')
# Outcome pages change far less often than class schedules: each subject's are
# refreshed one day in this many, so a daily run reads about half the pages.
OUTCOME_PERIOD_DAYS = 7


def outcome_due(subject, day, period=OUTCOME_PERIOD_DAYS):
    """Whether `subject` refreshes its outcome pages on `day`; a stable weekly slot per subject."""
    return day.toordinal() % period == int(hashlib.sha256(subject.encode()).hexdigest(), 16) % period


def carry_outcomes(rows, baseline):
    """Give courses whose outcome page was skipped their last published outcome fields."""
    carried = 0
    for row in rows:
        previous = baseline.get(row['code'])
        if 'outcome' in row or previous is None:
            continue
        row.update({key: previous[key] for key in OUTCOME_FIELDS if key in previous})
        carried += 1
    return carried


class Pacer:
    """Space requests from every worker at least `interval` seconds apart."""

    def __init__(self, interval, clock=time.monotonic, sleep=time.sleep):
        self.interval = interval
        self.clock = clock
        self.sleep = sleep
        self.lock = threading.Lock()
        self.next_at = None

    def wait(self):
        if self.interval <= 0:
            return
        with self.lock:
            now = self.clock()
            start = now if self.next_at is None else max(now, self.next_at)
            self.next_at = start + self.interval
        if start > now:
            self.sleep(start - now)


def read_checkpoint(saved, expected_state, subject, earliest, now):
    if (not isinstance(saved, dict) or saved.get('subject') != subject or
            not isinstance(saved.get('courses'), list) or
            not all(saved.get(key) == value for key, value in expected_state.items())):
        return None
    try:
        checked_at = datetime.fromisoformat(saved['checkedAt'].replace('Z', '+00:00'))
        if earliest < checked_at <= now:
            return saved['courses'], checked_at
    except (AttributeError, KeyError, TypeError, ValueError):
        pass
    return None


def record_outage(s3, bucket, previous, previous_etag, failure, now=None):
    """Mark the live manifest so the app and health checks know why data is stale.

    Only metadata outside the content hash changes: the version, objects and
    `checkedAt` stay those of the last verified crawl.
    """
    now = iso(now or datetime.now(timezone.utc))
    prior = (previous or {}).get('source') or {}
    source = {'status': 'unavailable', 'reason': failure.reason,
              'since': prior['since'] if prior.get('status') == 'unavailable' and prior.get('since') else now,
              'lastAttemptAt': now}
    if previous:
        s3.put_object(Bucket=bucket, Key='published/manifest.json', Body=canonical({**previous, 'source': source}),
                      ContentType='application/json; charset=utf-8',
                      CacheControl='public,max-age=60,s-maxage=60', IfMatch=previous_etag)
    return source


def source_status(source, last_full_crawl, today=None):
    """Repository record of source health; changes at most once a day while it is down."""
    today = today or datetime.now(ZoneInfo('Asia/Hong_Kong')).date()
    status = {'status': source['status'] if source else 'available',
              'lastCheckedOn': today.isoformat(), 'lastFullCrawlAt': last_full_crawl}
    if source and source['status'] == 'unavailable':
        status.update(reason=source['reason'], since=source['since'])
    return status


def crawl(s3, bucket, data, work, run_id, current_term, previous, workers,
          request_interval=0.0, all_outcomes=False):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scraper'))
    from cuscraper import CourseScraper
    from requests.adapters import HTTPAdapter
    from urllib3.util.retry import Retry

    scraper_version = hashlib.sha256(
        Path(__file__).read_bytes() +
        (Path(__file__).resolve().parents[1] / 'scraper/cuscraper/__init__.py').read_bytes() +
        (Path(__file__).resolve().parents[1] / 'scraper/cuscraper/utils.py').read_bytes()
    ).hexdigest()
    class BoundedRetry(Retry):
        # Honour Retry-After, but never let one response stall a worker for long.
        def get_retry_after(self, response):
            seconds = super().get_retry_after(response)
            return None if seconds is None else min(seconds, 60)

    output = work / 'crawl/catalog'
    os.chdir(work)
    local = threading.local()
    pacer = Pacer(request_interval)

    def make_scraper(retries=2):
        cs = CourseScraper(current_term=current_term, merge_dir=str(data),
                           dirname=str(work / 'crawl'), timestamp='catalog')
        cs.log_file.close()
        cs.log_file = io.StringIO()
        cs.course_url = cs.course_url.replace('http://', 'https://')
        cs.request_errors = []
        request = cs.sess.request

        def timed_request(method, url, **kwargs):
            kwargs.setdefault('timeout', (10, 30))
            pacer.wait()
            try:
                response = request(method, url.replace('http://', 'https://'), **kwargs)
                if urlsplit(response.url).path.lower() == '/maintenance.html':
                    response.close()
                    raise UpstreamMaintenance()
                response.raise_for_status()
            except Exception as error:
                # The scraper swallows some request errors while reading course
                # details. Record them so a partly fetched subject is never saved.
                cs.request_errors.append(error)
                raise
            return response

        cs.sess.request = timed_request
        # Back off when the server says it is busy, honouring Retry-After. The
        # last response is returned, not raised, so outages still classify.
        cs.sess.mount('https://', HTTPAdapter(max_retries=BoundedRetry(
            total=retries, backoff_factor=1, allowed_methods=None, status_forcelist=(429, 502, 503, 504),
            respect_retry_after_header=True, raise_on_status=False)))
        captcha = cs.get_captcha

        def bounded_captcha(soup, manual=False):
            if manual or cs.auto_captcha_attempts >= 10:
                raise RuntimeError('Captcha retry limit exceeded')
            return captcha(soup, manual=False)

        cs.get_captcha = bounded_captcha
        return cs

    # The subject list doubles as a fast reachability probe: when the source is
    # down, give up within about a minute before touching checkpoints.
    coordinator = make_scraper(retries=0)
    with coordinator.sess:
        expected = load_subject_codes(coordinator.sess, coordinator.course_url)
    shutil.copytree(data / 'courses', output / 'courses', dirs_exist_ok=True)
    expected_state = {'schemaVersion': 2, 'scraperVersion': scraper_version,
                      'baselineVersion': previous['version'] if previous else None,
                      'baselineCheckedAt': previous['checkedAt'] if previous else None,
                      'currentTerm': current_term}
    started_at = datetime.now(timezone.utc)
    rotation_day = started_at.astimezone(ZoneInfo('Asia/Hong_Kong')).date()
    earliest = started_at - timedelta(hours=24)
    if previous:
        previous_checked = datetime.fromisoformat(previous['checkedAt'].replace('Z', '+00:00'))
        earliest = max(earliest, previous_checked)
    print(f'Using checkpoint group {run_id}', flush=True)
    done = 0
    lock = threading.Lock()
    outage = []
    partial = []
    outcomes = {'subjectsRefreshed': 0, 'coursesCarried': 0}

    def progress(message):
        nonlocal done
        with lock:
            done += 1
            print(f'{message} {done}/{len(expected)} subjects', file=sys.__stderr__, flush=True)

    def stop(failure):
        with lock:
            if not outage:
                outage.append(failure)
        return outage[0]

    def confirm_outage():
        # One slow course page is a crawler fault; a dead source is an outage.
        probe = make_scraper(retries=0)
        with probe.sess:
            try:
                load_subject_codes(probe.sess, probe.course_url, delays=(0, 15))
            except SourceUnavailable as failure:
                return failure
            except Exception:
                return None
        return None

    def subject(code):
        if outage:
            raise outage[0]
        key = f'checkpoints/{run_id}/{code}.json'
        path = output / 'courses' / (code + '.json')
        saved, _ = get_json(s3, bucket, key)
        checkpoint = read_checkpoint(saved, expected_state, code, earliest, started_at)
        if checkpoint is not None:
            rows, checked_at = checkpoint
            path.write_bytes(canonical(rows))
            progress('Resumed')
            return checked_at

        baseline_path = data / 'courses' / (code + '.json')
        baseline = ({row['code']: row for row in json.loads(baseline_path.read_text())}
                    if baseline_path.is_file() else {})
        # New courses, and courses never given outcome fields, always fetch the page.
        refresh_outcomes = all_outcomes or outcome_due(code, rotation_day)

        def fetch_outcome(course_id):
            return refresh_outcomes or 'outcome' not in baseline.get(course_id[len(code):], {})

        for attempt in range(3):
            if outage:
                raise outage[0]
            if not hasattr(local, 'scraper'):
                local.scraper = make_scraper()
            cs = local.scraper
            cs.fetch_outcome = fetch_outcome
            cs.auto_captcha_attempts = 0
            cs.log_file.seek(0)
            cs.log_file.truncate()
            cs.request_errors.clear()
            checked_at = datetime.now(timezone.utc)
            error = None
            try:
                cs.search_subject(code)
                errors = cs.log_file.getvalue()
                if 'Error parsing course section' in errors or 'Error parsing course info' in errors:
                    raise RuntimeError(f'Incomplete parsing for {code}: {errors[-1000:]}')
                rows = json.loads(path.read_text())
            except Exception as caught:
                error = caught
            # The scraper swallows request errors in course details, so a subject
            # can "succeed" with sections missing. Treat that as a failed attempt.
            swallowed = cs.request_errors[-1] if cs.request_errors and error is None else None
            if error is not None or swallowed is not None:
                cs.sess.close()
                del local.scraper
                cause = error or swallowed
                failure = source_failure(cause) or (
                    source_failure(cs.request_errors[-1]) if cs.request_errors else None)
                if isinstance(failure, UpstreamMaintenance):
                    raise stop(failure) from cause
                if attempt < 2:
                    continue
                confirmed = confirm_outage() if failure is not None else None
                if confirmed is not None:
                    raise stop(confirmed) from cause
                if error is not None:
                    raise error
                # The source is up and one page keeps failing: keep the previous
                # behaviour (save what was read) rather than block every update.
                with lock:
                    partial.append(code)
                print(f'Saved {code} after repeated request errors: {swallowed!r}'[:300],
                      file=sys.__stderr__, flush=True)

            carried = carry_outcomes(rows, baseline)
            if carried:
                path.write_bytes(canonical(rows))
            with lock:
                outcomes['coursesCarried'] += carried
                outcomes['subjectsRefreshed'] += refresh_outcomes
            s3.put_object(Bucket=bucket, Key=key,
                          Body=canonical({**expected_state, 'subject': code, 'courses': rows,
                                          'checkedAt': checked_at.isoformat()}),
                          ContentType='application/json')
            progress('Completed')
            return checked_at

    with open(work / 'crawl.log', 'w') as log, contextlib.redirect_stdout(log):
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(subject, code) for code in expected]
        # An outage explains every other failure in this run; report it first.
        if outage:
            raise outage[0]
        checked_at = min(future.result() for future in futures)
        coordinator.generate_stat()
    # Retain known faculty mappings when an official department was renamed.
    old = json.loads((data / 'derived/faculty_subjects.json').read_text())
    faculty_file = output / 'derived/faculty_subjects.json'
    faculties = json.loads(faculty_file.read_text())
    assigned = {code for codes in faculties.values() for code in codes}
    for faculty, codes in old.items():
        faculties.setdefault(faculty, []).extend(code for code in codes if code not in assigned)
        faculties[faculty] = sorted(set(faculties[faculty]))
    faculty_file.write_bytes(canonical(faculties))
    return output, len(expected), iso(checked_at), sorted(partial), outcomes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', type=Path, required=True)
    parser.add_argument('--bucket', required=True)
    parser.add_argument('--current-term')
    parser.add_argument('--run-id', default=datetime.now(timezone.utc).strftime('%Y-%m-%d'))
    # Two workers, at most about three requests a second: gentle on a public,
    # captcha-gated site, and still finishes a daily run in about an hour.
    parser.add_argument('--workers', type=int, default=2, choices=range(1, 7))
    parser.add_argument('--request-interval', type=float, default=0.3,
                        help='minimum seconds between requests across all workers')
    parser.add_argument('--all-outcomes', action='store_true',
                        help='refresh every course outcome page, not only today\'s rotation')
    parser.add_argument('--publish-only', action='store_true')
    args = parser.parse_args()
    if not re.fullmatch('[a-zA-Z0-9._-]{1,80}', args.run_id):
        parser.error('Invalid run ID')
    import boto3
    s3 = boto3.client('s3', region_name=os.environ.get('AWS_REGION', 'ap-southeast-1'))
    data = args.data_dir.resolve()
    previous, etag = get_json(s3, args.bucket, 'published/manifest.json')
    config_path = data / 'catalog-config.json'
    config = json.loads(config_path.read_text()) if config_path.exists() else {}
    if args.current_term:
        config['currentTerm'] = args.current_term
    previous_term = previous['currentTerm'] if previous else None
    current_term = config.get('currentTerm') or previous_term or select_term(data, config)[0]
    if args.publish_only:
        require_published_courses(data, previous)
    with tempfile.TemporaryDirectory(prefix='cutopia-catalog-') as temporary:
        work = Path(temporary)
        partial = []
        outcomes = None
        if args.publish_only:
            output, count = data, 0
            checked_at = previous['checkedAt'] if previous else None
        else:
            try:
                output, count, checked_at, partial, outcomes = crawl(
                    s3, args.bucket, data, work, args.run_id, current_term, previous, args.workers,
                    request_interval=args.request_interval, all_outcomes=args.all_outcomes)
            except SourceUnavailable as failure:
                # Skip validation and publication: users keep the last verified
                # snapshot, and the health check can tell why it is not newer.
                source = record_outage(s3, args.bucket, previous, etag, failure)
                status = source_status(source, previous['checkedAt'] if previous else None)
                (data / 'source-status.json').write_text(json.dumps(status, indent=2) + '\n')
                print(f'{failure}; kept the published snapshot. '
                      f'Cause: {failure.cause or failure.reason}', file=sys.stderr)
                print(json.dumps(status, indent=2))
                sys.exit(EXIT_SOURCE_UNAVAILABLE)
        current_term, selection_reason = select_term(output, config, previous_term)
        summary = validate(output, data, current_term, previous_term)
        update_availability(output, current_term)
        # A publish-only run did not contact the source, so it keeps any outage notice.
        source = previous.get('source') if args.publish_only and previous else None
        manifest, changed = publish(s3, args.bucket, output, current_term, previous, etag, checked_at, source)
        if output != data:
            for name in ('courses', 'derived', 'resources'):
                shutil.copytree(output / name, data / name, dirs_exist_ok=True)
        report = {**summary, 'subjectsChecked': count, 'version': manifest['version'],
                  'checkedAt': manifest['checkedAt'], 'changed': changed, 'runId': args.run_id,
                  'currentTerm': current_term, 'availableTerms': manifest['availableTerms'],
                  'termSelection': selection_reason, 'publicationMode': 'publish-only' if args.publish_only else 'full-crawl',
                  'subjectsWithRequestErrors': partial, 'outcomeRefresh': outcomes}
        (data / 'last-update.json').write_text(json.dumps(report, indent=2) + '\n')
        if not args.publish_only:
            status = source_status(None, manifest['checkedAt'])
            (data / 'source-status.json').write_text(json.dumps(status, indent=2) + '\n')
        print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
