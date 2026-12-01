#!/usr/bin/env python3
"""Report blocked or failed upstream syncs as one deduplicated issue per fork.

This module only talks to the GitHub issues API through a caller-supplied
function and treats every failure excerpt as untrusted text. It is imported by
fork_ci.py (which owns the HTTP call and the `Blocked` error type) and run
directly for the `record-failure` step of the unprivileged build job.
"""
import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sys

LABEL = 'upstream-sync-blocked'
LABEL_COLOR = 'b60205'
LABEL_DESCRIPTION = 'Upstream sync needs attention; managed by dave-fork-ci'
MARKER_NAME = 'fork-ci:upstream-sync-blocked'
MARKER = re.compile(r'<!-- ' + re.escape(MARKER_NAME) + r' (\{[^\n]*?\}) -->')
MAX_LINES = 40
MAX_LINE = 300
MAX_CHARS = 4000
MAX_PATHS = 20
# The only failing steps a build job may claim. Anything else is ignored.
BUILD_STEPS = {'scan': 'Incoming history secret scan', 'build': 'Package build and fork checks'}
OK_RESULTS = {'success', 'skipped'}
JOBS = ('prepare', 'build', 'cache', 'gate', 'promote')

ANSI = re.compile(r'\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)?|[@-Z\\-_])')
CONTROL = re.compile(r'[\x00-\x08\x0b-\x1f\x7f-\x9f]')
SECRETS = [
    re.compile(r'(?i)\b(?:gh[pousr]_|github_pat_|glpat-|xox[abprs]-|sk-[A-Za-z0-9]{0,8})[A-Za-z0-9_-]{16,}'),
    re.compile(r'\bA(?:KIA|SIA)[0-9A-Z]{16}\b'),
    re.compile(r'\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*'),
    re.compile(r'-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)', re.S),
    re.compile(r'(?i)\b(bearer|basic)[ \t]+[A-Za-z0-9._~+/=-]{8,}'),
    re.compile(r'(?i)(x-access-token:)[^\s@]+'),
    re.compile(r'(?i)(authorization[ \t]*[:=][ \t]*)\S+(?:[ \t]+\S+)?'),
    re.compile(r'(?i)\b([A-Za-z0-9_.-]*(?:token|secret|passw(?:or)?d|api[_-]?key|credential)[A-Za-z0-9_.-]*\s*[=:]\s*)["\']?[^\s"\']+'),
    re.compile(r'(?i)(://[^/\s:@]+:)[^/\s@]+(?=@)'),
]
REDACTED = '[redacted]'


def redact(text, secrets=()):
    text = ANSI.sub('', text).replace('\r', '')
    text = CONTROL.sub('', text.replace('\t', '    '))
    for value in secrets:
        if value and len(value) >= 6:
            text = text.replace(value, REDACTED)
    for pattern in SECRETS:
        if pattern.groups:
            text = pattern.sub(lambda m: m.group(1) + REDACTED, text)
        else:
            text = pattern.sub(REDACTED, text)
    return text


def sanitize_line(line, secrets=()):
    """One line, safe for a Markdown code block and free of credentials."""
    line = redact(line, secrets)
    # Never let an excerpt close the code fence, forge the marker, or ping someone.
    line = line.replace('```', "'''").replace('<!--', '<!-').replace('-->', '->').replace('@', '@\u200b')
    if len(line) > MAX_LINE:
        line = line[:MAX_LINE - 1] + '\u2026'
    return line.rstrip()


def sanitize_lines(value, secrets=(), max_lines=MAX_LINES, max_chars=MAX_CHARS, keep='tail'):
    """Bounded, sanitized list of non-empty lines from text or a list of lines."""
    lines = value.splitlines() if isinstance(value, str) else [str(v) for v in value]
    # Strip secrets before dropping blanks: a private key spans several lines.
    lines = redact('\n'.join(lines), secrets).split('\n') if lines else []
    lines = [sanitize_line(line, secrets) for line in lines]
    lines = [line for line in lines if line.strip()]
    lines = lines[-max_lines:] if keep == 'tail' else lines[:max_lines]
    kept, total = [], 0
    for line in (reversed(lines) if keep == 'tail' else lines):
        total += len(line) + 1
        if total > max_chars:
            break
        kept.append(line)
    return kept[::-1] if keep == 'tail' else kept


def sanitize_message(value, secrets=()):
    return ' '.join(sanitize_lines(str(value), secrets, max_lines=3, max_chars=600, keep='head'))


