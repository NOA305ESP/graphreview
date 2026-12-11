"""Review orchestrator — CLI-first implementation.

Pipeline (docs/architecture.md, section 3):

1. Parse the diff and compute its blast radius against the graph
   (changed symbols, their callers, related tests) via query.impact.
2. Assemble a context pack — diff, changed-symbol definitions, caller and
   callee neighbourhood, related tests — bounded by a token budget with
   deterministic dropping, exactly like query.context_pack.
3. Call a model backend (review/model.py) with the pack as the prompt.
4. **Verification pass:** a finding survives only if (a) its `evidence`
   names a symbol that exists in the graph or is defined by the diff
   itself, (b) its cited file:line is grounded — present in the diff's
   new-side lines or in an included pack item (definition range,
   caller/callee call site), and (c) the cited location is associated
   with the evidence symbol in the pack, not merely grounded somewhere.
   Every drop is logged with its reason.

Posting findings to GitHub is NOT implemented here — that remains the
GitHub integration stub's job. This module returns findings as data.
"""

from __future__ import annotations

import re
import sqlite3

from graphreview import graphstore, query
from graphreview.diffparse import parse_unified_diff
from graphreview.review import model as model_layer

# Definition patterns applied to lines a diff ADDS. The index describes the
# pre-change tree, so symbols a patch introduces are not in the graph; these
# patterns let the verification pass ground findings about new code against
# the diff itself. Heuristic by design (line-level, no parsing) — a symbol
# found this way is labelled as diff-defined wherever it is reported.
_DEF_RES = [
    re.compile(p)
    for p in (
        r"^\s*(?:async\s+)?def\s+([A-Za-z_]\w*)",
        r"^\s*class\s+([A-Za-z_]\w*)",
        r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)",
        r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=",
        r"^\s*(?:export\s+)?class\s+([A-Za-z_$][\w$]*)",
    )
]


def diff_defined_symbols(file_diffs) -> dict:
    """Symbols introduced by a diff: name -> {file, line} (new-side)."""
    found: dict[str, dict] = {}
    for fd in file_diffs:
        for h in fd.hunks:
            for ln in h.lines:
                if ln.kind != "add":
                    continue
                for rx in _DEF_RES:
                    m = rx.match(ln.text)
                    if m:
                        found.setdefault(
                            m.group(1), {"file": fd.path, "line": ln.new_lineno}
                        )
                        break
    return found


