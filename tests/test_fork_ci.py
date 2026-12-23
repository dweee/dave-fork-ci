import copy
import io
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'bin'))
import fork_ci as ci

POLICY = {'version': 1, 'upstream': 'example/project', 'branch': 'main', 'track': 'both',
          'author': {'name': 'dave', 'email': 'git@d.monke.fail'},
          'required_paths': ['local-patch.txt', 'nix/package.nix'],
          'matrix': [{'system': 'x86_64-linux', 'packages': ['default'], 'checks': [], 'tests': []}]}



class NativeRunnerPolicyTests(unittest.TestCase):
    def test_existing_platform_defaults_are_unchanged(self):
        for system, expected in ci.RUNNERS.items():
            with self.subTest(system=system):
                self.assertEqual(ci.policy_runner({'system': system}), expected)

    def test_pared_can_select_its_maintained_xcode_27_route(self):
        policy = copy.deepcopy(POLICY)
        policy['matrix'] = [{'system': 'aarch64-darwin', 'runner': 'xcode-27',
                             'packages': ['pared'], 'checks': [], 'tests': []}]
        self.assertEqual(ci.validate_policy(policy), policy)
        self.assertEqual(ci.policy_runner(policy['matrix'][0]), 'xcode-27')

    def test_arbitrary_or_cross_platform_runner_overrides_fail_closed(self):
        for system, runner in [('aarch64-darwin', 'self-hosted'),
                               ('aarch64-darwin', ['self-hosted', 'xcode-27']),
                               ('aarch64-darwin', '${{ secrets.RUNNER }}'),
                               ('x86_64-linux', 'xcode-27'),
                               ('aarch64-linux', 'macos-15'),
                               ('aarch64-darwin', None)]:
            with self.subTest(system=system, runner=runner):
                policy = copy.deepcopy(POLICY)
                policy['matrix'][0].update(system=system, runner=runner)
                with self.assertRaises(ci.Blocked):
                    ci.validate_policy(policy)


class MergeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name) / 'repo'
        self.repo.mkdir()
        ci.git(self.repo, 'init', '--quiet')
        ci.git(self.repo, 'config', 'user.name', 'dave')
        ci.git(self.repo, 'config', 'user.email', 'git@d.monke.fail')
        (self.repo / 'upstream.txt').write_text('base\n')
        self.upstream_base = self.commit('upstream base')
        (self.repo / 'flake.nix').write_text('{}\n')
        (self.repo / '.fork-ci.json').write_text(json.dumps(POLICY))
        (self.repo / 'local-patch.txt').write_text('preserve custom behavior\n')
        (self.repo / 'nix').mkdir()
        (self.repo / 'nix/package.nix').write_text('{}\n')
        self.base = self.commit('fork packaging and custom behavior')

    def commit(self, message):
        ci.git(self.repo, 'add', '--all')
        ci.git(self.repo, 'commit', '--no-gpg-sign', '-qm', message)
        return ci.text(self.repo, 'rev-parse', 'HEAD')

    def upstream(self, path='upstream.txt', contents='new upstream\n'):
        ci.git(self.repo, 'checkout', '--detach', self.upstream_base)
        file = self.repo / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(contents)
        return self.commit('upstream update')

    def candidate(self, target):
        state = {'version': 1, 'upstream': 'example/project', 'track': 'both',
                 'branch': target, 'release': None}
        return ci.merge_candidate(self.repo, self.base, [target], POLICY, state)

    def test_three_way_merge_preserves_fork_history_and_custom_changes(self):
        target = self.upstream()
        candidate = self.candidate(target)
        self.assertEqual(ci.tree_bytes(self.repo, candidate, 'local-patch.txt'), b'preserve custom behavior\n')
        self.assertEqual(ci.tree_bytes(self.repo, candidate, 'upstream.txt'), b'new upstream\n')
        ci.verify(self.repo, self.base, candidate, self.base, POLICY)
        self.assertEqual(ci.text(self.repo, 'show', '-s', '--format=%an <%ae>', candidate), 'dave <git@d.monke.fail>')
        self.assertEqual(ci.text(self.repo, 'rev-parse', candidate + '~2'), self.base)

    def gate_args(self):
        import argparse
        return argparse.Namespace(repository='owner/tool', candidate='c' * 40, workflow='pr-checks.yml', check='test')

    def run_for(self, status, conclusion='success', sha='c' * 40):
        return {'workflow_runs': [{'id': 123, 'head_sha': sha, 'status': status, 'conclusion': conclusion,
                                   'head_branch': 'sync/upstream/' + sha, 'event': 'workflow_dispatch'}]}

    def test_gate_dispatches_the_check_on_the_candidate_branch_and_waits_for_success(self):
        calls = []
        jobs = {'jobs': [{'name': 'test', 'head_sha': 'c' * 40, 'conclusion': 'success'}]}
        replies = iter([{}, {}, self.run_for('queued', None), self.run_for('completed'), jobs, {}])
        def call(method, endpoint, payload=None):
            calls.append((method, endpoint, payload))
            return next(replies)
        with patch.object(ci, 'github_call', call), patch.object(ci, 'emit') as emit:
            ci.gate(self.gate_args(), sleep=lambda n: None)
        self.assertEqual(calls[1], ('POST', 'repos/owner/tool/actions/workflows/pr-checks.yml/dispatches',
                                    {'ref': 'sync/upstream/' + 'c' * 40}))
        self.assertIn('pr-checks.yml/runs?head_sha=' + 'c' * 40, calls[2][1])
        self.assertEqual(calls[-1][:2], ('POST', 'repos/owner/tool/statuses/' + 'c' * 40))
        self.assertEqual((calls[-1][2]['state'], calls[-1][2]['context']), ('success', 'test'))
        emit.assert_called_with({'gated': 'passed'})

    def test_gate_blocks_when_the_status_cannot_be_recorded(self):
        jobs = {'jobs': [{'name': 'test', 'head_sha': 'c' * 40, 'conclusion': 'success'}]}
        replies = iter([{}, {}, self.run_for('completed'), jobs, None])
        with patch.object(ci, 'github_call', lambda *a, **k: next(replies)), patch.object(ci, 'emit') as emit:
            with self.assertRaises(ci.Blocked):
                ci.gate(self.gate_args(), sleep=lambda n: None)
        emit.assert_not_called()

    def test_gate_rejects_failed_foreign_and_missing_checks(self):
        for runs, jobs in [
                (self.run_for('completed', 'failure'), {}),
                (self.run_for('completed', sha='d' * 40), {}),
                (self.run_for('completed'), {'jobs': [{'name': 'test', 'head_sha': 'c' * 40, 'conclusion': 'skipped'}]}),
                ({'workflow_runs': []}, {})]:
            replies = iter([{}, {}, runs, jobs])
            with self.subTest(runs=runs), patch.object(ci, 'github_call', lambda *a, **k: next(replies)):
                with self.assertRaises(ci.Blocked):
                    ci.gate(self.gate_args(), sleep=lambda n: None, timeout=0)

    def test_gate_defers_to_the_ruleset_when_no_check_workflow_exists(self):
        with patch.object(ci, 'github_call', return_value=None), patch.object(ci, 'emit') as emit:
            ci.gate(self.gate_args(), sleep=lambda n: None)
        emit.assert_called_once_with({'gated': 'skipped'})

    def test_gate_blocks_when_configured_workflow_cannot_be_dispatched(self):
        with patch.object(ci, 'github_call', side_effect=[{}, None]):
            with self.assertRaisesRegex(ci.Blocked, 'cannot be dispatched'):
                ci.gate(self.gate_args(), sleep=lambda n: None)

    def test_promotion_rejects_main_advanced_since_build(self):
        candidate = self.candidate(self.upstream())
        with self.assertRaises(ci.Blocked):
            ci.verify(self.repo, self.base, candidate, 'f' * 40, POLICY)

    def test_conflicting_local_patch_is_not_overwritten(self):
        ci.git(self.repo, 'checkout', '--detach', self.base)
        (self.repo / 'upstream.txt').write_text('local divergence\n')
        self.base = self.commit('local behavior')
        with self.assertRaises(ci.Blocked):
            self.candidate(self.upstream())

    def test_workflow_change_keeps_fork_control_files(self):
        candidate = self.candidate(self.upstream('.github/workflows/upstream.yml', 'name: changed\n'))
        self.assertIsNone(ci.tree_bytes(self.repo, candidate, '.github/workflows/upstream.yml', optional=True))
        self.assertEqual(ci.tree_bytes(self.repo, candidate, 'local-patch.txt'), b'preserve custom behavior\n')
        ci.verify(self.repo, self.base, candidate, self.base, POLICY)

    def test_clean_protected_edit_stays_on_the_fork_version(self):
        ci.git(self.repo, 'checkout', '--detach', self.base)
        path = self.repo / '.github/CODEOWNERS'
        path.parent.mkdir(parents=True)
        path.write_text('fork\n')
        self.base = self.commit('fork codeowners')
        ci.git(self.repo, 'checkout', '--detach', self.base)
        path.write_text('upstream\n')
        (self.repo / 'upstream.txt').write_text('synced\n')
        target = self.commit('upstream codeowners and source')
        candidate = self.candidate(target)
        self.assertEqual(ci.tree_bytes(self.repo, candidate, '.github/CODEOWNERS'), b'fork\n')
        self.assertEqual(ci.tree_bytes(self.repo, candidate, 'upstream.txt'), b'synced\n')

    def test_protected_workflow_conflict_keeps_fork_deletion_and_upstream_source(self):
        ci.git(self.repo, 'checkout', '--detach', self.base)
        path = self.repo / '.github/workflows/tests.yml'
        path.parent.mkdir(parents=True)
        path.write_text('name: old\n')
        shared = self.commit('shared workflow')
        ci.git(self.repo, 'checkout', '--detach', shared)
        path.write_text('name: new\n')
        (self.repo / 'upstream.txt').write_text('synced\n')
        target = self.commit('upstream edits workflow and source')
        ci.git(self.repo, 'checkout', '--detach', shared)
        path.unlink()
        self.base = self.commit('fork removes upstream workflow')
        candidate = self.candidate(target)
        self.assertIsNone(ci.tree_bytes(self.repo, candidate, '.github/workflows/tests.yml', optional=True))
        self.assertEqual(ci.tree_bytes(self.repo, candidate, 'upstream.txt'), b'synced\n')
        self.assertEqual(ci.tree_bytes(self.repo, candidate, 'local-patch.txt'), b'preserve custom behavior\n')

    def followed(self, target, paths=('nix/hash.txt',)):
        policy = copy.deepcopy(POLICY)
        policy['protected_paths'] = ['nix/**']
        policy['upstream_paths'] = list(paths)
        ci.validate_policy(policy)
        state = {'version': 1, 'upstream': 'example/project', 'track': 'both', 'branch': target, 'release': None}
        candidate = ci.merge_candidate(self.repo, self.base, [target], policy, state)
        ci.verify(self.repo, self.base, candidate, self.base, policy)
        return candidate

    def hashes(self, change):
        """A protected directory both sides share; change(repo) is the upstream edit."""
        ci.git(self.repo, 'checkout', '--detach', self.base)
        (self.repo / 'nix/hash.txt').write_text('old\n')
        self.base = self.commit('shared hash')
        change(self.repo)
        target = self.commit('upstream edit')
        ci.git(self.repo, 'checkout', '--detach', self.base)
        return target

    def test_upstream_path_moves_while_its_directory_stays_on_the_fork(self):
        def change(repo):
            (repo / 'nix/hash.txt').write_text('new\n')
            (repo / 'nix/package.nix').write_text('upstream build\n')
            (repo / 'nix/added.nix').write_text('new upstream build file\n')
            (repo / 'upstream.txt').write_text('synced\n')
        candidate = self.followed(self.hashes(change))
        self.assertEqual(ci.tree_bytes(self.repo, candidate, 'nix/hash.txt'), b'new\n')
        self.assertEqual(ci.tree_bytes(self.repo, candidate, 'nix/package.nix'), b'{}\n')
        self.assertIsNone(ci.tree_bytes(self.repo, candidate, 'nix/added.nix', optional=True))
        self.assertEqual(ci.tree_bytes(self.repo, candidate, 'upstream.txt'), b'synced\n')
        self.assertEqual(ci.text(self.repo, 'diff', '--name-only', 'HEAD'), '')

    def test_upstream_path_deletion_follows_upstream(self):
        candidate = self.followed(self.hashes(lambda repo: (repo / 'nix/hash.txt').unlink()))
        self.assertIsNone(ci.tree_bytes(self.repo, candidate, 'nix/hash.txt', optional=True))

    def test_upstream_path_cannot_become_a_symlink_or_program(self):
        def link(repo):
            (repo / 'nix/hash.txt').unlink()
            (repo / 'nix/hash.txt').symlink_to('/etc/passwd')
        start = self.base
        for change in (link, lambda repo: (repo / 'nix/hash.txt').chmod(0o755)):
            with self.subTest(change=change):
                self.base = start
                target = self.hashes(change)
                with self.assertRaisesRegex(ci.Blocked, 'plain file'):
                    self.followed(target)
                self.assertEqual(ci.text(self.repo, 'status', '--porcelain'), '')

    def test_upstream_path_parent_cannot_become_a_symlink(self):
        import shutil

        def change(repo):
            shutil.rmtree(repo / 'nix')
            (repo / 'nix').symlink_to('/tmp')
        target = self.hashes(change)
        with self.assertRaisesRegex(ci.Blocked, 'plain directory'):
            self.followed(target)
        self.assertEqual(ci.tree_bytes(self.repo, 'HEAD', 'nix/hash.txt'), b'old\n')

    def test_upstream_path_cannot_become_a_directory(self):
        def change(repo):
            (repo / 'nix/hash.txt').unlink()
            (repo / 'nix/hash.txt').mkdir()
            (repo / 'nix/hash.txt/inner').write_text('new\n')
        target = self.hashes(change)
        with self.assertRaisesRegex(ci.Blocked, 'plain file'):
            self.followed(target)
        self.assertEqual(ci.tree_bytes(self.repo, 'HEAD', 'nix/hash.txt'), b'old\n')

    def test_branch_and_release_that_both_add_a_protected_file(self):
        def change(repo):
            (repo / 'nix/added.nix').write_text('one\n')
            (repo / 'nix/hash.txt').write_text('one\n')
        first = self.hashes(change)
        ci.git(self.repo, 'checkout', '--detach', first)
        (self.repo / 'nix/added.nix').write_text('two\n')
        (self.repo / 'nix/hash.txt').write_text('two\n')
        second = self.commit('upstream branch after the release')
        ci.git(self.repo, 'checkout', '--detach', self.base)
        policy = copy.deepcopy(POLICY)
        policy.update(protected_paths=['nix/**'], upstream_paths=['nix/hash.txt'])
        state = {'version': 1, 'upstream': 'example/project', 'track': 'both', 'branch': second, 'release': None}
        candidate = ci.merge_candidate(self.repo, self.base, [first, second], policy, state)
        self.assertEqual(ci.tree_bytes(self.repo, candidate, 'nix/hash.txt'), b'two\n')
        self.assertIsNone(ci.tree_bytes(self.repo, candidate, 'nix/added.nix', optional=True))

    def test_guard_sees_a_protected_file_renamed_away(self):
        policy = copy.deepcopy(POLICY)
        policy['protected_paths'] = ['nix/**']
        ci.git(self.repo, 'checkout', '--detach', self.base)
        ci.git(self.repo, 'mv', 'nix/package.nix', 'moved.nix')
        head = self.commit('rename')
        with self.assertRaisesRegex(ci.Blocked, 'nix/package.nix'):
            ci.guard(self.repo, self.base, head, policy)

    def test_upstream_path_conflict_still_needs_a_person(self):
        target = self.hashes(lambda repo: (repo / 'nix/hash.txt').write_text('new\n'))
        (self.repo / 'nix/hash.txt').write_text('fork\n')
        self.base = self.commit('fork hash')
        with self.assertRaisesRegex(ci.Blocked, 'local resolution'):
            self.followed(target)

    def test_new_submodule_transport_is_not_imported(self):
        candidate = self.candidate(self.upstream('.gitmodules', '[submodule "x"]\n'))
        self.assertIsNone(ci.tree_bytes(self.repo, candidate, '.gitmodules', optional=True))
        self.assertEqual(ci.tree_bytes(self.repo, candidate, 'local-patch.txt'), b'preserve custom behavior\n')
        ci.verify(self.repo, self.base, candidate, self.base, POLICY)

    def test_symlink_state_directory_cannot_escape(self):
        ci.git(self.repo, 'checkout', '--detach', self.upstream_base)
        (self.repo / '.fork-ci').symlink_to(self.tmp.name, target_is_directory=True)
        target = self.commit('upstream state symlink')
        outside = Path(self.tmp.name) / 'upstream-state.json'
        candidate = self.candidate(target)
        self.assertFalse(outside.exists())
        self.assertFalse((self.repo / '.fork-ci').is_symlink())
        self.assertEqual(ci.text(self.repo, 'ls-tree', candidate, '--', '.fork-ci').split(' ', 1)[0], '040000')
        self.assertTrue((self.repo / ci.STATE).is_file())

    def test_conflict_error_names_the_upstream_revision_and_paths(self):
        target = self.upstream('upstream.txt', 'upstream side\n')
        ci.git(self.repo, 'checkout', '--detach', self.base)
        (self.repo / 'upstream.txt').write_text('fork side\n')
        self.base = self.commit('fork edits the same line')
        with self.assertRaises(ci.Blocked) as caught:
            self.candidate(target)
        self.assertEqual(caught.exception.paths, ['upstream.txt'])
        self.assertIn('upstream.txt', str(caught.exception))
        self.assertIn(target[:12], str(caught.exception))
        self.assertIn('1 path(s)', str(caught.exception))

    def test_main_emits_a_bounded_failure_record_when_a_phase_is_blocked(self):
        error = ci.Blocked('Merging upstream abc conflicts in 1 path(s): ghp_' + 'a' * 30, paths=['a.txt'])
        emitted = {}
        argv = ['fork_ci', 'prepare', '--repository', 'o/r', '--work', '/nonexistent/work']
        with patch.object(sys, 'argv', argv), patch.object(ci, 'prepare', side_effect=error), \
                patch.object(ci, 'emit', side_effect=emitted.update), patch.object(ci.sys, 'stderr', io.StringIO()):
            self.assertEqual(ci.main(), 1)
        failure = emitted['failure']
        self.assertEqual(failure['paths'], ['a.txt'])
        self.assertNotIn('ghp_', failure['message'])
        self.assertFalse(failure['transient'])

    def test_only_deterministic_blocks_are_marked_for_skipping(self):
        target = self.upstream('upstream.txt', 'upstream side\n')
        ci.git(self.repo, 'checkout', '--detach', self.base)
        (self.repo / 'upstream.txt').write_text('fork side\n')
        self.base = self.commit('fork edits the same line')
        with self.assertRaises(ci.Blocked) as caught:
            self.candidate(target)
        self.assertTrue(caught.exception.deterministic)
        self.assertFalse(ci.Blocked('Git fetch failed', transient=True).deterministic)
        self.assertFalse(ci.Blocked('anything else').deterministic)

    def test_removed_custom_path_is_blocked(self):
        ci.git(self.repo, 'checkout', '--detach', self.base)
        (self.repo / 'local-patch.txt').unlink()
        head = self.commit('remove required custom behavior marker')
        with self.assertRaises(ci.Blocked):
            ci.guard(self.repo, self.base, head, POLICY)

    def test_candidate_must_contain_recorded_upstream(self):
        candidate = self.candidate(self.upstream())
        value = json.loads(ci.tree_bytes(self.repo, candidate, ci.STATE))
        value['branch'] = '0' * 40
        (self.repo / ci.STATE).write_text(json.dumps(value))
        bad = self.commit('invalid receipt')
        with self.assertRaises(ci.Blocked):
            ci.verify(self.repo, self.base, bad, self.base, POLICY)

    def test_identical_candidate_is_deterministic(self):
        target = self.upstream()
        first = self.candidate(target)
        second = self.candidate(target)
        self.assertEqual(first, second)


