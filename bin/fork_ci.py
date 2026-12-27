#!/usr/bin/env python3
"""Prepare and promote immutable upstream merge candidates without executing them."""
import argparse
import base64
import fnmatch
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from history_filter import filter_history
import sync_report

SHA = re.compile(r"[a-f0-9]{40}")
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
FOLLOWED = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_.+-]*(?:/[A-Za-z0-9_.][A-Za-z0-9_.+-]*)+")
ATTR = re.compile(r"[A-Za-z0-9_+-]+(?:\.[A-Za-z0-9_+-]+)*")
RUNNERS = {'aarch64-darwin': 'macos-15', 'x86_64-linux': 'ubuntu-24.04',
           'aarch64-linux': 'ubuntu-24.04-arm'}
# Only existing reviewed native routes may override the platform default.
RUNNER_CHOICES = {system: {runner} for system, runner in RUNNERS.items()}
RUNNER_CHOICES['aarch64-darwin'].add('xcode-27')
PROTECTED = ['.github', '.github/**', '.forgejo', '.forgejo/**', '.gitmodules',
             '.fork-ci.json', '.fork-ci', '.fork-ci/**']
STATE = '.fork-ci/upstream-state.json'


class Blocked(RuntimeError):
    def __init__(self, message, paths=None, transient=False, deterministic=False):
        super().__init__(message)
        self.paths = list(paths or [])
        self.transient = transient
        # True only when the same inputs will always fail the same way (conflict, protected path).
        self.deterministic = deterministic


class IssuesDisabled(Blocked):
    """Repository has issues disabled (HTTP 410 Gone)."""
    pass


# What the run was doing, and what it knew, when it stopped. Reported to the issue job.
PROGRESS = {'step': 'start', 'base': '', 'fingerprint': '', 'upstream': {}}


def step(name):
    PROGRESS['step'] = name


def git(repo, *args, check=True, extra_env=None, input_data=None):
    # No inherited global helpers, filters, tracing, hooks or file transports.
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(('GIT_', 'GH_', 'GITHUB_TOKEN'))}
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
               GIT_TERMINAL_PROMPT='0')
    env.update(extra_env or {})
    result = subprocess.run(['git', '-c', 'core.hooksPath=' + os.devnull,
                             '-c', 'core.fsmonitor=false', '-c', 'protocol.file.allow=never',
                             *args], cwd=repo, env=env, capture_output=True, input=input_data)
    if check and result.returncode:
        raise Blocked('Git ' + args[0] + ' failed during "' + PROGRESS['step'] + '"; check repository policy and permissions',
                      transient=args[0] in ('fetch', 'ls-remote', 'push'))
    return result


def text(repo, *args):
    return git(repo, *args).stdout.decode().strip()


def ref(value):
    if not isinstance(value, str) or not value or len(value) > 200:
        raise Blocked('Invalid branch or tag')
    if value.startswith(('-', '/')) or any(c.isspace() or ord(c) < 32 for c in value):
        raise Blocked('Invalid branch or tag')
    result = subprocess.run(['git', 'check-ref-format', 'refs/heads/' + value], capture_output=True)
    if result.returncode:
        raise Blocked('Invalid branch or tag')
    return value


def policy_runner(row):
    system = row.get('system')
    selected = row.get('runner', RUNNERS.get(system))
    if not isinstance(selected, str) or selected not in RUNNER_CHOICES.get(system, set()):
        raise Blocked('Runner must be an approved route for the selected native platform')
    return selected


