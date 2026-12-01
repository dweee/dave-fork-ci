"""Blocked-sync issue reporting: dedup, closing, bounding, and token isolation."""
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'bin'))
import sync_report as sr

REPO = 'owner/fork'
SHA_A, SHA_B, SHA_C = 'a' * 40, 'b' * 40, 'c' * 40
F1, F2, F9 = '1' * 64, '2' * 64, '9' * 64
CTX = {'run_id': '100', 'base': SHA_A, 'fingerprint': F1, 'upstream': {'branch': SHA_B}}
FAILURE = [{'step': 'prepare: merge upstream into fork', 'message': 'Merging upstream conflicts in 1 path(s)',
            'paths': ['src/main.rs'], 'lines': ['CONFLICT (content): Merge conflict in src/main.rs'], 'deterministic': True}]


class FakeForge:
    """Just enough of the issues API, with a log of every call."""
    def __init__(self):
        self.issues, self.comments, self.labels, self.calls = {}, [], [], []
        # What GraphQL reports about the last edit of the issue body: never edited by default.
        self.last_edit = {'lastEditedAt': None, 'editor': None}

    def __call__(self, method, endpoint, payload=None):
        self.calls.append((method, endpoint))
        prefix = 'repos/' + REPO
        if method == 'POST' and endpoint == 'graphql':
            return {'data': {'repository': {'issue': dict(self.last_edit)}}}
        if method == 'GET' and endpoint.startswith(prefix + '/issues?'):
            return [dict(i, number=n) for n, i in sorted(self.issues.items()) if i['state'] == 'open']
        if method == 'POST' and endpoint == prefix + '/labels':
            self.labels.append(payload)
            return {}
        if method == 'POST' and endpoint == prefix + '/issues':
            number = len(self.issues) + 1
            self.issues[number] = dict(payload, state='open', user={'login': sr.DEFAULT_AUTHOR})
            return {'number': number}
        match = re.fullmatch(re.escape(prefix) + r'/issues/(\d+)(/comments)?', endpoint)
        if match and method == 'POST' and match.group(2):
            self.comments.append((int(match.group(1)), payload['body']))
            return {}
        if match and method == 'PATCH':
            self.issues[int(match.group(1))].update(payload)
            return {}
        raise AssertionError('unexpected call ' + method + ' ' + endpoint)

    @property
    def writes(self):
        return [c for c in self.calls if c[0] != 'GET' and c[1] != 'graphql']

    def open_issues(self):
        return [i for i in self.issues.values() if i['state'] == 'open']


class IssueLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.forge = FakeForge()

    def fail(self, ctx=CTX, stamp='2026-12-01T06:00:00Z', failures=FAILURE):
        sr.upsert_failure(self.forge, REPO, ctx, failures, 'https://github.com/owner/fork/actions/runs/' + ctx['run_id'], stamp)

    def test_first_failure_opens_one_labelled_issue_with_the_required_details(self):
        self.fail()
        (issue,) = self.forge.open_issues()
        self.assertEqual(issue['labels'], [sr.LABEL])
        self.assertEqual(self.forge.labels[0]['name'], sr.LABEL)
        body = issue['body']
        for expected in ['merge upstream into fork', 'src/main.rs', SHA_A[:12], SHA_B[:12], '/actions/runs/100',
                         '2026-12-01T06:00:00Z', 'Failed attempts | 1', 'CONFLICT (content)']:
            self.assertIn(expected, body)
        marker = sr.decode_marker(body)
        self.assertEqual((marker['attempts'], marker['fingerprint'], marker['first_seen']),
                         (1, F1, '2026-12-01T06:00:00Z'))
        self.assertEqual(body.count('<!--'), 1)

    def test_repeat_failure_updates_the_same_issue_and_counts_attempts(self):
        self.fail()
        self.fail(dict(CTX, run_id='101'), stamp='2026-12-01T12:00:00Z')
        (issue,) = self.forge.open_issues()
        marker = sr.decode_marker(issue['body'])
        self.assertEqual((marker['attempts'], marker['first_seen'], marker['last_run']),
                         (2, '2026-12-01T06:00:00Z', '101'))
        self.assertEqual(len(self.forge.issues), 1)
        self.assertEqual(self.forge.comments, [])  # same inputs: no comment

    def test_a_different_failure_signature_adds_one_comment(self):
        self.fail()
        self.fail(dict(CTX, run_id='102', fingerprint=F2, base=SHA_C))
        self.assertEqual(len(self.forge.comments), 1)
        self.assertIn('attempt 2', self.forge.comments[0][1])
        self.assertEqual(len(self.forge.issues), 1)

    def test_an_unlabelled_or_markerless_issue_is_never_adopted(self):
        self.forge.issues[1] = {'state': 'open', 'body': 'a human wrote this', 'labels': [sr.LABEL]}
        self.fail()
        self.assertEqual(len(self.forge.issues), 2)
        self.assertEqual(self.forge.issues[1]['body'], 'a human wrote this')

    def test_pull_requests_in_the_listing_are_ignored(self):
        self.fail()
        issue = next(iter(self.forge.issues.values()))
        self.forge.issues[9] = dict(issue, pull_request={}, state='open')
        issue['state'] = 'closed'
        self.assertEqual(sr.find_issue(self.forge, REPO), (None, None))

    def test_marker_survives_dashes_and_angle_brackets(self):
        text = sr.encode_marker({'a': 'x-->y--<z>', 'n': 2})
        self.assertEqual(text.count('--'), 2)  # only the comment delimiters
        self.assertEqual(sr.decode_marker('before\n' + text + '\nafter'), {'a': 'x-->y--<z>', 'n': 2})

    def test_success_closes_the_issue_once_with_a_comment(self):
        self.fail()
        sr.close_resolved(self.forge, REPO, 'https://run', CTX)
        self.assertEqual(self.forge.open_issues(), [])
        self.assertEqual(self.forge.issues[1]['state_reason'], 'completed')
        self.assertIn('succeeded again', self.forge.comments[0][1])
        before = len(self.forge.writes)
        sr.close_resolved(self.forge, REPO, 'https://run', CTX)
        self.assertEqual(len(self.forge.writes), before)

    def test_no_issue_means_a_successful_sync_writes_nothing(self):
        sr.close_resolved(self.forge, REPO, 'https://run', CTX)
        self.assertEqual(self.forge.writes, [])


