#!/usr/bin/env python3
"""Commit tightened records on the default branch: the measuring step
stages them, and the push step, the only one holding the deploy key,
commits that one file on github.sha and fast-forwards the branch."""
from __future__ import annotations

import os
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path
from time import monotonic, sleep

import records

STAGED = 'size-ratchet-records'
MESSAGE = 'ci: tighten size-ratchet records'
BOT_NAME = 'github-actions[bot]'
BOT_EMAIL = '41898282+github-actions[bot]@users.noreply.github.com'
# Seconds, one call and all of them: the block's job has 10 minutes.
CALL_LIMIT = 45
NETWORK_LIMIT = 240
# GitHub's Meta endpoint ssh_keys, pinned: ssh-keyscan trusts any answer.
KNOWN_HOSTS = (
    'github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl\n'
    'github.com ecdsa-sha2-nistp256 AAAAE2VjZHNhLXNoYTItbmlzdHAyNTYAAAAIbmlzdHAyNTYAAABBBEmKSENjQEezOmxkZMy7opKgwFB9nkt5YRrYMjNuG5N87uRgg6CLrbo5wAdT/y6v0mKV0U2w0WZ2YB/++Tpockg=\n'
    'github.com ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABgQCj7ndNxQowgcQnjshcLrqPEiiphnt+VTTvDP6mHBL9j1aNUkY4Ue1gvwnGLVlOhGeYrnZaMgRK6+PKCUXaDbC7qtbW8gIkhL7aGCsOr/C56SJMy/BCZfxd1nWzAOxSDPgVsmerOBYfNqltV9/hWCqBywINIR+5dIg6JTJ72pcEpEjcYgXkE2YEFXV1JHnsKgbLWNlhScqb2UmyRkQyytRLtL+38TGxkxCflmO+5Z8CSSNY7GidjMIZ7Q4zMjA2n1nGrlTDkzwDCsw+wqFPGQA179cnfGWOWRVruj16z6XyvxvjJwbz0wQZ75XK5tKSb7FNyeIEs4TT4jk+S4dhPeAUC5y+bDYirYgM4GC7uEnztnZyaVWQ7B381AK4Qdrwt51ZqExKbQpTUNn+EjqoTwvqNj4kqx5QUCI0ThS/YkOxJCXmPUWZbhjpCg56i+2aB6CmK2JGhn57K5mj0MNdBXA4/WnwH6XoPWJzK5Nyu2zB3nAZp+S5hpQs+p1vN1/wsjk=\n')


def _required(name):
    value = os.environ.get(name, '')
    if not value:
        raise ValueError(f'{name} is unset; the push needs it')
    return value


def _git(root, *args, env=None, data=None, timeout=300):
    return subprocess.run(['git', '-C', str(root), *args], input=data,
                          capture_output=True, env=env, timeout=timeout)


def _out(done, what):
    if done.returncode != 0:
        detail = done.stderr.decode(errors='replace').strip()
        raise OSError(f'{what} failed: {detail}')
    return done.stdout.decode().strip()


def check_head(root):
    """The run tightens github.sha's tree and nothing else."""
    sha = _required('GITHUB_SHA')
    actual = _out(_git(root, 'rev-parse', 'HEAD'), 'git rev-parse HEAD')
    if actual != sha:
        raise ValueError(f'the checkout HEAD {actual} is not github.sha '
                         f'{sha}; check out github.sha so the pushed '
                         'records describe the pushed tree')


def stage(root, records_path, maps):
    """Stage HEAD's records file with each {member: map} spliced for the
    push, or a created document when HEAD has none."""
    document = None
    if records.exists_at(root, 'HEAD', records_path):
        shown = _git(root, 'cat-file', 'blob', '--', f'HEAD:{records_path}')
        _out(shown, 'reading the records file')
        document = shown.stdout.decode('utf-8')
    for member, updated in maps.items():
        document = (records.document_text(member, updated) if document is None
                    else records.splice(document, member,
                                        records.serialize_map(updated)))
    path = Path(_required('RUNNER_TEMP')) / STAGED
    path.write_bytes(document.encode('utf-8'))
    with open(_required('GITHUB_OUTPUT'), 'a', encoding='utf-8') as out:
        out.write('push=true\n')


def _remote(root, *args):
    """Return the git result and whether a transport failure warrants a retry."""
    try:
        result = _git(root, *args, timeout=CALL_LIMIT)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, 124, b'', b'git timed out'), True
    if result.returncode == 0:
        return result, False
    # A hook's rejection text may itself mention a network error.
    lines = result.stderr.lower().splitlines()
    faults = (b'could not resolve host', b'temporary failure in name resolution',
              b'name or service not known', b'connection refused', b'connection reset',
              b'timed out', b'connection timeout', b'network is unreachable',
              b'no route to host', b'broken pipe', b'connection closed by',
              b'closed by remote host', b'timeout, server')
    return result, any(fault in line for line in lines
                       if not line.lstrip().startswith((b'remote:', b'!'))
                       for fault in faults)


