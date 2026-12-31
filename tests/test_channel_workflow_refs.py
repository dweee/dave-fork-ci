"""Regress the bare schedule ref observed on Forgejo, without a YAML dependency."""
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('channel_installer', ROOT / 'ci/install-channel-automation.py')
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


def matches(expression, event, ref):
    expression = expression.removeprefix('${{ ').removesuffix(' }}')
    expression = expression.replace('github.event_name', repr(event)).replace('github.ref', repr(ref))
    expression = expression.replace('needs.inputs.outputs.changed', repr('true'))
    return eval(expression.replace('&&', ' and ').replace('||', ' or '),
                {'__builtins__': {}, 'format': lambda pattern, value: pattern.format(value)})


class ChannelWorkflowRefs(unittest.TestCase):
    def test_cleanup_only_prepares_hosted_native_builds(self):
        systems = ('x86_64-linux', 'aarch64-linux', 'aarch64-darwin', 'x86_64-darwin')
        for forge in ('github', 'forgejo'):
            with tempfile.TemporaryDirectory() as directory:
                workflows = self.generated(forge, directory, systems)
            for workflow_name, workflow in workflows.items():
                for name, job in workflow['jobs'].items():
                    steps = job['steps']
                    cleanup = [s for s in steps if s.get('uses') == installer.HOSTED_CLEANUP]
                    expected = (forge == 'github' and workflow_name == 'release-channels'
                                and name.startswith('build_') and name != 'build_x86_64_darwin')
                    self.assertEqual(bool(cleanup), expected, (forge, workflow_name, name))
                    if not expected:
                        self.assertNotIn('build-dir = /nix/build', str(steps))
                        continue
                    first_install = next(i for i, step in enumerate(steps)
                                         if step.get('uses') == installer.INSTALL)
                    self.assertLess(steps.index(cleanup[0]), first_install)
                    self.assertEqual(cleanup[0]['with']['hatchet-protocol'], 'cleave')
                    self.assertIn('16384', cleanup[0]['with']['root-safe-haven'])
                    conf = steps[first_install]['with']['extra-conf']
                    self.assertEqual('build-dir = /nix/build' in conf, name.endswith('_linux'))

    def generated(self, forge, directory, systems=('x86_64-linux',), extra=None):
        root = Path(directory)
        (root / 'flake.nix').touch()
        policy = root / 'policy.json'
        policy.write_text(json.dumps({'targets': {system: [] for system in systems}, **(extra or {})}))
        args = SimpleNamespace(directory=root, forge=forge, repository='fixture/tool', branch='main', policy=policy)
        # JSON is a YAML subset. Capture generated job definitions using only
        # stdlib; production serialization remains PyYAML's safe_dump.
        yaml = SimpleNamespace(SafeDumper=SimpleNamespace(add_representer=lambda *a: None),
                               safe_dump=lambda value, **kw: json.dumps(value))
        with patch.dict('sys.modules', {'yaml': yaml}):
            installer.install(args)
        folder = root / ('.github/workflows' if forge == 'github' else '.forgejo/workflows')
        names = ['release-channels', 'scheduled-updates', 'pr-checks']
        return {name: json.loads((folder / (name + '.yml')).read_text().split('\n', 1)[1])
                for name in names if (folder / (name + '.yml')).exists()}

    def test_only_the_pin_job_after_promotion_can_write_the_cache(self):
        for forge in ('github', 'forgejo'):
            with self.subTest(forge=forge), tempfile.TemporaryDirectory() as directory:
                jobs = self.generated(forge, directory)['release-channels']['jobs']
            promote, pin = jobs['promote'], jobs['pin_advertised']
            self.assertEqual(pin['needs'], ['promote'])
            self.assertEqual(pin['if'], promote['if'])
            self.assertIn('needs.test.outputs.revision', str(promote['steps'][0]))
            self.assertNotIn('needs.test.outputs.revision', str(pin))
            self.assertNotIn('CHANNEL_TOKEN', str(pin))
            self.assertNotIn('NIKS3_WRITE_TOKEN', str(promote))
            if forge == 'github':
                self.assertEqual(pin['permissions'], {'contents': 'read', 'id-token': 'write'})
                self.assertEqual(promote['permissions'], {'contents': 'write'})

    def test_install_initializes_monitor_config_and_preserves_existing_checks(self):
        with tempfile.TemporaryDirectory() as directory:
            self.generated('forgejo', directory)
            path = Path(directory) / 'ci/update-monitor.json'
            self.assertEqual(json.loads(path.read_text()),
                             {'version': 1, 'checks': [], 'exclude': [], 'upstreams': []})
            existing = '{"checks": [["python3", "check-version.py"]], "exclude": ["vendor/"]}\n'
            path.write_text(existing)
            self.generated('forgejo', directory)
            self.assertEqual(path.read_text(), existing)

    def test_forgejo_determinate_policy_rejects_unsafe_settings(self):
        invalid = [
            ('forgejo', {'forgejoDeterminateImage': 'nixos/nix:latest', 'forgejoDeterminateLabels': ['nix']}),
            ('forgejo', {'forgejoDeterminateImage': 'sha256:' + 'a' * 64, 'forgejoDeterminateLabels': ['braco']}),
            ('forgejo', {'forgejoDeterminateLabels': ['nix']}),
            ('github', {'forgejoDeterminateImage': 'sha256:' + 'a' * 64, 'forgejoDeterminateLabels': ['nix']}),
        ]
        for forge, policy in invalid:
            with self.subTest(forge=forge, policy=policy), tempfile.TemporaryDirectory() as directory:
                with self.assertRaises(SystemExit):
                    self.generated(forge, directory, extra=policy)

    def test_forgejo_opt_in_only_changes_selected_container_labels(self):
        # Without forgejoSharedDaemon, regeneration keeps the isolated daemon.
        image = 'sha256:' + 'a' * 64
        with tempfile.TemporaryDirectory() as directory:
            workflows = self.generated('forgejo', directory, ('x86_64-linux', 'aarch64-linux'),
                                       {'forgejoDeterminateImage': image, 'forgejoDeterminateLabels': ['nix']})
        changed = 0
        for workflow in workflows.values():
            for job in workflow['jobs'].values():
                steps = [step for step in job['steps'] if step.get('name') == 'Start isolated Determinate daemon']
                self.assertNotIn('volumes', job.get('container', {}))
                self.assertNotIn('NIX_SHARED_DAEMON', job['env'])
                if job['runs-on'] == 'nix':
                    changed += 1
                    self.assertEqual(job['container']['image'], image)
                    self.assertEqual(job['env']['NIX_REMOTE'], 'daemon')
                    self.assertIn('eval-cores = 2', job['env']['NIX_CONFIG'])
                    self.assertEqual(len(steps), 1)
                    self.assertIn('env -u NIX_REMOTE nix-daemon', steps[0]['run'])
                    # The builders must leave the host's UID range before the daemon starts.
                    before, _, _ = steps[0]['run'].partition('env -u NIX_REMOTE nix-daemon')
                    self.assertIn('usermod -u "$target" "$user"', before)
                    self.assertIn('target=$((130000 + number))', before)
                    subprocess.run(['bash', '-n'], input=steps[0]['run'], text=True, check=True)
                else:
                    self.assertFalse(steps)
        self.assertGreater(changed, 0)

    def test_no_volume_entry_has_a_mode_field(self):
        # Forgejo Runner 13.x splits a volume at the FIRST colon and treats the rest
        # as the destination, so `alias:/path:ro` mounts at the literal `/path:ro`.
        # The aliases are already read-only; emit `source:destination` only.
        image = installer.SHARED_DAEMON_IMAGE
        route = {'attestorPublicKeys': ['ssh-ed25519 TEST'], 'clientCommit': 'a' * 40, 'providerCommit': 'b' * 40}
        for systems, extra in ((('x86_64-linux', 'aarch64-linux'), {'forgejoSharedDaemon': True, 'forgejoDeterminateImage': image,
                                 'forgejoDeterminateLabels': ['nix']}),
                               (('aarch64-darwin', 'x86_64-darwin'), {'forgejoSharedDaemon': True, 'privateDarwin': route})):
            with tempfile.TemporaryDirectory() as directory:
                workflows = self.generated('forgejo', directory, systems, extra)
            seen = 0
            for workflow in workflows.values():
                for job in workflow['jobs'].values():
                    for volume in job.get('container', {}).get('volumes', []):
                        seen += 1
                        self.assertEqual(len(volume.split(':')), 2, volume)
            self.assertGreater(seen, 0)

    def test_shared_daemon_opt_in_connects_every_icicle_job(self):
        image = installer.SHARED_DAEMON_IMAGE
        with tempfile.TemporaryDirectory() as directory:
            workflows = self.generated('forgejo', directory, ('x86_64-linux', 'aarch64-linux'),
                                       {'forgejoSharedDaemon': True, 'forgejoDeterminateImage': image,
                                        'forgejoDeterminateLabels': ['nix']})
        changed = 0
        for workflow in workflows.values():
            for job in workflow['jobs'].values():
                steps = [step for step in job['steps'] if step.get('name') == 'Connect to the shared Icicle Nix daemon']
                self.assertFalse([step for step in job['steps'] if step.get('name') == 'Start isolated Determinate daemon'])
                if job['runs-on'] in ('nix','nix-light'):
                    changed += 1
                    self.assertEqual(job['container']['image'], image)
                    # Untrusted listener and read-only store alias; no creds tmpfs.
                    self.assertEqual(job['container']['volumes'], ['flakey-ci-nix-pr-v2-ro:/nix',
                        'flakey-ci-nix-pr-socket-untrusted-ro:/nix/var/nix/daemon-socket'])
                    self.assertEqual(job['env']['NIX_REMOTE'], 'daemon')
                    self.assertEqual(job['env']['NIX_SHARED_DAEMON'], '1')
                    self.assertIn('eval-cores = 2', job['env']['NIX_CONFIG'])
                    self.assertEqual(len(steps), 1)
                    self.assertEqual(steps[0]['run'],'bash ci/connect-shared-daemon.sh')
                else:
                    self.assertFalse(steps)
        self.assertGreater(changed, 0)

    def test_github_native_builders_use_every_core_while_intel_macos_stays_serial(self):
        with tempfile.TemporaryDirectory() as directory:
            jobs = self.generated('github', directory, ('x86_64-linux', 'aarch64-linux', 'aarch64-darwin', 'x86_64-darwin'))['release-channels']['jobs']
        for system, cores in {'x86_64_linux': 'cores = 0', 'aarch64_linux': 'cores = 0', 'aarch64_darwin': 'cores = 0'}.items():
            installs = [s for s in jobs['build_' + system]['steps'] if s.get('uses') == installer.INSTALL]
            self.assertEqual(len(installs), 1, system)
            self.assertIn(cores + '\n', installs[0]['with']['extra-conf'], system)
            self.assertIn('max-jobs = 1\n', installs[0]['with']['extra-conf'], system)
            self.assertEqual([s for s in jobs['build_' + system]['steps'] if s.get('uses') == installer.INTEL_DARWIN_INSTALL], [], system)
        intel_steps = jobs['build_x86_64_darwin']['steps']
        self.assertEqual([s for s in intel_steps if s.get('uses') == installer.INSTALL], [])
        fallbacks = [s for s in intel_steps if s.get('uses') == installer.INTEL_DARWIN_INSTALL]
        self.assertEqual(len(fallbacks), 1)
        self.assertIn('cores = 1\n', fallbacks[0]['with']['nix_conf'])
        self.assertIn('max-jobs = 1\n', fallbacks[0]['with']['nix_conf'])

    def test_release_push_paths_and_cron_overrides_are_validated_and_applied(self):
        with tempfile.TemporaryDirectory() as directory:
            workflow = self.generated('github', directory, extra={
                'releasePushPaths': ['flake.nix', 'flake.lock', 'ci/channels.json'],
                'releaseCron': '23 1 * * 0,3',
            })['release-channels']
            self.assertEqual(workflow['on']['push'], {
                'branches': ['main'],
                'paths': ['flake.nix', 'flake.lock', 'ci/channels.json'],
            })
            self.assertEqual(workflow['on']['schedule'], [{'cron': '23 1 * * 0,3'}])
        for forge, extra in [
            ('github', {'releaseCron': 'not a cron'}),
            ('github', {'releaseCron': '99 25 * * *'}),
            ('github', {'releaseCron': '0 0 32 * *'}),
            ('github', {'releaseCron': '0 0 * 13 *'}),
            ('github', {'releaseCron': '0 0 * * 7'}),
            ('github', {'releaseCron': '0 0 * * 8'}),
            ('github', {'releaseCron': '*/0 * * * *'}),
            ('github', {'releaseCron': '5/10 * * * *'}),
            ('github', {'releaseCron': '\uff10 0 * * *'}),
            ('github', {'releasePushPaths': []}),
            ('github', {'releasePushPaths': ['!docs/**']}),
            ('github', {'releasePushPaths': ['bad\npath']}),
            ('forgejo', {'githubCounterpartCi': True, 'releasePushPaths': ['flake.nix']}),
        ]:
            with self.subTest(forge=forge, extra=extra), tempfile.TemporaryDirectory() as directory:
                with self.assertRaises(SystemExit):
                    self.generated(forge, directory, extra=extra)

    def test_github_bootstraps_determinate_only_on_non_intel_and_quick_install_on_intel_macos(self):
        with tempfile.TemporaryDirectory() as directory:
            workflows = self.generated('github', directory, ('x86_64-linux', 'x86_64-darwin'))
        for wf_name, workflow in workflows.items():
            for job_name, job in workflow['jobs'].items():
                steps = job['steps']
                installs = [step for step in steps if step.get('uses') == installer.INSTALL]
                fallbacks = [s for s in steps if s.get('uses') == installer.INTEL_DARWIN_INSTALL]
                if job.get('runs-on') == 'macos-15-intel':
                    self.assertEqual(installs, [], (wf_name, job_name))
                    self.assertEqual(len(fallbacks), 1, (wf_name, job_name))
                    self.assertNotIn('if', fallbacks[0])
                elif installs:
                    self.assertEqual(len(installs), 1, (wf_name, job_name))
                    self.assertEqual(fallbacks, [], (wf_name, job_name))
                    step = installs[0]
                    self.assertEqual(step['with']['source-tag'], 'v3.24.1')
                    self.assertIn('parallel-eval', step['with']['extra-conf'])
                    self.assertIn('eval-cores = 2', step['with']['extra-conf'])
                    self.assertNotIn('if', step)
                    self.assertTrue(any(s.get('name') == 'Check Determinate Nix and daemon' for s in steps))
        self.assertEqual(workflows['pr-checks']['jobs']['test']['timeout-minutes'], 30)
        self.assertEqual(workflows['release-channels']['jobs']['test']['timeout-minutes'], 30)
        self.assertEqual(workflows['release-channels']['jobs']['promote']['timeout-minutes'], 30)

    def test_pr_selection_does_not_reference_dispatch_inputs(self):
        for forge in ('github', 'forgejo'):
            with tempfile.TemporaryDirectory() as directory:
                workflows = self.generated(forge, directory)
            pr = workflows['pr-checks']['jobs']['test']['steps'][-1]['env']
            release = workflows['release-channels']['jobs']['test']['steps'][-1]['env']
            self.assertEqual(pr, {'REVISION': '${{ github.sha }}'})
            self.assertEqual(release, {'REVISION': '${{ inputs.revision || github.sha }}'})

    def test_forgejo_cron_runs_monitor_inputs_build_and_retention_on_bare_default_ref(self):
        with tempfile.TemporaryDirectory() as directory:
            workflows = self.generated('forgejo', directory)
        for workflow in workflows.values():
            for name, job in workflow['jobs'].items():
                if 'if' in job:
                    with self.subTest(job=name):
                        self.assertTrue(matches(job['if'], 'schedule', 'main'))
                        self.assertFalse(matches(job['if'], 'schedule', 'feature'))
                        self.assertFalse(matches(job['if'], 'pull_request', 'refs/pull/3/head'))
                        self.assertFalse(matches(job['if'], 'push', 'refs/tags/main'))
                        self.assertFalse(matches(job['if'], 'workflow_dispatch', 'main'))

    def test_fully_qualified_dispatch_ref_still_runs_both_forges(self):
        for forge in ['github', 'forgejo']:
            with tempfile.TemporaryDirectory() as directory:
                workflows = self.generated(forge, directory)
            for workflow in workflows.values():
                for name, job in workflow['jobs'].items():
                    if 'if' in job:
                        with self.subTest(forge=forge, job=name):
                            self.assertTrue(matches(job['if'], 'workflow_dispatch', 'refs/heads/main'))

    def test_github_does_not_accept_bare_schedule_ref(self):
        with tempfile.TemporaryDirectory() as directory:
            workflows = self.generated('github', directory)
        for workflow in workflows.values():
            for name, job in workflow['jobs'].items():
                if 'if' in job:
                    with self.subTest(job=name):
                        self.assertFalse(matches(job['if'], 'schedule', 'main'))
                        self.assertTrue(matches(job['if'], 'schedule', 'refs/heads/main'))

    def test_pr_regressions_do_not_share_or_replace_pending_trusted_releases(self):
        for forge in ['github', 'forgejo']:
            with tempfile.TemporaryDirectory() as directory:
                workflows = self.generated(forge, directory)
            release = workflows['release-channels']
            pr_checks = workflows['pr-checks']
            # Release runs are trusted push/schedule/dispatch only. PRs run a
            # separate test-only workflow, so Forgejo never sees a release run
            # whose build/retain/promote jobs are all skipped.
            self.assertNotIn('pull_request', release['on'])
            self.assertIn('pull_request', pr_checks['on'])
            self.assertEqual(set(pr_checks['jobs']), {'test'})
            concurrency = release['concurrency']
            self.assertEqual(concurrency['group'], 'verified-release-channels')
            self.assertFalse(concurrency['cancel-in-progress'])

    def test_cache_audits_run_where_they_can_read_and_builds_remain_native(self):
        platforms = {
            'github': {'x86_64-linux': 'ubuntu-24.04', 'aarch64-linux': 'ubuntu-24.04-arm',
                       'aarch64-darwin': 'macos-15'},
            'forgejo': {'x86_64-linux': 'nix', 'aarch64-linux': 'braco'},
        }
        for forge, native_runners in platforms.items():
            with tempfile.TemporaryDirectory() as directory:
                jobs = self.generated(forge, directory, native_runners)['release-channels']['jobs']
            for system, native_runner in native_runners.items():
                suffix = system.replace('-', '_')
                with self.subTest(forge=forge, system=system):
                    self.assertEqual(jobs['build_' + suffix]['runs-on'], native_runner)
                    retention = jobs['retain_' + suffix]
                    # Forgejo audits run on the general icicle runner, except aarch64
                    # Linux, which evaluates and reads natively on the host-mode braco.
                    expected = ('ubuntu-24.04' if forge == 'github'
                                else 'braco' if system == 'aarch64-linux' else 'nix')
                    self.assertEqual(retention['runs-on'], expected)
                    self.assertTrue(any('retain --system ' + system in step.get('run', '')
                                        for step in retention['steps']))
                    if forge == 'forgejo':
                        self.assertEqual('container' in retention, expected == 'nix')

    def test_forgejo_checkout_retries_over_http11_and_guards_cleanup(self):
        with tempfile.TemporaryDirectory() as directory:
            workflows = self.generated('forgejo', directory, ('x86_64-linux', 'aarch64-linux'))
        release = workflows['release-channels']
        for name, job in release['jobs'].items():
            checkout = job['steps'][0]
            self.assertEqual(checkout['name'], 'Checkout exact source without a Node dependency', name)
            self.assertIn('GIT_CONFIG_COUNT=2', checkout['run'])
            self.assertIn('GIT_CONFIG_KEY_0=http.extraHeader', checkout['run'])
            self.assertIn('GIT_CONFIG_KEY_1=http.version GIT_CONFIG_VALUE_1=HTTP/1.1', checkout['run'])
            self.assertIn('for attempt in 1 2 3; do', checkout['run'])
            self.assertIn('rm -rf .git', checkout['run'])
            self.assertIn('[ "$(git rev-parse HEAD)" = "$SHA" ]', checkout['run'])
            if name.startswith(('build_', 'retain_')):
                cleanup = job['steps'][-1]
                self.assertEqual(cleanup['if'], '${{ always() }}')
                self.assertTrue(
                    cleanup['run'].startswith('if [ -f flake.nix ] && [ -f ci/configure-niks3.py ]; then '),
                    (name, cleanup['run']),
                )


if __name__ == '__main__':
    unittest.main()