STAMP = '2026-12-01T12:00:00Z'


class UnchangedTests(unittest.TestCase):
    def setUp(self):
        self.forge = FakeForge()
        sr.upsert_failure(self.forge, REPO, CTX, FAILURE, 'https://run/100', '2026-12-01T06:00:00Z')

    def test_same_fingerprint_is_recognised_with_the_failed_run(self):
        marker = sr.unchanged_attempt(self.forge, REPO, F1, 'schedule', STAMP)
        self.assertEqual(marker['last_run'], '100')

    def test_other_fingerprint_empty_fingerprint_and_manual_runs_retry(self):
        self.assertIsNone(sr.unchanged_attempt(self.forge, REPO, F2, 'schedule', STAMP))
        self.assertIsNone(sr.unchanged_attempt(self.forge, REPO, '', 'schedule', STAMP))
        self.assertIsNone(sr.unchanged_attempt(self.forge, REPO, F1, 'workflow_dispatch', STAMP))

    def test_touch_updates_only_last_checked_and_posts_no_comment(self):
        sr.touch_checked(self.forge, REPO, 'https://run/101', '2026-12-01T12:00:00Z',
                         {'number': 1, 'body_sha256': sr.body_digest(self.forge.issues[1]['body'])})
        after = self.forge.issues[1]['body']
        self.assertIn('Last checked | 2026-12-01T12:00:00Z', after)
        self.assertEqual(sr.decode_marker(after)['last_checked'], '2026-12-01T12:00:00Z')
        marker = sr.decode_marker(after)
        self.assertEqual((marker['attempts'], marker['first_seen'], marker['last_run']), (1, '2026-12-01T06:00:00Z', '100'))
        self.assertEqual(self.forge.comments, [])


