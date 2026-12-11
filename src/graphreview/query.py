"""Graph query API: neighbourhood context packs, related tests, diff impact.

Built on top of graphstore.py's SQLite schema. Everything here is read-only
and deterministic: same index + same arguments -> same output, including the
order in which a token budget drops items.
"""

from __future__ import annotations

import os
import sqlite3

from graphreview.diffparse import parse_unified_diff

# ---------------------------------------------------------------------------
# helpers


def estimate_tokens(text: str) -> int:
    """Cheap deterministic token estimate (~4 chars/token)."""
    return max(1, (len(text) + 3) // 4)


_TEST_SEGMENTS = {"__tests__", "tests", "test", "spec", "specs"}


def is_test_path(path: str) -> bool:
    parts = path.replace("\\", "/").split("/")
    base = parts[-1]
    if any(seg in _TEST_SEGMENTS for seg in parts[:-1]):
        return True
    if base.startswith("test_") and base.endswith(".py"):
        return True
    if base.endswith("_test.py"):
        return True
    if ".test." in base or ".spec." in base:
        return True
    return False


def repo_root(conn: sqlite3.Connection) -> str:
    row = conn.execute(
        "SELECT value FROM meta WHERE key = 'repo_root'"
    ).fetchone()
    return row[0] if row else ""


def matching_symbols(conn: sqlite3.Connection, name: str) -> list[dict]:
    """Symbols matching a plain or Class.method name (same rule as the CLI)."""
    if "." in name:
        rows = conn.execute(
            "SELECT s.*, f.path AS file_path FROM symbols s"
            " JOIN files f ON f.id = s.file_id WHERE s.qualified_name = ?"
            " ORDER BY f.path, s.start_line",
            (name,),
        ).fetchall()
        if rows:
            return [dict(r) for r in rows]
    rows = conn.execute(
        "SELECT s.*, f.path AS file_path FROM symbols s"
        " JOIN files f ON f.id = s.file_id WHERE s.name = ? AND s.kind != 'module'"
        " ORDER BY f.path, s.start_line",
        (name,),
    ).fetchall()
    return [dict(r) for r in rows]


def symbol_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM symbols WHERE name = ? OR qualified_name = ? LIMIT 1",
        (name, name),
    ).fetchone()
    return row is not None


def read_source(root: str, relpath: str, start_line: int, end_line: int) -> str:
    """Source lines [start_line, end_line] (1-based, inclusive) of a repo file."""
    if start_line <= 0 or not root:
        return ""
    path = os.path.join(root, relpath)
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return ""
    return "\n".join(lines[start_line - 1 : end_line])


# ---------------------------------------------------------------------------
# direct neighbourhood


def direct_callers(conn: sqlite3.Connection, symbol_id: int) -> list[dict]:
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


def direct_callees(conn: sqlite3.Connection, symbol_id: int) -> list[dict]:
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


def importing_files(conn: sqlite3.Connection, file_id: int) -> list[dict]:
    """Files that import anything from the given file, with imported names."""
    rows = conn.execute(
        "SELECT f.path AS file, i.imported_name, i.local_name, i.module"
        " FROM imports i JOIN files f ON f.id = i.file_id"
        " WHERE i.resolved_file_id = ? ORDER BY f.path, i.imported_name",
        (file_id,),
    ).fetchall()
    by_file: dict[str, list[str]] = {}
    for r in rows:
        by_file.setdefault(r["file"], []).append(r["imported_name"] or r["local_name"])
    return [
        {"file": f, "imported_names": sorted(set(names))}
        for f, names in sorted(by_file.items())
    ]


# ---------------------------------------------------------------------------
# context pack


def validate_pack_params(hops: int, budget: int) -> None:
    """Reject pack parameters that cannot produce a meaningful pack."""
    if budget < 100:
        raise ValueError(f"budget must be at least 100 tokens (got {budget})")
    if not 0 <= hops <= 5:
        raise ValueError(f"hops must be between 0 and 5 (got {hops})")


