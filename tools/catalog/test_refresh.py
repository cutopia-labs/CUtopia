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
                output, count, observed = run('recovery')

            self.assertEqual(checked, ['AAAA', 'BBBB', 'BBBB', 'CCCC'])
            self.assertEqual(count, 3)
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


if __name__ == '__main__':
    unittest.main()