def tail_file(path, secrets=()):
    try:
        with open(path, 'rb') as stream:
            stream.seek(0, os.SEEK_END)
            stream.seek(max(0, stream.tell() - 65536))
            data = stream.read().decode('utf-8', 'replace')
    except OSError:
        return []
    return sanitize_lines(data, secrets)


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def fingerprint(base, state):
    """Identity of one sync attempt: the fork head plus every resolved upstream revision."""
    return hashlib.sha256(json.dumps({'base': base, 'state': state}, sort_keys=True).encode()).hexdigest()


def encode_marker(data):
    text = json.dumps(data, sort_keys=True, separators=(',', ':'))
    # Keep the HTML comment well formed: no '--', '<' or '>' can appear.
    text = text.replace('-', '\\u002d').replace('<', '\\u003c').replace('>', '\\u003e')
    return '<!-- ' + MARKER_NAME + ' ' + text + ' -->'


def decode_marker(body):
    found = MARKER.search(body or '')
    if not found:
        return None
    try:
        data = json.loads(found.group(1))
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def find_issue(call, repository):
    """Oldest open issue carrying both the label and a well-formed marker."""
    found = call('GET', 'repos/' + repository + '/issues?labels=' + LABEL + '&state=open&per_page=100') or []
    for issue in sorted((i for i in found if isinstance(i, dict) and 'pull_request' not in i),
                        key=lambda i: i.get('number', 0)):
        marker = decode_marker(issue.get('body'))
        if marker is not None:
            return issue, marker
    return None, None


def unchanged_attempt(call, repository, digest, event):
    """The recorded marker when this exact attempt already failed; a manual run always retries."""
    if event == 'workflow_dispatch' or not digest:
        return None
    issue, marker = find_issue(call, repository)
    if issue and marker.get('fingerprint') == digest:
        return marker
    return None


def code_block(lines):
    return '```text\n' + '\n'.join(lines) + '\n```'


def render_body(marker, failures, repository, run_url):
    base, upstream = marker.get('base') or '', marker.get('upstream') or {}
    short = lambda sha: '`' + sha[:12] + '`' if isinstance(sha, str) and sha else 'unknown'
    link = lambda sha: ('[' + sha[:12] + '](https://github.com/' + repository + '/commit/' + sha + ')'
                        if re.fullmatch(r'[0-9a-f]{40}', sha or '') else short(sha))
    out = [encode_marker(marker), '',
           'The scheduled upstream sync cannot produce a tested candidate. This issue is maintained by the '
           'shared fork CI controller and closes itself after the next successful sync.', '',
           '| | |', '|---|---|',
           '| Failing step | ' + ', '.join(sorted({f['step'] for f in failures})) + ' |',
           '| Fork default branch | ' + link(base) + ' |']
    for name in sorted(upstream):
        out.append('| Upstream ' + name + ' | ' + (link(upstream[name]) if isinstance(upstream[name], str) else short('')) + ' |')
    out += ['| Latest failed run | ' + run_url + ' |',
            '| First seen | ' + marker['first_seen'] + ' |',
            '| Failed attempts | ' + str(marker['attempts']) + ' |',
            '| Last checked | ' + marker['last_checked'] + ' |', '']
    for failure in failures:
        out += ['### ' + failure['step'], '', failure['message'], '']
        if failure.get('paths'):
            out += ['Conflicting or blocked paths:', ''] + ['- `' + p + '`' for p in failure['paths']] + ['']
        if failure.get('lines'):
            out += ['Last output lines (sanitized, bounded):', '', code_block(failure['lines']), '']
    out += ['The sync is not retried while the fork default branch and the upstream revisions stay as listed '
            'above; any change on either side retries on the next schedule. Run the sync workflow manually '
            '(`workflow_dispatch`) to retry unchanged inputs, for example after a transient runner failure.']
    return '\n'.join(out) + '\n'


def ensure_label(call, repository):
    # 422 (already exists) comes back as None; both outcomes are fine.
    call('POST', 'repos/' + repository + '/labels',
         {'name': LABEL, 'color': LABEL_COLOR, 'description': LABEL_DESCRIPTION})


