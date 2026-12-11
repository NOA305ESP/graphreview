"""Review orchestrator — CLI-first implementation.

Pipeline (docs/architecture.md, section 3):

1. Parse the diff and compute its blast radius against the graph
   (changed symbols, their callers, related tests) via query.impact.
2. Assemble a context pack — diff, changed-symbol definitions, caller and
   callee neighbourhood, related tests — bounded by a token budget with
   deterministic dropping, exactly like query.context_pack.
3. Call a model backend (review/model.py) with the pack as the prompt.
4. **Verification pass:** a finding survives only if (a) its `evidence`
   names a symbol that exists in the graph, and (b) its cited file:line is
   grounded — present in the diff's new-side lines or in an included pack
   item (definition range, caller/callee call site). Every drop is logged
   with its reason.

Posting findings to GitHub is NOT implemented here — that remains the
GitHub integration stub's job. This module returns findings as data.
"""

from __future__ import annotations

import sqlite3

from graphreview import graphstore, query
from graphreview.diffparse import parse_unified_diff
from graphreview.review import model as model_layer


def build_context_pack(
    conn: sqlite3.Connection,
    root: str,
    diff_text: str,
    hops: int = 1,
    budget: int = 12000,
) -> dict:
    """Assemble the review context pack for a diff. See module docstring."""
    impact = query.impact(conn, diff_text)
    items: list[dict] = []
    dropped: list[dict] = []
    grounded: set[tuple[str, int]] = set()
    used = 0

    def try_add(kind: str, ref: str, text: str) -> bool:
        nonlocal used
        cost = query.estimate_tokens(text)
        if used + cost > budget:
            dropped.append({"kind": kind, "ref": ref, "tokens": cost})
            return False
        used += cost
        items.append({"kind": kind, "ref": ref, "text": text, "tokens": cost})
        return True

    # --- 1. the diff itself -------------------------------------------------
    diff_text_block = "## Diff\n```diff\n" + diff_text.rstrip("\n") + "\n```"
    if try_add("diff", "diff", diff_text_block):
        for fd in parse_unified_diff(diff_text):
            for h in fd.hunks:
                for ln in h.new_lines():
                    grounded.add((fd.path, ln))
    else:
        # Truncated diff: keep as many whole lines as fit; a truncated diff
        # contributes no grounded lines (its hunks were not fully shown).
        lines = diff_text_block.splitlines()
        kept: list[str] = []
        for ln in lines:
            if query.estimate_tokens("\n".join(kept + [ln])) > budget - used:
                break
            kept.append(ln)
        if kept:
            text = "\n".join(kept) + f"\n(diff truncated by budget at line {len(kept)})"
            used += query.estimate_tokens(text)
            items.append(
                {"kind": "diff", "ref": "diff", "text": text, "tokens": query.estimate_tokens(text)}
            )

    # --- 2. changed-symbol definitions --------------------------------------
    changed_rows: list[dict] = []
    for sym in impact["changed_symbols"]:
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
            for ln in range(sym["start_line"], sym["end_line"] + 1):
                grounded.add((sym["file"], ln))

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
        text += (
            f"\n\n# Dropped by budget: {len(dropped)} item(s)"
            f" ({sum(d['tokens'] for d in dropped)} tokens over)"
        )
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
        "tokens_used": used,
        "budget": budget,
        "grounded_lines": sorted(grounded),
        "text": text,
        "prompt": prompt,
    }


def verify_findings(
    conn: sqlite3.Connection,
    findings: list[dict],
    grounded_lines,
) -> tuple[list[dict], list[dict]]:
    """Split raw findings into (kept, dropped-with-reason). See docstring."""
    grounded = set(grounded_lines)
    kept: list[dict] = []
    dropped: list[dict] = []
    for f in findings:
        if not isinstance(f, dict) or not all(
            k in f for k in ("file", "line", "claim", "evidence")
        ):
            dropped.append({"finding": f, "reason": "malformed finding (needs file, line, claim, evidence)"})
            continue
        evidence = str(f["evidence"])
        if not query.symbol_exists(conn, evidence):
            dropped.append(
                {"finding": f, "reason": f"evidence symbol '{evidence}' not in graph"}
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
    kept, dropped = verify_findings(conn, findings_in, pack["grounded_lines"])
    return {
        "backend": backend.name,
        "pack": {
            "items": len(pack["items"]),
            "tokens_used": pack["tokens_used"],
            "budget": pack["budget"],
            "dropped": len(pack["dropped"]),
        },
        "findings_in": findings_in,
        "dropped": dropped,
        "findings": kept,
    }


def review_pull_request(db_path: str, diff: str) -> list[dict]:
    """Review a unified diff against the graph stored at `db_path`.

    Uses the backend selected by the environment (OpenAI-compatible when
    GRAPHREVIEW_BASE_URL is set, otherwise the deterministic mock) and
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
