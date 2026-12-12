"""SQLite graph store: schema, index writes, and query surface.

One database holds one repository's index. Re-indexing replaces all rows in
a single transaction.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY,
    path TEXT UNIQUE NOT NULL,
    language TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS symbols (
    id INTEGER PRIMARY KEY,
    file_id INTEGER NOT NULL REFERENCES files(id),
    name TEXT NOT NULL,
    qualified_name TEXT NOT NULL,
    kind TEXT NOT NULL,
    start_line INTEGER NOT NULL,
    end_line INTEGER NOT NULL,
    signature TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS imports (
    id INTEGER PRIMARY KEY,
    file_id INTEGER NOT NULL REFERENCES files(id),
    module TEXT NOT NULL,
    imported_name TEXT NOT NULL,
    local_name TEXT NOT NULL,
    level INTEGER NOT NULL DEFAULT 0,
    resolved_file_id INTEGER REFERENCES files(id)
);
CREATE TABLE IF NOT EXISTS edges (
    id INTEGER PRIMARY KEY,
    caller_symbol_id INTEGER NOT NULL REFERENCES symbols(id),
    callee_symbol_id INTEGER REFERENCES symbols(id),
    callee_name TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'call',
    confidence TEXT NOT NULL,
    file_id INTEGER NOT NULL REFERENCES files(id),
    line INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_symbols_name ON symbols(name);
CREATE INDEX IF NOT EXISTS idx_symbols_qualified ON symbols(qualified_name);
CREATE INDEX IF NOT EXISTS idx_edges_callee ON edges(callee_symbol_id);
CREATE INDEX IF NOT EXISTS idx_edges_caller ON edges(caller_symbol_id);
"""


def connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    return conn


def write_index(
    conn: sqlite3.Connection,
    repo_root: str,
    extractions,
    edges,
    resolver,
    repo_commit: str = "",
) -> None:
    """Replace the entire index with the given extraction + resolution result."""
    from graphreview import __version__

    with conn:
        for table in ("edges", "imports", "symbols", "files", "meta"):
            conn.execute(f"DELETE FROM {table}")
        conn.execute(
            "INSERT INTO meta(key, value) VALUES ('repo_root', ?)", (repo_root,)
        )
        if repo_commit:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES ('repo_commit', ?)",
                (repo_commit,),
            )
        conn.execute(
            "INSERT INTO meta(key, value) VALUES ('indexer_version', ?)", (__version__,)
        )
        conn.execute(
            "INSERT INTO meta(key, value) VALUES ('indexed_at', ?)",
            (datetime.now(timezone.utc).isoformat(),),
        )

        file_ids: dict[str, int] = {}
        for ex in extractions:
            cur = conn.execute(
                "INSERT INTO files(path, language) VALUES (?, ?)",
                (ex.file, ex.language),
            )
            file_ids[ex.file] = cur.lastrowid

        symbol_ids: dict[tuple[str, str, int], int] = {}
        for ex in extractions:
            for sym in ex.symbols:
                cur = conn.execute(
                    "INSERT INTO symbols(file_id, name, qualified_name, kind,"
                    " start_line, end_line, signature) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        file_ids[sym.file],
                        sym.name,
                        sym.qualified_name,
                        sym.kind,
                        sym.start_line,
                        sym.end_line,
                        sym.signature,
                    ),
                )
                symbol_ids[sym.key] = cur.lastrowid

        for ex in extractions:
            for imp in ex.imports:
                targets = resolver.import_target_files(imp)
                resolved_id = file_ids.get(targets[0]) if targets else None
                conn.execute(
                    "INSERT INTO imports(file_id, module, imported_name,"
                    " local_name, level, resolved_file_id) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        file_ids[imp.file],
                        imp.module,
                        imp.imported_name,
                        imp.local_name,
                        imp.level,
                        resolved_id,
                    ),
                )

        for edge in edges:
            conn.execute(
                "INSERT INTO edges(caller_symbol_id, callee_symbol_id, callee_name,"
                " kind, confidence, file_id, line) VALUES (?, ?, ?, 'call', ?, ?, ?)",
                (
                    symbol_ids.get(edge.caller.key),
                    symbol_ids.get(edge.callee.key) if edge.callee else None,
                    edge.callee_name,
                    edge.confidence,
                    file_ids[edge.file],
                    edge.line,
                ),
            )