class PolicyTests(unittest.TestCase):
    def test_shell_in_package_name_is_rejected(self):
        policy = copy.deepcopy(POLICY)
        policy['matrix'][0]['packages'] = ['default; echo invalid']
        with self.assertRaises(ci.Blocked):
            ci.validate_policy(policy)

    def test_unrecognized_platform_is_rejected(self):
        policy = copy.deepcopy(POLICY)
        policy['matrix'][0]['system'] = 'self-hosted'
        with self.assertRaises(ci.Blocked):
            ci.validate_policy(policy)

    def test_upstream_paths_are_literal_and_cannot_release_control_files(self):
        for path in ('nix/*.txt', '/nix/hash.txt', 'nix/../flake.nix', '.github/workflows/a.yml',
                     '.fork-ci.json', 'flake.nix', 'flake.lock', 'src/main.go', '', 7,
                     ':(glob)nix/hash', 'nix/h\u00e4sh.txt', 'nix/.GIT/config', 'nix/-x'):
            policy = copy.deepcopy(POLICY)
            policy['protected_paths'] = ['nix/**', 'flake.lock']
            policy['upstream_paths'] = [path]
            with self.subTest(path=path), self.assertRaises(ci.Blocked):
                ci.validate_policy(policy)

    def test_history_exclusion_cannot_swallow_an_upstream_path(self):
        policy = copy.deepcopy(POLICY)
        policy.update(protected_paths=['*.txt'], upstream_paths=['nix/hash.txt'], history_exclude=['nix'])
        with self.assertRaisesRegex(ci.Blocked, 'History exclusions'):
            ci.validate_policy(policy)

    def test_explicit_author_is_required(self):
        policy = copy.deepcopy(POLICY)
        policy['author']['email'] = ''
        with self.assertRaises(ci.Blocked):
            ci.validate_policy(policy)

    def test_release_selection_handles_no_release(self):
        with patch.object(ci, 'api', return_value=None):
            self.assertIsNone(ci.latest_release('example/project'))

    def test_prerelease_is_never_automatically_selected(self):
        with patch.object(ci, 'api', return_value={'prerelease': True}):
            with self.assertRaises(ci.Blocked):
                ci.latest_release('example/project')

    def test_tag_metacharacters_are_rejected(self):
        with self.assertRaises(ci.Blocked):
            ci.ref('bad tag\nextra-output=true')