def needs(**jobs):
    base = {j: {'result': 'skipped', 'outputs': {}} for j in sr.JOBS}
    base.update(jobs)
    return json.dumps(base)


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.forge = FakeForge()
        self.env = {'GITHUB_REPOSITORY': REPO, 'GITHUB_RUN_ID': '200', 'GH_TOKEN': 'job-token-value'}

    def run_report(self, **jobs):
        sr.report(self.forge, dict(self.env, NEEDS_JSON=needs(**jobs)), '2026-12-01T18:00:00Z')

    def blocked(self, **extra):
        failure = {'step': 'prepare: merge upstream into fork', 'message': 'conflict in x', 'paths': ['x'],
                   'base': SHA_A, 'fingerprint': F9, 'upstream': {'branch': SHA_B}, 'transient': False, 'deterministic': True} | extra
        return {'result': 'failure', 'outputs': {'failure': json.dumps(failure)}}

    def test_blocked_prepare_opens_an_issue_with_revisions_from_the_failure_record(self):
        self.run_report(prepare=self.blocked())
        (issue,) = self.forge.open_issues()
        marker = sr.decode_marker(issue['body'])
        self.assertEqual((marker['base'], marker['fingerprint'], marker['upstream']), (SHA_A, F9, {'branch': SHA_B}))
        self.assertIn('/actions/runs/200', issue['body'])

    def test_transient_prepare_failure_opens_nothing(self):
        self.run_report(prepare=self.blocked(transient=True))
        self.assertEqual(self.forge.writes, [])

    def test_build_failure_uses_the_untrusted_artifact_excerpt(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory) / 'fork-failure-x86_64-linux-abc'
            folder.mkdir()
            (folder / 'failure.json').write_text(json.dumps({
                'step': 'build', 'system': 'x86_64-linux',
                'lines': ['\x1b[31merror: build of foo failed\x1b[0m', 'token=hunter2hunter2']}))
            other = Path(directory) / 'fork-failure-evil'
            other.mkdir()
            (other / 'failure.json').write_text(json.dumps({'step': '<script>', 'lines': ['ignored']}))
            self.env['FAILURE_DIR'] = directory
            ok = {'result': 'success', 'outputs': {'base': SHA_A, 'fingerprint': '3' * 64, 'upstream': json.dumps({'branch': SHA_B})}}
            self.run_report(prepare=ok, build={'result': 'failure', 'outputs': {}}, cache={'result': 'failure', 'outputs': {}})
        (issue,) = self.forge.open_issues()
        self.assertIn('Package build and fork checks', issue['body'])
        self.assertIn('error: build of foo failed', issue['body'])
        self.assertNotIn('\x1b', issue['body'])
        self.assertNotIn('hunter2', issue['body'])
        self.assertNotIn('ignored', issue['body'])
        self.assertNotIn('Cache publication', issue['body'])

    def test_unchanged_since_failed_attempt_touches_without_comment_or_new_issue(self):
        self.run_report(prepare=self.blocked())
        outputs = {'unchanged': json.dumps({'run': '200', 'number': 1, 'body_sha256': sr.body_digest(self.forge.issues[1]['body'])}),
                   'fingerprint': F9}
        sr.report(self.forge, dict(self.env, GITHUB_RUN_ID='201',
                                   NEEDS_JSON=needs(prepare={'result': 'success', 'outputs': outputs})), '2026-12-02T00:00:00Z')
        (issue,) = self.forge.open_issues()
        marker = sr.decode_marker(issue['body'])
        self.assertEqual((marker['attempts'], marker['last_checked']), (1, '2026-12-02T00:00:00Z'))
        self.assertEqual(self.forge.comments, [])

    def test_clean_run_closes_the_open_issue(self):
        self.run_report(prepare=self.blocked())
        done = {'result': 'success', 'outputs': {}}
        self.run_report(prepare=done, build=done, cache=done, gate=done, promote=done)
        self.assertEqual(self.forge.open_issues(), [])

    def test_nothing_to_do_run_also_closes_a_stale_issue(self):
        self.run_report(prepare=self.blocked())
        self.run_report(prepare={'result': 'success', 'outputs': {'changed': 'false'}})
        self.assertEqual(self.forge.open_issues(), [])

    def test_skipped_or_cancelled_runs_leave_the_issue_alone(self):
        self.run_report(prepare=self.blocked())
        before = len(self.forge.writes)
        self.run_report(prepare={'result': 'skipped', 'outputs': {}})
        self.run_report(prepare={'result': 'success', 'outputs': {}}, build={'result': 'cancelled', 'outputs': {}})
        self.assertEqual(len(self.forge.writes), before)
        self.assertEqual(len(self.forge.open_issues()), 1)

    def test_failed_gate_is_reported_with_its_message(self):
        ok = {'result': 'success', 'outputs': {'base': SHA_A, 'fingerprint': '4' * 64}}
        gate = {'result': 'failure', 'outputs': {'failure': json.dumps({'step': 'gate: dispatch and wait', 'message': 'Check workflow pr-checks.yml concluded failure on candidate abc'})}}
        self.run_report(prepare=ok, build=ok, gate=gate)
        self.assertIn('concluded failure', self.forge.open_issues()[0]['body'])


class SanitizeTests(unittest.TestCase):
    def test_ansi_and_control_characters_are_stripped(self):
        lines = sr.sanitize_lines('\x1b[1;31mred\x1b[0m\x1b]0;title\x07 ok\x00\x08 x\r\n')
        self.assertEqual(lines, ['red ok x'])

    def test_credentials_are_redacted(self):
        samples = ['ghp_' + 'A1' * 20, 'github_pat_' + 'B2' * 20, 'Authorization: Bearer abcdef123456',
                   'x-access-token:ghs_' + 'c' * 36, 'https://user:s3cret@github.com/o/r', 'API_KEY=abc123xyz',
                   'AKIA' + 'A' * 16, 'eyJhbGciOiJI.eyJzdWIiOiIx.c2ln',
                   '-----BEGIN PRIVATE KEY-----\nMIIEvQ\n-----END PRIVATE KEY-----']
        out = '\n'.join(sr.sanitize_lines('\n'.join('line ' + s for s in samples)))
        for secret in ['A1A1A1', 'B2B2', 'abcdef123456', 'ghs_', 's3cret', 'abc123xyz', 'AKIAAAAA', 'c2ln', 'MIIEvQ']:
            self.assertNotIn(secret, out)
        self.assertIn(sr.REDACTED, out)

    def test_known_runtime_tokens_are_removed_wherever_they_appear(self):
        self.assertEqual(sr.sanitize_lines('weird opaque-job-token-123 here', secrets=['opaque-job-token-123']),
                         ['weird [redacted] here'])

    def test_output_is_bounded_and_keeps_the_tail(self):
        text = '\n'.join('line %d' % i for i in range(500))
        lines = sr.sanitize_lines(text)
        self.assertEqual(len(lines), sr.MAX_LINES)
        self.assertEqual(lines[-1], 'line 499')
        long = sr.sanitize_lines('x' * 10000)
        self.assertLessEqual(len(long[0]), sr.MAX_LINE)
        wide = sr.sanitize_lines('\n'.join('y' * 290 for _ in range(40)))
        self.assertLessEqual(sum(len(line) + 1 for line in wide), sr.MAX_CHARS)

    def test_text_cannot_break_out_of_the_code_block_marker_or_mention_users(self):
        out = sr.sanitize_line('<!-- fork-ci:x --> @maintainer')
        self.assertNotIn('<!--', out)
        self.assertNotIn('-->', out)
        self.assertNotIn('@m', out)

    def test_clean_failure_bounds_paths_message_and_lines(self):
        failure = sr.clean_failure({'step': 's' * 500, 'message': 'm\n' * 500, 'paths': ['p'] * 100,
                                    'lines': ['l'] * 500})
        self.assertLessEqual(len(failure['paths']), sr.MAX_PATHS)
        self.assertLessEqual(len(failure['step']), 120)
        self.assertLessEqual(len(failure['message']), 600)
        self.assertLessEqual(len(failure['lines']), sr.MAX_LINES)

    def test_record_failure_writes_only_sanitized_tail_of_the_failing_log(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'build.log').write_text('\n'.join(['noise'] * 100 + ['\x1b[31merror: boom\x1b[0m', 'GH_TOKEN=abcdefgh1234']))
            (root / 'scan.log').write_text('scan output')
            out = root / 'failure.json'
            args = type('A', (), {'build_outcome': 'failure', 'system': 'x86_64-linux', 'scan_log': str(root / 'scan.log'),
                                  'build_log': str(root / 'build.log'), 'output': str(out)})
            sr.record_failure(args)
            record = json.loads(out.read_text())
        self.assertEqual(record['step'], 'build')
        self.assertEqual(record['lines'][-2], 'error: boom')
        self.assertNotIn('abcdefgh1234', json.dumps(record))
        self.assertLessEqual(len(record['lines']), sr.MAX_LINES)


