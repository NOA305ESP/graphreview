"""GraphReview command line interface.

Usage:
    python -m graphreview [--db PATH] index <repo-path>
    python -m graphreview [--db PATH] callers <symbol-name>
    python -m graphreview [--db PATH] callees <symbol-name>
    python -m graphreview [--db PATH] context <symbol-name> [--hops N] [--budget T]
    python -m graphreview [--db PATH] related-tests <symbol-name>
    python -m graphreview [--db PATH] impact --diff <patchfile>
    python -m graphreview [--db PATH] review --diff <patchfile> [--repo PATH]
                               [--backend mock|openai] [--dry-run]
    python -m graphreview [--db PATH] stats
"""

from __future__ import annotations

import argparse
import os
import sys

from graphreview import graphstore, query
from graphreview.indexer import index_repository

DEFAULT_DB = os.environ.get("GRAPHREVIEW_DB", "graphreview.db")


def _format_stats(st: dict) -> str:
    lines = [
        f"repo:        {st['repo_root']}",
        f"commit:      {st.get('repo_commit') or '(not recorded)'}",
        f"indexed_at:  {st['indexed_at']}",
        f"files:       {st['files']} parsed"
        + (
            f" ({st['files_skipped_unsupported']} skipped: unsupported/oversize)"
            if st.get("files_skipped_unsupported")
            else ""
        ),
    ]
    if st.get("files_with_parse_errors"):
        lines.append(f"             {st['files_with_parse_errors']} with parse errors")
    lines.append(
        "  by language: "
        + ", ".join(f"{k}={v}" for k, v in sorted(st["files_by_language"].items()))
    )
    lines.append(
        f"symbols:     {st['symbols']} ("
        + ", ".join(f"{k}={v}" for k, v in sorted(st["symbols_by_kind"].items()))
        + ")"
    )
    lines.append(
        f"imports:     {st['imports']} ({st['imports_resolved']} resolved to a repo file)"
    )
    lines.append(f"call edges:  {st['edges']}")
    for conf in ("same-file", "import", "global-unique", "unresolved"):
        if conf in st["edges_by_confidence"]:
            lines.append(f"  {conf:<14} {st['edges_by_confidence'][conf]}")
    total = st["edges"] or 1
    lines.append(
        f"unresolved rate: {st['unresolved_edges'] / total:.1%}"
        f" ({st['unresolved_edges']}/{st['edges']})"
    )
    return "\n".join(lines)


def _print_impact(result: dict) -> None:
    print("files changed:")
    for f in result["files_changed"]:
        print(f"  {f}")
    for f in result["unindexed_files"]:
        print(f"  (not in index: {f})")
    print("changed symbols:")
    if not result["changed_symbols"]:
        print("  (none mapped)")
    for s in result["changed_symbols"]:
        sig = f"  {s['signature']}" if s["signature"] else ""
        print(
            f"  {s['qualified_name']} ({s['kind']})"
            f" at {s['file']}:{s['start_line']}-{s['end_line']}{sig}"
        )
    print(f"blast radius: {result['caller_count']} caller call site(s)")
    for f, sites in result["callers_by_file"].items():
        print(f"  {f}:")
        for e in sites:
            print(
                f"    {e['caller']} calls {e['callee']} at line {e['line']}"
                f"  [{e['confidence']}]"
            )
    print("related tests:")
    if not result["related_tests"]:
        print("  (none)")
    for t in result["related_tests"]:
        why = f"{t['call_sites']} call site(s)" if t["call_sites"] else "imports only"
        print(f"  {t['test_file']}  ({why})")


def _run_review(conn, args) -> int:
    from graphreview.review.model import ModelError, get_backend
    from graphreview.review.orchestrator import build_context_pack, review_diff

    try:
        with open(args.diff, encoding="utf-8") as fh:
            diff_text = fh.read()
    except OSError as exc:
        print(f"error: cannot read diff file: {exc}", file=sys.stderr)
        return 2
    root = args.repo or query.repo_root(conn)
    try:
        pack = build_context_pack(conn, root, diff_text, hops=args.hops, budget=args.budget)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.dry_run:
        print(pack["prompt"])
        print(
            f"# dry-run: pack items={len(pack['items'])},"
            f" tokens {pack['tokens_used']}/{pack['budget']},"
            f" dropped {len(pack['dropped'])} item(s); no model called",
            file=sys.stderr,
        )
        return 0
    try:
        backend = get_backend(args.backend)
        result = review_diff(conn, root, diff_text, backend, hops=args.hops, budget=args.budget)
    except (ValueError, ModelError) as exc:
        print(f"error: review failed: {exc}", file=sys.stderr)
        return 2
    if result.get("usage"):
        print(f"usage: {result['usage']}", file=sys.stderr)
    return _print_review_result(result)


