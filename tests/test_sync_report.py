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
CTX = {'run_id': '100', 'base': SHA_A, 'fingerprint': 'f1', 'upstream': {'branch': SHA_B}}
FAILURE = [{'step': 'prepare: merge upstream into fork', 'message': 'Merging upstream conflicts in 1 path(s)',
            'paths': ['src/main.rs'], 'lines': ['CONFLICT (content): Merge conflict in src/main.rs']}]


class FakeForge:
    """Just enough of the issues API, with a log of every call."""
    def __init__(self):
        self.issues, self.comments, self.labels, self.calls = {}, [], [], []

    def __call__(self, method, endpoint, payload=None):
        self.calls.append((method, endpoint))
        prefix = 'repos/' + REPO
        if method == 'GET' and endpoint.startswith(prefix + '/issues?'):
            return [dict(i, number=n) for n, i in sorted(self.issues.items()) if i['state'] == 'open']
        if method == 'POST' and endpoint == prefix + '/labels':
            self.labels.append(payload)
            return {}
        if method == 'POST' and endpoint == prefix + '/issues':
            number = len(self.issues) + 1
            self.issues[number] = dict(payload, state='open')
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
        return [c for c in self.calls if c[0] != 'GET']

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
                         (1, 'f1', '2026-12-01T06:00:00Z'))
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
        self.fail(dict(CTX, run_id='102', fingerprint='f2', base=SHA_C))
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


class UnchangedTests(unittest.TestCase):
    def setUp(self):
        self.forge = FakeForge()
        sr.upsert_failure(self.forge, REPO, CTX, FAILURE, 'https://run/100', '2026-12-01T06:00:00Z')

    def test_same_fingerprint_is_recognised_with_the_failed_run(self):
        marker = sr.unchanged_attempt(self.forge, REPO, 'f1', 'schedule')
        self.assertEqual(marker['last_run'], '100')

    def test_other_fingerprint_empty_fingerprint_and_manual_runs_retry(self):
        self.assertIsNone(sr.unchanged_attempt(self.forge, REPO, 'f2', 'schedule'))
        self.assertIsNone(sr.unchanged_attempt(self.forge, REPO, '', 'schedule'))
        self.assertIsNone(sr.unchanged_attempt(self.forge, REPO, 'f1', 'workflow_dispatch'))

    def test_touch_updates_only_last_checked_and_posts_no_comment(self):
        sr.touch_checked(self.forge, REPO, 'https://run/101', '2026-12-01T12:00:00Z')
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
                   'base': SHA_A, 'fingerprint': 'f9', 'upstream': {'branch': SHA_B}, 'transient': False} | extra
        return {'result': 'failure', 'outputs': {'failure': json.dumps(failure)}}

    def test_blocked_prepare_opens_an_issue_with_revisions_from_the_failure_record(self):
        self.run_report(prepare=self.blocked())
        (issue,) = self.forge.open_issues()
        marker = sr.decode_marker(issue['body'])
        self.assertEqual((marker['base'], marker['fingerprint'], marker['upstream']), (SHA_A, 'f9', {'branch': SHA_B}))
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
            ok = {'result': 'success', 'outputs': {'base': SHA_A, 'fingerprint': 'f3', 'upstream': json.dumps({'branch': SHA_B})}}
            self.run_report(prepare=ok, build={'result': 'failure', 'outputs': {}}, cache={'result': 'failure', 'outputs': {}})
        (issue,) = self.forge.open_issues()
        self.assertIn('Package build and fork checks (x86_64-linux)', issue['body'])
        self.assertIn('error: build of foo failed', issue['body'])
        self.assertNotIn('\x1b', issue['body'])
        self.assertNotIn('hunter2', issue['body'])
        self.assertNotIn('ignored', issue['body'])
        self.assertNotIn('Cache publication', issue['body'])

    def test_unchanged_since_failed_attempt_touches_without_comment_or_new_issue(self):
        self.run_report(prepare=self.blocked())
        outputs = {'unchanged': json.dumps({'run': '200'}), 'fingerprint': 'f9'}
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
        ok = {'result': 'success', 'outputs': {'base': SHA_A, 'fingerprint': 'f4'}}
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
        out = sr.sanitize_line('``` <!-- fork-ci:x --> @maintainer')
        self.assertNotIn('```', out)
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

    def test_top_level_permissions_stay_empty(self):
        self.assertIn('\npermissions: {}\n', self.source)


if __name__ == '__main__':
    unittest.main()