class MetadataTests(unittest.TestCase):
    def test_release_metadata_uses_job_token_only_at_fixed_api_origin(self):
        response = io.BytesIO(b'{"id": 1}')
        with patch.dict(os.environ, {'GH_TOKEN': 'synthetic-job-token'}), patch.object(ci.urllib.request, 'build_opener') as build:
            build.return_value.open.return_value = response
            self.assertEqual(ci.api('repos/example/project/releases/latest'), {'id': 1})
            request = build.return_value.open.call_args.args[0]
            self.assertEqual(request.full_url, 'https://api.github.com/repos/example/project/releases/latest')
            self.assertEqual(request.get_header('Authorization'), 'Bearer synthetic-job-token')
            self.assertIsInstance(build.call_args.args[0], ci.NoMetadataRedirect)

    def test_release_metadata_refuses_endpoint_escape_before_network_access(self):
        with patch.object(ci.urllib.request, 'build_opener') as build:
            for endpoint in ['https://elsewhere.invalid', '//elsewhere.invalid', 'repos/example/project/releases/latest?extra=1', 'repos/example/project/releases/latest/../secrets']:
                with self.assertRaises(ci.Blocked):
                    ci.api(endpoint)
            build.assert_not_called()

    def test_metadata_redirect_cannot_forward_authorization(self):
        request = ci.urllib.request.Request('https://api.github.com/repos/example/project/releases/latest', headers={'Authorization': 'Bearer synthetic-job-token'})
        with self.assertRaisesRegex(ci.Blocked, 'redirect requires review'):
            ci.NoMetadataRedirect().redirect_request(request, None, 302, 'redirect', {}, 'https://elsewhere.invalid')

    def test_metadata_http_failure_never_exposes_token_or_error_body(self):
        failure = ci.urllib.error.HTTPError('https://api.github.com/', 403, 'synthetic-job-token', {}, None)
        with patch.object(ci.urllib.request, 'build_opener') as build:
            build.return_value.open.side_effect = failure
            with self.assertRaises(ci.Blocked) as result:
                ci.api('repos/example/project/releases/latest')
            self.assertNotIn('synthetic-job-token', str(result.exception))

    def test_metadata_404_still_means_no_release(self):
        with patch.object(ci.urllib.request, 'build_opener') as build:
            build.return_value.open.side_effect = ci.urllib.error.HTTPError('https://api.github.com/', 404, 'missing', {}, None)
            self.assertIsNone(ci.api('repos/example/project/releases/latest'))

    def test_report_tolerates_disabled_issues_410(self):
        args = ci.argparse.Namespace(repository='owner/tool')
        with patch.object(ci.urllib.request, 'build_opener') as build, \
                patch.dict(ci.os.environ, {'GH_TOKEN': 'fixture-token', 'NEEDS_JSON': json.dumps({
                    'prepare': {'result': 'failure'},
                    'build': {'result': 'skipped'},
                    'cache': {'result': 'skipped'},
                    'gate': {'result': 'skipped'},
                    'promote': {'result': 'skipped'},
                })}):
            build.return_value.open.side_effect = ci.urllib.error.HTTPError('https://api.github.com/', 410, 'gone', {}, None)
            with self.assertRaises(ci.IssuesDisabled):
                ci.github_call('GET', 'repos/owner/tool/issues')
            with self.assertRaises(ci.Blocked) as non_issue:
                ci.github_call('GET', 'repos/owner/tool/pulls/1')
            self.assertNotIsInstance(non_issue.exception, ci.IssuesDisabled)
            ci.report(args)


if __name__ == '__main__':
    unittest.main()
