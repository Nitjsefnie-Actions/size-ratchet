"""A check whose base branch shrank files after the head branched off."""
from __future__ import annotations

import pytest

from tests.helpers import RECORDS_PATH, git, make_repo, run_gate, write_files
from tests.test_trees import document


def commit(repo, big, tree, message, record=True):
    write_files(repo, {'src/big.py': 'x\n' * big, 'tests/a.txt': 'a\n' * tree})
    if record:
        write_files(repo, {RECORDS_PATH: document({'tests/': tree}, {'src/big.py': big})})
    git(repo, 'add', '.')
    git(repo, 'commit', '-qm', message, '--allow-empty')


@pytest.mark.parametrize('tightened', [False, True])
@pytest.mark.parametrize('big,tree,shallow,line', [
    (620, 20, False, None),
    (621, 20, False, 'src/big.py: 621 lines above its record of 620'),
    (620, 21, False, 'tests/: 21 lines above its record of 20'),
    # A shallow clone cannot show the branch point: the base tip binds.
    (620, 20, True, 'src/big.py: 620 lines above its '),
])
def test_the_branch_point_binds_a_head_behind_its_base(tmp_path, big, tree, shallow, line, tightened):
    repo = make_repo(tmp_path, {'keep.py': 'x\n'})
    commit(repo, 620, 20, 'chore: carry the records')
    git(repo, 'checkout', '-qb', 'topic')
    commit(repo, big, tree, 'docs: the pull request', record=False)
    git(repo, 'checkout', '-q', 'main')
    commit(repo, 610, 19, 'refactor: shrink two files', record=tightened)
    git(repo, 'checkout', '-q', 'topic')
    if shallow:
        git(tmp_path, 'clone', '-q', '--depth', '1', '--no-single-branch', f'file://{repo}', 'shallow')
        repo = tmp_path / 'shallow'
    base, trees = ('origin/main', '') if shallow else ('main', 'tests/')
    done = run_gate(repo, 'check', base_ref=base, tree_budgets=trees)
    assert done.returncode == int(line is not None) and (line or '') in done.stderr, done.stderr
