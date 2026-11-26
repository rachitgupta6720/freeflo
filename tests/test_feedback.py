"""Help & feedback reports (engine/feedback.py): the scrubber, the report,
the GitHub link length cap and the zip."""
import os
import shutil
import tempfile
import unittest
import zipfile
from urllib.parse import parse_qs, urlparse

import support  # noqa: F401  (puts the repo on sys.path)

from engine import feedback


HOME = '/Users/jane.doe'


class Scrub(unittest.TestCase):
    def s(self, text):
        return feedback.scrub(text, home=HOME)

    def test_home_paths(self):
        self.assertEqual(self.s('opened /Users/jane.doe/Library/Logs/freeflo'),
                         'opened ~/Library/Logs/freeflo')
        # Another account's folder (a path copied in from elsewhere) too.
        self.assertEqual(self.s('File "/Users/bob/x.py", line 3'), 'File "~/x.py", line 3')

    def test_emails(self):
        out = self.s('signed in as jane.doe+work@example.co.uk ok')
        self.assertNotIn('example', out)
        self.assertIn('<email>', out)

    def test_tokens_and_secrets(self):
        samples = [
            'Authorization: Bearer ya29.a0AfH6SMBxyzxyzxyzxyz',
            'refresh_token=1//0gAbCdEfGhIjKlMnOpQrStUv',
            '{"access_token": "ya29.abc.def-ghi", "expires_in": 3599}',
            "client_secret='GOCSPX-AbCdEfGhIjKlMnOp'",
            'key AIzaSyA1234567890abcdefghijklmnop',
            'posthog phc_abcdefghijklmnopqrstuvwxyz0123',
            'dsn https://abcdef0123456789@o123.ingest.sentry.io/42',
            'GET /token?code=4/0AbCdEf&state=xyz123 200',
            '123456-abcdef.apps.googleusercontent.com',
            'id 3f2a9c1e7b8d4f6a9c1e7b8d4f6a9c1e7b8d',
        ]
        leaks = ['a0AfH6SMB', '0gAbCdEf', 'abc.def-ghi', 'GOCSPX-AbCd', 'AIzaSyA1234',
                 'phc_abcdef', 'abcdef0123456789@', '4/0AbCdEf', 'xyz123',
                 '123456-abcdef', '3f2a9c1e7b8d4f6a9c1e']
        out = '\n'.join(self.s(x) for x in samples)
        for leak in leaks:
            self.assertNotIn(leak, out)
        self.assertIn('"expires_in": 3599', out)   # harmless values survive

    def test_text_fields(self):
        out = self.s('{"event": "final", "text": "my secret plan", "id": 3}')
        self.assertNotIn('secret plan', out)
        self.assertIn('"event": "final"', out)
        self.assertNotIn('hello there', self.s("partial='hello there'"))

    def test_ordinary_lines_untouched(self):
        line = ('2026-11-26 10:00:01 INFO [MainThread] freeflo: session 12 stop: '
                '1.25 s audio; drain 40.1 ms (en-IN)')
        self.assertEqual(self.s(line), line)

    def test_microphone_names(self):
        # Older helpers logged the device by name, often the owner's name.
        line = ('2026-11-26 10:00:01 INFO [helper] freeflo.speech: helper: '
                "mic live: Jane's AirPods @ 48000 Hz, 1 ch")
        out = self.s(line)
        self.assertNotIn('Jane', out)
        self.assertTrue(out.endswith('mic live: <device> @ 48000 Hz, 1 ch'), out)
        out = self.s('helper: fake mic live: /tmp/jane-take.wav, b.wav x1.00')
        self.assertNotIn('jane', out)
        self.assertTrue(out.endswith('fake mic live: <device> x1.00'), out)
        # The helper now logs only the kind; that is harmless and masked too.
        self.assertIn('mic live: <device> @ 16000 Hz',
                      self.s('mic live: bluetooth @ 16000 Hz, 1 ch'))
        self.assertEqual(self.s(self.s(line)), self.s(line))

    def test_idempotent_and_empty(self):
        once = self.s('jane@example.com in /Users/jane.doe token=abcdefgh12345')
        self.assertEqual(self.s(once), once)
        self.assertEqual(feedback.scrub(None), '')


