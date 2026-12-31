"""Small-repo template: dirty-checkout evidence, no tracked bytecode, daemon health, bounded retries."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


installer = load('channel_installer', 'ci/install-channel-automation.py')
channel = load('channel', 'ci/release-channel.py')


class HostedRunnerRetries(unittest.TestCase):
    def setUp(self):
        workflows = {}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'rust-checks.yml').write_text('name: Rust checks\n')
            installer.install_unacquired_retry(root, root, workflows.__setitem__,
                                              sweep_paths=['.github/workflows/pr-checks.yml'])
        self.workflow = workflows['retry-unacquired-runners.yml']
        self.job = self.workflow['jobs']['retry']

    def test_first_attempt_failures_and_cancellations_are_eligible(self):
        self.assertEqual(self.workflow['permissions'], {'actions': 'write', 'checks': 'read'})
        minute, hours = self.workflow['on']['schedule'][0]['cron'].split(' ')[:2]
        self.assertLess(int(minute), 60)
        self.assertIn(hours, ('0-23/2', '1-23/2'))
        self.assertIn("github.event_name != 'workflow_run'", self.job['if'])
        self.assertIn('Rust checks', self.workflow['on']['workflow_run']['workflows'])
        self.assertIn("github.event.workflow_run.conclusion == 'cancelled'", self.job['if'])
        self.assertIn("github.event.workflow_run.conclusion == 'failure'", self.job['if'])
        self.assertIn('github.event.workflow_run.run_attempt < 3', self.job['if'])
        self.assertIn('github.event.workflow_run.repository.full_name == github.repository', self.job['if'])

    def script(self, runs, annotated, annotation_error=False, live=None, event=None):
        """Run the generated script with real jq against a stub `gh`; returns its rerun requests.

        runs maps a run ID to (listing fields, jobs). `event` is the workflow_run ID, or
        None for the sweep. `live` overrides what the last look at a run answers.
        """
        fixture = '''
gh() {
  if [[ "$1 $2" == "run rerun" ]]; then echo "request $*"; return; fi
  [[ "$1" == api ]] || return 1
  shift
  if [[ "$1" == --paginate ]]; then shift; fi
  case "$1" in
    repos/org/repo/actions/runs\\?*) jq -c '.[] | .run' <<< "$RUNS" ;;
    repos/org/repo/actions/runs/*/attempts/*/jobs*)
      id=${1#repos/org/repo/actions/runs/}; id=${id%%/*}
      attempt=${1#*/attempts/}; attempt=${attempt%%/*}
      jq -ce --arg id "$id" --argjson attempt "$attempt" '.[$id] | select(.run.run_attempt == $attempt) | .jobs[]' <<< "$RUNS" ;;
    repos/org/repo/check-runs/*/annotations)
      if [[ "$ANNOTATION_ERROR" == 1 ]]; then return 22; fi
      id=${1#repos/org/repo/check-runs/}
      if jq -e --argjson id "${id%/annotations}" 'index($id) != null' <<< "$ANNOTATED" >/dev/null; then
        echo "The job was not acquired by Runner of type hosted even after multiple attempts"
      fi ;;
    repos/org/repo/actions/runs/*)
      id=${1##*/}
      if [[ -n "$LIVE" ]]; then echo "$LIVE"; else jq -r --arg id "$id" '.[$id].run | "\\(.status) \\(.run_attempt)"' <<< "$RUNS"; fi ;;
    *) echo "unexpected gh call $*" >&2; return 1 ;;
  esac
}
'''
        records = {}
        for number, (fields, jobs) in runs.items():
            run = dict({'id': number, 'workflow_id': number, 'path': '.github/workflows/pr-checks.yml',
                        'head_branch': 'b', 'event': 'schedule', 'status': 'completed',
                        'conclusion': 'failure', 'run_attempt': 1, 'updated_at': '2020-01-01T00:00:00Z'}, **fields)
            records[str(number)] = {'run': run, 'jobs': jobs}
        env = dict(os.environ, REPOSITORY='org/repo', RUNS=json.dumps(records), ANNOTATED=json.dumps(annotated),
                   SWEEP_WORKFLOWS=self.job['steps'][0]['env']['SWEEP_WORKFLOWS'],
                   ANNOTATION_ERROR=str(int(annotation_error)), LIVE=live or '')
        if event is None:
            env.update(RUN_ID='', RUN_CONCLUSION='', RUN_ATTEMPT='')
        else:
            run = records[str(event)]['run']
            env.update(RUN_ID=str(event), RUN_CONCLUSION=run['conclusion'], RUN_ATTEMPT=str(run['run_attempt']))
        result = subprocess.run(['bash', '-c', fixture + self.job['steps'][0]['run']],
                                env=env, capture_output=True, text=True)
        self.returncode, self.output = result.returncode, result.stdout + result.stderr
        return [line for line in result.stdout.splitlines() if line.startswith('request ')]

    def retries(self, jobs, annotated, live=None, annotation_error=False, conclusion='failure'):
        records = [dict(id=i, conclusion=result, steps=steps) for i, (result, steps) in enumerate(jobs, 1)]
        requests = self.script({17: ({'conclusion': conclusion}, records)}, annotated, annotation_error, live, event=17)
        if not annotation_error:
            self.assertEqual(self.returncode, 0, self.output)
        return requests

    def test_only_retry_confirmed_acquisition_failures(self):
        cancelled = ('cancelled', [])
        failed = ('failure', [])
        self.assertEqual(self.retries([('success', [{}]), cancelled, ('skipped', [])], [2]),
                         ['request run rerun --job 2 --repo org/repo'])
        for jobs in ([cancelled, cancelled], [cancelled, failed], [cancelled, cancelled, ('skipped', [])]):
            with self.subTest(jobs=jobs):
                self.assertEqual(self.retries(jobs, [1, 2], conclusion='cancelled'),
                                 ['request run rerun 17 --repo org/repo'])
        self.assertEqual(self.retries([failed, failed], [1, 2]),
                         ['request run rerun 17 --repo org/repo --failed'])
        # Paneru run 46749349895 requeued both cancelled jobs using --failed
        # and carried the completed plan into attempt two without executing it.
        self.assertEqual(self.retries([('success', [{}]), cancelled, cancelled, ('skipped', [])], [2, 3]),
                         ['request run rerun 17 --repo org/repo --failed'])
        for live in ('completed 2', 'in_progress 1', 'queued 2'):
            self.assertEqual(self.retries([cancelled], [1], live=live), [])
        self.assertEqual(self.retries([('failure', [{}])], [1]), [])
        self.assertEqual(self.retries([cancelled], []), [])  # a person cancelled it

    def test_an_unrelated_failure_neither_blocks_the_retry_nor_is_retried(self):
        for other in [('failure', [{}]), ('cancelled', [{}]), ('timed_out', []), ('failure', [])]:
            for conclusion in ('failure', 'cancelled'):
                with self.subTest(other=other, conclusion=conclusion):
                    # Only the unacquired job is named; --failed would replay the other one.
                    self.assertEqual(self.retries([other, ('cancelled', []), ('cancelled', [])], [2, 3], conclusion=conclusion),
                                     ['request run rerun --job 2 --repo org/repo'])

    def test_a_second_attempt_is_judged_by_its_own_jobs(self):
        jobs = [dict(id=1, conclusion='success', steps=[{}]), dict(id=2, conclusion='cancelled', steps=[])]
        self.assertEqual(self.script({17: ({'run_attempt': 2}, jobs)}, [2], event=17),
                         ['request run rerun --job 2 --repo org/repo'])

    def test_annotation_api_error_fails_the_retry_workflow(self):
        self.assertEqual(self.retries([('cancelled', [])], [], annotation_error=True), [])
        self.assertEqual(self.returncode, 22)

    def test_multiple_cancellations_do_not_replay_a_publisher(self):
        for prior in ('success', 'neutral'):
            with self.subTest(prior=prior):
                self.assertEqual(self.retries([(prior, [{}]), ('cancelled', []), ('cancelled', [])], [2, 3], conclusion='cancelled'),
                                 ['request run rerun --job 2 --repo org/repo'])

    def test_sweep_covers_dispatched_runs_and_bounds_the_attempts(self):
        def job(number):
            return [dict(id=number, conclusion='cancelled', steps=[])]
        recent = '2999-01-01T00:00:00Z'
        runs = {
            1: ({'event': 'workflow_dispatch'}, job(11)),
            2: ({'run_attempt': 2}, job(12)),
            3: ({'run_attempt': 3}, job(13)),                   # out of attempts
            4: ({'updated_at': recent}, job(14)),               # not spaced out yet
            5: ({'status': 'in_progress', 'conclusion': None}, job(15)),
            6: ({'workflow_id': 60}, job(16)),                  # superseded by 7
            7: ({'workflow_id': 60, 'conclusion': 'success'}, job(17)),
            8: ({'conclusion': 'action_required'}, job(18)),
            9: ({'path': '.github/workflows/retry-unacquired-runners.yml'}, job(19)),  # this workflow
        }
        self.assertEqual(self.script(runs, list(range(11, 20))),
                         ['request run rerun --job 11 --repo org/repo', 'request run rerun --job 12 --repo org/repo'])
        self.assertEqual(self.returncode, 0, self.output)
        self.assertEqual(self.script({}, []), [])
        self.assertEqual(self.returncode, 0, self.output)

    def test_sweep_requires_an_exact_reviewed_path_before_reading_jobs(self):
        # Empty jobs would fail the stub if a rejected workflow reached retry_run.
        rejected = [None, '', '.github/workflows/release-channels.yml', '.github/workflows/scheduled-updates.yml',
                    '.github/workflows/rust-checks.yml', 'other/pr-checks.yml', '.github/workflows/pr-checks.yml.bak',
                    '.github/workflows/PR-checks.yml', '.github/workflows/pr-checks.yml@main']
        runs = {i: ({'path': path, 'name': 'PR automation checks'}, []) for i, path in enumerate(rejected, 1)}
        runs[20] = ({'event': 'workflow_dispatch'}, [dict(id=21, conclusion='cancelled', steps=[])])
        self.assertEqual(self.script(runs, [21]), ['request run rerun --job 21 --repo org/repo'])
        self.assertEqual(self.returncode, 0, self.output)
        self.job['steps'][0]['env']['SWEEP_WORKFLOWS'] = '[]'
        self.assertEqual(self.script(runs, [21]), [])
        self.assertEqual(self.returncode, 0, self.output)

    def test_installer_only_allows_checks_it_generates_for_consumers(self):
        import yaml
        for policy, expected in [
            ({'targets': {'x86_64-linux': []}}, ['.github/workflows/pr-checks.yml']),
            ({'excludedSystems': ['x86_64-linux']}, ['.github/workflows/automation-checks.yml']),
            ({}, []),
        ]:
            with self.subTest(policy=policy), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                folder = root / '.github/workflows'
                folder.mkdir(parents=True)
                (folder / 'checks.yml').write_text('name: Controller checks\n')
                (root / 'flake.nix').touch()
                config = root / 'policy.json'
                config.write_text(json.dumps(dict(policy, testWorkflow='checks.yml', inputCheckWorkflows=['checks.yml'])))
                installer.install(SimpleNamespace(directory=root, forge='github', repository='fixture/tool',
                                                  branch='main', policy=config))
                retry = yaml.safe_load((folder / 'retry-unacquired-runners.yml').read_text())
                env = retry['jobs']['retry']['steps'][0]['env']
                self.assertEqual(json.loads(env['SWEEP_WORKFLOWS']), expected)
                for path in expected:
                    check = yaml.safe_load((root / path).read_text())
                    self.assertEqual(check['permissions'], {'contents': 'read'})
                    self.assertEqual(list(check['jobs']), ['test'])
                    self.assertNotIn('permissions', check['jobs']['test'])

    def test_controller_sweep_allows_only_its_own_checks(self):
        import yaml
        workflow = yaml.safe_load((ROOT / '.github/workflows/retry-unacquired-runners.yml').read_text())
        self.job = workflow['jobs']['retry']
        self.assertEqual(self.job['steps'][0]['run'], installer.UNACQUIRED_RETRY)
        self.assertEqual(json.loads(self.job['steps'][0]['env']['SWEEP_WORKFLOWS']), ['.github/workflows/checks.yml'])
        jobs = [dict(id=11, conclusion='cancelled', steps=[])]
        runs = {1: ({'path': '.github/workflows/checks.yml'}, jobs),
                2: ({'path': '.github/workflows/upstream-sync.yml'}, []),
                3: ({'path': '.github/workflows/pr-checks.yml'}, [])}
        self.assertEqual(self.script(runs, [11]), ['request run rerun --job 11 --repo org/repo'])
        self.assertEqual(self.returncode, 0, self.output)

    def test_sweep_reports_a_run_it_cannot_read_and_checks_the_rest(self):
        good = [dict(id=11, conclusion='cancelled', steps=[])]
        requests = self.script({1: ({}, []), 2: ({}, good)}, [11])  # the stub fails for an empty job list
        self.assertEqual(requests, ['request run rerun --job 11 --repo org/repo'])
        self.assertEqual(self.returncode, 1)
        self.assertIn('::warning::Could not check run 1', self.output)


class Categories(unittest.TestCase):
    def test_transport_and_daemon_errors_are_retryable(self):
        for text in ["error: opening a connection to remote store 'daemon' previously failed",
                     'error: Cannot connect to socket at /nix/var/nix/daemon-socket/socket',
                     'error: unable to download: Could not resolve host: cache.nixos.org',
                     'error: unable to download: Resolving timed out after 5000 milliseconds',
                     'error: unable to download: HTTP error 503']:
            self.assertIn(channel.failure_category(text), channel.RETRYABLE, text)

    def test_integrity_and_build_errors_are_not_retryable(self):
        for text in ['error: hash mismatch in fixed-output derivation', 'error: path is not signed',
                     'error: HTTP error 401', 'error: builder for x failed with exit code 1',
                     'error: attribute horizon missing']:
            self.assertNotIn(channel.failure_category(text), channel.RETRYABLE, text)


class Retries(unittest.TestCase):
    def failing(self, category, times):
        calls = []
        def attempt():
            calls.append(1)
            if len(calls) <= times:
                raise channel.CommandFailure(category + ' (exit 1)', category)
            return 'ok'
        return calls, attempt

    def test_transport_failure_is_retried_with_a_daemon_check(self):
        calls, attempt = self.failing('transport', 2)
        sleeps = []
        with patch.object(channel, 'ensure_daemon') as ensure:
            self.assertEqual(channel.with_transport_retries(['nix', 'path-info'], attempt, sleeps.append), 'ok')
        self.assertEqual((len(calls), sleeps, ensure.call_count), (3, [20, 60], 2))

    def test_retries_are_bounded(self):
        calls, attempt = self.failing('transport', 99)
        with patch.object(channel, 'ensure_daemon'), self.assertRaises(channel.CommandFailure):
            channel.with_transport_retries(['nix', 'path-info'], attempt, lambda _: None)
        self.assertEqual(len(calls), 1 + len(channel.TRANSPORT_RETRY_DELAYS))

    def test_validation_hash_and_non_nix_commands_are_never_retried(self):
        for category, command in [('source-hash-mismatch', 'nix'), ('evaluation', 'nix'), ('command-failed', 'nix'),
                                  ('transport', 'git')]:
            calls, attempt = self.failing(category, 5)
            with self.assertRaises(channel.CommandFailure):
                channel.with_transport_retries([command, 'x'], attempt, lambda _: None)
            self.assertEqual(len(calls), 1, (category, command))

    def test_builds_only_retry_an_unreachable_daemon(self):
        calls, attempt = self.failing('transport', 5)
        with self.assertRaises(channel.CommandFailure):
            channel.with_transport_retries(['nix', 'build'], attempt, lambda _: None)
        self.assertEqual(len(calls), 1)
        calls, attempt = self.failing('daemon-unavailable', 1)
        with patch.object(channel, 'ensure_daemon'):
            self.assertEqual(channel.with_transport_retries(['nix', 'build'], attempt, lambda _: None), 'ok')
        self.assertEqual(len(calls), 2)


class DaemonHealth(unittest.TestCase):
    def test_not_in_daemon_mode_does_nothing(self):
        with patch.dict(os.environ, {}, clear=False), patch.object(channel, 'daemon_healthy') as healthy:
            os.environ.pop('NIX_REMOTE', None)
            channel.ensure_daemon()
        healthy.assert_not_called()

    def test_healthy_daemon_is_left_alone(self):
        with patch.dict(os.environ, {'NIX_REMOTE': 'daemon'}), patch.object(channel, 'daemon_healthy', return_value=True), \
                patch.object(channel.subprocess, 'Popen') as popen:
            channel.ensure_daemon()
        popen.assert_not_called()

    def test_dead_daemon_that_cannot_restart_fails_clearly(self):
        child = SimpleNamespace(poll=lambda: 1)
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'NIX_REMOTE': 'daemon'}), \
                patch.object(channel, 'daemon_healthy', return_value=False), \
                patch.object(channel.subprocess, 'Popen', return_value=child), \
                patch.object(channel, 'DAEMON_SOCKET', Path(directory) / 'missing'), \
                patch.object(channel.time, 'sleep'), patch('builtins.open', create=True):
            with self.assertRaises(channel.CommandFailure) as caught:
                channel.ensure_daemon()
        self.assertEqual(caught.exception.category, 'daemon-unavailable')
        self.assertIn('could not be restarted', str(caught.exception))


class DirtyNames(unittest.TestCase):
    def test_lists_names_only(self):
        with tempfile.TemporaryDirectory() as directory:
            def git(*args):
                subprocess.run(['git', '-C', directory, '-c', 'user.name=t', '-c', 'user.email=t@t', *args], check=True,
                               capture_output=True)
            git('init', '-q')
            (Path(directory) / 'a.txt').write_text('one secret-content\n')
            git('add', '.')
            git('commit', '-qm', 'x')
            (Path(directory) / 'a.txt').write_text('two secret-content\n')
            with patch.object(channel, 'ROOT', Path(directory)):
                names = channel.dirty_tracked_paths()
        self.assertEqual(names, ['a.txt'])


class Installer(unittest.TestCase):
    def install(self, directory, forge, existing_ignore=None, tracked_pyc=False):
        root = Path(directory)
        (root / 'flake.nix').touch()
        if existing_ignore is not None:
            (root / '.gitignore').write_text(existing_ignore)
        if tracked_pyc:
            (root / 'ci/__pycache__').mkdir(parents=True)
            (root / 'ci/__pycache__/release-channel.cpython-314.pyc').write_bytes(b'x')
        policy = root / 'policy.json'
        policy.write_text(json.dumps({'targets': {'x86_64-linux': []}}))
        args = SimpleNamespace(directory=root, forge=forge, repository='fixture/tool', branch='main', policy=policy)
        yaml = SimpleNamespace(SafeDumper=SimpleNamespace(add_representer=lambda *a: None),
                               safe_dump=lambda value, **kw: json.dumps(value))
        with patch.dict('sys.modules', {'yaml': yaml}):
            installer.install(args)
        folder = root / ('.github/workflows' if forge == 'github' else '.forgejo/workflows')
        return {path.name: json.loads(path.read_text().split('\n', 1)[1]) for path in folder.glob('*.yml')}

    def test_every_job_disables_bytecode_and_bounds_forgejo_downloads(self):
        for forge in ['forgejo', 'github']:
            with tempfile.TemporaryDirectory() as directory:
                workflows = self.install(directory, forge)
            for name, workflow in workflows.items():
                for job_name, job in workflow['jobs'].items():
                    self.assertEqual(job['env']['PYTHONDONTWRITEBYTECODE'], '1', (forge, name, job_name))
                    if forge == 'forgejo':
                        for setting in ['connect-timeout = 20', 'stalled-download-timeout = 120', 'download-attempts = 5']:
                            self.assertIn(setting, job['env']['NIX_CONFIG'])

    def test_release_manifests_flow_from_each_build_to_promotion_only(self):
        for forge in ['forgejo', 'github']:
            with tempfile.TemporaryDirectory() as directory:
                jobs = self.install(directory, forge)['release-channels.yml']['jobs']
            with self.subTest(forge=forge):
                self.assertEqual(jobs['build_x86_64_linux']['outputs']['retention'],
                                 '${{ steps.release.outputs.retention }}')
                promote = jobs['promote']['steps'][-1]
                self.assertEqual(json.loads(promote['env']['RELEASE_RETENTION']),
                                 {'x86_64-linux': '${{ needs.build_x86_64_linux.outputs.retention }}'})
                self.assertIn('--retention "$RELEASE_RETENTION"', promote['run'])
                retain = jobs['retain_x86_64_linux']
                self.assertNotIn('x86_64-linux', retain)
                self.assertNotIn('retain', retain.get('needs', []))
                self.assertNotIn('retain_x86_64_linux', jobs['promote']['needs'])
                build = next(s for s in jobs['build_x86_64_linux']['steps'] if 'release-channel.py build' in s.get('run', ''))
                self.assertEqual(build.get('env'), {'SOURCE_TOKEN': '${{ github.token }}'} if forge == 'forgejo'
                                 else {'STATUS_TOKEN': '${{ github.token }}'})
                if forge == 'github':
                    self.assertEqual(jobs['build_x86_64_linux']['permissions'],
                                     {'contents': 'read', 'id-token': 'write', 'checks': 'write'})
                    for job_name, job in jobs.items():
                        if job_name != 'build_x86_64_linux':
                            self.assertNotIn('checks', job.get('permissions', {}), job_name)

    def test_required_status_check_names_are_stable(self):
        # Branch protection requires "PR automation checks / test (pull_request)"
        # (and "Automation checks / test" for repositories without release targets).
        with tempfile.TemporaryDirectory() as directory:
            workflows = self.install(directory, 'forgejo')
        pr = workflows['pr-checks.yml']
        self.assertEqual((pr['name'], list(pr['jobs']), pr['on']), ('PR automation checks', ['test'], {'pull_request': {}}))
        self.assertNotIn('if', pr['jobs']['test'])
        self.assertNotIn('release-channels.yml', {n for n, w in workflows.items() if 'pull_request' in w['on']})

    def test_tracked_bytecode_is_removed_and_ignored(self):
        with tempfile.TemporaryDirectory() as directory:
            self.install(directory, 'forgejo', existing_ignore='result\n', tracked_pyc=True)
            root = Path(directory)
            self.assertFalse((root / 'ci/__pycache__').exists())
            self.assertEqual((root / '.gitignore').read_text().splitlines(), ['result', '__pycache__/', '*.pyc'])

    def test_existing_ignore_rules_are_not_duplicated(self):
        with tempfile.TemporaryDirectory() as directory:
            self.install(directory, 'forgejo', existing_ignore='__pycache__/\n*.pyc\n')
            self.assertEqual((Path(directory) / '.gitignore').read_text(), '__pycache__/\n*.pyc\n')

    def test_pull_request_workflows_never_receive_id_token_permissions(self):
        for forge in ['forgejo', 'github']:
            with tempfile.TemporaryDirectory() as directory:
                workflows = self.install(directory, forge)
            for name, workflow in workflows.items():
                triggers = workflow.get('on') or {}
                if 'pull_request' in triggers or 'pull_request_target' in triggers:
                    self.assertNotIn('id-token', workflow.get('permissions', {}), (forge, name))
                    for job_name, job in workflow.get('jobs', {}).items():
                        self.assertNotIn('id-token', job.get('permissions', {}), (forge, name, job_name))

    def test_github_scheduled_monitor_uses_least_privilege_and_automation_checks_limits(self):
        with tempfile.TemporaryDirectory() as directory:
            workflows = self.install(directory, 'github')
        sched = workflows['scheduled-updates.yml']
        self.assertEqual(sched['permissions'], {'contents': 'read'})
        self.assertEqual(sched['jobs']['monitor']['permissions'], {'contents': 'read', 'issues': 'write'})
        # The job that evaluates new inputs cannot write; the one that writes evaluates nothing.
        self.assertEqual(sched['jobs']['inputs']['permissions'], {'contents': 'read'})
        self.assertNotIn('UPDATE_TOKEN', json.dumps(sched['jobs']['inputs']))
        publisher = sched['jobs']['publish_inputs']
        self.assertEqual(publisher['permissions'],
                         {'contents': 'write', 'pull-requests': 'write', 'actions': 'write', 'statuses': 'write'})
        self.assertNotIn('environment', publisher)
        runs = [step.get('run', '') for step in publisher['steps']]
        self.assertLess(next(i for i, run in enumerate(runs) if 'verify-inputs' in run),
                        next(i for i, run in enumerate(runs) if 'automation-forge.py inputs' in run))

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'flake.nix').touch()
            policy = root / 'policy.json'
            policy.write_text(json.dumps({'targets': {}, 'excludedSystems': ['aarch64-darwin']}))
            args = SimpleNamespace(directory=root, forge='forgejo', repository='fixture/tool', branch='main', policy=policy)
            yaml_mod = SimpleNamespace(SafeDumper=SimpleNamespace(add_representer=lambda *a: None),
                                       safe_dump=lambda value, **kw: json.dumps(value))
            with patch.dict('sys.modules', {'yaml': yaml_mod}):
                installer.install(args)
            auto = json.loads((root / '.forgejo/workflows/automation-checks.yml').read_text().split('\n', 1)[1])
        self.assertEqual(auto['jobs']['test']['timeout-minutes'], 30)
        self.assertNotIn('id-token', auto.get('permissions', {}))
        self.assertNotIn('id-token', auto['jobs']['test'].get('permissions', {}))

    def test_controller_input_check_workflows_are_dispatchable(self):
        import yaml
        policy = json.loads((ROOT / 'ci/channels.json').read_text())
        configured = policy.get('inputCheckWorkflows', [])
        self.assertIn('checks.yml', configured)
        for workflow in configured:
            path = ROOT / '.github/workflows' / workflow
            self.assertTrue(path.is_file(), workflow)
            doc = yaml.safe_load(path.read_text())
            triggers = doc.get('on', doc.get(True, {}))
            self.assertIn('workflow_dispatch', triggers, workflow)

    def test_controller_helper_hashes_match_manifest(self):
        self.assertTrue((ROOT / 'ci/channel-tool-hashes.json').is_file())
        with patch.object(channel, 'ROOT', ROOT):
            channel.verify_tool_hashes()


if __name__ == '__main__':
    unittest.main()
