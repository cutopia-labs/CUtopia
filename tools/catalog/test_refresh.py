import hashlib
from datetime import date, datetime, timedelta, timezone
import importlib.util
import json
from io import BytesIO, StringIO
import os
from pathlib import Path
import tempfile
from types import ModuleType
import unittest
import sys
from unittest.mock import MagicMock, patch

spec = importlib.util.spec_from_file_location('catalog_refresh', Path(__file__).with_name('refresh.py'))
refresh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(refresh)


class MissingObject(Exception):
    response = {'ResponseMetadata': {'HTTPStatusCode': 404}}


class MemoryS3:
    class exceptions:
        NoSuchKey = MissingObject

    def __init__(self):
        self.objects = {}
        self.writes = []

    def head_object(self, Bucket, Key):
        if Key not in self.objects:
            raise MissingObject()
        return {}

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise MissingObject()
        body = self.objects[Key]
        return {'Body': BytesIO(body), 'ETag': hashlib.md5(body).hexdigest()}

    def put_object(self, Bucket, Key, Body, **kwargs):
        previous = self.objects.get(Key)
        if 'IfMatch' in kwargs:
            if previous is None or hashlib.md5(previous).hexdigest() != kwargs['IfMatch']:
                raise RuntimeError('Concurrent publication')
        if kwargs.get('IfNoneMatch') == '*' and previous is not None:
            raise RuntimeError('Concurrent publication')
        self.objects[Key] = Body
        self.writes.append(Key)


class SubjectIndexTests(unittest.TestCase):
    def setUp(self):
        self.session = MagicMock()
        self.url = 'https://example.test/catalog'

    def response(self, html):
        response = MagicMock()
        response.__enter__.return_value.text = html
        return response

    def test_retries_maintenance_until_the_full_subject_list_returns(self):
        codes = [f'T{chr(65 + n // 26)}{chr(65 + n % 26)}A' for n in range(100)]
        options = ''.join(f'<option value="{code}">{code}</option>' for code in codes)
        self.session.get.side_effect = [
            self.response('<title>System Maintenance</title>'),
            self.response(f'<select id="ddl_subject"><option value=""></option>{options}</select>'),
        ]
        with patch.object(refresh.time, 'sleep') as sleep:
            self.assertEqual(refresh.load_subject_codes(self.session, self.url), codes)
        sleep.assert_called_once_with(15)

    def test_fails_closed_when_the_subject_list_stays_incomplete(self):
        options = '<option value="TEST">TEST</option>' * 100
        self.session.get.return_value = self.response(
            f'<select id="ddl_subject"><option value=""></option>{options}</select>'
        )
        with patch.object(refresh.time, 'sleep'), self.assertRaisesRegex(RuntimeError, 'valid subject list'):
            refresh.load_subject_codes(self.session, self.url)
        self.assertEqual(self.session.get.call_count, 3)


    def subject_list(self):
        codes = [f'T{chr(65 + n // 26)}{chr(65 + n % 26)}A' for n in range(100)]
        options = ''.join(f'<option value="{code}">{code}</option>' for code in codes)
        return codes, self.response(f'<select id="ddl_subject"><option value=""></option>{options}</select>')

    def test_unreachable_source_becomes_an_outage_after_bounded_attempts(self):
        import requests
        self.session.get.side_effect = requests.ConnectTimeout('connect timeout=10')
        with patch.object(refresh.time, 'sleep') as sleep, \
                self.assertRaises(refresh.SourceUnavailable) as raised:
            refresh.load_subject_codes(self.session, self.url)
        self.assertEqual(raised.exception.reason, 'unreachable')
        self.assertEqual(raised.exception.cause, 'ConnectTimeout')
        self.assertEqual(self.session.get.call_count, 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [15, 30])

    def test_moved_page_fails_loudly_instead_of_waiting_for_recovery(self):
        import requests
        response = requests.Response()
        response.status_code = 404
        self.session.get.side_effect = requests.HTTPError(response=response)
        with patch.object(refresh.time, 'sleep'), self.assertRaises(requests.HTTPError):
            refresh.load_subject_codes(self.session, self.url)
        self.assertEqual(self.session.get.call_count, 1)

    def test_transient_server_error_is_retried(self):
        import requests
        response = requests.Response()
        response.status_code = 503
        codes, page = self.subject_list()
        self.session.get.side_effect = [requests.HTTPError(response=response), page]
        with patch.object(refresh.time, 'sleep'):
            self.assertEqual(refresh.load_subject_codes(self.session, self.url), codes)