class Report(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix='freeflo-fb-')
        self.log = os.path.join(self.dir, 'freeflo.log')
        with open(self.log + '.1', 'w') as f:
            f.write('old line 1\nold line 2\n')
        with open(self.log, 'w') as f:
            for i in range(30):
                f.write('line %d from %s/Library\n' % (i, HOME))
            f.write('signed in as jane@example.com\n')
        self.faults = os.path.join(self.dir, 'faults.log')
        with open(self.faults, 'w') as f:
            f.write('===== session =====\n')

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def build(self, kind='bug', text='It stopped typing', include_logs=True, **kw):
        return feedback.build_report(
            kind, text, contact='octocat', include_logs=include_logs,
            environment_rows=[('freeflo', '1.9.0'), ('macOS', '15.1'), ('Chip', 'Apple M2')],
            settings_rows=[('Languages', 'en-IN + hi-IN'), ('Sounds', 'off')],
            diagnostics='engine  : ready\nlast err: %s/x failed' % HOME,
            log_paths={'freeflo.log': self.log, 'faults.log': self.faults,
                       'missing.log': os.path.join(self.dir, 'nope.log')},
            home=HOME, **kw)

    def test_bug_with_logs(self):
        r = self.build()
        self.assertEqual(r['kind'], 'bug')
        self.assertEqual(r['label'], 'bug')
        self.assertEqual(r['title'], '[Bug] It stopped typing')
        self.assertTrue(r['with_logs'])
        self.assertEqual(sorted(r['logs']), ['faults.log', 'freeflo.log'])
        log = r['logs']['freeflo.log']
        self.assertIn('old line 2', log)              # topped up from .1
        self.assertNotIn('jane.doe', log)
        self.assertNotIn('jane@example.com', log)
        self.assertIn('~/Library', log)
        self.assertIn('~/x failed', r['diagnostics'])
        md = r['report_md']
        for part in ('It stopped typing', 'octocat', '**Chip:** Apple M2', 'en-IN + hi-IN',
                     'Attached as files: faults.log, freeflo.log'):
            self.assertIn(part, md)

    def test_tail_is_capped(self):
        r = self.build(tail_lines=5)
        self.assertEqual(len(r['logs']['freeflo.log'].splitlines()), 5)

    def test_logs_only_for_problems_and_when_asked(self):
        self.assertFalse(self.build(include_logs=False)['logs'])
        self.assertEqual(self.build(include_logs=False)['diagnostics'], '')
        for kind in ('feature', 'feedback'):
            r = self.build(kind=kind)
            self.assertFalse(r['with_logs'])
            self.assertFalse(r['logs'])
            self.assertNotIn('## Logs', r['report_md'])
        self.assertEqual(self.build(kind='feature')['label'], 'enhancement')
        self.assertEqual(self.build(kind='feedback')['label'], 'feedback')

    def test_kinds_and_titles(self):
        self.assertEqual(feedback.normalize_kind('Bug report'), 'bug')
        self.assertEqual(feedback.normalize_kind('idea'), 'feature')
        self.assertEqual(feedback.normalize_kind(None), 'feedback')
        self.assertEqual(feedback.make_title('feature', '\n\n  a  b \nc'), '[Feature] a b')
        self.assertEqual(feedback.make_title('feedback', ''), '[Feedback] Feedback')
        long = feedback.make_title('bug', 'x' * 200)
        self.assertLessEqual(len(long), 80)
        self.assertTrue(long.endswith('…'))

    def test_issue_link(self):
        r = self.build()
        url, body = feedback.issue_link(r, 'freeflo-report-1.zip',
                                        zip_dir='~/Library/Logs/freeflo/reports')
        self.assertTrue(url.startswith('https://github.com/rachitgupta6720/freeflo/issues/new?'))
        q = parse_qs(urlparse(url).query)
        # The issue form: its label applies for every reporter, and its
        # fields are filled by id (forms ignore `body`).
        self.assertEqual(q['template'], ['bug_report.yml'])
        self.assertEqual(q['labels'], ['bug'])
        self.assertEqual(q['title'], ['[Bug] It stopped typing'])
        self.assertNotIn('body', q)
        what = q['what-happened'][0]
        self.assertIn('It stopped typing', what)
        self.assertIn('drag `freeflo-report-1.zip`', what)
        self.assertIn('`~/Library/Logs/freeflo/reports`', what)
        self.assertIn('**Chip:** Apple M2', q['environment'][0])
        self.assertIn('line 29', q['logs'][0])
        self.assertEqual(q['contact'], ['octocat'])
        for v in q.values():
            self.assertNotIn('jane', v[0])
        self.assertIn('It stopped typing', body)
        self.assertIn('Recent log lines', body)
        self.assertNotIn('jane', body)

    def test_issue_forms_for_each_kind(self):
        root = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..',
                            '.github', 'ISSUE_TEMPLATE')
        for kind in ('bug', 'feature', 'feedback'):
            r = self.build(kind=kind)
            url, _ = feedback.issue_link(r)
            q = parse_qs(urlparse(url).query)
            template = feedback.KINDS[kind][3]
            self.assertEqual(q['template'], [template])
            with open(os.path.join(root, template), encoding='utf-8') as f:
                form = f.read()
            # Every prefilled field exists in that form.
            for field in q:
                if field not in ('template', 'title', 'labels'):
                    self.assertIn('id: %s\n' % field, form, (kind, field))
            if kind != 'bug':
                self.assertIn('It stopped typing', q['description'][0])

    def test_tail_reads_only_the_end(self):
        big = os.path.join(self.dir, 'big.log')
        with open(big, 'w') as f:
            for i in range(50000):
                f.write('%06d %s\n' % (i, 'x' * 40))
        with open(big + '.1', 'w') as f:
            f.write('rotated\n')
        text = feedback.read_tail(big, lines=10, max_chars=1000)
        self.assertEqual(text.splitlines()[-1].split()[0], '049999')
        self.assertNotIn('rotated', text)      # current file had enough
        self.assertLessEqual(len(text), 1000)
        short = feedback.read_tail(self.log, lines=1000)
        self.assertTrue(short.startswith('old line 1\n'))

    def test_issue_link_stays_under_the_cap(self):
        long_log = os.path.join(self.dir, 'big.log')
        with open(long_log, 'w') as f:
            for i in range(2000):
                f.write('%05d %s\n' % (i, 'detail ' * 30))
        r = feedback.build_report('bug', 'Описание проблемы ' * 400, include_logs=True,
                                  environment_rows=[('freeflo', '1')],
                                  settings_rows=[('k%d' % i, 'v' * 40) for i in range(40)],
                                  log_paths={'freeflo.log': long_log}, home=HOME)
        for cap in (7000, 3000, 1200):
            url, body = feedback.issue_link(r, 'x.zip', max_chars=cap)
            self.assertLessEqual(len(url), cap)
        # The full body (clipboard) keeps everything the link had to drop.
        full = feedback.full_body(r, 'x.zip')
        self.assertIn('Описание проблемы ' * 50, full)

    def test_short_report_is_not_trimmed(self):
        r = self.build(include_logs=False)
        url, body = feedback.issue_link(r)
        self.assertEqual(body, feedback.full_body(r))
        self.assertLess(len(url), feedback.MAX_URL_CHARS)

    def test_preview_shows_everything_shared(self):
        r = self.build()
        p = feedback.preview_text(r, 'freeflo-report-1.zip')
        self.assertIn('Title: [Bug] It stopped typing', p)
        self.assertIn('--- report.md ---', p)
        self.assertIn('--- logs/freeflo.log ---', p)
        self.assertIn('--- logs/faults.log ---', p)
        self.assertNotIn('report.md', feedback.preview_text(self.build(kind='feature')))

    def test_zip(self):
        r = self.build()
        out = os.path.join(self.dir, 'out')
        path = feedback.write_zip(r, out, name='freeflo-report-test.zip')
        self.assertEqual(path, os.path.join(out, 'freeflo-report-test.zip'))
        with zipfile.ZipFile(path) as z:
            self.assertEqual(sorted(z.namelist()),
                             ['logs/faults.log', 'logs/freeflo.log', 'report.md'])
            self.assertEqual(z.read('report.md').decode('utf-8'), r['report_md'])
            self.assertNotIn(b'jane', z.read('logs/freeflo.log'))
        self.assertFalse(os.path.exists(path + '.part'))

    def test_zip_falls_back_when_a_folder_cannot_be_written(self):
        r = self.build()
        blocked = os.path.join(self.dir, 'blocked')
        with open(blocked, 'w') as f:          # a file: no folder can go there
            f.write('x')
        old = os.environ.get('FREEFLO_REPORT_DIR')
        os.environ['FREEFLO_REPORT_DIR'] = os.path.join(blocked, 'reports')
        try:
            path = feedback.write_zip(r, name='freeflo-report-fallback.zip')
        finally:
            if old is None:
                os.environ.pop('FREEFLO_REPORT_DIR', None)
            else:
                os.environ['FREEFLO_REPORT_DIR'] = old
        try:
            self.assertEqual(os.path.dirname(path), tempfile.gettempdir())
            self.assertTrue(zipfile.is_zipfile(path))
        finally:
            os.remove(path)

    def test_default_report_folder_needs_no_permission(self):
        old = {k: os.environ.pop(k, None) for k in ('FREEFLO_REPORT_DIR', 'FREEFLO_DATA_DIR')}
        try:
            dirs = feedback.report_dirs()
        finally:
            for k, v in old.items():
                if v is not None:
                    os.environ[k] = v
        self.assertTrue(dirs[0].endswith(os.path.join('freeflo', 'reports')) or
                        dirs[0].endswith(os.path.join('logs', 'reports')), dirs)
        self.assertNotIn(os.path.join(os.path.expanduser('~'), 'Desktop'), dirs)
        self.assertEqual(dirs[-1], tempfile.gettempdir())

    def test_report_dir_follows_env(self):
        old = {k: os.environ.get(k) for k in ('FREEFLO_REPORT_DIR', 'FREEFLO_DATA_DIR')}
        try:
            os.environ['FREEFLO_REPORT_DIR'] = self.dir
            self.assertEqual(feedback.report_dir(), self.dir)
            del os.environ['FREEFLO_REPORT_DIR']
            os.environ['FREEFLO_DATA_DIR'] = self.dir
            self.assertEqual(feedback.report_dir(), os.path.join(self.dir, 'reports'))
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


if __name__ == '__main__':
    unittest.main()