def context_pack(
    conn: sqlite3.Connection,
    root: str,
    name: str,
    hops: int = 1,
    budget: int = 8000,
) -> dict:
    """Bounded neighbourhood export for one symbol name.

    Item priority (deterministic): definitions, then per hop (callers,
    callees, importing files at hop 1 only). An item that does not fit the
    remaining budget is dropped and recorded; later, smaller items may
    still fit. Definition source is line-truncated if it alone exceeds the
    budget.
    """
    validate_pack_params(hops, budget)
    symbols = matching_symbols(conn, name)
    items: list[dict] = []
    dropped: list[dict] = []
    used = 0

    def try_add(kind: str, ref: str, text: str) -> bool:
        nonlocal used
        cost = estimate_tokens(text)
        if used + cost > budget:
            dropped.append({"kind": kind, "ref": ref, "tokens": cost})
            return False
        used += cost
        items.append({"kind": kind, "ref": ref, "text": text, "tokens": cost})
        return True

    if not symbols:
        return {
            "symbol": name,
            "found": False,
            "items": [],
            "dropped": [],
            "tokens_used": 0,
            "budget": budget,
            "text": f"# Context for '{name}'\n\nSymbol not found in the index.\n",
        }

    # --- definitions (tier 0) ---------------------------------------------
    for sym in symbols:
        src = read_source(root, sym["file_path"], sym["start_line"], sym["end_line"])
        header = (
            f"## Definition: {sym['qualified_name']} ({sym['kind']})"
            f" at {sym['file_path']}:{sym['start_line']}-{sym['end_line']}"
        )
        if sym["signature"]:
            header += f"\nSignature: {sym['signature']}"
        text = header + "\n```\n" + src + "\n```"
        if estimate_tokens(text) > budget - used and src:
            # Truncate the definition body line by line to fit the budget.
            lines = src.splitlines()
            kept: list[str] = []
            for ln in lines:
                cand = header + "\n```\n" + "\n".join(kept + [ln]) + "\n```"
                if estimate_tokens(cand) > budget - used:
                    break
                kept.append(ln)
            if kept:
                text = (
                    header
                    + f"\n(truncated to {len(kept)} of {len(lines)} lines by budget)"
                    + "\n```\n"
                    + "\n".join(kept)
                    + "\n```"
                )
        try_add("definition", f"{sym['file_path']}:{sym['start_line']}", text)

    # --- neighbourhood (tiers 1..hops) -------------------------------------
    seen_edges: set[int] = set()
    frontier = {s["id"]: s for s in symbols}
    for hop in range(1, hops + 1):
        next_frontier: dict[int, dict] = {}
        # callers of the frontier
        for sid in sorted(frontier):
            for e in direct_callers(conn, sid):
                if e["edge_id"] in seen_edges:
                    continue
                seen_edges.add(e["edge_id"])
                ref = f"{e['call_file']}:{e['line']}"
                text = (
                    f"Caller (hop {hop}): {e['caller']} ({e['caller_file']})"
                    f" calls at {ref} [{e['confidence']}]"
                )
                try_add("caller", ref, text)
                if e["caller_id"] not in frontier:
                    row = conn.execute(
                        "SELECT s.*, f.path AS file_path FROM symbols s"
                        " JOIN files f ON f.id = s.file_id WHERE s.id = ?",
                        (e["caller_id"],),
                    ).fetchone()
                    if row:
                        next_frontier[e["caller_id"]] = dict(row)
        # callees of the frontier
        for sid in sorted(frontier):
            for e in direct_callees(conn, sid):
                if e["edge_id"] in seen_edges:
                    continue
                seen_edges.add(e["edge_id"])
                ref = f"{e['call_file']}:{e['line']}"
                target = e["callee"] or e["callee_name"]
                loc = f" ({e['callee_file']})" if e["callee_file"] else ""
                text = (
                    f"Callee (hop {hop}): calls {target}{loc}"
                    f" at {ref} [{e['confidence']}]"
                )
                try_add("callee", ref, text)
                if e["callee_id"] and e["callee_id"] not in frontier:
                    row = conn.execute(
                        "SELECT s.*, f.path AS file_path FROM symbols s"
                        " JOIN files f ON f.id = s.file_id WHERE s.id = ?",
                        (e["callee_id"],),
                    ).fetchone()
                    if row:
                        next_frontier[e["callee_id"]] = dict(row)
        frontier = next_frontier
        if not frontier:
            break

    # --- importing files (hop-1 tier, after direct neighbourhood) ----------
    seen_importers: set[str] = set()
    for sym in symbols:
        for imp in importing_files(conn, sym["file_id"]):
            if imp["file"] in seen_importers:
                continue
            seen_importers.add(imp["file"])
            names = ", ".join(imp["imported_names"])
            text = f"Importer: {imp['file']} imports [{names}] from {sym['file_path']}"
            try_add("importer", imp["file"], text)

    rendered = [f"# Context for '{name}' (budget {budget} tokens, hops {hops})"]
    rendered += [it["text"] for it in items]
    if dropped:
        rendered.append(
            f"# Dropped by budget: {len(dropped)} item(s) "
            f"({sum(d['tokens'] for d in dropped)} tokens over)"
        )
    return {
        "symbol": name,
        "found": True,
        "symbols": [
            {
                "qualified_name": s["qualified_name"],
                "kind": s["kind"],
                "file": s["file_path"],
                "start_line": s["start_line"],
                "end_line": s["end_line"],
            }
            for s in symbols
        ],
        "items": items,
        "dropped": dropped,
        "tokens_used": used,
        "budget": budget,
        "text": "\n\n".join(rendered) + "\n",
    }


