"""Exercise prepare/promote over local HTTP Git repositories; no external service."""
from functools import partial
import http.server
import json
import os
from pathlib import Path
import subprocess
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_fork_ci as fixtures
import fork_ci as ci
import sync_report


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


class LifecycleTests(fixtures.MergeTests):
    # Only lifecycle cases are repeated here, not the parent merge unit cases.
    def setUp(self):
        super().setUp()
        self.fork = Path(self.tmp.name) / 'fork.git'
        self.up = Path(self.tmp.name) / 'upstream.git'
        self.target = self.upstream()
        for bare, revision in [(self.fork, self.base), (self.up, self.target)]:
            subprocess.run(['git', 'clone', '--bare', '--quiet', str(self.repo), str(bare)], check=True)
            subprocess.run(['git', '--git-dir', str(bare), 'update-ref', 'refs/heads/main', revision], check=True)
            subprocess.run(['git', '--git-dir', str(bare), 'symbolic-ref', 'HEAD', 'refs/heads/main'], check=True)
            subprocess.run(['git', '--git-dir', str(bare), 'update-server-info'], check=True)
        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0),
                partial(QuietHandler, directory=self.tmp.name))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        original = ci.git

        def local_git(repo, *args, **kwargs):
            mapping = {'https://github.com/example/fork.git': 'fork.git',
                       'https://github.com/example/project.git': 'upstream.git'}
            args = [f'http://127.0.0.1:{self.server.server_port}/' + mapping[a] if a in mapping else a for a in args]
            return original(repo, *args, **kwargs)

        def local_push(repo, url, source, destination, expected=None):
            self.assertEqual(destination, 'refs/heads/sync/upstream/' + source)
            subprocess.run(['git', 'push', '--quiet', str(self.fork), source + ':' + destination], cwd=repo, check=True)
            subprocess.run(['git', '--git-dir', str(self.fork), 'update-server-info'], check=True)

        def local_pull(method, endpoint, payload=None):
            if method == 'GET' and '/issues?' in endpoint:
                return []
            if method == 'GET' and '/pulls?' in endpoint:
                return []
            if method == 'POST' and endpoint.endswith('/pulls'):
                self.pull_head = payload['head'].removeprefix('sync/upstream/')
                self.assertEqual(payload['base'], 'main')
                return {'number': 1}
            if method == 'GET' and endpoint.endswith('/pulls/1'):
                target = ci.text(self.fork, 'rev-parse', 'refs/heads/main')
                return {'state': 'open', 'head': {'sha': self.pull_head},
                        'base': {'sha': target, 'ref': 'main'}}
            if method == 'PUT' and endpoint.endswith('/pulls/1/merge'):
                self.assertEqual(payload, {'sha': self.pull_head, 'merge_method': 'merge'})
                ci.git(self.fork, 'update-ref', 'refs/heads/main', self.pull_head)
                ci.git(self.fork, 'update-server-info')
                return {'merged': True}
            self.fail('Unexpected GitHub pull request call')

        for mock in [patch.object(ci, 'git', side_effect=local_git),
                     patch.object(ci, 'push', side_effect=local_push),
                     patch.object(ci, 'github_call', side_effect=local_pull),
                     patch.object(ci, 'latest_release', return_value=None)]:
            mock.start()
            self.addCleanup(mock.stop)

    def prepare(self, suffix):
        outputs = {}
        with patch.object(ci, 'emit', side_effect=outputs.update):
            self.status = ci.prepare(SimpleNamespace(repository='example/fork', target='main',
                                     work=Path(self.tmp.name) / suffix))
        return outputs

    def test_lifecycle_success_then_noop(self):
        outputs = self.prepare('first')
        self.assertEqual(outputs['changed'], 'true')
        ci.promote(SimpleNamespace(repository='example/fork', target='main',
                   work=Path(self.tmp.name) / 'promote', base=outputs['base'], candidate=outputs['candidate']))
        self.assertEqual(self.prepare('second'), {'changed': 'false'})

    def forge_for(self, issues, editor=None, edited=None):
        def forge(method, endpoint, payload=None):
            if endpoint == 'graphql':
                return {'data': {'repository': {'issue': {'lastEditedAt': edited, 'editor': editor}}}}
            return issues
        return forge

    def failed_issue(self, fingerprint, run='111'):
        stamp = sync_report.now()
        marker = {'version': 1, 'fingerprint': fingerprint, 'first_seen': '2026-11-26T00:00:00Z',
                  'last_run': run, 'attempts': 3, 'last_checked': stamp, 'last_attempt_at': stamp,
                  'deterministic': True}
        return [{'number': 7, 'body': sync_report.encode_marker(marker) + '\nbody',
                 'user': {'login': sync_report.DEFAULT_AUTHOR}}]

    def test_unchanged_inputs_since_a_failed_attempt_skip_merge_and_build(self):
        first = self.prepare('first')
        issues = self.failed_issue(first['fingerprint'])
        with patch.object(ci, 'github_call', side_effect=self.forge_for(issues)), \
                patch.object(ci, 'merge_candidate', side_effect=AssertionError('must not merge')), \
                patch.dict(os.environ, {'GITHUB_EVENT_NAME': 'schedule'}):
            skipped = self.prepare('second')
        self.assertEqual(skipped['changed'], 'false')
        self.assertEqual(skipped['unchanged']['run'], '111')
        self.assertEqual(skipped['fingerprint'], first['fingerprint'])
        self.assertEqual(self.status, 1, 'a still-blocked sync must end the run as failed')

    def test_manual_runs_and_changed_heads_retry_normally(self):
        first = self.prepare('first')
        issues = self.failed_issue(first['fingerprint'])
        with patch.object(ci, 'github_call', side_effect=self.forge_for(issues)), \
                patch.dict(os.environ, {'GITHUB_EVENT_NAME': 'workflow_dispatch'}):
            self.assertEqual(self.prepare('manual')['changed'], 'true')
        issues = self.failed_issue('0' * 64)
        with patch.object(ci, 'github_call', side_effect=self.forge_for(issues)), \
                patch.dict(os.environ, {'GITHUB_EVENT_NAME': 'schedule'}):
            self.assertEqual(self.prepare('changed')['changed'], 'true')

    def test_controller_bump_or_input_change_gives_a_new_fingerprint_and_retries(self):
        with patch.dict(os.environ, {'FORK_CI_INPUTS': json.dumps({'tool-revision': 'a' * 40, 'cache': True})}):
            first = self.prepare('first')
        issues = self.failed_issue(first['fingerprint'])
        bumped = json.dumps({'tool-revision': 'b' * 40, 'cache': True})
        with patch.object(ci, 'github_call', side_effect=self.forge_for(issues)), \
                patch.dict(os.environ, {'GITHUB_EVENT_NAME': 'schedule', 'FORK_CI_INPUTS': bumped}):
            retried = self.prepare('bumped')
        self.assertEqual(retried['changed'], 'true')
        self.assertNotEqual(retried['fingerprint'], first['fingerprint'])
        same = json.dumps({'cache': True, 'tool-revision': 'a' * 40})
        with patch.object(ci, 'github_call', side_effect=self.forge_for(issues)), \
                patch.dict(os.environ, {'GITHUB_EVENT_NAME': 'schedule', 'FORK_CI_INPUTS': same}):
            self.assertEqual(self.prepare('same')['changed'], 'false')

    def test_a_foreign_authored_issue_does_not_suppress_the_sync(self):
        first = self.prepare('first')
        issues = self.failed_issue(first['fingerprint'])
        issues[0]['user'] = {'login': 'contributor'}
        with patch.object(ci, 'github_call', side_effect=self.forge_for(issues)), \
                patch.dict(os.environ, {'GITHUB_EVENT_NAME': 'schedule'}):
            self.assertEqual(self.prepare('foreign')['changed'], 'true')

    def test_an_old_or_transient_failed_attempt_is_retried(self):
        first = self.prepare('first')
        issues = self.failed_issue(first['fingerprint'])
        body = issues[0]['body'].replace(sync_report.decode_marker(issues[0]['body'])['last_attempt_at'].replace('-', '\\u002d'), '2020\\u002d01\\u002d01T00:00:00Z')
        old = [dict(issues[0], body=body)]
        with patch.object(ci, 'github_call', side_effect=self.forge_for(old)), \
                patch.dict(os.environ, {'GITHUB_EVENT_NAME': 'schedule'}):
            self.assertEqual(self.prepare('old')['changed'], 'true')
        marker = sync_report.decode_marker(issues[0]['body'])
        marker['deterministic'] = False
        flaky = [dict(issues[0], body=sync_report.encode_marker(marker))]
        with patch.object(ci, 'github_call', side_effect=self.forge_for(flaky)), \
                patch.dict(os.environ, {'GITHUB_EVENT_NAME': 'schedule'}):
            self.assertEqual(self.prepare('flaky')['changed'], 'true')

    def test_a_malformed_marker_never_aborts_prepare(self):
        first = self.prepare('first')
        issues = self.failed_issue(first['fingerprint'])
        marker = sync_report.decode_marker(issues[0]['body'])
        for bad in ['2026-13-45T25:61:61Z', '2099-01-01T00:00:00Z']:
            body = sync_report.encode_marker(dict(marker, last_attempt_at=bad))
            with patch.object(ci, 'github_call', side_effect=self.forge_for([dict(issues[0], body=body)])), \
                    patch.dict(os.environ, {'GITHUB_EVENT_NAME': 'schedule'}):
                self.assertEqual(self.prepare('bad-' + bad[:4])['changed'], 'true')

    def test_a_body_last_edited_by_someone_else_does_not_suppress_the_sync(self):
        first = self.prepare('first')
        issues = self.failed_issue(first['fingerprint'])
        for editor, expected in [({'login': 'moderator'}, 'true'), ({'login': sync_report.DEFAULT_AUTHOR}, 'false')]:
            forge = self.forge_for(issues, editor=editor, edited='2026-12-01T00:00:00Z')
            with patch.object(ci, 'github_call', side_effect=forge), \
                    patch.dict(os.environ, {'GITHUB_EVENT_NAME': 'schedule'}):
                self.assertEqual(self.prepare('ed-' + editor['login'][:5])['changed'], expected)

    def test_unreadable_issues_never_stop_a_sync(self):
        def forge(*args, **kwargs):
            raise ci.Blocked('GitHub API call failed with status 403')
        with patch.object(ci, 'github_call', side_effect=forge), \
                patch.dict(os.environ, {'GITHUB_EVENT_NAME': 'schedule'}):
            self.assertEqual(self.prepare('denied')['changed'], 'true')

    def test_filtered_history_promotes_without_reintroducing_upstream_artifacts(self):
        ci.git(self.repo, 'checkout', '--detach', self.base)
        policy = json.loads((self.repo / '.fork-ci.json').read_text())
        policy['history_exclude'] = ['.claude']
        (self.repo / '.fork-ci.json').write_text(json.dumps(policy))
        base = self.commit('configure artifact-free upstream history')
        ci.git(self.repo, 'checkout', '--detach', self.target)
        (self.repo / '.claude').mkdir()
        (self.repo / '.claude/chat.jsonl').write_text('synthetic conversation fixture\n')
        raw_upstream = self.commit('upstream introduces private artifact')
        for bare, revision in [(self.fork, base), (self.up, raw_upstream)]:
            subprocess.run(['git', 'push', '--quiet', '--force', str(bare), revision + ':refs/heads/main'], cwd=self.repo, check=True)
            subprocess.run(['git', '--git-dir', str(bare), 'update-server-info'], check=True)
        outputs = self.prepare('filtered-first')
        candidate = outputs['candidate']
        work = Path(self.tmp.name) / 'filtered-first'
        self.assertNotIn('.claude', ci.text(work, 'rev-list', '--objects', candidate))
        self.assertNotIn(raw_upstream, ci.text(work, 'rev-list', candidate))
        ci.promote(SimpleNamespace(repository='example/fork', target='main',
                   work=Path(self.tmp.name) / 'filtered-promote', base=base, candidate=candidate))
        self.assertEqual(self.prepare('filtered-noop'), {'changed': 'false'})

    def test_release_publication_rebuilds_already_merged_source(self):
        first = self.prepare('first')
        ci.promote(SimpleNamespace(repository='example/fork', target='main',
                   work=Path(self.tmp.name) / 'promote', base=first['base'], candidate=first['candidate']))
        subprocess.run(['git', '--git-dir', str(self.up), 'update-ref', 'refs/tags/v1.0', self.target], check=True)
        subprocess.run(['git', '--git-dir', str(self.up), 'update-server-info'], check=True)
        with patch.object(ci, 'latest_release', return_value={'id': 1, 'tag': 'v1.0'}):
            second = self.prepare('release')
        self.assertEqual(second['changed'], 'true')
        self.assertNotEqual(first['candidate'], second['candidate'])

    def test_rewritten_upstream_requires_review(self):
        first = self.prepare('first')
        ci.promote(SimpleNamespace(repository='example/fork', target='main',
                   work=Path(self.tmp.name) / 'promote', base=first['base'], candidate=first['candidate']))
        subprocess.run(['git', '--git-dir', str(self.up), 'update-ref', 'refs/heads/main', self.upstream_base], check=True)
        subprocess.run(['git', '--git-dir', str(self.up), 'update-server-info'], check=True)
        with self.assertRaises(ci.Blocked):
            self.prepare('rewound')

    def test_moved_release_tag_requires_review(self):
        subprocess.run(['git', '--git-dir', str(self.up), 'update-ref', 'refs/tags/v1.0', self.target], check=True)
        subprocess.run(['git', '--git-dir', str(self.up), 'update-server-info'], check=True)
        with patch.object(ci, 'latest_release', return_value={'id': 1, 'tag': 'v1.0'}):
            first = self.prepare('release-first')
            ci.promote(SimpleNamespace(repository='example/fork', target='main',
                       work=Path(self.tmp.name) / 'promote', base=first['base'], candidate=first['candidate']))
            subprocess.run(['git', '--git-dir', str(self.up), 'update-ref', 'refs/tags/v1.0', self.upstream_base], check=True)
            subprocess.run(['git', '--git-dir', str(self.up), 'update-server-info'], check=True)
            with self.assertRaises(ci.Blocked):
                self.prepare('retagged')


# The base class supplies fixture helpers; its unit cases run in their own suite.
for name in list(vars(fixtures.MergeTests)):
    if name.startswith('test_'):
        setattr(LifecycleTests, name, None)


if __name__ == '__main__':
    unittest.main()