class OutageTests(unittest.TestCase):
    """Crawls whose source fails part-way, driven by a fake scraper."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.data = self.root / 'data'
        (self.data / 'courses').mkdir(parents=True)
        (self.data / 'derived').mkdir()
        (self.data / 'derived' / 'faculty_subjects.json').write_text('{}')
        self.s3 = MemoryS3()
        self.behaviour = {}
        self.calls = []
        self.cwd = Path.cwd()
        self.search_path = sys.path[:]

    def tearDown(self):
        os.chdir(self.cwd)
        sys.path[:] = self.search_path
        self.temp.cleanup()

    def crawl(self, probe):
        test = self

        class Scraper:
            def __init__(self, dirname, timestamp, **kwargs):
                self.root = Path(dirname) / timestamp
                (self.root / 'courses').mkdir(parents=True, exist_ok=True)
                self.log_file = StringIO()
                self.sess = MagicMock()
                self.raw_request = self.sess.request
                self.raw_request.return_value = MagicMock(url='https://example.test/catalog')
                self.get_captcha = MagicMock()
                self.course_url = 'https://example.test/catalog'

            def search_subject(self, code):
                test.calls.append(code)
                action = test.behaviour.get(code)
                outcome = action(test.calls.count(code)) if action else None
                if isinstance(outcome, tuple):
                    # parse_course_detail logs request errors and carries on.
                    self.raw_request.side_effect = outcome[1]
                    try:
                        self.sess.request('POST', self.course_url)
                    except Exception:
                        pass
                    self.raw_request.side_effect = None
                elif outcome is not None:
                    raise outcome
                (self.root / 'courses' / f'{code}.json').write_text('[]')

            def generate_stat(self):
                (self.root / 'derived').mkdir(exist_ok=True)
                (self.root / 'derived' / 'faculty_subjects.json').write_text('{}')

        module = ModuleType('cuscraper')
        module.CourseScraper = Scraper

        def subject_codes(session, url, delays=(0, 15, 30)):
            return ['AAAA', 'BBBB', 'CCCC'] if delays == (0, 15, 30) else probe()

        work = self.root / f'work{len(self.calls)}-{len(self.s3.writes)}'
        work.mkdir()
        with patch.dict(sys.modules, {'cuscraper': module}), \
                patch.object(refresh, 'load_subject_codes', side_effect=subject_codes):
            return refresh.crawl(self.s3, 'catalog', self.data, work, 'group', '2026-27 Term 2', None, 1)

    @staticmethod
    def source_down():
        raise refresh.SourceUnavailable('unreachable')

    def test_source_dying_mid_crawl_is_an_outage_and_keeps_checkpoints(self):
        import requests
        self.behaviour['BBBB'] = lambda attempt: requests.ConnectionError('connection reset')
        with self.assertRaises(refresh.SourceUnavailable) as raised:
            self.crawl(probe=self.source_down)
        self.assertEqual(raised.exception.reason, 'unreachable')
        self.assertIn('checkpoints/group/AAAA.json', self.s3.objects)
        self.assertNotIn('checkpoints/group/BBBB.json', self.s3.objects)
        self.assertNotIn('CCCC', self.calls)
        self.assertEqual(self.calls.count('BBBB'), 3)

    def test_persistent_failure_with_a_live_source_is_a_crawler_fault(self):
        import requests
        self.behaviour['BBBB'] = lambda attempt: requests.ReadTimeout('read timeout=30')
        with self.assertRaises(requests.ReadTimeout):
            self.crawl(probe=lambda: ['AAAA', 'BBBB', 'CCCC'])

    def test_parser_fault_never_probes_or_hides_as_an_outage(self):
        self.behaviour['BBBB'] = lambda attempt: KeyError('missing column')
        probe = MagicMock()
        with self.assertRaises(KeyError):
            self.crawl(probe=probe)
        probe.assert_not_called()

    def test_maintenance_stops_without_retrying(self):
        self.behaviour['AAAA'] = lambda attempt: refresh.UpstreamMaintenance()
        with self.assertRaises(refresh.UpstreamMaintenance):
            self.crawl(probe=MagicMock())
        self.assertEqual(self.calls, ['AAAA'])

    def test_swallowed_request_error_retries_the_subject(self):
        import requests
        self.behaviour['BBBB'] = lambda attempt: ('swallow', requests.ConnectionError('dropped')) \
            if attempt == 1 else None
        _, count, _, partial, _ = self.crawl(probe=MagicMock())
        self.assertEqual((count, partial), (3, []))
        self.assertEqual(self.calls.count('BBBB'), 2)

    def test_swallowed_errors_during_an_outage_are_not_saved_as_partial_data(self):
        import requests
        self.behaviour['BBBB'] = lambda attempt: ('swallow', requests.ConnectTimeout('timed out'))
        with self.assertRaises(refresh.SourceUnavailable):
            self.crawl(probe=self.source_down)
        self.assertNotIn('checkpoints/group/BBBB.json', self.s3.objects)

    def test_one_failing_page_with_a_live_source_keeps_previous_behaviour(self):
        import requests
        self.behaviour['BBBB'] = lambda attempt: ('swallow', requests.ReadTimeout('slow page'))
        _, count, _, partial, _ = self.crawl(probe=lambda: ['AAAA', 'BBBB', 'CCCC'])
        self.assertEqual((count, partial), (3, ['BBBB']))


class OutageRecordTests(unittest.TestCase):
    def setUp(self):
        self.s3 = MemoryS3()
        self.previous = {'schemaVersion': 1, 'version': 'a' * 64, 'checkedAt': '2026-12-03T21:04:23.472Z',
                         'publishedAt': '2026-12-03T21:04:23.472Z', 'currentTerm': '2026-27 Term 2'}
        self.s3.objects['published/manifest.json'] = refresh.canonical(self.previous)

    def record(self, moment):
        previous, etag = refresh.get_json(self.s3, 'catalog', 'published/manifest.json')
        return refresh.record_outage(self.s3, 'catalog', previous, etag,
                                     refresh.SourceUnavailable('unreachable'), moment)

    def test_marks_live_manifest_without_touching_content_or_crawl_time(self):
        first = datetime(2026, 12, 20, 2, tzinfo=timezone.utc)
        self.record(first)
        source = self.record(first + timedelta(hours=6))
        manifest = json.loads(self.s3.objects['published/manifest.json'])
        self.assertEqual({k: manifest[k] for k in self.previous}, self.previous)
        self.assertEqual(manifest['source'], source)
        self.assertEqual(source, {'status': 'unavailable', 'reason': 'unreachable',
                                  'since': '2026-12-20T02:00:00.000Z',
                                  'lastAttemptAt': '2026-12-20T08:00:00.000Z'})

    def test_refuses_to_overwrite_a_concurrent_publication(self):
        previous, etag = refresh.get_json(self.s3, 'catalog', 'published/manifest.json')
        self.s3.objects['published/manifest.json'] = refresh.canonical({**self.previous, 'version': 'b' * 64})
        with self.assertRaisesRegex(RuntimeError, 'Concurrent'):
            refresh.record_outage(self.s3, 'catalog', previous, etag, refresh.SourceUnavailable('maintenance'))

    def test_repository_status_changes_at_most_daily(self):
        source = {'status': 'unavailable', 'reason': 'unreachable', 'since': '2026-12-20T02:00:00.000Z',
                  'lastAttemptAt': '2026-12-20T08:00:00.000Z'}
        later = {**source, 'lastAttemptAt': '2026-12-20T14:00:00.000Z'}
        day = date(2026, 12, 20)
        self.assertEqual(refresh.source_status(source, 'x', day), refresh.source_status(later, 'x', day))
        self.assertEqual(refresh.source_status(None, 'x', day),
                         {'status': 'available', 'lastCheckedOn': '2026-12-20', 'lastFullCrawlAt': 'x'})

    def test_main_skips_publication_and_exits_for_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            boto3 = ModuleType('boto3')
            boto3.client = lambda *args, **kwargs: self.s3
            argv = ['refresh.py', '--data-dir', str(data), '--bucket', 'catalog', '--run-id', 'group']
            cwd = Path.cwd()
            try:
                with patch.dict(sys.modules, {'boto3': boto3}), patch.object(sys, 'argv', argv), \
                        patch.object(refresh, 'crawl', side_effect=refresh.SourceUnavailable('unreachable')), \
                        self.assertRaises(SystemExit) as exited:
                    refresh.main()
            finally:
                os.chdir(cwd)
            self.assertEqual(exited.exception.code, refresh.EXIT_SOURCE_UNAVAILABLE)
            self.assertFalse((data / 'last-update.json').exists())
            status = json.loads((data / 'source-status.json').read_text())
            self.assertEqual((status['status'], status['reason'], status['lastFullCrawlAt']),
                             ('unavailable', 'unreachable', self.previous['checkedAt']))
        manifest = json.loads(self.s3.objects['published/manifest.json'])
        self.assertEqual(manifest['version'], self.previous['version'])
        self.assertEqual(manifest['source']['status'], 'unavailable')

    def test_full_crawl_clears_the_notice_but_publish_only_keeps_it(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__('shutil').rmtree(root))
        for name in ('courses', 'resources', 'derived'):
            (root / name).mkdir()
        files = {
            'courses/TEST.json': [{'code': '1000', 'title': 'Test course'}],
            'resources/course_list.json': {'TEST': [{'c': 'TEST1000'}]},
            'resources/instructors.json': [],
            'derived/faculty_subjects.json': {'Science': ['TEST']},
            'derived/subject_course_names.json': {'TEST': ['1000']},
        }
        for name, value in files.items():
            (root / name).write_text(json.dumps(value))
        s3 = MemoryS3()
        notice = {'status': 'unavailable', 'reason': 'unreachable'}
        kept, _ = refresh.publish(s3, 'catalog', root, '2026-27 Term 2', None, None, source=notice)
        self.assertEqual(kept['source'], notice)
        etag = hashlib.md5(s3.objects['published/manifest.json']).hexdigest()
        cleared, _ = refresh.publish(s3, 'catalog', root, '2026-27 Term 2', kept, etag)
        self.assertNotIn('source', cleared)


class CheckpointTests(unittest.TestCase):
    def test_rejects_stale_future_and_mismatched_checkpoints(self):
        now = datetime(2026, 12, 5, 16, tzinfo=timezone.utc)
        earliest = now - timedelta(hours=24)
        state = {'schemaVersion': 2, 'baselineCheckedAt': '2026-12-04T16:00:00Z'}
        checked = now - timedelta(hours=6)
        saved = {**state, 'subject': 'TEST', 'courses': [], 'checkedAt': checked.isoformat()}
        self.assertEqual(refresh.read_checkpoint(saved, state, 'TEST', earliest, now), ([], checked))

        for invalid in (
            {'checkedAt': earliest.isoformat()}, {'checkedAt': (now + timedelta(hours=1)).isoformat()},
            {'checkedAt': '2026-12-05T10:00:00'}, {'checkedAt': None},
            {'subject': 'OTHER'}, {'baselineCheckedAt': '2026-12-05T00:00:00Z'},
        ):
            with self.subTest(invalid=invalid):
                self.assertIsNone(refresh.read_checkpoint({**saved, **invalid}, state, 'TEST', earliest, now))

    def test_resumes_completed_subjects_after_maintenance(self):
        checked = []
        maintenance = True

        class Scraper:
            def __init__(self, dirname, timestamp, **kwargs):
                self.root = Path(dirname) / timestamp
                (self.root / 'courses').mkdir(parents=True, exist_ok=True)
                self.log_file = StringIO()
                self.sess = MagicMock()
                self.get_captcha = MagicMock()
                self.course_url = 'https://example.test/catalog'

            def search_subject(self, code):
                checked.append(code)
                if maintenance and code == 'BBBB':
                    raise refresh.UpstreamMaintenance()
                (self.root / 'courses' / f'{code}.json').write_text('[]')

            def generate_stat(self):
                (self.root / 'derived').mkdir()
                (self.root / 'derived' / 'faculty_subjects.json').write_text('{}')

        scraper_module = ModuleType('cuscraper')
        scraper_module.CourseScraper = Scraper
        s3 = MemoryS3()
        cwd = Path.cwd()
        search_path = sys.path[:]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / 'data'
            (data / 'courses').mkdir(parents=True)
            (data / 'derived').mkdir()
            (data / 'derived' / 'faculty_subjects.json').write_text('{}')

            def run(name):
                work = root / name
                work.mkdir()
                try:
                    return refresh.crawl(
                        s3, 'catalog', data, work, 'scheduled-date', '2026-27 Term 2', None, 1)
                finally:
                    os.chdir(cwd)
                    sys.path[:] = search_path

            with patch.dict(sys.modules, {'cuscraper': scraper_module}), patch.object(
                refresh, 'load_subject_codes', return_value=['AAAA', 'BBBB', 'CCCC']
            ):
                with self.assertRaises(refresh.UpstreamMaintenance):
                    run('first')
                key = 'checkpoints/scheduled-date/AAAA.json'
                first = json.loads(s3.objects[key])['checkedAt']
                self.assertEqual(s3.writes, [key])
                self.assertEqual(checked, ['AAAA', 'BBBB'])

                maintenance = False
                output, count, observed, partial, _ = run('recovery')

            self.assertEqual(checked, ['AAAA', 'BBBB', 'BBBB', 'CCCC'])
            self.assertEqual(count, 3)
            self.assertEqual(partial, [])
            self.assertTrue((output / 'courses' / 'AAAA.json').is_file())
            oldest = datetime.fromisoformat(first).isoformat(timespec='milliseconds').replace('+00:00', 'Z')
            self.assertEqual(observed, oldest)


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.s3 = MemoryS3()
        for name in ('courses', 'resources', 'derived'):
            (self.root / name).mkdir()
        files = {
            'courses/TEST.json': [{'code': '1000', 'title': 'Test course'}],
            'resources/course_list.json': {'TEST': [{'c': 'TEST1000', 't': 'Test course'}]},
            'resources/instructors.json': [],
            'derived/faculty_subjects.json': {'Science': ['TEST']},
            'derived/subject_course_names.json': {'TEST': ['1000']},
        }
        for name, value in files.items():
            (self.root / name).write_text(json.dumps(value))

    def tearDown(self):
        self.temp.cleanup()

    def test_location_quality_keeps_official_placeholders_and_multiple_venues(self):
        term = '2026-27 Term 2'
        courses = {'TEST1000': {'terms': {term: {
            'LEC': {'locations': ['Room 1', 'Room 2', 'TBA']},
            'LAB': {'locations': ['No Room Required']},
        }}}}
        self.assertEqual(refresh.venue_quality(courses, term), {
            'meetings': 4, 'namedLocation': 2, 'toBeAnnounced': 1,
            'noRoomRequired': 1, 'multiLocationSections': 1,
        })
        for bad in ('', None, 'undefined', '<html>error</html>'):
            courses['TEST1000']['terms'][term]['LAB']['locations'] = [bad]
            with self.assertRaisesRegex(ValueError, 'Malformed meeting location'):
                refresh.venue_quality(courses, term)

    def test_promotes_only_after_all_immutable_objects_exist(self):
        manifest, changed = refresh.publish(self.s3, 'catalog', self.root, '2026-27 Term 1', None, None)
        self.assertTrue(changed)
        self.assertEqual(self.s3.writes[-1], 'published/manifest.json')
        for key in [*manifest['subjects'].values(), *manifest['resources'].values()]:
            self.assertIn('published/' + key, self.s3.objects)

    def test_unchanged_data_does_not_create_new_objects_or_change_version(self):
        before, _ = refresh.publish(self.s3, 'catalog', self.root, '2026-27 Term 1', None, None)
        etag = hashlib.md5(self.s3.objects['published/manifest.json']).hexdigest()
        count = len(self.s3.objects)
        after, changed = refresh.publish(self.s3, 'catalog', self.root, '2026-27 Term 1', before, etag)
        self.assertFalse(changed)
        self.assertEqual(before['version'], after['version'])
        self.assertEqual(before['publishedAt'], after['publishedAt'])
        self.assertEqual(count, len(self.s3.objects))

    def test_rejects_stale_publisher_without_replacing_live_manifest(self):
        before, _ = refresh.publish(self.s3, 'catalog', self.root, '2026-27 Term 1', None, None)
        current = self.s3.objects['published/manifest.json']
        with self.assertRaisesRegex(RuntimeError, 'Concurrent'):
            refresh.publish(self.s3, 'catalog', self.root, '2026-27 Term 1', before, 'stale')
        self.assertEqual(self.s3.objects['published/manifest.json'], current)

    def test_reselecting_default_preserves_actual_crawl_timestamp(self):
        before, _ = refresh.publish(self.s3, 'catalog', self.root, '2026-27 Term 1', None, None)
        etag = hashlib.md5(self.s3.objects['published/manifest.json']).hexdigest()
        after, _ = refresh.publish(self.s3, 'catalog', self.root, '2026-27 Term 2', before, etag,
                                   checked_at=before['checkedAt'])
        self.assertEqual(after['checkedAt'], before['checkedAt'])
        self.assertEqual(after['currentTerm'], '2026-27 Term 2')

    def test_publish_only_refuses_an_outdated_data_checkout(self):
        before, _ = refresh.publish(self.s3, 'catalog', self.root, '2026-27 Term 1', None, None)
        refresh.require_published_courses(self.root, before)
        (self.root / 'courses/TEST.json').write_text(json.dumps([{'code': '1000', 'title': 'Stale data'}]))
        with self.assertRaisesRegex(ValueError, 'currently published'):
            refresh.require_published_courses(self.root, before)

    def test_validates_indexes_and_refuses_data_loss(self):
        self.assertEqual(refresh.validate(self.root, self.root, '2026-27 Term 1')['courses'], 1)
        (self.root / 'derived/subject_course_names.json').write_text('{}')
        with self.assertRaisesRegex(ValueError, 'Course ID index'):
            refresh.validate(self.root, self.root, '2026-27 Term 1')


class PlanningTermTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / 'courses').mkdir()
        self.first = '2026-27 Term 1'
        self.second = '2026-27 Term 2'

    def tearDown(self):
        self.temp.cleanup()

    def dataset(self, terms):
        section = {'S1': {'days': [], 'startTimes': [], 'endTimes': [], 'locations': [], 'instructors': []}}
        for n in range(30):
            subject = f'T{chr(65 + n // 26)}{chr(65 + n % 26)}A'
            rows = [{'code': f'{i:04d}', 'title': 'Course',
                     'terms': {term: section for term, limit in terms.items() if i * 30 + n < limit}}
                    for i in range(40)]
            (self.root / 'courses' / f'{subject}.json').write_text(json.dumps(rows))

    def choose(self, day, config=None, previous=None):
        return refresh.select_term(self.root, config or {}, previous or self.first, date.fromisoformat(day))[0]

    def test_november_uses_second_term_without_selecting_programme_or_future_terms(self):
        self.dataset({self.first: 600, self.second: 600, '2026-27 Term 4': 600,
                      '2026-27 Winter': 600, '2027-28 Term 1': 1200})
        self.assertEqual(self.choose('2026-11-05'), self.second)

    def test_first_term_registration_does_not_jump_to_preloaded_second_term(self):
        self.dataset({self.first: 600, self.second: 600})
        self.assertEqual(self.choose('2026-09-10'), self.first)

    def test_second_term_add_drop_does_not_jump_to_summer_or_four_term_programmes(self):
        self.dataset({self.first: 600, self.second: 600, '2026-27 Summer Session': 600,
                      '2026-27 Term 3': 600, '2026-27 Term 4': 600})
        self.assertEqual(self.choose('2027-01-24', previous=self.second), self.second)

    def test_new_academic_year_waits_for_first_term_planning_window(self):
        next_first = '2027-28 Term 1'
        self.dataset({self.first: 600, self.second: 600, next_first: 600})
        self.assertEqual(self.choose('2027-06-30', previous=self.second), self.second)
        self.assertEqual(self.choose('2027-07-01', previous=self.second), next_first)

    def test_official_release_override_delays_automatic_switch(self):
        self.dataset({self.first: 600, self.second: 600})
        config = {'termNotBefore': {self.second: '2026-11-04'}}
        self.assertEqual(self.choose('2026-11-03', config), self.first)
        self.assertEqual(self.choose('2026-11-04', config), self.second)

    def test_sparse_schedule_retains_existing_default(self):
        self.dataset({self.first: 600, self.second: 100})
        self.assertEqual(self.choose('2026-11-05'), self.first)

    def test_bootstrap_cannot_bypass_the_official_release_floor(self):
        self.dataset({self.first: 600, self.second: 600})
        selected, _ = refresh.select_term(
            self.root, {'termNotBefore': {self.second: '2026-11-04'}},
            today=date(2026, 11, 3))
        self.assertEqual(selected, self.first)

    def test_bootstrap_rejects_sparse_data_instead_of_inventing_a_default(self):
        self.dataset({self.first: 100, self.second: 100})
        with self.assertRaisesRegex(ValueError, 'No sufficiently published'):
            refresh.select_term(self.root, {}, today=date(2026, 11, 5))

    def test_partial_schedule_fails_relative_coverage_threshold(self):
        self.dataset({self.first: 1200, self.second: 800})
        self.assertEqual(self.choose('2026-11-05'), self.first)

    def test_term_picker_keeps_previous_regular_term_and_default_first(self):
        self.dataset({self.first: 600, self.second: 600, '2026-27 Winter': 600,
                      '2026-27 Summer Session': 100})
        self.assertEqual(refresh.available_terms(self.root, self.second),
                         [self.second, self.first, '2026-27 Summer Session'])

    def test_search_availability_follows_the_selected_default(self):
        self.dataset({self.first: 600, self.second: 500})
        (self.root / 'resources').mkdir()
        listing = {'TEST': [{'c': 'TAAA0000'}, {'c': 'TBDA0039', 'o': 1}]}
        path = self.root / 'resources/course_list.json'
        path.write_text(json.dumps(listing))
        refresh.update_availability(self.root, self.second)
        rows = json.loads(path.read_text())['TEST']
        self.assertEqual(rows[0]['o'], 1)
        self.assertNotIn('o', rows[1])


class CrawlLoadTests(unittest.TestCase):
    """Daily runs read every schedule but only a weekly share of outcome pages."""

    def test_each_subject_refreshes_outcomes_exactly_once_a_week(self):
        subjects = ['ACCT', 'CSCI', 'ENGG', 'MATH', 'UGFH', 'ZZZZ']
        for start in (date(2026, 12, 20), date(2027, 1, 11)):
            week = [start + timedelta(days=offset) for offset in range(7)]
            for subject in subjects:
                with self.subTest(subject=subject, start=start):
                    self.assertEqual(sum(refresh.outcome_due(subject, day) for day in week), 1)

    def test_skipped_outcome_pages_keep_published_values(self):
        baseline = {'1000': {'code': '1000', 'outcome': 'old', 'syllabus': 'S', 'assessments': {'Exam': '100'}},
                    '2000': {'code': '2000', 'outcome': 'kept'}}
        rows = [{'code': '1000', 'title': 'Skipped', 'terms': {}},
                {'code': '2000', 'title': 'Fetched', 'outcome': 'new'},
                {'code': '3000', 'title': 'Not published before'}]
        self.assertEqual(refresh.carry_outcomes(rows, baseline), 1)
        self.assertEqual(rows[0], {'code': '1000', 'title': 'Skipped', 'terms': {},
                                   'outcome': 'old', 'syllabus': 'S', 'assessments': {'Exam': '100'}})
        self.assertEqual(rows[1]['outcome'], 'new')
        self.assertNotIn('outcome', rows[2])

    def test_pacer_spaces_requests_from_all_workers(self):
        now = [100.0]
        slept = []

        def sleep(seconds):
            slept.append(round(seconds, 3))
            now[0] += seconds

        pacer = refresh.Pacer(0.3, clock=lambda: now[0], sleep=sleep)
        for _ in range(3):
            pacer.wait()
        now[0] += 5
        pacer.wait()
        self.assertEqual(slept, [0.3, 0.3])
        refresh.Pacer(0, clock=MagicMock(side_effect=AssertionError), sleep=sleep).wait()

    def crawl(self, baseline, all_outcomes=False, due=False):
        fetched = []

        class Scraper:
            def __init__(self, dirname, timestamp, **kwargs):
                self.root = Path(dirname) / timestamp
                (self.root / 'courses').mkdir(parents=True, exist_ok=True)
                self.log_file = StringIO()
                self.sess = MagicMock()
                self.get_captcha = MagicMock()
                self.course_url = 'https://example.test/catalog'

            def search_subject(self, code):
                rows = []
                for number in ('1000', '2000'):
                    row = {'code': number, 'title': f'Course {number}', 'terms': {'2026-27 Term 2': {}}}
                    if self.fetch_outcome(code + number):
                        fetched.append(code + number)
                        row.update(outcome='new', syllabus='new')
                    rows.append(row)
                (self.root / 'courses' / f'{code}.json').write_text(json.dumps(rows))

            def generate_stat(self):
                (self.root / 'derived').mkdir(exist_ok=True)
                (self.root / 'derived' / 'faculty_subjects.json').write_text('{}')

        module = ModuleType('cuscraper')
        module.CourseScraper = Scraper
        cwd, search_path = Path.cwd(), sys.path[:]
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / 'data'
            (data / 'courses').mkdir(parents=True)
            (data / 'derived').mkdir()
            (data / 'derived' / 'faculty_subjects.json').write_text('{}')
            (data / 'courses' / 'AAAA.json').write_text(json.dumps(baseline))
            (Path(tmp) / 'work').mkdir()
            s3 = MemoryS3()
            try:
                with patch.dict(sys.modules, {'cuscraper': module}), \
                        patch.object(refresh, 'load_subject_codes', return_value=['AAAA']), \
                        patch.object(refresh, 'outcome_due', return_value=due):
                    output, _, _, _, stats = refresh.crawl(
                        s3, 'catalog', data, Path(tmp) / 'work', 'group', '2026-27 Term 2', None, 1,
                        all_outcomes=all_outcomes)
                rows = json.loads((output / 'courses' / 'AAAA.json').read_text())
                saved = json.loads(s3.objects['checkpoints/group/AAAA.json'])['courses']
            finally:
                os.chdir(cwd)
                sys.path[:] = search_path
        return fetched, rows, saved, stats

    def test_off_day_reads_schedules_but_reuses_outcome_pages(self):
        baseline = [{'code': '1000', 'title': 'Course 1000', 'outcome': 'old', 'syllabus': 'old'}]
        fetched, rows, saved, stats = self.crawl(baseline)
        # 2000 is new, so its outcome page is fetched even on an off day.
        self.assertEqual(fetched, ['AAAA2000'])
        self.assertEqual([(row['code'], row['outcome'], 'terms' in row) for row in rows],
                         [('1000', 'old', True), ('2000', 'new', True)])
        self.assertEqual(saved, rows)
        self.assertEqual(stats, {'subjectsRefreshed': 0, 'coursesCarried': 1})

    def test_rotation_day_and_manual_override_refresh_every_outcome_page(self):
        baseline = [{'code': '1000', 'title': 'Course 1000', 'outcome': 'old', 'syllabus': 'old'}]
        for options in ({'due': True}, {'all_outcomes': True}):
            with self.subTest(**options):
                fetched, rows, _, stats = self.crawl(baseline, **options)
                self.assertEqual(fetched, ['AAAA1000', 'AAAA2000'])
                self.assertEqual([row['outcome'] for row in rows], ['new', 'new'])
                self.assertEqual(stats, {'subjectsRefreshed': 1, 'coursesCarried': 0})


@unittest.skipUnless(importlib.util.find_spec('ddddocr'), 'needs the scraper requirements')
class ScraperOutcomeHookTests(unittest.TestCase):
    PAGE = """<html><body>
      <span id="uc_course_lbl_acad_career">Undergraduate</span><span id="uc_course_lbl_units">3</span>
      <span id="uc_course_lbl_grading_basis">Graded</span><span id="uc_course_lbl_component">LEC</span>
      <span id="uc_course_lbl_campus">Main</span><span id="uc_course_lbl_acad_group">ENF</span>
      <span id="uc_course_lbl_crse_descrlong">About</span>
      <select id="uc_course_ddl_class_term"><option value="2290" selected>2026-27 Term 2</option></select>
      <input id="__VIEWSTATEFIELDCOUNT" value="1"/><input id="__EVENTVALIDATION" value="e"/>
      <input id="__VIEWSTATEGENERATOR" value="g"/><input id="__VIEWSTATE" value="v"/>
      <input id="hf_course_offer_nbr" value="1"/><input id="hf_course_id" value="2"/>
    </body></html>"""

    def test_skipped_outcome_page_is_not_requested_and_leaves_fields_out(self):
        cwd, search_path = Path.cwd(), sys.path[:]
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scraper'))
        with tempfile.TemporaryDirectory() as tmp:
            os.chdir(tmp)
            try:
                from cuscraper import CourseScraper, OUTCOME_FIELDS
                scraper = CourseScraper(merge_dir=tmp, timestamp='test')
                scraper.sess = MagicMock()
                scraper.fetch_outcome = lambda course_id: course_id != 'TEST1000'
                detail = scraper.parse_course_detail(self.PAGE, 'TEST1000')
                scraper.sess.post.assert_not_called()
                self.assertEqual(detail['units'], '3')
                self.assertFalse(set(OUTCOME_FIELDS) & set(detail))
                self.assertEqual(set(OUTCOME_FIELDS), set(refresh.OUTCOME_FIELDS))
                scraper.parse_course_detail(self.PAGE, 'TEST2000')
                self.assertIn('btn_course_outcome', scraper.sess.post.call_args.kwargs['data'])
                scraper.log_file.close()
            finally:
                os.chdir(cwd)
                sys.path[:] = search_path


if __name__ == '__main__':
    unittest.main()