def clean_failure(raw, secrets=()):
    """Normalize a failure record from any job into bounded, sanitized fields."""
    paths = [sanitize_line(str(p), secrets)[:200] for p in (raw.get('paths') or [])[:MAX_PATHS]]
    return {'step': sanitize_message(raw.get('step') or 'Upstream sync', secrets)[:120],
            'message': sanitize_message(raw.get('message') or 'The step failed; see the run log.', secrets),
            'paths': paths, 'lines': sanitize_lines(raw.get('lines') or [], secrets)}


def upsert_failure(call, repository, ctx, failures, run_url, stamp=None):
    """Create or update the single issue. A new failure signature adds one short comment."""
    stamp = stamp or now()
    issue, old = find_issue(call, repository)
    old = old or {}
    marker = {'version': 1, 'fingerprint': ctx.get('fingerprint') or '', 'base': ctx.get('base') or '',
              'upstream': ctx.get('upstream') or {}, 'first_seen': old.get('first_seen') or stamp,
              'attempts': int(old.get('attempts') or 0) + 1, 'last_checked': stamp,
              'last_attempt_at': stamp, 'last_run': ctx.get('run_id') or ''}
    body = render_body(marker, failures, repository, run_url)
    title = 'Upstream sync blocked: ' + failures[0]['step']
    if issue is None:
        ensure_label(call, repository)
        created = call('POST', 'repos/' + repository + '/issues',
                       {'title': title, 'body': body, 'labels': [LABEL]})
        print('Opened upstream sync issue' + (' #' + str(created['number']) if created else ''))
        return
    call('PATCH', 'repos/' + repository + '/issues/' + str(issue['number']), {'title': title, 'body': body})
    if marker['fingerprint'] != old.get('fingerprint'):
        call('POST', 'repos/' + repository + '/issues/' + str(issue['number']) + '/comments',
             {'body': 'The inputs changed and the sync failed again (attempt ' + str(marker['attempts']) +
                      '): ' + failures[0]['step'] + '. Run ' + run_url + '.'})
    print('Updated upstream sync issue #' + str(issue['number']) + ' (attempt ' + str(marker['attempts']) + ')')


def touch_checked(call, repository, run_url, stamp=None):
    """Unchanged since the failed attempt: refresh the last-checked time and post nothing."""
    issue, marker = find_issue(call, repository)
    if not issue:
        return
    marker['last_checked'] = stamp or now()
    # The body is rebuilt from the stored marker plus the previously rendered detail.
    body = issue.get('body') or ''
    body = MARKER.sub(lambda m: encode_marker(marker), body, count=1)
    body = re.sub(r'(\| Last checked \| )[^|\n]*( \|)', lambda m: m.group(1) + marker['last_checked'] + m.group(2), body, count=1)
    call('PATCH', 'repos/' + repository + '/issues/' + str(issue['number']), {'body': body})


def close_resolved(call, repository, run_url, ctx):
    issue, marker = find_issue(call, repository)
    if not issue:
        return
    where = ''
    if ctx.get('base'):
        where = ' (fork ' + ctx['base'][:12] + ')'
    call('POST', 'repos/' + repository + '/issues/' + str(issue['number']) + '/comments',
         {'body': 'The upstream sync succeeded again' + where + ' in ' + run_url + '. Closing this issue.'})
    call('PATCH', 'repos/' + repository + '/issues/' + str(issue['number']),
         {'state': 'closed', 'state_reason': 'completed'})
    print('Closed upstream sync issue #' + str(issue['number']))


def parse_json(value):
    try:
        data = json.loads(value) if value else None
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def collect_failures(needs, failure_dir, secrets=()):
    """Failure records for every job that failed. Returns (records, any_actionable)."""
    records, actionable = [], False
    for job in JOBS:
        info = needs.get(job) or {}
        if info.get('result') != 'failure':
            continue
        raw = parse_json((info.get('outputs') or {}).get('failure'))
        if job == 'build':
            records += build_failures(failure_dir, secrets) or [clean_failure(
                {'step': 'Package build and fork checks', 'message': 'The build job failed; see the run log.'}, secrets)]
            actionable = True
        elif job == 'cache':
            if (needs.get('build') or {}).get('result') == 'failure':
                continue  # the build failure already explains the missing closures
            records.append(clean_failure({'step': 'Cache publication',
                                          'message': 'Publishing the tested closures failed; see the run log.'}, secrets))
            actionable = True
        elif raw:
            if not raw.get('transient'):
                actionable = True
            records.append(clean_failure(raw, secrets))
            records[-1]['transient'] = bool(raw.get('transient'))
        else:
            records.append(clean_failure({'step': job.capitalize() + ' job',
                                          'message': 'The ' + job + ' job failed; see the run log.'}, secrets))
            actionable = True
    return records, actionable