def _publish(root, git, remote, branch, sha, commit):
    target = f'refs/heads/{branch}'
    success = f'size-ratchet: pushed {commit} to {branch}'
    pauses = (1, 2, None)
    connected = False
    deadline = monotonic() + NETWORK_LIMIT

    def fits(calls):
        # 2 is the longest pause.
        return monotonic() + 2 + calls * CALL_LIMIT <= deadline

    for attempts, pause in enumerate(pauses, 1):
        pushed, retry = _remote(root, *git, 'push', remote, f'{commit}:{target}')
        if pushed.returncode == 0:
            print(success)
            return 0
        detail = pushed.stderr.decode(errors='replace').strip()
        # ssh names itself only where it never connected.
        connected |= b'\nssh: ' not in b'\n' + pushed.stderr
        # The push may have landed before we lost the connection. Read a
        # fresh tip after the pause, and never replay a push on a failed read.
        if retry and pause:
            sleep(pause)
        for delay in pauses:
            listed, retry_read = _remote(root, *git, 'ls-remote', '--exit-code', remote, target)
            if not retry_read or not delay or not fits(1):
                break
            sleep(delay)
        if listed.returncode != 0:
            detail += ('; reading the branch afterwards failed too: '
                       + listed.stderr.decode(errors='replace').strip())
            break
        tip = listed.stdout.split()[:1]
        if tip == [commit.encode()]:
            print(success)
            return 0
        if tip != [sha.encode()]:
            print(f'::notice::{branch} moved past {sha} before the '
                  'records push landed; the newer push run measures again')
            return 0
        # The push and the read that follows it.
        if not retry or not fits(2):
            break
    if retry:
        if listed.returncode == 0:
            reason = f'the records push to {branch} had not landed'
        elif connected:
            reason = f'the records push to {branch} may or may not have landed'
        else:
            reason = 'could not reach the remote'
        unit = 'attempt' if attempts == 1 else 'attempts'
        reason += f' after {attempts} {unit}'
    else:
        reason = (f'the records push to {branch} was refused, '
                  f'and the remote does not show it moved past {sha}')
    print(f'size-ratchet: {reason}: {detail}', file=sys.stderr)
    return 2


def push(root, records_path, default_branch):
    """Commit the staged records on github.sha and push it. 0 or 2."""
    sha = _required('GITHUB_SHA')
    key = _required('SIZE_RATCHET_PUSH_KEY')
    # From here the key lives only in its file, never in a child's env.
    del os.environ['SIZE_RATCHET_PUSH_KEY']
    if not default_branch:
        raise ValueError('the default branch is unknown; nothing to push to')
    # The suite's remote; on a runner the pinned github.com remote.
    remote = os.environ.get('SIZE_RATCHET_PUSH_REMOTE') or \
        f'git@github.com:{_required("GITHUB_REPOSITORY")}.git'
    staged = (Path(_required('RUNNER_TEMP')) / STAGED).read_bytes()
    with tempfile.TemporaryDirectory(dir=_required('RUNNER_TEMP')) as scratch:
        # Deleted with this directory, whatever the outcome.
        key_file = Path(scratch) / 'key'
        handle = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(handle, 'w') as out:
            out.write(key if key.endswith('\n') else key + '\n')
        hosts = Path(scratch) / 'known_hosts'
        hosts.write_text(KNOWN_HOSTS)
        ssh = (f'ssh -F /dev/null -i {shlex.quote(str(key_file))} '
               '-o IdentitiesOnly=yes -o GlobalKnownHostsFile=/dev/null '
               f'-o UserKnownHostsFile={shlex.quote(str(hosts))} '
               '-o StrictHostKeyChecking=yes -o ConnectTimeout=15 '
               '-o ServerAliveInterval=10 -o ServerAliveCountMax=2')
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(scratch) / 'index'),
                   GIT_AUTHOR_NAME=BOT_NAME, GIT_AUTHOR_EMAIL=BOT_EMAIL,
                   GIT_COMMITTER_NAME=BOT_NAME, GIT_COMMITTER_EMAIL=BOT_EMAIL)
        # No hook from the checkout's configuration runs beside the key.
        git = ('-c', f'core.sshCommand={ssh}', '-c', 'core.hooksPath=/dev/null')
        _out(_git(root, 'read-tree', sha, env=env), 'git read-tree')
        blob = _out(_git(root, 'hash-object', '-w', '--stdin', data=staged),
                    'git hash-object')
        _out(_git(root, 'update-index', '--add', '--cacheinfo',
                  f'100644,{blob},{records_path}', env=env), 'git update-index')
        tree = _out(_git(root, 'write-tree', env=env), 'git write-tree')
        commit = _out(_git(root, 'commit-tree', tree, '-p', sha, '-m', MESSAGE,
                           env=env), 'git commit-tree')
        return _publish(root, git, remote, default_branch, sha, commit)