def _matching_symbols(conn: sqlite3.Connection, name: str) -> list[sqlite3.Row]:
    """The one symbol-matching rule (plain name, or Class.method qualified).

    query.matching_symbols delegates here; do not re-implement the SQL.
    """
    if "." in name:
        rows = conn.execute(
            "SELECT s.*, f.path AS file_path FROM symbols s"
            " JOIN files f ON f.id = s.file_id WHERE s.qualified_name = ?"
            " ORDER BY f.path, s.start_line",
            (name,),
        ).fetchall()
        if rows:
            return rows
    return conn.execute(
        "SELECT s.*, f.path AS file_path FROM symbols s"
        " JOIN files f ON f.id = s.file_id WHERE s.name = ? AND s.kind != 'module'"
        " ORDER BY f.path, s.start_line",
        (name,),
    ).fetchall()


def callers_of(conn: sqlite3.Connection, symbol_id: int) -> list[dict]:
    """Edges into one symbol id, with caller details (single implementation;
    query.direct_callers delegates here)."""
    rows = conn.execute(
        "SELECT e.id AS edge_id, e.line, e.confidence,"
        " cs.id AS caller_id, cs.qualified_name AS caller, cs.name AS caller_name,"
        " cf.path AS caller_file, f.path AS call_file"
        " FROM edges e"
        " JOIN symbols cs ON cs.id = e.caller_symbol_id"
        " JOIN files cf ON cf.id = cs.file_id"
        " JOIN files f ON f.id = e.file_id"
        " WHERE e.callee_symbol_id = ? ORDER BY f.path, e.line",
        (symbol_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def callees_of(conn: sqlite3.Connection, symbol_id: int) -> list[dict]:
    """Edges out of one symbol id, with callee details (single implementation;
    query.direct_callees delegates here)."""
    rows = conn.execute(
        "SELECT e.id AS edge_id, e.line, e.confidence, e.callee_name,"
        " ts.id AS callee_id, ts.qualified_name AS callee, tf.path AS callee_file,"
        " f.path AS call_file"
        " FROM edges e"
        " LEFT JOIN symbols ts ON ts.id = e.callee_symbol_id"
        " LEFT JOIN files tf ON tf.id = ts.file_id"
        " JOIN files f ON f.id = e.file_id"
        " WHERE e.caller_symbol_id = ? ORDER BY f.path, e.line",
        (symbol_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def callers(conn: sqlite3.Connection, name: str) -> list[dict]:
    """Edges into any symbol matching `name`, with caller details."""
    out = []
    for sym in _matching_symbols(conn, name):
        for r in callers_of(conn, sym["id"]):
            out.append(
                {
                    "callee": sym["qualified_name"],
                    "callee_file": sym["file_path"],
                    "caller": r["caller"],
                    "caller_file": r["caller_file"],
                    "call_file": r["call_file"],
                    "line": r["line"],
                    "confidence": r["confidence"],
                }
            )
    return out


def callees(conn: sqlite3.Connection, name: str) -> list[dict]:
    """Edges out of any symbol matching `name`, with callee details."""
    out = []
    for sym in _matching_symbols(conn, name):
        for r in callees_of(conn, sym["id"]):
            out.append(
                {
                    "caller": sym["qualified_name"],
                    "caller_file": sym["file_path"],
                    "callee_written": r["callee_name"],
                    "callee": r["callee"],
                    "callee_file": r["callee_file"],
                    "call_file": r["call_file"],
                    "line": r["line"],
                    "confidence": r["confidence"],
                }
            )
    return out


def stats(conn: sqlite3.Connection) -> dict:
    def count(sql, params=()):
        return conn.execute(sql, params).fetchone()[0]

    meta = {
        r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM meta")
    }
    return {
        "repo_root": meta.get("repo_root", ""),
        "repo_commit": meta.get("repo_commit", ""),
        "indexed_at": meta.get("indexed_at", ""),
        "files": count("SELECT COUNT(*) FROM files"),
        "files_by_language": {
            r["language"]: r["n"]
            for r in conn.execute(
                "SELECT language, COUNT(*) AS n FROM files GROUP BY language"
            )
        },
        "symbols": count("SELECT COUNT(*) FROM symbols WHERE kind != 'module'"),
        "symbols_by_kind": {
            r["kind"]: r["n"]
            for r in conn.execute(
                "SELECT kind, COUNT(*) AS n FROM symbols WHERE kind != 'module'"
                " GROUP BY kind"
            )
        },
        "imports": count("SELECT COUNT(*) FROM imports"),
        "imports_resolved": count(
            "SELECT COUNT(*) FROM imports WHERE resolved_file_id IS NOT NULL"
        ),
        "edges": count("SELECT COUNT(*) FROM edges"),
        "edges_by_confidence": {
            r["confidence"]: r["n"]
            for r in conn.execute(
                "SELECT confidence, COUNT(*) AS n FROM edges GROUP BY confidence"
            )
        },
        "unresolved_edges": count(
            "SELECT COUNT(*) FROM edges WHERE confidence = 'unresolved'"
        ),
    }