class TrustTests(unittest.TestCase):
    def setUp(self):
        self.forge = FakeForge()
        sr.upsert_failure(self.forge, REPO, CTX, FAILURE, 'https://run/100', '2026-12-01T06:00:00Z')

    def impersonate(self, **changes):
        issue = self.forge.issues[1]
        if 'login' in changes:
            issue['user'] = {'login': changes['login']}
        if 'marker' in changes:
            issue['body'] = sr.encode_marker(changes['marker']) + '\nedited'

    def marker(self, **changes):
        return dict(sr.decode_marker(self.forge.issues[1]['body']), **changes)

    def test_issue_from_another_author_is_ignored_everywhere(self):
        self.impersonate(login='some-contributor')
        self.assertEqual(sr.find_issue(self.forge, REPO), (None, None))
        self.assertIsNone(sr.unchanged_attempt(self.forge, REPO, F1, 'schedule', '2026-12-01T07:00:00Z'))
        before = len(self.forge.writes)
        sr.close_resolved(self.forge, REPO, 'https://run', CTX)
        sr.touch_checked(self.forge, REPO, 'https://run', STAMP, {'number': 1, 'body_sha256': sr.body_digest(self.forge.issues[1]['body'])})
        self.assertEqual(len(self.forge.writes), before)
        self.assertEqual(self.forge.issues[1]['state'], 'open')

    def test_a_failure_opens_our_own_issue_beside_a_foreign_one(self):
        self.impersonate(login='some-contributor')
        sr.upsert_failure(self.forge, REPO, CTX, FAILURE, 'https://run/101', STAMP)
        self.assertEqual(len(self.forge.issues), 2)
        self.assertEqual(self.forge.issues[2]['user']['login'], sr.DEFAULT_AUTHOR)

    def test_the_trusted_author_is_configurable(self):
        self.impersonate(login='fork-ci-bot')
        self.assertEqual(sr.find_issue(self.forge, REPO), (None, None))
        self.assertEqual(sr.trusted_author({'FORK_CI_ISSUE_AUTHOR': 'fork-ci-bot'}), 'fork-ci-bot')
        self.assertEqual(sr.find_issue(self.forge, REPO, 'fork-ci-bot')[0]['number'], 1)

    def test_markers_are_validated_strictly(self):
        good = self.marker()
        self.assertIsNotNone(sr.valid_marker(good))
        bad = [dict(good, extra=1), dict(good, version=2), dict(good, attempts=True), dict(good, attempts='3'),
               dict(good, attempts=0), dict(good, fingerprint='xyz'), dict(good, base='A' * 40),
               dict(good, base='a' * 39), dict(good, upstream={'branch': 'nothex'}),
               dict(good, upstream={'other': SHA_A}), dict(good, upstream=[SHA_A]),
               dict(good, first_seen='yesterday'), dict(good, last_attempt_at=7),
               dict(good, deterministic='yes'), dict(good, last_run='run-1'), dict(good, last_run=100)]
        bad += [{k: v for k, v in good.items() if k != 'deterministic'}, []]
        for marker in bad:
            with self.subTest(marker=marker):
                self.assertIsNone(sr.valid_marker(marker))
        self.impersonate(marker=dict(good, fingerprint='not-a-digest'))
        self.assertEqual(sr.find_issue(self.forge, REPO), (None, None))