def _run_review_pr(conn, args) -> int:
    import os

    from graphreview.github.pr import (
        GitHubError,
        fetch_pr,
        format_comment,
        github_token,
        parse_pr_ref,
        post_or_update_comment,
    )
    from graphreview.review.model import ModelError, get_backend
    from graphreview.review.orchestrator import review_diff

    try:
        owner, repo, number = parse_pr_ref(args.pr)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    token = github_token()
    if not token and not args.dry_run:
        print(
            "error: GITHUB_TOKEN is not set — needed to post the comment "
            "(or use --dry-run to only print it)",
            file=sys.stderr,
        )
        return 2
    try:
        pr = fetch_pr(owner, repo, number, token)
    except GitHubError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    root = args.repo or query.repo_root(conn)
    indexed_name = os.path.basename(root.rstrip("/")) if root else ""
    if indexed_name and indexed_name != repo:
        print(
            f"warning: the index was built from '{indexed_name}' but the PR "
            f"is on '{repo}' — the graph may not match this repository",
            file=sys.stderr,
        )
    indexed_commit = graphstore.stats(conn).get("repo_commit", "")
    base_sha = pr.get("base_sha", "")
    if indexed_commit and base_sha and indexed_commit != base_sha:
        print(
            f"warning: STALE INDEX — the index was built from commit "
            f"{indexed_commit[:12]} but the PR base is {base_sha[:12]}; "
            "the graph may have drifted from the code under review and "
            "evidence checks may silently weaken. Re-index from a "
            "checkout of the PR base to trust this review.",
            file=sys.stderr,
        )
    elif not indexed_commit:
        print(
            "warning: the index does not record the commit it was built "
            "from, so staleness against the PR base cannot be checked — "
            "re-index with a current GraphReview to enable the check",
            file=sys.stderr,
        )
    try:
        backend = get_backend(args.backend)
        result = review_diff(
            conn, root, pr["diff"], backend, hops=args.hops, budget=args.budget
        )
    except (ValueError, ModelError) as exc:
        print(f"error: review failed: {exc}", file=sys.stderr)
        return 2
    comment = format_comment(result, pr, owner, repo, number)
    if args.dry_run:
        print(comment)
        print(
            f"# dry-run: {len(result['findings'])} verified finding(s); "
            "comment not posted",
            file=sys.stderr,
        )
        return 0
    try:
        action, url = post_or_update_comment(owner, repo, number, comment, token)
    except GitHubError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"comment {action}: {url}")
    print(
        f"findings: {len(result['findings'])} verified, "
        f"{len(result['dropped'])} dropped by verification"
    )
    return 0


