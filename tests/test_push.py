"""The default-branch push: the action's steps run as the runner runs them,
against a disposable bare remote."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from tests._block_harness import MEASURE, PUSH, run_action
from tests.helpers import add_and_commit, git, head, make_repo, put_records
from scripts.ci import deliver as delivery

RECORDS = '.github/size-baseline.json'
BOT = 'github-actions[bot] <41898282+github-actions[bot]@users.noreply.github.com>'
REFUSED = 'the records push to main was refused'
UNREACHED = b'ssh: connect to host github.com port 22: Connection timed out'


def push_context(repo, branch='main', sha=None):
    # The block's own run: its workflow is the block's name.
    return {'workflow': 'size baseline', 'event_name': 'push',
            'ref': f'refs/heads/{branch}', 'ref_type': 'branch', 'ref_name': branch, 'sha': sha or head(repo),
            'event': {'repository': {'default_branch': branch}}}


def loose_repo(tmp_path, limit=550):
    repo = make_repo(tmp_path, {'src/x.py': 'a\n' * 520, 'src/y.py': 'b\n'})
    sha = head(repo) if limit is None else put_records(repo, {'src/x.py': limit})
    remote = tmp_path / 'remote.git'
    git(tmp_path, 'clone', '-q', '--bare', str(repo), str(remote))
    return repo, sha, remote


def deliver(repo, remote, key='dummy-key', sha=None, **inputs):
    return run_action(repo, {'push-key': key, **inputs}, push_context(repo, sha=sha), {'SIZE_RATCHET_PUSH_REMOTE': str(remote)})


@pytest.mark.parametrize('inputs', [{}, {'records': './' + RECORDS}])
def test_records_commit_lands_on_the_pushed_sha_and_its_own_run_pushes_nothing(tmp_path, inputs):
    repo, sha, remote = loose_repo(tmp_path)
    # No hook of the checkout runs beside the key.
    hook = repo / '.git' / 'hooks' / 'pre-push'
    hook.write_text('#!/bin/sh\nexit 1\n')
    hook.chmod(0o755)
    done = deliver(repo, remote, **inputs)
    assert done[MEASURE].returncode == 0 and '~ src/x.py: required 520, recorded 550' in done[MEASURE].stdout
    assert done[PUSH].returncode == 0, done[PUSH].stderr
    tip = git(remote, 'rev-parse', 'main').strip()
    assert git(remote, 'rev-parse', f'{tip}^').strip() == sha
    assert git(remote, 'diff', '--name-only', sha, tip) == RECORDS + '\n'
    assert git(remote, 'show', f'{tip}:{RECORDS}') == '{\n  "schema_version": 1,\n  "baseline": {\n    "src/x.py": 520\n  }\n}\n'
    assert git(remote, 'log', '-1', '--format=%an <%ae>|%cn <%ce>|%B', tip) == f'{BOT}|{BOT}|ci: tighten size-ratchet records\n\n'
    # The checkout itself is untouched: only objects were written.
    assert head(repo) == sha and git(repo, 'status', '--porcelain') == ''
    git(repo, 'fetch', '-q', str(remote), 'main')
    git(repo, 'checkout', '-q', tip)
    done = deliver(repo, remote)
    assert done[MEASURE].returncode == 0, done[MEASURE].stderr
    assert 'nothing to push' in done[MEASURE].stdout and PUSH not in done
    assert git(remote, 'rev-parse', 'main').strip() == tip


@pytest.mark.parametrize('pushes,reads,pauses,failure', [
    ([b'landed'], [None], [1], None),
    ([b'landed'], [UNREACHED] * 3, [1, 1, 2], 'the records push to main may or may not have landed after 1 attempt: Connection reset by peer'),
    ([b'Connection reset', UNREACHED], [None] + [UNREACHED] * 3, [1, 2, 1, 2], 'the records push to main may or may not have landed after 2 attempts: ssh: connect'),
    ([UNREACHED], [UNREACHED] * 3, [1, 1, 2], 'could not reach the remote after 1 attempt: ssh: connect'),
    ([b'Could not resolve hostname', b'Connection reset by peer', None], [None, None], [1, 2], None),
    ([b'Connection refused'], [b'Connection timed out', b'Connection reset', b'moved'], [1, 1, 2], None),
    ([b'Connection closed by host port 22', None], [b'kex_exchange_identification: Connection closed by remote host', None], [1, 1], None),
    ([b'Connection reset', b'Connection refused', UNREACHED], [None] * 3, [1, 2], 'the records push to main had not landed after 3 attempts: ssh: connect'),
    ([UNREACHED] * 3, [None] * 3, [1, 2], 'the records push to main had not landed after 3 attempts: ssh: connect'),
    ([b'timeout', None], [b'timeout', None], [1, 1], None),
    ([b'timeout'] * 2, [b'timeout', None, b'timeout', b'timeout'], [1, 1, 2, 1], 'the records push to main may or may not have landed after 2 attempts: git timed out'),
    ([b'timeout'] * 2, [b'timeout', None, b'timeout', None], [1, 1, 2, 1], 'the records push to main had not landed after 2 attempts: git timed out'),
    ([b'Connection reset'], [b'Permission denied'], [1], 'the records push to main may or may not have landed after 1 attempt: Connection reset'),
    ([b'@    WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!     @\nHost key verification failed.\nfatal: Could not read from remote repository.'], [None], [], REFUSED),
    ([b'Connection reset', b'remote: rejected'], [None, None], [1], REFUSED),
    ([b'remote: rejected'], [b'Connection refused'] * 3, [1, 2], REFUSED),
    ([b' ! [remote rejected] main -> main (backend connection timed out)'], [None], [], REFUSED),
    ([b'Channel closed by policy\nremote: ruleset says connection refused'], [None], [], REFUSED)] + [([fault, None], [None], [1], None) for fault in (
        b'Temporary failure in name resolution', b'Name or service not known', b'Connection timeout',
        b'connect: Network is unreachable', b'connect: No route to host', b'client_loop: send disconnect: Broken pipe', b'Connection to github.com closed by remote host.', b'Timeout, server github.com not responding.')])
def test_network_retries(tmp_path, monkeypatch, capsys, pushes, reads, pauses, failure):
    repo, sha, remote = loose_repo(tmp_path)
    for name, value in dict(GITHUB_SHA=sha, RUNNER_TEMP=str(tmp_path), SIZE_RATCHET_PUSH_KEY='test', SIZE_RATCHET_PUSH_REMOTE=str(remote)).items():
        monkeypatch.setenv(name, value)
    (tmp_path / delivery.STAGED).write_bytes((repo / RECORDS).read_bytes())
    run, delays, stalls, moved = subprocess.run, [], [], b'moved' in reads

    def attempt(args, **kwargs):
        reply = pushes.pop(0) if 'push' in args else reads.pop(0) if 'ls-remote' in args else None
        if reply == b'landed':
            assert run(args, **kwargs).returncode == 0
            reply = b'Connection reset by peer'
        if reply == b'timeout':
            stalls.append(kwargs['timeout'])
            raise subprocess.TimeoutExpired(args, kwargs['timeout'])
        if reply == b'moved':
            return subprocess.CompletedProcess(args, 0, b'new-tip refs/heads/main', b'')
        if reply:
            return subprocess.CompletedProcess(args, 128, b'', reply)
        return run(args, **kwargs)
    monkeypatch.setattr(subprocess, 'run', attempt)
    monkeypatch.setattr(delivery, 'sleep', delays.append)
    monkeypatch.setattr(delivery, 'monotonic', lambda: sum(delays + stalls))
    assert (delivery.push(repo, RECORDS, 'main'), pushes, reads, delays) == (2 if failure else 0, [], [], pauses) and sum(delays + stalls) <= 240
    out, err = capsys.readouterr()
    if failure:
        assert not out and err.startswith(f'size-ratchet: {failure}')
    elif moved:
        assert f'::notice::main moved past {sha}' in out
    else:
        assert out == f"size-ratchet: pushed {git(remote, 'rev-parse', 'main').strip()} to main\n"
        assert git(remote, 'rev-parse', 'main^').strip() == sha


def test_a_branch_that_moved_passes_and_pushes_nothing(tmp_path):
    repo, sha, remote = loose_repo(tmp_path)
    newer = git(repo, 'commit-tree', f'{sha}^{{tree}}', '-p', sha, '-m', 'a newer push').strip()
    git(repo, 'push', '-q', str(remote), f'{newer}:main')
    done = deliver(repo, remote, sha=sha)
    assert done[PUSH].returncode == 0, done[PUSH].stderr
    assert f'::notice::main moved past {sha}' in done[PUSH].stdout
    assert git(remote, 'rev-parse', 'main').strip() == newer


@pytest.mark.parametrize('missing', [False, True])
def test_a_refusal_without_a_newer_branch_tip_fails_naming_it(tmp_path, missing):
    repo, sha, remote = loose_repo(tmp_path)
    if missing:
        git(remote, 'update-ref', '-d', 'refs/heads/main')
    hook = remote / 'hooks' / 'pre-receive'
    hook.write_text('#!/bin/sh\necho "ruleset says no" >&2\nexit 1\n')
    hook.chmod(0o755)
    step = deliver(repo, remote)[PUSH]
    assert step.returncode == 2 and '::notice::' not in step.stdout
    assert f'refused, and the remote does not show it moved past {sha}' in step.stderr and 'ruleset says no' in step.stderr
    assert git(remote, 'for-each-ref', '--format=%(objectname)', 'refs/heads/main').strip() == ('' if missing else sha)


@pytest.mark.parametrize('limit', [550, 520, None], ids=['loose', 'tight', 'absent'])
def test_a_checkout_that_is_not_github_sha_fails_without_pushing(tmp_path, limit):
    repo, sha, remote = loose_repo(tmp_path, limit)
    add_and_commit(repo, 'src/y.py', 'd\n', 'a commit the run was not for')
    done = deliver(repo, remote, sha=sha)
    assert done[MEASURE].returncode == 2
    assert f'is not github.sha {sha}' in done[MEASURE].stderr and PUSH not in done
    assert git(remote, 'rev-parse', 'main').strip() == sha


def test_growth_on_the_default_branch_is_kept_not_failed(tmp_path):
    # As on v2.0.4's default-branch run: a grown record is never raised and
    # never fails the run; the other entries still tighten.
    repo = make_repo(tmp_path, {'src/x.py': 'a\n' * 520, 'src/z.py': 'z\n' * 600})
    sha = put_records(repo, {'src/x.py': 550, 'src/z.py': 590})
    remote = tmp_path / 'remote.git'
    git(tmp_path, 'clone', '-q', '--bare', str(repo), str(remote))
    done = deliver(repo, remote)
    assert done[PUSH].returncode == 0, done[PUSH].stderr
    tip = git(remote, 'rev-parse', 'main').strip()
    assert git(remote, 'rev-parse', f'{tip}^').strip() == sha
    assert '"src/x.py": 520,\n    "src/z.py": 590\n' in git(remote, 'show', f'{tip}:{RECORDS}')


def test_an_empty_key_stages_nothing(tmp_path):
    repo, sha, remote = loose_repo(tmp_path)
    for tight, status in (('false', 0), ('true', 1)):
        done = deliver(repo, remote, key='', **{'require-tight': tight})
        assert done[MEASURE].returncode == status, done[MEASURE].stderr
        assert 'push-key is unset' in done[MEASURE].stdout + done[MEASURE].stderr and PUSH not in done
    assert git(remote, 'rev-parse', 'main').strip() == sha


def test_a_pull_request_never_pushes(tmp_path):
    repo, base, remote = loose_repo(tmp_path)
    add_and_commit(repo, 'src/x.py', 'a\n' * 510, 'shrink x')
    context = {'event_name': 'pull_request', 'ref': 'refs/pull/5/merge', 'sha': head(repo),
               'event': {'pull_request': {'base': {'sha': base}},
                         'repository': {'default_branch': 'main'}}}
    done = run_action(repo, {'push-key': 'dummy-key'}, context, {'SIZE_RATCHET_PUSH_REMOTE': str(remote)})
    assert done[MEASURE].returncode == 0, done[MEASURE].stderr
    assert PUSH not in done and git(remote, 'rev-parse', 'main').strip() == base


def test_the_key_is_a_0600_file_for_pinned_ssh_and_gone_after(tmp_path):
    # A stand-in ssh records what git hands it and refuses the connection.
    repo, _, _ = loose_repo(tmp_path)
    log, bin_dir = tmp_path / 'ssh.log', tmp_path / 'bin'
    bin_dir.mkdir()
    fake = bin_dir / 'ssh'
    fake.write_text(
        f'#!/bin/sh\nlog={log}\n'
        'printf "%s\\n" "$@" "env-key=${SIZE_RATCHET_PUSH_KEY:-}" >> "$log"\n'
        'while [ $# -gt 0 ]; do\n'
        '  case "$1" in\n'
        '    -i) ls -ld "$2" | cut -c1-10 >> "$log"; cat "$2" >> "$log";;\n'
        '    UserKnownHostsFile=*) cat "${1#UserKnownHostsFile=}" >> "$log";;\n'
        '  esac\n'
        '  shift\ndone\nexit 255\n')
    fake.chmod(0o755)
    done = run_action(
        repo, {'push-key': 'SECRET-KEY-TEXT'}, push_context(repo),
        {'SIZE_RATCHET_PUSH_REMOTE': 'git@github.com:example/consumer.git',
         'PATH': f'{bin_dir}{os.pathsep}{os.environ["PATH"]}'})
    assert done[PUSH].returncode == 2 and 'reading the branch afterwards failed too' in done[PUSH].stderr
    seen = log.read_text()
    assert '-rw-------\nSECRET-KEY-TEXT\n' in seen
    lines = seen.splitlines()
    for option in ('IdentitiesOnly=yes', 'StrictHostKeyChecking=yes', 'GlobalKnownHostsFile=/dev/null',
                   'ConnectTimeout=15', 'ServerAliveInterval=10', 'ServerAliveCountMax=2'):
        assert option in lines
    assert ['-F', '/dev/null'] in [lines[i:i + 2] for i in range(len(lines))]
    assert 'env-key=' in lines and 'SECRET-KEY-TEXT' not in seen.replace('-rw-------\nSECRET-KEY-TEXT\n', '')
    for kind in ('ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl\n',
                 'ecdsa-sha2-nistp256 AAAAE2VjZHNh', 'ssh-rsa AAAAB3NzaC1yc2E'):
        assert f'github.com {kind}' in seen
    assert 'git@github.com' in seen
    # The key file and its directory went with the push step.
    temp = Path(repo.parent / f'{repo.name}-runner-temp')
    assert sorted(item.name for item in temp.iterdir()) == sorted(['size-ratchet-records', 'output-4', 'output-5'])
    assert 'SECRET-KEY-TEXT' not in done[MEASURE].stdout + done[PUSH].stdout + done[PUSH].stderr