class RenderingTests(unittest.TestCase):
    def outside_fences(self, body):
        out, fence = [], None
        for line in body.splitlines():
            if fence is None:
                match = re.match(r'(`{3,})text$', line)
                if match:
                    fence = match.group(1)
                else:
                    out.append(line)
            elif line == fence:
                fence = None
        self.assertIsNone(fence, 'unterminated fence')
        return '\n'.join(out)

    def render(self, **failure):
        marker = {'version': 1, 'fingerprint': F1, 'attempts': 1, 'first_seen': STAMP, 'last_checked': STAMP,
                  'last_attempt_at': STAMP, 'deterministic': True, 'base': SHA_A, 'upstream': {'branch': SHA_B}}
        record = sr.clean_failure(dict({'step': 'prepare: merge upstream into fork', 'message': 'x'}, **failure))
        return sr.render_body(marker, [record], REPO, 'https://run')

    def test_a_filename_with_backticks_cannot_escape_or_render_a_link(self):
        evil = 'a`[click](https://evil.example/x)`b.txt'
        body = self.render(paths=[evil], message='Merging upstream conflicts in ' + ascii(evil))
        outside = self.outside_fences(body)
        self.assertNotIn('evil.example', outside)
        self.assertIn(evil, body)
        self.assertNotIn('click', outside)

    def test_the_fence_is_longer_than_any_backtick_run_in_the_content(self):
        for run in (3, 4, 9):
            tick = '`' * run
            block = sr.fenced(['x' + tick + 'y', 'safe'])
            fence = re.match(r'(`+)text', block).group(1)
            self.assertGreater(len(fence), run)
            self.assertTrue(block.endswith('\n' + fence))
            body = self.render(lines=['out ' + tick + ' [x](https://evil.example)'])
            self.assertNotIn('evil.example', self.outside_fences(body))

    def test_step_names_and_markup_outside_fences_are_literal(self):
        body = self.render(step='[x](https://evil.example) <b>|', message='m')
        outside = self.outside_fences(body)
        self.assertNotIn('](https://evil.example', outside)
        self.assertNotIn('<b>', outside)

    def test_quoted_and_query_credentials_are_redacted(self):
        samples = ['{"password": "opaque#value with space"}', "{'client_secret': 'q w e r t y'}",
                   'password: hunter22hunter', 'DB_PASSWORD=plainsecret1', '"auth": "abcdefg"',
                   'url https://h/p?access_token=querysecret1&page=2', 'GET /x?sig=abc123&y=1',
                   'X-Amz-Signature=awssig12345', '  "api_key" : "k-1234567890"']
        out = '\n'.join(sr.sanitize_lines('\n'.join(samples)))
        for leaked in ['opaque', 'q w e', 'hunter22', 'plainsecret1', 'abcdefg', 'querysecret1', 'abc123',
                       'awssig12345', 'k-1234567890']:
            self.assertNotIn(leaked, out)
        self.assertIn('page=2', out)
        self.assertEqual(sr.sanitize_lines(out), sr.sanitize_lines('\n'.join(sr.sanitize_lines(out))))

    def test_hostile_long_lines_redact_quickly(self):
        import time
        start = time.time()
        sr.sanitize_lines('token' * 20000 + '\n' + 'a' * 200000)
        self.assertLess(time.time() - start, 2)