# ---------------------------------------------------------------------------
# related tests


def related_tests(conn: sqlite3.Connection, name: str) -> list[dict]:
    """Test files that call the symbol or import its file.

    Ranked by number of call sites (desc), then path. A file that only
    imports the symbol's file is listed with call_sites = 0.
    """
    symbols = matching_symbols(conn, name)
    by_file: dict[str, dict] = {}
    for sym in symbols:
        for e in direct_callers(conn, sym["id"]):
            f = e["call_file"]
            if not is_test_path(f):
                continue
            entry = by_file.setdefault(
                f, {"test_file": f, "call_sites": 0, "imports_file": False}
            )
            entry["call_sites"] += 1
        for imp in importing_files(conn, sym["file_id"]):
            f = imp["file"]
            if not is_test_path(f):
                continue
            entry = by_file.setdefault(
                f, {"test_file": f, "call_sites": 0, "imports_file": False}
            )
            entry["imports_file"] = True
    return sorted(by_file.values(), key=lambda d: (-d["call_sites"], d["test_file"]))


# ---------------------------------------------------------------------------
# diff impact


def impact(conn: sqlite3.Connection, diff_text: str) -> dict:
    """Blast radius of a unified diff against the index.

    Changed hunks are mapped to indexed symbols via old-side line numbers
    (the index is in pre-change coordinates). For each changed symbol: all
    of its callers grouped by file, plus related tests merged across the
    changed symbols.
    """
    file_diffs = parse_unified_diff(diff_text)
    changed_symbols: list[dict] = []
    unindexed_files: list[str] = []
    callers_by_file: dict[str, list[dict]] = {}
    tests_by_file: dict[str, dict] = {}

    for fd in file_diffs:
        row = conn.execute(
            "SELECT id FROM files WHERE path = ?", (fd.path,)
        ).fetchone()
        if row is None:
            if fd.hunks:
                unindexed_files.append(fd.path)
            continue
        file_id = row[0]
        touched = set(fd.touched_old_lines())
        if not touched:
            continue
        syms = [
            dict(s)
            for s in conn.execute(
                "SELECT s.*, f.path AS file_path FROM symbols s"
                " JOIN files f ON f.id = s.file_id"
                " WHERE s.file_id = ? ORDER BY s.start_line",
                (file_id,),
            ).fetchall()
        ]
        module_sym = next((s for s in syms if s["kind"] == "module"), None)
        concrete = [s for s in syms if s["kind"] != "module"]
        # Innermost symbol per touched line: a method edit marks the method,
        # not the whole enclosing class. Lines covered by no concrete symbol
        # are top-level code (constants, imports, registration) and map to
        # the file's module symbol.
        picked: dict[int, dict] = {}
        for t in sorted(touched):
            containing = [
                s for s in concrete if s["start_line"] <= t <= s["end_line"]
            ]
            if containing:
                best = min(
                    containing,
                    key=lambda s: (s["end_line"] - s["start_line"], -s["start_line"]),
                )
                picked[best["id"]] = best
            elif module_sym is not None:
                picked[module_sym["id"]] = module_sym
        for s in picked.values():
            changed_symbols.append(
                {
                    "name": s["name"],
                    "qualified_name": s["qualified_name"],
                    "kind": s["kind"],
                    "file": s["file_path"],
                    "start_line": s["start_line"],
                    "end_line": s["end_line"],
                    "signature": s["signature"],
                }
            )
            for e in direct_callers(conn, s["id"]):
                callers_by_file.setdefault(e["call_file"], []).append(
                    {
                        "caller": e["caller"],
                        "caller_file": e["caller_file"],
                        "line": e["line"],
                        "confidence": e["confidence"],
                        "callee": s["qualified_name"],
                    }
                )
            for t in related_tests(conn, s["qualified_name"]):
                entry = tests_by_file.setdefault(
                    t["test_file"],
                    {"test_file": t["test_file"], "call_sites": 0, "imports_file": False},
                )
                entry["call_sites"] += t["call_sites"]
                entry["imports_file"] = entry["imports_file"] or t["imports_file"]

    for lst in callers_by_file.values():
        lst.sort(key=lambda d: (d["line"], d["caller"]))
    return {
        "files_changed": [fd.path for fd in file_diffs],
        "unindexed_files": unindexed_files,
        "changed_symbols": changed_symbols,
        "callers_by_file": dict(sorted(callers_by_file.items())),
        "caller_count": sum(len(v) for v in callers_by_file.values()),
        "related_tests": sorted(
            tests_by_file.values(), key=lambda d: (-d["call_sites"], d["test_file"])
        ),
    }