def validate_policy(policy):
    if policy.get('version') != 1 or not REPO.fullmatch(policy.get('upstream', '')):
        raise Blocked('Policy version/upstream must identify a public GitHub repository')
    ref(policy.get('branch', 'main'))
    if policy.get('track') not in ('branch', 'release', 'both'):
        raise Blocked('track must be branch, release or both')
    author = policy.get('author', {})
    if any(not isinstance(author.get(k), str) or not author[k].strip()
           or any(c in author[k] for c in '\r\n<>') for k in ('name', 'email')):
        raise Blocked('Configure an explicit Git author')
    matrix = policy.get('matrix', [])
    if not matrix or len(matrix) > 3 or len({r['system'] for r in matrix}) != len(matrix):
        raise Blocked('Configure one unique row per supported platform')
    for row in matrix:
        if row.get('system') not in RUNNERS or not row.get('packages'):
            raise Blocked('Unsupported platform or empty package list')
        policy_runner(row)
        if not all(isinstance(a, str) and ATTR.fullmatch(a)
                   for a in row['packages'] + row.get('checks', [])):
            raise Blocked('Package/check names must be plain flake attribute paths')
        for key in ('tests', 'advisory_tests'):
            if not isinstance(row.get(key, []), list):
                raise Blocked('Tests must be argument vectors')
        for command in row.get('tests', []) + row.get('advisory_tests', []):
            if not isinstance(command, list) or not command or not all(
                    isinstance(a, str) and a and '\0' not in a for a in command):
                raise Blocked('Tests must be nonempty argument vectors')
    for path in policy.get('required_paths', []):
        if not isinstance(path, str) or path.startswith('/') or '..' in path.split('/'):
            raise Blocked('Required paths must stay within the fork')
    for pattern in policy.get('protected_paths', []):
        if not isinstance(pattern, str) or not pattern:
            raise Blocked('Invalid protected path pattern')
    followed = policy.get('upstream_paths', [])
    if not isinstance(followed, list) or len(followed) > 20:
        raise Blocked('Upstream paths must be a bounded list of literal files')
    for path in followed:
        # Plain ASCII names only: no pathspec magic, quoting or look-alike characters.
        if (not isinstance(path, str) or not FOLLOWED.fullmatch(path)
                or any(p in ('.', '..') or p.lower() == '.git' for p in path.split('/'))):
            raise Blocked('Upstream paths must be literal files within the fork')
        if any(fnmatch.fnmatchcase(path, p)
               for p in PROTECTED + ['flake.nix', 'flake.lock'] + policy.get('required_paths', [])):
            raise Blocked('Upstream paths cannot release control/required files')
        if not any(fnmatch.fnmatchcase(path, p) for p in policy.get('protected_paths', [])):
            raise Blocked('Upstream paths only make sense inside protected paths')
    excluded = policy.get('history_exclude', [])
    if not isinstance(excluded, list) or len(excluded) > 100:
        raise Blocked('History exclusions must be a bounded list of literal paths')
    for path in excluded:
        if (not isinstance(path, str) or not path or path.startswith(('/', '-'))
                or any(p in ('', '.', '..', '.git') for p in path.split('/'))
                or any(c in path for c in '*?[]\\\r\n\0')
                or any(fnmatch.fnmatchcase(path, p) or p.startswith(path + '/')
                       for p in PROTECTED + ['flake.nix'] + policy.get('required_paths', [])
                       + policy.get('protected_paths', []))
                or any(p == path or p.startswith(path + '/') for p in followed)):
            raise Blocked('History exclusions cannot hide control/protected files')
    return policy


class NoMetadataRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        # Authorization belongs only to the API origin, including on redirects.
        raise Blocked('GitHub metadata redirect requires review')