class RetryPolicyTests(unittest.TestCase):
    def issue(self, deterministic, stamp='2026-12-01T06:00:00Z'):
        forge = FakeForge()
        failure = [dict(FAILURE[0], deterministic=deterministic)]
        sr.upsert_failure(forge, REPO, CTX, failure, 'https://run/100', stamp)
        return forge

    def skip(self, forge, now):
        return sr.unchanged_attempt(forge, REPO, F1, 'schedule', now)

    def test_only_deterministic_failures_are_skipped(self):
        self.assertIsNotNone(self.skip(self.issue(True), '2026-12-01T12:00:00Z'))
        self.assertIsNone(self.skip(self.issue(False), '2026-12-01T12:00:00Z'))

    def test_the_skip_expires_after_24_hours_even_when_checked_since(self):
        forge = self.issue(True)
        self.assertIsNotNone(self.skip(forge, '2026-12-02T05:59:59Z'))
        # Refreshing last-checked never extends the window; only a real attempt does.
        sr.touch_checked(forge, REPO, 'run', '2026-12-02T05:00:00Z',
                         {'number': 1, 'body_sha256': sr.body_digest(forge.issues[1]['body'])})
        self.assertIsNone(self.skip(forge, '2026-12-02T06:00:00Z'))

    def test_the_controller_revision_and_inputs_change_the_fingerprint(self):
        state = {'branch': SHA_B}
        one = sr.fingerprint(SHA_A, state, json.dumps({'tool-revision': SHA_A}))
        two = sr.fingerprint(SHA_A, state, json.dumps({'tool-revision': SHA_B}))
        three = sr.fingerprint(SHA_A, state, json.dumps({'tool-revision': SHA_A, 'cache': False}))
        self.assertEqual(len({one, two, three, sr.fingerprint(SHA_A, state)}), 4)
        self.assertEqual(one, sr.fingerprint(SHA_A, state, json.dumps({'tool-revision': SHA_A})))

    def run_build(self, lines, **env):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory) / 'fork-failure-x'
            folder.mkdir()
            (folder / 'failure.json').write_text(json.dumps({'step': 'build', 'system': 'x86_64-linux', 'lines': lines}))
            forge = FakeForge()
            needs_json = needs(prepare={'result': 'success', 'outputs': {'base': SHA_A, 'fingerprint': F1}},
                               build={'result': 'failure', 'outputs': {}})
            sr.report(forge, {'GITHUB_REPOSITORY': REPO, 'GITHUB_RUN_ID': '9', 'NEEDS_JSON': needs_json,
                              'FAILURE_DIR': directory}, STAMP)
        return sr.decode_marker(forge.open_issues()[0]['body'])

    def test_build_failures_need_positive_evidence_to_be_deterministic(self):
        positive = [['error[E0308]: mismatched types'], ['error: could not compile `foo` due to 2 previous errors'],
                    ['test result: FAILED. 3 passed; 1 failed'], ["thread 'x' panicked at src/lib.rs:3"],
                    ['FAILURE: Build failed with an exception.', 'Execution failed: Compilation failed; see output'],
                    ['src/a.c:10:5: error: expected identifier'],
                    ['error: builder for foo.drv failed with exit code 1', 'error[E0425]: cannot find value']]
        for lines in positive:
            with self.subTest(lines=lines):
                self.assertTrue(self.run_build(lines)['deterministic'])

    def test_empty_unrecognised_or_infrastructure_output_is_never_deterministic(self):
        quiet = [[], ['error: builder for foo.drv failed with exit code 1'], ['something went wrong'],
                 ['error[E0308]: mismatched types', 'error: unable to download https://cache/x'],
                 ['could not compile foo', 'Connection timed out'],
                 ['error: HTTP error 503'], ['fatal: No space left on device']]
        for lines in quiet:
            with self.subTest(lines=lines):
                self.assertFalse(self.run_build(lines)['deterministic'])

    def test_a_timeout_pushed_out_of_the_tail_does_not_make_the_failure_deterministic(self):
        # The timeout and the earlier compiler error both fall outside the bounded tail.
        lines = ['error[E0308]: mismatched types', 'Connection timed out'] + ['cleanup %d' % i for i in range(200)]
        self.assertFalse(self.run_build(lines)['deterministic'])

    def test_scan_failures_need_a_reported_leak(self):
        self.assertTrue(sr.deterministic_failure('scan', ['WRN leaks found: 2']))
        self.assertFalse(sr.deterministic_failure('scan', []))
        self.assertFalse(sr.deterministic_failure('scan', ['error: could not run gitleaks']))
        self.assertFalse(sr.deterministic_failure('unknown', ['error[E0308]']))

    def test_cache_gate_and_missing_excerpts_are_never_skipped(self):
        forge = FakeForge()
        ok = {'result': 'success', 'outputs': {'base': SHA_A, 'fingerprint': F1}}
        sr.report(forge, {'GITHUB_REPOSITORY': REPO, 'GITHUB_RUN_ID': '9',
                          'NEEDS_JSON': needs(prepare=ok, build=ok, cache={'result': 'failure', 'outputs': {}})}, STAMP)
        self.assertFalse(sr.decode_marker(forge.open_issues()[0]['body'])['deterministic'])

    def test_conflicts_from_prepare_are_deterministic_and_unclassified_prepare_failures_are_not(self):
        for flag, expected in [(True, True), (False, False)]:
            forge = FakeForge()
            failure = {'step': 'prepare: merge', 'message': 'm', 'deterministic': flag, 'fingerprint': F1, 'base': SHA_A}
            sr.report(forge, {'GITHUB_REPOSITORY': REPO, 'GITHUB_RUN_ID': '9', 'NEEDS_JSON': needs(
                prepare={'result': 'failure', 'outputs': {'failure': json.dumps(failure)}})}, STAMP)
            self.assertEqual(sr.decode_marker(forge.open_issues()[0]['body'])['deterministic'], expected)


class RedactionWindowTests(unittest.TestCase):
    def test_unterminated_quoted_secret_is_redacted_to_the_end_of_the_line(self):
        value = ' '.join('word%d' % i for i in range(600))  # far past 300 characters, with spaces
        for line in ['{"password": "' + value, '{"client_secret": "' + value + '\nnext line']:
            out = '\n'.join(sr.sanitize_lines(line))
            with self.subTest(line=line[:30]):
                self.assertNotIn('word0', out)
                self.assertNotIn('word1 ', out)
                self.assertNotIn('word599', out)

    def test_a_long_terminated_quoted_secret_is_fully_redacted(self):
        value = ' '.join('part%d' % i for i in range(1000))  # longer than the old 2000-character cut
        out = '\n'.join(sr.sanitize_lines('{"password": "' + value + '", "ok": 1}'))
        self.assertNotIn('part', out)

    def test_yaml_doubled_apostrophes_do_not_leak_the_suffix(self):
        for line in ["password: 'it''s a secret value' # c", "api_key: 'a''b''c d'", "token: 'x'''"]:
            out = '\n'.join(sr.sanitize_lines(line))
            with self.subTest(line=line):
                for leaked in ['secret value', 's a', "b''c", 'c d']:
                    self.assertNotIn(leaked, out)
                self.assertIn(sr.REDACTED, out)

    def test_only_the_displayed_line_is_shortened_after_redaction(self):
        lines = sr.sanitize_lines('"password": "' + 'z' * 5000 + '"')
        self.assertEqual(lines, ['"password": [redacted]'])


