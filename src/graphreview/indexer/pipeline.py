"""Indexing pipeline: walk -> extract -> resolve -> store."""

from __future__ import annotations

import os
import subprocess

from graphreview import graphstore
from graphreview.indexer.model import FileExtraction
from graphreview.indexer.python_lang import extract_python
from graphreview.indexer.resolve import Resolver, load_tsconfig_aliases
from graphreview.indexer.typescript_lang import extract_typescript

SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", ".venv", "venv", "__pycache__",
    "dist", "build", ".next", ".turbo", ".graphreview", "vendor", "target",
    ".idea", ".tox", "coverage", ".pytest_cache", ".mypy_cache",
}

MAX_FILE_BYTES = 2_000_000


def _iter_repo_files(root: str):
    """Yield (abspath, relpath) for every non-skipped file in the repo."""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for fn in sorted(filenames):
            abspath = os.path.join(dirpath, fn)
            relpath = os.path.relpath(abspath, root).replace(os.sep, "/")
            yield abspath, relpath


def _git_head_commit(root: str) -> str:
    """The checkout's HEAD commit, or "" when it isn't a git checkout.

    Recorded in the index meta so review-pr can detect a stale index
    (one built from a different commit than the PR's base). Best-effort:
    any failure — no git, not a repo, no commits — yields "".
    """
    try:
        out = subprocess.run(
            ["git", "-C", root, "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if out.returncode != 0:
        return ""
    return out.stdout.strip()


def index_repository(repo_path: str, db_path: str, force: bool = False) -> dict:
    """Index the repository at `repo_path` into the SQLite db at `db_path`.

    Returns the stats dict from graphstore.stats(). Re-indexing replaces
    any previous index in that database.

    Safety: `repo_path` must be an existing directory, and an existing
    non-empty index is never replaced by an empty one (zero extractable
    files) unless `force` is set — a typo'd path must not wipe the graph.
    """
    root = os.path.abspath(repo_path)
    if not os.path.isdir(root):
        raise ValueError(f"index path is not a directory: {repo_path}")
    all_files: set[str] = set()
    extractions: list[FileExtraction] = []
    skipped_unsupported = 0
    parse_errors = 0

    for abspath, relpath in _iter_repo_files(root):
        all_files.add(relpath)
        lower = relpath.lower()
        if lower.endswith(".d.ts"):
            skipped_unsupported += 1
            continue
        try:
            if os.path.getsize(abspath) > MAX_FILE_BYTES:
                skipped_unsupported += 1
                continue
            with open(abspath, "rb") as fh:
                source = fh.read()
        except OSError:
            skipped_unsupported += 1
            continue

        if lower.endswith(".py"):
            ex = extract_python(relpath, source)
        elif lower.endswith(".tsx"):
            ex = extract_typescript(relpath, source, tsx=True)
        elif lower.endswith(".ts"):
            ex = extract_typescript(relpath, source, tsx=False)
        else:
            skipped_unsupported += 1
            continue
        if ex.parse_error:
            parse_errors += 1
        extractions.append(ex)

    resolver = Resolver(
        extractions, all_files, path_aliases=load_tsconfig_aliases(root, all_files)
    )
    edges = resolver.resolve_all(extractions)

    conn = graphstore.connect(db_path)
    try:
        if not force and not extractions:
            existing = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
            if existing:
                raise ValueError(
                    f"refusing to replace the existing index ({existing} files) "
                    f"with an empty one — no indexable files found under {root}. "
                    "Pass force=True / --force if this is intended."
                )
        graphstore.write_index(
            conn, root, extractions, edges, resolver,
            repo_commit=_git_head_commit(root),
        )
        result = graphstore.stats(conn)
    finally:
        conn.close()

    result["files_skipped_unsupported"] = skipped_unsupported
    result["files_with_parse_errors"] = parse_errors
    return result