def _print_review_result(result) -> int:
    print(f"backend: {result['backend']}")
    print(f"findings in: {len(result['findings_in'])}")
    for f in result["findings_in"]:
        print(
            f"  [{f.get('severity', '?')}] {f.get('file')}:{f.get('line')}"
            f" — {f.get('claim')} (evidence: {f.get('evidence')})"
        )
    print(f"dropped by verification: {len(result['dropped'])}")
    for d in result["dropped"]:
        f = d["finding"]
        print(
            f"  DROP {f.get('file')}:{f.get('line')} — {f.get('claim')}"
            f"  [{d['reason']}]"
        )
    print(f"findings out: {len(result['findings'])}")
    for f in result["findings"]:
        print(
            f"  [{f.get('severity', '?')}] {f.get('file')}:{f.get('line')}"
            f" — {f.get('claim')} (evidence: {f.get('evidence')})"
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="graphreview", description=__doc__)
    parser.add_argument(
        "--db",
        default=DEFAULT_DB,
        help=f"SQLite graph database path (default: {DEFAULT_DB})",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_index = sub.add_parser("index", help="index a repository")
    p_index.add_argument("path", help="path to the repository root")
    p_index.add_argument(
        "--force",
        action="store_true",
        help="allow replacing an existing index with an empty one",
    )

    p_callers = sub.add_parser("callers", help="list callers of a symbol")
    p_callers.add_argument("name", help="symbol name, e.g. get_user or UserService.get")

    p_callees = sub.add_parser("callees", help="list callees of a symbol")
    p_callees.add_argument("name", help="symbol name, e.g. get_user or UserService.get")

    p_context = sub.add_parser(
        "context", help="bounded neighbourhood export for a symbol"
    )
    p_context.add_argument("name", help="symbol name, e.g. get_user or UserService.get")
    p_context.add_argument("--hops", type=int, default=1, help="neighbourhood depth (default 1)")
    p_context.add_argument(
        "--budget", type=int, default=8000, help="token budget (default 8000)"
    )

    p_tests = sub.add_parser("related-tests", help="test files touching a symbol")
    p_tests.add_argument("name", help="symbol name, e.g. get_user or UserService.get")

    p_impact = sub.add_parser("impact", help="blast radius of a unified diff")
    p_impact.add_argument("--diff", required=True, help="path to a unified-diff patch file")

    p_review = sub.add_parser("review", help="review a unified diff against the graph")
    p_review.add_argument("--diff", required=True, help="path to a unified-diff patch file")
    p_review.add_argument("--repo", help="repo root for source text (default: indexed root)")
    p_review.add_argument(
        "--backend",
        choices=("mock", "openai"),
        default=None,
        help="model backend (default: openai when GRAPHREVIEW_BASE_URL is set; mock is never selected implicitly)",
    )
    p_review.add_argument(
        "--dry-run",
        action="store_true",
        help="print the context pack + prompt without calling a model",
    )
    p_review.add_argument("--hops", type=int, default=1, help="context depth (default 1)")
    p_review.add_argument(
        "--budget", type=int, default=12000, help="context token budget (default 12000)"
    )

    p_review_pr = sub.add_parser(
        "review-pr", help="review a GitHub PR and post one summary comment"
    )
    p_review_pr.add_argument("pr", help="PR URL or owner/repo#123")
    p_review_pr.add_argument("--repo", help="repo root for source text (default: indexed root)")
    p_review_pr.add_argument(
        "--backend",
        choices=("mock", "openai"),
        default=None,
        help="model backend (default: openai when GRAPHREVIEW_BASE_URL is set; mock is never selected implicitly)",
    )
    p_review_pr.add_argument(
        "--dry-run",
        action="store_true",
        help="fetch and review, print the comment, do not post it",
    )
    p_review_pr.add_argument("--hops", type=int, default=1, help="context depth (default 1)")
    p_review_pr.add_argument(
        "--budget", type=int, default=12000, help="context token budget (default 12000)"
    )

    sub.add_parser("stats", help="show index statistics")

    args = parser.parse_args(argv)

    if args.command == "index":
        try:
            st = index_repository(args.path, args.db, force=args.force)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        print(_format_stats(st))
        return 0

    if not os.path.exists(args.db):
        print(f"error: no index database at {args.db} — run `index` first", file=sys.stderr)
        return 2

    conn = graphstore.connect(args.db)
    try:
        if args.command == "context":
            pack = query.context_pack(
                conn,
                query.repo_root(conn),
                args.name,
                hops=args.hops,
                budget=args.budget,
            )
            print(pack["text"], end="")
            print(
                f"# items: {len(pack['items'])}, tokens used: {pack['tokens_used']}"
                f"/{pack['budget']}, dropped: {len(pack['dropped'])}",
                file=sys.stderr,
            )
        elif args.command == "related-tests":
            rows = query.related_tests(conn, args.name)
            if not rows:
                print(f"no related tests found for '{args.name}'")
            for r in rows:
                why = f"{r['call_sites']} call site(s)" if r["call_sites"] else "imports only"
                print(f"{r['test_file']}  ({why})")
        elif args.command == "impact":
            try:
                with open(args.diff, encoding="utf-8") as fh:
                    result = query.impact(conn, fh.read())
            except OSError as exc:
                print(f"error: cannot read diff file: {exc}", file=sys.stderr)
                return 2
            _print_impact(result)
        elif args.command == "review":
            return _run_review(conn, args)
        elif args.command == "review-pr":
            return _run_review_pr(conn, args)
        elif args.command == "stats":
            print(_format_stats(graphstore.stats(conn)))
        elif args.command == "callers":
            rows = graphstore.callers(conn, args.name)
            if not rows:
                print(f"no resolved callers found for '{args.name}'")
            for r in rows:
                print(
                    f"{r['caller']}  ({r['caller_file']})"
                    f"  calls {r['callee']} [defined in {r['callee_file']}]"
                    f" at {r['call_file']}:{r['line']}"
                    f"  [{r['confidence']}]"
                )
        elif args.command == "callees":
            rows = graphstore.callees(conn, args.name)
            if not rows:
                print(f"no callees found for '{args.name}'")
            for r in rows:
                target = r["callee"] or r["callee_written"]
                loc = f" ({r['callee_file']})" if r["callee_file"] else ""
                print(
                    f"{r['caller']} -> {target}{loc}"
                    f"  at {r['call_file']}:{r['line']}  [{r['confidence']}]"
                )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    finally:
        conn.close()
    return 0