class MarkerFreshnessAndEditorTests(unittest.TestCase):
    def setUp(self):
        self.forge = FakeForge()
        sr.upsert_failure(self.forge, REPO, CTX, FAILURE, 'https://run/100', '2026-12-01T06:00:00Z')
        self.now = '2026-12-01T07:00:00Z'

    def marker(self, **changes):
        return dict(sr.decode_marker(self.forge.issues[1]['body']), **changes)

    def skip(self):
        return sr.unchanged_attempt(self.forge, REPO, F1, 'schedule', self.now)

    def test_invalid_calendar_and_future_timestamps_are_rejected(self):
        good = self.marker()
        for key in ('first_seen', 'last_checked', 'last_attempt_at'):
            for bad in ['2026-13-45T25:61:61Z', '2026-02-30T00:00:00Z', '2099-01-01T00:00:00Z', '2026-12-01T07:06:00Z']:
                with self.subTest(key=key, bad=bad):
                    self.assertIsNone(sr.valid_marker(dict(good, **{key: bad}), self.now))
        self.assertIsNotNone(sr.valid_marker(dict(good, last_checked='2026-12-01T07:04:00Z'), self.now))

    def test_a_malformed_or_future_marker_means_no_marker_not_an_error_or_a_longer_skip(self):
        for bad in ['2026-13-45T25:61:61Z', '2099-01-01T00:00:00Z']:
            self.forge.issues[1]['body'] = sr.encode_marker(self.marker(last_attempt_at=bad))
            self.assertIsNone(self.skip())
            self.assertEqual(sr.find_issue(self.forge, REPO, stamp=self.now), (None, None))

    def test_skip_needs_an_untouched_body_or_the_bot_as_last_editor(self):
        self.assertIsNotNone(self.skip())
        self.forge.last_edit = {'lastEditedAt': '2026-12-01T06:30:00Z', 'editor': {'login': sr.DEFAULT_AUTHOR}}
        self.assertIsNotNone(self.skip())
        for edit in [{'lastEditedAt': '2026-12-01T06:30:00Z', 'editor': {'login': 'moderator'}},
                     {'lastEditedAt': '2026-12-01T06:30:00Z', 'editor': None},
                     {'lastEditedAt': None, 'editor': {'login': 'moderator'}}]:
            with self.subTest(edit=edit):
                self.forge.last_edit = edit
                self.assertIsNone(self.skip())

    def test_an_unverifiable_editor_means_no_skip_but_updates_and_closing_still_work(self):
        answers = {'errors': {'errors': [{'message': 'denied'}], 'data': None}, 'none': None, 'garbage': {'data': 5}}
        for failure in ['errors', 'none', 'garbage', 'raise']:
            class Forge(FakeForge):
                def __call__(inner, method, endpoint, payload=None):
                    if endpoint == 'graphql':
                        if failure == 'raise':
                            raise RuntimeError('boom')
                        return answers[failure]
                    return FakeForge.__call__(inner, method, endpoint, payload)
            forge = Forge()
            sr.upsert_failure(forge, REPO, CTX, FAILURE, 'https://run/100', '2026-12-01T06:00:00Z')
            with self.subTest(failure=failure):
                self.assertIsNone(sr.unchanged_attempt(forge, REPO, F1, 'schedule', self.now))
                sr.upsert_failure(forge, REPO, CTX, FAILURE, 'https://run/101', '2026-12-01T06:30:00Z')
                self.assertEqual(sr.decode_marker(forge.issues[1]['body'])['attempts'], 2)
                sr.close_resolved(forge, REPO, 'https://run/102', CTX, self.now)
                self.assertEqual(forge.issues[1]['state'], 'closed')

    def test_the_editor_query_asks_for_the_last_edit_fields(self):
        self.skip()
        self.assertIn(('POST', 'graphql'), self.forge.calls)
        self.assertIn('lastEditedAt editor{login}', sr.EDITOR_QUERY)