def build_context_pack(
    conn: sqlite3.Connection,
    root: str,
    diff_text: str,
    hops: int = 1,
    budget: int = 12000,
) -> dict:
    """Assemble the review context pack for a diff. See module docstring."""
    query.validate_pack_params(hops, budget)
    impact = query.impact(conn, diff_text)
    file_diffs = parse_unified_diff(diff_text)
    builder = query.PackBuilder(budget)
    items, dropped = builder.items, builder.dropped
    try_add = builder.try_add
    grounded: set[tuple[str, int]] = set()

    # Evidence binding: symbol name -> the (file, line) locations in this
    # pack that are actually about that symbol. Verification requires a
    # finding's cited location to be associated with its evidence symbol,
    # not merely grounded somewhere. Diff-defined symbols start with the
    # new-side lines of the hunk that introduces them.
    symbol_lines: dict[str, set[tuple[str, int]]] = {}
    diff_symbols = diff_defined_symbols(file_diffs)
    for fd in file_diffs:
        for h in fd.hunks:
            # Per-hunk scoping: a diff-defined symbol is associated only
            # with the new-side lines of the hunk that introduces it —
            # not with every hunk in the file.
            hunk_new = {(fd.path, n) for n in h.new_lines()}
            for name, info in diff_symbols.items():
                if info["file"] == fd.path and info["line"] in h.new_lines():
                    symbol_lines.setdefault(name, set()).update(hunk_new)

    # --- 1. the diff itself -------------------------------------------------
    diff_text_block = "## Diff\n```diff\n" + diff_text.rstrip("\n") + "\n```"
    if try_add("diff", "diff", diff_text_block):
        for fd in file_diffs:
            for h in fd.hunks:
                for ln in h.new_lines():
                    grounded.add((fd.path, ln))
    else:
        # Truncated diff: keep as many whole lines as fit; a truncated diff
        # contributes no grounded lines (its hunks were not fully shown).
        lines = diff_text_block.splitlines()
        kept: list[str] = []
        for ln in lines:
            if query.estimate_tokens("\n".join(kept + [ln])) > budget - builder.used:
                break
            kept.append(ln)
        if kept:
            text = "\n".join(kept) + f"\n(diff truncated by budget at line {len(kept)})"
            builder.add_forced("diff", "diff", text)

    # --- 2. changed-symbol definitions --------------------------------------
    changed_rows: list[dict] = []
    for sym in impact["changed_symbols"]:
        if sym["kind"] == "module":
            # Module symbols have no definition body to show (range 0-0 and
            # matching_symbols filters them out) — but their neighbourhood
            # is real: top-level call sites are the module's callees, and
            # they belong in the pack. Fetch the row directly and skip the
            # definition item.
            row = conn.execute(
                "SELECT s.*, f.path AS file_path FROM symbols s"
                " JOIN files f ON f.id = s.file_id"
                " WHERE f.path = ? AND s.kind = 'module'",
                (sym["file"],),
            ).fetchone()
            if row:
                changed_rows.append(dict(row))
            continue
        rows = query.matching_symbols(conn, sym["qualified_name"])
        for row in rows:
            if row["file_path"] == sym["file"] and row["start_line"] == sym["start_line"]:
                changed_rows.append(row)
        src = query.read_source(root, sym["file"], sym["start_line"], sym["end_line"])
        header = (
            f"## Changed symbol: {sym['qualified_name']} ({sym['kind']})"
            f" at {sym['file']}:{sym['start_line']}-{sym['end_line']}"
        )
        if sym["signature"]:
            header += f"\nSignature (pre-change): {sym['signature']}"
        if try_add(
            "definition", f"{sym['file']}:{sym['start_line']}", header + "\n```\n" + src + "\n```"
        ):
            assoc = symbol_lines.setdefault(sym["qualified_name"], set())
            for ln in range(sym["start_line"], sym["end_line"] + 1):
                grounded.add((sym["file"], ln))
                assoc.add((sym["file"], ln))
            # The definition's coordinates are pre-change; the new-side
            # lines of the hunks that touch this symbol are the post-change
            # view of the same code, so they ground citations for it too.
            # (Scoped to touching hunks, not the whole file.)
            for fd in file_diffs:
                if fd.path == sym["file"]:
                    for h in fd.hunks:
                        if any(
                            sym["start_line"] <= t <= sym["end_line"]
                            for t in h.touched_old_lines()
                        ):
                            for n in h.new_lines():
                                assoc.add((fd.path, n))

    # --- 3. blast radius: callers, BFS up to `hops` levels ------------------
    frontier = {r["id"]: r for r in changed_rows}
    seen_edges: set[int] = set()
    for hop in range(1, hops + 1):
        next_frontier: dict[int, dict] = {}
        for sid in sorted(frontier):
            for e in query.direct_callers(conn, sid):
                if e["edge_id"] in seen_edges:
                    continue
                seen_edges.add(e["edge_id"])
                ref = f"{e['call_file']}:{e['line']}"
                text = (
                    f"Caller (hop {hop}): {e['caller']} ({e['caller_file']})"
                    f" calls at {ref} [{e['confidence']}]"
                )
                if try_add("caller", ref, text):
                    grounded.add((e["call_file"], e["line"]))
                    symbol_lines.setdefault(
                        frontier[sid]["qualified_name"], set()
                    ).add((e["call_file"], e["line"]))
                row = conn.execute(
                    "SELECT s.*, f.path AS file_path FROM symbols s"
                    " JOIN files f ON f.id = s.file_id WHERE s.id = ?",
                    (e["caller_id"],),
                ).fetchone()
                if row:
                    next_frontier[e["caller_id"]] = dict(row)
        frontier = next_frontier
        if not frontier:
            break

    # --- 4. callees of the changed symbols (hop 1) ---------------------------
    for row in changed_rows:
        for e in query.direct_callees(conn, row["id"]):
            ref = f"{e['call_file']}:{e['line']}"
            target = e["callee"] or e["callee_name"]
            loc = f" ({e['callee_file']})" if e["callee_file"] else ""
            text = f"Callee: {row['qualified_name']} calls {target}{loc} at {ref} [{e['confidence']}]"
            if try_add("callee", ref, text):
                grounded.add((e["call_file"], e["line"]))
                if target:
                    symbol_lines.setdefault(target, set()).add(
                        (e["call_file"], e["line"])
                    )

    # --- 5. related tests -----------------------------------------------------
    if impact["related_tests"]:
        lines = ["## Related tests"]
        for t in impact["related_tests"]:
            why = f"{t['call_sites']} call site(s)" if t["call_sites"] else "imports only"
            lines.append(f"- {t['test_file']} ({why})")
        try_add("related-tests", "related-tests", "\n".join(lines))

    text = "\n\n".join(
        ["# GraphReview context pack"] + [it["text"] for it in items]
    )
    if dropped:
        notice = (
            f"\n\n# Dropped by budget: {len(dropped)} item(s)"
            f" ({sum(d['tokens'] for d in dropped)} tokens over)"
        )
        # The notice is part of the pack the model reads, so its cost is
        # counted in tokens_used rather than appended for free.
        builder.used += query.estimate_tokens(notice)
        text += notice
    prompt = (
        "Review the change below. The context pack contains the diff, the"
        " definitions of the changed symbols, their callers and callees"
        " from the repository call graph, and related tests. Report only"
        " findings you can ground in that context.\n\n" + text + "\n"
    )
    return {
        "impact": impact,
        "items": items,
        "dropped": dropped,
        "tokens_used": builder.used,
        "budget": budget,
        "grounded_lines": sorted(grounded),
        "symbol_lines": {k: sorted(v) for k, v in symbol_lines.items()},
        "diff_symbols": diff_symbols,
        "text": text,
        "prompt": prompt,
    }


