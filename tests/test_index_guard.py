"""The index command must never silently wipe an existing graph."""

import pytest

from graphreview.indexer import index_repository

TINY = "def hello():\n    return 1\n"


def _make_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.py").write_text(TINY)
    return repo


def test_bad_path_raises_and_keeps_db(tmp_path):
    repo = _make_repo(tmp_path)
    db = str(tmp_path / "g.db")
    index_repository(str(repo), db)
    with pytest.raises(ValueError):
        index_repository(str(tmp_path / "does-not-exist"), db)
    with pytest.raises(ValueError):
        index_repository(str(repo / "a.py"), db)  # a file, not a directory
    # DB still intact
    stats = index_repository(str(repo), db)
    assert stats["files"] == 1


def test_empty_overwrite_refused_unless_forced(tmp_path):
    repo = _make_repo(tmp_path)
    db = str(tmp_path / "g.db")
    index_repository(str(repo), db)
    empty = tmp_path / "empty"
    empty.mkdir()
    (empty / "README.md").write_text("no code here\n")
    with pytest.raises(ValueError):
        index_repository(str(empty), db)
    stats = index_repository(str(empty), db, force=True)
    assert stats["files"] == 0