class AcceptedBodyTests(unittest.TestCase):
    def setUp(self):
        self.forge = FakeForge()
        sr.upsert_failure(self.forge, REPO, CTX, FAILURE, 'https://run/100', '2026-12-01T06:00:00Z')
        body = self.forge.issues[1]['body']
        self.accepted = {'number': 1, 'body_sha256': sr.body_digest(body)}

    def patches(self):
        return [c for c in self.forge.writes if c[0] == 'PATCH']

    def touch(self, accepted):
        sr.touch_checked(self.forge, REPO, 'run', '2026-12-01T12:00:00Z', accepted)

    def test_the_accepted_body_is_refreshed(self):
        self.touch(self.accepted)
        self.assertEqual(len(self.patches()), 1)
        self.assertEqual(sr.decode_marker(self.forge.issues[1]['body'])['last_checked'], '2026-12-01T12:00:00Z')

    def test_a_human_edit_between_jobs_is_never_republished_as_bot_authored(self):
        self.forge.issues[1]['body'] += '\nhuman edit'
        self.touch(self.accepted)
        self.assertEqual(self.patches(), [])
        self.assertIn('human edit', self.forge.issues[1]['body'])

    def test_a_refresh_needs_the_accepted_number_digest_and_a_verified_editor(self):
        for accepted in [None, {}, {'number': 1}, {'number': 2, 'body_sha256': self.accepted['body_sha256']},
                         {'number': 1, 'body_sha256': 'f' * 64}]:
            with self.subTest(accepted=accepted):
                self.touch(accepted)
        self.forge.last_edit = {'lastEditedAt': '2026-12-01T09:00:00Z', 'editor': {'login': 'moderator'}}
        self.touch(self.accepted)
        self.assertEqual(self.patches(), [])

    def test_line_ending_normalisation_does_not_change_the_digest(self):
        self.assertEqual(sr.body_digest('a\r\nb'), sr.body_digest('a\nb'))


class HeaderRedactionTests(unittest.TestCase):
    def test_quoted_authorization_values_are_redacted_whole(self):
        samples = ['Authorization: "Bearer a b c"', '"authorization": "Basic x y"', "authorization: 'Bearer it''s s e c r e t'",
                   'Authorization: "Bearer a b c', "'Authorization' = 'Token one two three' tail", 'Authorization: Bearer abc123456 trailing']
        for line in samples:
            out = '\n'.join(sr.sanitize_lines(line))
            with self.subTest(line=line):
                for leaked in [' a b', 'b c', 'x y', 'one two', 'three', 's e c', 'abc123456', 'Basic x', 'Bearer a']:
                    self.assertNotIn(leaked, out)
                self.assertIn(sr.REDACTED, out)
        self.assertIn('tail', '\n'.join(sr.sanitize_lines(samples[3 + 1])))

    def test_header_redaction_is_idempotent(self):
        once = sr.sanitize_lines('Authorization: "Bearer a b c" after')
        self.assertEqual(sr.sanitize_lines('\n'.join(once)), once)


class WorkflowTokenTests(unittest.TestCase):
    source = (ROOT / '.github/workflows/upstream-sync.yml').read_text()

    def job(self, name):
        rest = self.source.split('\n  ' + name + ':\n', 1)[1]
        return re.split(r'\n  [a-z]+:\n', rest, maxsplit=1)[0]

    def test_only_the_report_job_can_write_issues(self):
        for name in ['prepare', 'build', 'cache', 'gate', 'promote']:
            self.assertNotIn('issues: write', self.job(name), name)
        report = self.job('report')
        self.assertIn('issues: write', report)
        self.assertIn('contents: read', report)
        for forbidden in ['contents: write', 'pull-requests: write', 'actions: write', 'id-token', 'statuses: write']:
            self.assertNotIn(forbidden, report)

    def test_build_job_has_no_token_and_no_issue_permission(self):
        build = self.job('build')
        self.assertIn('contents: read', build)
        self.assertNotIn('issues:', build)
        self.assertNotIn('GH_TOKEN', build)
        self.assertNotIn('github.token', build)
        self.assertNotIn('secrets.', build)

    def test_prepare_only_reads_issues_for_the_unchanged_check(self):
        self.assertIn('issues: read', self.job('prepare'))

    def test_report_runs_only_the_reviewed_controller_not_candidate_code(self):
        report = self.job('report')
        self.assertIn('inputs.tool-repository', report)
        self.assertNotIn('needs.prepare.outputs.candidate }}\n          path: candidate', report)
        self.assertNotIn('build.py', report)
        self.assertNotIn('nix ', report)
        self.assertIn('controller/bin/fork_ci.py report', report)
        # Untrusted outputs reach the script by environment, never by interpolation into the command.
        command = [line for line in report.splitlines() if line.strip().startswith('run:')]
        self.assertTrue(command)
        self.assertFalse(any('${{' in line for line in command))
        self.assertTrue(re.search(r'if: \$\{\{ always\(\) && !cancelled\(\)', report))

    def test_report_validates_the_immutable_pin_before_checking_it_out(self):
        report = self.job('report')
        prepare = self.job('prepare')
        rule = "run: '[[ \"$TOOL_REVISION\" =~ ^[0-9a-f]{40}$ ]]'"
        self.assertIn(rule, prepare)
        self.assertIn(rule, report)
        self.assertIn('TOOL_REVISION: ${{ inputs.tool-revision }}', report)
        self.assertLess(report.index(rule), report.index('actions/checkout'))
        self.assertLess(report.index(rule), report.index('fork_ci.py report'))

    def test_prepare_fingerprints_the_controller_revision_and_inputs(self):
        self.assertIn('FORK_CI_INPUTS: ${{ toJSON(inputs) }}', self.job('prepare'))

    def test_top_level_permissions_stay_empty(self):
        self.assertIn('\npermissions: {}\n', self.source)


if __name__ == '__main__':
    unittest.main()