def verify_findings(
    conn: sqlite3.Connection,
    findings: list[dict],
    grounded_lines,
    symbol_lines=None,
    diff_symbols=None,
) -> tuple[list[dict], list[dict]]:
    """Split raw findings into (kept, dropped-with-reason). See docstring.

    A finding survives only if all three hold:

    1. its `evidence` names a symbol that exists — in the graph, or defined
       by the diff itself (`diff_symbols`: the index is pre-change, so new
       code is grounded against the patch that introduces it);
    2. its cited file:line is grounded — present in the diff or the pack;
    3. the cited location is *associated with the evidence symbol* in this
       pack (its definition range, a call site of it, or the hunk that
       introduces it) — a real symbol plus an unrelated grounded line is
       not evidence.

    Note: association lookup tail-matches names (`Foo.load_config` finds
    the lines of a real `load_config`). That is deliberate — models often
    qualify names loosely — and the association check itself is the guard:
    a hallucinated name only survives if it tail-matches a real symbol
    AND cites one of that symbol's own locations. Do not "fix" the
    tail-matching without replacing that guard.
    """
    grounded = set(grounded_lines)
    symbol_lines = symbol_lines or {}
    diff_symbols = diff_symbols or {}

    def associated_lines(evidence: str):
        """Union of pack locations associated with `evidence`, or None."""
        sets = []
        tail = evidence.rsplit(".", 1)[-1]
        for key, lines in symbol_lines.items():
            if key == evidence or key.rsplit(".", 1)[-1] == tail:
                sets.append(set(lines))
        if not sets:
            return None
        out: set = set()
        for s in sets:
            out |= s
        return out

    kept: list[dict] = []
    dropped: list[dict] = []
    for f in findings:
        if not isinstance(f, dict) or not all(
            k in f for k in ("file", "line", "claim", "evidence")
        ):
            dropped.append({"finding": f, "reason": "malformed finding (needs file, line, claim, evidence)"})
            continue
        evidence = str(f["evidence"])
        assoc = associated_lines(evidence)
        if (
            not query.symbol_exists(conn, evidence)
            and evidence not in diff_symbols
            and assoc is None
        ):
            dropped.append(
                {"finding": f, "reason": f"evidence symbol '{evidence}' not in graph or diff"}
            )
            continue
        try:
            line = int(f["line"])
        except (TypeError, ValueError):
            dropped.append({"finding": f, "reason": "line is not an integer"})
            continue
        if (str(f["file"]), line) not in grounded:
            dropped.append(
                {
                    "finding": f,
                    "reason": f"cited location {f['file']}:{line} not in diff or context pack",
                }
            )
            continue
        if assoc is None:
            dropped.append(
                {
                    "finding": f,
                    "reason": (
                        f"evidence symbol '{evidence}' has no associated "
                        "locations in this diff or context pack"
                    ),
                }
            )
            continue
        if (str(f["file"]), line) not in assoc:
            dropped.append(
                {
                    "finding": f,
                    "reason": (
                        f"cited location {f['file']}:{line} is not associated "
                        f"with evidence symbol '{evidence}'"
                    ),
                }
            )
            continue
        kept.append(f)
    return kept, dropped


def review_diff(
    conn: sqlite3.Connection,
    root: str,
    diff_text: str,
    backend,
    hops: int = 1,
    budget: int = 12000,
) -> dict:
    """Full pipeline: pack -> backend -> verification. Returns all stages."""
    pack = build_context_pack(conn, root, diff_text, hops=hops, budget=budget)
    backend_pack = {
        "impact": pack["impact"],
        "grounded_lines": pack["grounded_lines"],
    }
    findings_in = backend.generate(pack["prompt"], backend_pack)
    kept, dropped = verify_findings(
        conn,
        findings_in,
        pack["grounded_lines"],
        symbol_lines=pack["symbol_lines"],
        diff_symbols=pack["diff_symbols"],
    )
    return {
        "backend": backend.name,
        "usage": getattr(backend, "last_usage", None),
        "pack": {
            "items": len(pack["items"]),
            "tokens_used": pack["tokens_used"],
            "budget": pack["budget"],
            "dropped": len(pack["dropped"]),
        },
        "impact": {
            "changed_symbols": pack["impact"]["changed_symbols"],
            "caller_count": pack["impact"]["caller_count"],
            "related_tests": pack["impact"]["related_tests"],
            "unindexed_files": pack["impact"]["unindexed_files"],
        },
        "findings_in": findings_in,
        "dropped": dropped,
        "findings": kept,
    }


def review_pull_request(db_path: str, diff: str) -> list[dict]:
    """Review a unified diff against the graph stored at `db_path`.

    Uses the backend selected by the environment (OpenAI-compatible when
    GRAPHREVIEW_BASE_URL is set; the mock is never selected implicitly) and
    returns the findings that survive verification. GitHub posting is not
    implemented — see graphreview.github.webhook.
    """
    conn = graphstore.connect(db_path)
    try:
        backend = model_layer.get_backend(None)
        result = review_diff(conn, query.repo_root(conn), diff, backend)
        return result["findings"]
    finally:
        conn.close()