def build_failures(directory, secrets=()):
    out = []
    root = Path(directory) if directory else None
    if not root or not root.is_dir():
        return out
    for path in sorted(root.glob('*/failure.json'))[:6]:
        try:
            if path.stat().st_size > 1 << 20:
                continue
            raw = json.loads(path.read_text(errors='replace'))
        except (OSError, ValueError):
            continue
        if not isinstance(raw, dict) or raw.get('step') not in BUILD_STEPS:
            continue
        system = re.sub(r'[^A-Za-z0-9_-]', '', str(raw.get('system', '')))[:30]
        record = clean_failure({'step': BUILD_STEPS[raw['step']] + (' (' + system + ')' if system else ''),
                                'message': 'The step failed on the candidate merge; the end of its output follows.',
                                'lines': raw.get('lines') or []}, secrets)
        out.append(record)
    return out


def report(call, env, stamp=None):
    """Decide from the finished jobs whether to open, refresh or close the issue."""
    repository = env['GITHUB_REPOSITORY']
    needs = parse_json(env.get('NEEDS_JSON')) or {}
    run_url = (env.get('GITHUB_SERVER_URL') or 'https://github.com') + '/' + repository + \
        '/actions/runs/' + env.get('GITHUB_RUN_ID', '')
    secrets = [env.get(k, '') for k in ('GH_TOKEN', 'GITHUB_TOKEN')]
    prepare = needs.get('prepare') or {}
    results = {job: (needs.get(job) or {}).get('result', 'skipped') for job in JOBS}
    if results['prepare'] in ('skipped', 'cancelled') or 'cancelled' in results.values():
        print('Sync did not run to completion; leaving the issue unchanged.')
        return
    outputs = prepare.get('outputs') or {}
    ctx = {'run_id': env.get('GITHUB_RUN_ID', ''), 'base': outputs.get('base') or '',
           'fingerprint': outputs.get('fingerprint') or '',
           'upstream': parse_json(outputs.get('upstream')) or {}}
    unchanged = parse_json(outputs.get('unchanged'))
    if unchanged:
        print('Unchanged since failed attempt ' + str(unchanged.get('run')) + '; refreshed last-checked time only.')
        touch_checked(call, repository, run_url, stamp)
        return
    failures, actionable = collect_failures(needs, env.get('FAILURE_DIR'), secrets)
    if not failures:
        if all(r in OK_RESULTS for r in results.values()):
            close_resolved(call, repository, run_url, ctx)
        return
    # Failures carry the revisions they saw even when prepare never produced outputs.
    raw = parse_json(outputs.get('failure')) or {}
    for key in ('base', 'fingerprint'):
        ctx[key] = ctx[key] or (raw.get(key) if isinstance(raw.get(key), str) else '')
    ctx['upstream'] = ctx['upstream'] or (raw.get('upstream') if isinstance(raw.get('upstream'), dict) else {})
    ctx['base'] = ctx['base'] if re.fullmatch(r'[0-9a-f]{40}', ctx['base'] or '') else ''
    ctx['upstream'] = {str(k)[:20]: v for k, v in ctx['upstream'].items()
                       if isinstance(v, str) and re.fullmatch(r'[0-9a-f]{40}', v)}
    if not actionable:
        print('Only transient failures (' + failures[0]['message'] + '); not opening an issue.')
        return
    upsert_failure(call, repository, ctx, [{k: v for k, v in f.items() if k != 'transient'} for f in failures],
                   run_url, stamp)


def record_failure(args):
    """Write the bounded failure record of the unprivileged build job (no token involved)."""
    step = 'build' if args.build_outcome == 'failure' else 'scan'
    log = args.scan_log if step == 'scan' else args.build_log
    Path(args.output).write_text(json.dumps({'step': step, 'system': args.system,
                                             'lines': tail_file(log)}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    rec = sub.add_parser('record-failure')
    rec.add_argument('--build-outcome', required=True)
    rec.add_argument('--system', default='')
    rec.add_argument('--scan-log', default='scan.log')
    rec.add_argument('--build-log', default='build.log')
    rec.add_argument('--output', default='failure.json')
    args = parser.parse_args()
    record_failure(args)
    return 0


if __name__ == '__main__':
    sys.exit(main())