def api(endpoint):
    if not re.fullmatch(r'repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/releases/latest', endpoint):
        raise Blocked('Invalid public release metadata endpoint')
    headers = {'Accept': 'application/vnd.github+json', 'User-Agent': 'dave-fork-ci'}
    token = os.environ.get('GH_TOKEN')
    if token:
        if any(c.isspace() or ord(c) < 32 for c in token):
            raise Blocked('Invalid GitHub job token')
        headers['Authorization'] = 'Bearer ' + token
    request = urllib.request.Request('https://api.github.com/' + endpoint, headers=headers)
    try:
        with urllib.request.build_opener(NoMetadataRedirect()).open(request, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        error.close()
        if error.code == 404:
            return None
        raise Blocked('Public GitHub metadata unavailable or rate limited (HTTP ' + str(error.code) + ')', transient=True) from None
    except urllib.error.URLError:
        raise Blocked('Public GitHub metadata unavailable', transient=True) from None


def latest_release(repository):
    # /latest follows GitHub's latest stable release designation; prereleases
    # and drafts are deliberately excluded, not lexically sorted as versions.
    release = api('repos/' + repository + '/releases/latest')
    if release is None:
        return None
    if release.get('draft') or release.get('prerelease'):
        raise Blocked('Unexpected nonstable latest release')
    return {'id': release['id'], 'tag': ref(release['tag_name'])}


def tree_bytes(repo, revision, path, optional=False):
    result = git(repo, 'show', revision + ':' + path, check=False)
    if result.returncode:
        if optional:
            return None
        raise Blocked('Required file is missing')
    return result.stdout


def changes(repo, base, head):
    return [p.decode() for p in git(repo, 'diff', '--no-renames', '--name-only', '-z', base, head).stdout.split(b'\0') if p]


def protected_patterns(policy):
    return PROTECTED + policy.get('protected_paths', [])


def path_protected(path, policy):
    # upstream_paths names single files (a dependency hash, say) that must move with
    # the source although the directory around them stays on the fork version.
    if path in policy.get('upstream_paths', []):
        return False
    return any(fnmatch.fnmatchcase(path, pattern) for pattern in protected_patterns(policy))


def protected_roots(policy):
    roots = []
    for pattern in protected_patterns(policy):
        root = pattern.split('*', 1)[0].rstrip('/')
        if root and root not in roots:
            roots.append(root)
    return roots


def unmerged(repo):
    return [p.decode() for p in git(repo, 'diff', '--name-only', '-z', '--diff-filter=U').stdout.split(b'\0') if p]


def plain_file(listing, path):
    """Pick one file out of `ls-files --stage -z` or `ls-tree -z` output for path and its parents.

    Returns (mode, blob), or None when the file was simply removed. A parent that is
    itself an entry is a symlink or submodule standing where a directory belongs, and
    an entry below path means upstream turned the file into a directory.
    """
    found = None
    for entry in filter(None, listing.stdout.decode().split('\0')):
        fields, name = entry.split('\t', 1)
        mode, *rest = fields.split(' ')
        # Index lines are "mode blob stage"; tree lines are "mode type blob".
        blob, clean = (rest[1], rest[0] == 'blob') if rest[0] in ('blob', 'tree', 'commit') else (rest[0], rest[1] == '0')
        if name == path and found is None and clean and mode == '100644':
            found = mode, blob
        elif (name == path or name.startswith(path + '/')
              or (path.startswith(name + '/') and mode != '040000')):
            raise Blocked('Upstream path ' + ascii(path) + ' is not a plain file in a plain directory',
                          paths=[path], deterministic=True)
    return found


def with_parents(path):
    parts = path.split('/')
    return ['/'.join(parts[:n]) for n in range(1, len(parts) + 1)]


def index_entry(repo, path):
    return plain_file(git(repo, '--literal-pathspecs', 'ls-files', '--stage', '-z', '--', *with_parents(path)), path)


def restore_protected(repo, base, policy):
    """Keep the fork's control files. Upstream edits there are not a source update."""
    followed = {path: index_entry(repo, path) for path in policy.get('upstream_paths', [])}
    for root in protected_roots(policy):
        worktree = repo / root
        if worktree.is_symlink():
            # Unlink the symlink itself. Never traverse it into another directory.
            worktree.unlink()
        git(repo, 'rm', '-r', '--cached', '--ignore-unmatch', '--quiet', '--', root, check=False)
        if git(repo, 'cat-file', '-e', base + ':' + root, check=False).returncode == 0:
            git(repo, 'checkout', base, '--', root)
        # Files upstream added here are out of the index now. Left on disk they would
        # stop the next merge of this run (a branch and a release are merged in turn).
        git(repo, '--literal-pathspecs', 'clean', '-ffdxq', '--', root)
    for path, entry in followed.items():
        if entry is None:
            git(repo, 'rm', '--force', '--ignore-unmatch', '--quiet', '--', path)
        else:
            git(repo, 'update-index', '--add', '--cacheinfo', ','.join((*entry, path)))
            git(repo, 'checkout-index', '--force', '--', path)
    if unmerged(repo):
        left = unmerged(repo)
        git(repo, 'merge', '--abort', check=False)
        raise Blocked('Conflicts remain in protected paths after keeping the fork versions; resolve locally',
                      paths=left, deterministic=True)


def guard(repo, base, head, policy, allow_state=False):
    blocked = [p for p in changes(repo, base, head)
               if not (allow_state and p == STATE) and path_protected(p, policy)]
    if blocked:
        raise Blocked('Upstream changes control/protected files (' + ', '.join(ascii(p) for p in blocked[:10])
                      + '); local review is required', paths=blocked, deterministic=True)
    for path in policy.get('upstream_paths', []):
        plain_file(git(repo, '--literal-pathspecs', 'ls-tree', '-z', head, '--', *with_parents(path)), path)
    for path in ['flake.nix', '.fork-ci.json', *policy.get('required_paths', [])]:
        mode = text(repo, 'ls-tree', head, '--', path).split(' ', 1)[0]
        if mode not in ('100644', '100755', '040000'):
            raise Blocked('Required fork path ' + ascii(path) + ' was removed or replaced by a symlink/submodule',
                          paths=[path], deterministic=True)


def merge_candidate(repo, base, targets, policy, state):
    """Only Git's three-way merge; preserve every fork commit and stop on conflict."""
    git(repo, 'checkout', '--detach', base)
    timestamp = max(int(text(repo, 'show', '-s', '--format=%ct', rev))
                    for rev in [base, *targets]) + 1
    env = {'GIT_AUTHOR_NAME': policy['author']['name'],
           'GIT_AUTHOR_EMAIL': policy['author']['email'],
           'GIT_COMMITTER_NAME': policy['author']['name'],
           'GIT_COMMITTER_EMAIL': policy['author']['email'],
           'GIT_AUTHOR_DATE': '@' + str(timestamp) + ' +0000',
           'GIT_COMMITTER_DATE': '@' + str(timestamp) + ' +0000'}
    for target in dict.fromkeys(targets):
        if git(repo, 'merge-base', '--is-ancestor', target, 'HEAD', check=False).returncode == 0:
            continue
        merged = git(repo, 'merge', '--no-ff', '--no-commit', target, extra_env=env, check=False)
        if merged.returncode:
            conflicts = unmerged(repo)
            if not conflicts or any(not path_protected(path, policy) for path in conflicts):
                git(repo, 'merge', '--abort', check=False)
                if conflicts:
                    paths = ', '.join(ascii(path) for path in conflicts[:10])
                    more = ' (and ' + str(len(conflicts) - 10) + ' more)' if len(conflicts) > 10 else ''
                    raise Blocked('Merging upstream ' + target[:12] + ' into the fork conflicts in '
                                  + str(len(conflicts)) + ' path(s) and requires local resolution: '
                                  + paths + more, paths=conflicts, deterministic=True)
                raise Blocked('Git could not start the merge of upstream ' + target[:12])
        step('check merged candidate against protected paths')
        try:
            restore_protected(repo, base, policy)
            guard(repo, base, 'HEAD', policy)
            # A pending merge is in the index; HEAD still points at its first parent.
            tree = text(repo, 'write-tree')
            guard(repo, base, tree, policy)
        except Blocked:
            git(repo, 'merge', '--abort', check=False)
            raise
        git(repo, 'commit', '--no-gpg-sign', '-m', 'Merge upstream ' + target, extra_env=env)
    guard(repo, base, 'HEAD', policy)
    file = repo / STATE
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(json.dumps(state, sort_keys=True, indent=2) + '\n')
    git(repo, 'add', '--', STATE)
    git(repo, 'commit', '--no-gpg-sign', '-m', 'ci: record reviewed upstream candidate', extra_env=env)
    return text(repo, 'rev-parse', 'HEAD')


def push(repo, url, source, destination, expected=None):
    token = os.environ.get('GH_TOKEN', '')
    if not token:
        raise Blocked('Repository-scoped write token is missing')
    header = base64.b64encode(('x-access-token:' + token).encode()).decode()
    auth = {'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'http.https://github.com/.extraheader',
            'GIT_CONFIG_VALUE_0': 'AUTHORIZATION: basic ' + header}
    if expected is not None:
        advertised = git(repo, 'ls-remote', url, destination, extra_env=auth).stdout.split()
        current = advertised[0].decode() if advertised else ''
        if current != expected and current != source:
            raise Blocked('Destination moved; refusing to overwrite concurrent work')
    # The server also enforces a normal fast-forward push. No force option or
    # branch-protection bypass is requested, even after checking the expected ref.
    git(repo, 'push', '--porcelain', url, source + ':' + destination, extra_env=auth)


def emit(values):
    output = os.environ.get('GITHUB_OUTPUT')
    if output:
        with open(output, 'a') as stream:
            for key, value in values.items():
                stream.write(key + '=' + (value if isinstance(value, str) else json.dumps(value, separators=(',', ':'))) + '\n')


def prepare(args):
    if not REPO.fullmatch(args.repository):
        raise Blocked('Invalid target GitHub repository')
    target = ref(args.target)
    url = 'https://github.com/' + args.repository + '.git'
    repo = args.work
    repo.mkdir(parents=True, exist_ok=False)
    git(repo, 'init', '--quiet')
    step('fetch fork default branch')
    git(repo, 'fetch', '--no-tags', url, 'refs/heads/' + target)
    base = text(repo, 'rev-parse', 'FETCH_HEAD')
    PROGRESS['base'] = base
    step('read fork policy')
    raw = tree_bytes(repo, base, '.fork-ci.json')
    policy = validate_policy(json.loads(raw))
    upstream = 'https://github.com/' + policy['upstream'] + '.git'
    state = {'version': 1, 'upstream': policy['upstream'], 'track': policy['track']}
    targets = []
    step('fetch upstream')
    if policy['track'] in ('branch', 'both'):
        git(repo, 'fetch', '--no-tags', upstream, 'refs/heads/' + policy.get('branch', 'main'))
        state['branch'] = text(repo, 'rev-parse', 'FETCH_HEAD^{commit}')
        targets.append(state['branch'])
    if policy['track'] in ('release', 'both'):
        release = latest_release(policy['upstream'])
        if release:
            git(repo, 'fetch', '--no-tags', upstream, 'refs/tags/' + release['tag'])
            release['sha'] = text(repo, 'rev-parse', 'FETCH_HEAD^{commit}')
            targets.append(release['sha'])
        state['release'] = release
    PROGRESS['upstream'] = {k: v for k, v in (('branch', state.get('branch')),
                                              ('release', (state.get('release') or {}).get('sha'))) if v}
    previous = tree_bytes(repo, base, STATE, optional=True)
    excluded = policy.get('history_exclude', [])
    step('filter upstream history')
    if excluded:
        state['history_exclude'] = sorted(set(excluded))
        filtered = {revision: filter_history(repo, revision, excluded, git)
                    for revision in dict.fromkeys(targets)}
        targets = [filtered[revision] for revision in targets]
        if state.get('branch'):
            state['filtered_branch'] = filtered[state['branch']]
        if state.get('release'):
            state['release']['filtered_sha'] = filtered[state['release']['sha']]
    if (previous is not None and json.loads(previous) == state) or not targets:
        emit({'changed': 'false'})
        return
    PROGRESS['fingerprint'] = sync_report.fingerprint(base, state, attempt_context())
    seen = failed_before(args, PROGRESS['fingerprint'])
    if seen:
        print('Unchanged since failed attempt ' + str(seen.get('last_run')) + ': fork ' + base[:12]
              + ' and upstream ' + ', '.join(k + ' ' + v[:12] for k, v in PROGRESS['upstream'].items())
              + ' match the failed attempt (first seen ' + str(seen.get('first_seen')) + '); skipping merge and build. '
              'Change either side or run the workflow manually to retry.')
        emit({'changed': 'false', 'fingerprint': PROGRESS['fingerprint'],
              'unchanged': {'run': seen.get('last_run'), 'fingerprint': PROGRESS['fingerprint'],
                            'number': seen['number'], 'body_sha256': seen['body_sha256']}})
        # Skipping the work must not look like a sync: the run stays failed while it is blocked.
        print('::error::Upstream sync is still blocked; see the open upstream sync issue.')
        return 1
    step('check recorded upstream state')
    # Refuse rewound upstream branches or retagged releases once recorded.
    if previous:
        old = json.loads(previous)
        if old.get('upstream') != policy['upstream'] or old.get('track') != policy['track']:
            raise Blocked('Upstream policy changed; review/reset its recorded state locally')
        if old.get('history_exclude', []) != state.get('history_exclude', []):
            raise Blocked('History exclusion policy changed; local review required')
        if old.get('branch') and state.get('branch') and git(repo, 'merge-base', '--is-ancestor', old['branch'], state['branch'], check=False).returncode:
            raise Blocked('Upstream branch was rewritten (recorded ' + old['branch'][:12] + ' is not an ancestor of ' + state['branch'][:12] + '); local review required', deterministic=True)
        if old.get('release') and state.get('release') and old['release']['tag'] == state['release']['tag'] and old['release']['sha'] != state['release']['sha']:
            raise Blocked('Upstream release tag ' + old['release']['tag'] + ' moved from ' + old['release']['sha'][:12] + ' to ' + state['release']['sha'][:12] + '; local review required', deterministic=True)
    step('merge upstream into fork')
    candidate = merge_candidate(repo, base, targets, policy, state)
    branch = 'sync/upstream/' + candidate
    step('publish candidate branch')
    push(repo, url, candidate, 'refs/heads/' + branch, expected='')
    emit({'changed': 'true', 'base': base, 'candidate': candidate, 'candidate_branch': branch,
          'fingerprint': PROGRESS['fingerprint'], 'upstream': PROGRESS['upstream'],
          'matrix': {'include': [{'system': r['system'], 'runner': policy_runner(r)}
                                 for r in policy['matrix']]}})


def attempt_context():
    """Controller revision and workflow inputs (toJSON(inputs) holds tool-revision), so a
    controller bump or input change is a different attempt and retries."""
    raw = os.environ.get('FORK_CI_INPUTS', '')
    try:
        return json.dumps(json.loads(raw), sort_keys=True) if raw else ''
    except ValueError:
        return raw


def failed_before(args, digest):
    """Marker of an open blocked-sync issue that recorded this exact attempt, if any."""
    try:
        found = sync_report.accepted_attempt(github_call, args.repository, digest,
                                             os.environ.get('GITHUB_EVENT_NAME', ''))
        # Carry what was accepted so the report job refreshes only that exact body.
        return dict(found[1], number=found[0]['number'],
                    body_sha256=sync_report.body_digest(found[0].get('body'))) if found else None
    except Exception:
        # Reading issues is an optimization; a denied read or a malformed marker never stops a sync.
        return None


def report(args):
    try:
        sync_report.report(github_call, dict(os.environ, GITHUB_REPOSITORY=args.repository))
    except IssuesDisabled:
        print('Issues are disabled on ' + args.repository + '; skipping issue reporting.')


def verify(repo, base, candidate, target, policy):
    if not SHA.fullmatch(base) or not SHA.fullmatch(candidate):
        raise Blocked('Expected immutable Git revisions')
    if target != base or git(repo, 'merge-base', '--is-ancestor', base, candidate, check=False).returncode:
        raise Blocked('Fork ' + target[:12] + ' moved from the tested base ' + base[:12] + ' or the candidate is not a fast-forward descendant')
    guard(repo, base, candidate, policy, allow_state=True)
    state = json.loads(tree_bytes(repo, candidate, STATE))
    if state['upstream'] != policy['upstream'] or state['track'] != policy['track']:
        raise Blocked('Candidate does not match the configured upstream')
    excluded = sorted(set(policy.get('history_exclude', [])))
    if state.get('history_exclude', []) != excluded:
        raise Blocked('Candidate history filter does not match policy')
    revisions = [state.get('branch'), (state.get('release') or {}).get('sha')]
    if excluded:
        filtered = [state.get('filtered_branch'), (state.get('release') or {}).get('filtered_sha')]
        for original, expected in zip(revisions, filtered):
            if original:
                if not SHA.fullmatch(original) or not isinstance(expected, str) or not SHA.fullmatch(expected):
                    raise Blocked('Invalid filtered upstream revision')
                git(repo, 'fetch', '--no-tags', 'https://github.com/' + policy['upstream'] + '.git', original)
                if filter_history(repo, original, excluded, git) != expected:
                    raise Blocked('Candidate filtered history does not match upstream')
        revisions = filtered
    for sha in revisions:
        if sha and (not SHA.fullmatch(sha) or git(repo, 'merge-base', '--is-ancestor', sha, candidate, check=False).returncode):
            raise Blocked('Candidate does not contain the recorded upstream commit')


def github_call(method, endpoint, payload=None):
    """Repository-scoped call to api.github.com with the job token; JSON in and out."""
    token = os.environ.get('GH_TOKEN', '')
    if not token or any(c.isspace() or ord(c) < 32 for c in token):
        raise Blocked('Repository-scoped job token is missing')
    request = urllib.request.Request(
        'https://api.github.com/' + endpoint, method=method,
        data=None if payload is None else json.dumps(payload).encode(),
        headers={'Accept': 'application/vnd.github+json', 'User-Agent': 'dave-fork-ci',
                 'Authorization': 'Bearer ' + token, 'X-GitHub-Api-Version': '2022-11-28'})
    try:
        with urllib.request.build_opener(NoMetadataRedirect()).open(request, timeout=30) as response:
            body = response.read()
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as error:
        error.close()
        if error.code in (404, 422):
            return None
        if error.code == 410 and ('/issues' in endpoint or '/labels' in endpoint):
            raise IssuesDisabled('GitHub API call failed with status 410') from None
        raise Blocked('GitHub API call failed with status ' + str(error.code)) from None


def gate(args, sleep=time.sleep, timeout=1800):
    """Run the repository's required check on the candidate branch before promotion.

    The Actions token cannot bypass a ruleset's required status check, and a
    personal repository cannot list GitHub Actions as a bypass actor.
    pull_request runs never start for a branch only this job pushed, so
    dispatch the PR check workflow on the immutable candidate branch and wait
    for its check run on the exact commit. The workflow is repository code from
    the fork's own reviewed default branch history; this job executes nothing
    from the candidate.

    GitHub does not count that workflow_dispatch check run toward the default
    branch's ruleset (the merge is refused with 'Required status check "test"
    is expected'), so once it has passed, record the same result as a commit
    status on the exact candidate. The status is written by GitHub Actions, the
    integration the ruleset names, and only after the real check succeeded.
    """
    if not REPO.fullmatch(args.repository) or not SHA.fullmatch(args.candidate):
        raise Blocked('Invalid repository or candidate')
    if not re.fullmatch(r'[A-Za-z0-9_-]+[.]ya?ml', args.workflow) or not re.fullmatch(r'[A-Za-z0-9_. -]{1,60}', args.check):
        raise Blocked('Invalid check workflow or name')
    step('dispatch and wait for the required check')
    base = 'repos/' + args.repository
    branch = 'sync/upstream/' + args.candidate
    endpoint = base + '/actions/workflows/' + args.workflow
    if github_call('GET', endpoint) is None:
        print('No ' + args.workflow + ' workflow; promotion relies on the repository ruleset as configured.')
        emit({'gated': 'skipped'})
        return
    query = urllib.parse.urlencode({'head_sha': args.candidate, 'branch': branch,
                                    'event': 'workflow_dispatch', 'per_page': 20})
    runs_endpoint = endpoint + '/runs?' + query
    if github_call('POST', endpoint + '/dispatches', {'ref': branch}) is None:
        raise Blocked('Configured check workflow cannot be dispatched: ' + args.workflow)
    waited = 0
    while waited <= timeout:
        runs = (github_call('GET', runs_endpoint) or {}).get('workflow_runs', [])
        run = next((run for run in runs if run.get('head_sha') == args.candidate
                    and run.get('head_branch') == branch and run.get('event') == 'workflow_dispatch'), None)
        if run and run.get('status') == 'completed':
            break
        if waited == timeout:
            raise Blocked('Timed out waiting for required check ' + args.check + ' on ' + args.candidate[:12])
        delay = min(15, timeout - waited)
        sleep(delay)
        waited += delay
    if run.get('conclusion') != 'success':
        raise Blocked('Check workflow ' + args.workflow + ' concluded ' + str(run.get('conclusion')) + ' on candidate ' + args.candidate[:12] + ' (run ' + str(run['id']) + ')')
    jobs = github_call('GET', base + '/actions/runs/' + str(run['id']) + '/jobs')
    checks = [job for job in (jobs or {}).get('jobs', [])
              if job.get('head_sha') == args.candidate and job.get('name') == args.check]
    if len(checks) != 1 or checks[0].get('conclusion') != 'success':
        raise Blocked('Required check ' + args.check + ' did not pass on candidate ' + args.candidate[:12] + ' (job missing or not successful in run ' + str(run['id']) + ')')
    status = {'state': 'success', 'context': args.check,
              'description': 'Passed on sync/upstream/' + args.candidate[:12],
              'target_url': 'https://github.com/' + args.repository + '/actions/runs/' + str(run['id'])}
    if github_call('POST', base + '/statuses/' + args.candidate, status) is None:
        raise Blocked('Could not record the passing ' + args.check + ' result on the candidate')
    emit({'gated': 'passed'})


def promote(args):
    if not REPO.fullmatch(args.repository):
        raise Blocked('Invalid GitHub repository')
    step('verify candidate before promotion')
    url = 'https://github.com/' + args.repository + '.git'
    repo = args.work
    repo.mkdir(parents=True, exist_ok=False)
    git(repo, 'init', '--quiet')
    git(repo, 'fetch', '--no-tags', url, 'refs/heads/' + ref(args.target))
    target = text(repo, 'rev-parse', 'FETCH_HEAD')
    git(repo, 'fetch', '--no-tags', url, 'refs/heads/sync/upstream/' + args.candidate)
    if text(repo, 'rev-parse', 'FETCH_HEAD') != args.candidate:
        raise Blocked('Candidate branch changed after its build')
    policy = validate_policy(json.loads(tree_bytes(repo, args.base, '.fork-ci.json')))
    verify(repo, args.base, args.candidate, target, policy)
    step('merge candidate pull request')
    merge_candidate_pr(args)
    emit({'promoted': args.candidate})


def merge_candidate_pr(args):
    prefix = 'repos/' + args.repository
    branch = 'sync/upstream/' + args.candidate
    query = urllib.parse.urlencode({'head': args.repository.split('/')[0] + ':' + branch,
                                    'base': args.target, 'state': 'open'})
    existing = github_call('GET', prefix + '/pulls?' + query)
    if not isinstance(existing, list) or len(existing) > 1:
        raise Blocked('Could not identify a unique upstream candidate pull request')
    pr = existing[0] if existing else github_call(
        'POST', prefix + '/pulls',
        {'title': 'Sync tested upstream candidate ' + args.candidate[:12],
         'body': 'The guarded upstream sync built this exact candidate and passed its configured gates.',
         'head': branch, 'base': args.target})
    if not pr:
        raise Blocked('Could not open the upstream candidate pull request')
    endpoint = prefix + '/pulls/' + str(pr['number'])
    live = github_call('GET', endpoint)
    if (not live or live.get('state') != 'open'
            or live.get('head', {}).get('sha') != args.candidate
            or live.get('base', {}).get('sha') != args.base
            or live.get('base', {}).get('ref') != args.target):
        raise Blocked('Pull request #' + str(pr['number']) + ' head or base changed after candidate validation (target moved or candidate rewritten)')
    result = github_call('PUT', endpoint + '/merge',
                         {'sha': args.candidate, 'merge_method': 'merge'})
    if not result or not result.get('merged'):
        raise Blocked('GitHub did not merge pull request #' + str(pr['number']) + '; check the branch ruleset and required checks')
    print('Merged upstream candidate pull request #' + str(pr['number']))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=['prepare', 'promote', 'gate', 'report'])
    parser.add_argument('--repository', default=os.environ.get('GITHUB_REPOSITORY', ''))
    parser.add_argument('--target', default='main')
    parser.add_argument('--work', type=Path, required=True)
    parser.add_argument('--base', default='')
    parser.add_argument('--candidate', default='')
    parser.add_argument('--workflow', default='pr-checks.yml')
    parser.add_argument('--check', default='test')
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if args.phase in ('promote', 'gate') and (not SHA.fullmatch(args.base) or not SHA.fullmatch(args.candidate)):
            raise Blocked('Promotion requires exact revisions')
        status = {'prepare': prepare, 'promote': promote, 'gate': gate, 'report': report}[args.phase](args)
    except (Blocked, OSError, ValueError, KeyError, TypeError, urllib.error.URLError) as error:
        # Do not emit subprocess output, HTTP bodies or token-bearing values.
        message = str(error) if isinstance(error, Blocked) else 'invalid input or unavailable dependency'
        print('Fork maintenance stopped at "' + PROGRESS['step'] + '": ' + message, file=sys.stderr)
        if args.phase != 'report':
            record = {'step': args.phase + ': ' + PROGRESS['step'], 'message': message,
                      'paths': getattr(error, 'paths', []),
                      'deterministic': bool(getattr(error, 'deterministic', False)),
                      'transient': bool(getattr(error, 'transient', False)) or (
                          args.phase == 'prepare' and PROGRESS['step'].startswith('fetch')),
                      'base': PROGRESS['base'], 'fingerprint': PROGRESS['fingerprint'],
                      'upstream': PROGRESS['upstream']}
            emit({'failure': sync_report.clean_failure(record, [os.environ.get('GH_TOKEN', '')])
                  | {k: record[k] for k in ('transient', 'base', 'fingerprint', 'upstream')}})
        return 1
    return status or 0


if __name__ == '__main__':
    raise SystemExit(main())
