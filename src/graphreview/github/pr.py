"""GitHub PR loop — polling mode.

`graphreview review-pr <pr>` fetches a pull request's diff from the
GitHub API, reviews it against the local graph index, and posts ONE
summary comment on the PR (updating GraphReview's previous comment in
place when the PR is re-reviewed, so re-runs don't spam the thread).

Auth: a token from the environment — `GITHUB_TOKEN` (or `GH_TOKEN`).
The index is the caller's responsibility: build it from a checkout of
the PR's base repository (`graphreview index <checkout>`); the loop
warns when the indexed root's directory name doesn't match the repo
name, but does not block — monorepo checkouts are often renamed.

The webhook/App mode remains the stub in webhook.py; this module is the
deliberate first step (see docs/architecture.md, section 4).
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request

API_BASE = "https://api.github.com"
COMMENT_MARKER = "<!-- graphreview -->"

_PR_URL_RE = re.compile(r"^https?://github\.com/([^/]+)/([^/]+)/pull/(\d+)")
_PR_SHORT_RE = re.compile(r"^([^/\s]+)/([^/#\s]+)(?:#|/pull/|/|: )(\d+)$".replace(": ", ":"))


class GitHubError(Exception):
    """A GitHub API call failed; the message is safe to show the user."""


def parse_pr_ref(ref: str) -> tuple[str, str, int]:
    """Parse a PR reference into (owner, repo, number).

    Accepts a full PR URL, `owner/repo#123`, or `owner/repo/123`.
    """
    m = _PR_URL_RE.match(ref.strip())
    if m:
        return m.group(1), m.group(2), int(m.group(3))
    m = _PR_SHORT_RE.match(ref.strip())
    if m:
        return m.group(1), m.group(2), int(m.group(3))
    raise ValueError(
        f"cannot parse PR reference {ref!r} — use a PR URL or owner/repo#123"
    )


def github_token() -> str | None:
    return os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")


def _request(
    method: str,
    url: str,
    token: str | None,
    accept: str = "application/vnd.github+json",
    body: dict | None = None,
) -> tuple[int, str]:
    headers = {"Accept": accept, "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    if data:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = json.loads(exc.read().decode("utf-8")).get("message", "")
        except Exception:
            pass
        hint = {
            401: "bad or missing token (set GITHUB_TOKEN)",
            403: "forbidden — token lacks access, or rate limit hit",
            404: "PR or repo not found (private repos need a token with access)",
        }.get(exc.code, "")
        raise GitHubError(
            f"GitHub API {method} {url} -> HTTP {exc.code}"
            + (f": {detail}" if detail else "")
            + (f" ({hint})" if hint else "")
        ) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise GitHubError(f"GitHub API unreachable: {exc}") from exc


def fetch_pr(owner: str, repo: str, number: int, token: str | None) -> dict:
    """PR metadata + unified diff."""
    _, meta_raw = _request(
        "GET", f"{API_BASE}/repos/{owner}/{repo}/pulls/{number}", token
    )
    meta = json.loads(meta_raw)
    _, diff = _request(
        "GET",
        f"{API_BASE}/repos/{owner}/{repo}/pulls/{number}",
        token,
        accept="application/vnd.github.diff",
    )
    return {
        "title": meta.get("title", ""),
        "html_url": meta.get("html_url", ""),
        "base_sha": (meta.get("base") or {}).get("sha", ""),
        "head_sha": (meta.get("head") or {}).get("sha", ""),
        "diff": diff,
    }


_SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3}


def format_comment(result: dict, pr: dict, owner: str, repo: str, number: int) -> str:
    """The single summary comment GraphReview posts on a PR."""
    findings = sorted(
        result["findings"],
        key=lambda f: (_SEVERITY_ORDER.get(str(f.get("severity", "")).lower(), 4),
                       str(f.get("file", "")), int(f.get("line", 0) or 0)),
    )
    impact = result["impact"]
    lines = [
        COMMENT_MARKER,
        "## GraphReview",
        "",
        f"**{len(findings)} verified finding(s)** · "
        f"{len(impact['changed_symbols'])} changed symbol(s) · "
        f"{impact['caller_count']} caller call site(s) in the blast radius · "
        f"{len(impact['related_tests'])} related test file(s)",
        "",
    ]
    if findings:
        for f in findings:
            lines.append(
                f"- **[{f.get('severity', '?')}]** "
                f"`{f.get('file')}:{f.get('line')}` — {f.get('claim')} "
                f"_(evidence: `{f.get('evidence')}`)_"
            )
    else:
        lines.append("No findings survived the verification pass.")
    if result["dropped"]:
        lines += [
            "",
            f"<details><summary>{len(result['dropped'])} finding(s) dropped "
            "by verification</summary>",
            "",
        ]
        for d in result["dropped"]:
            f = d["finding"] if isinstance(d["finding"], dict) else {}
            lines.append(
                f"- `{f.get('file', '?')}:{f.get('line', '?')}` — "
                f"{f.get('claim', d['finding'])} _({d['reason']})_"
            )
        lines += ["", "</details>"]
    if impact["unindexed_files"]:
        lines += [
            "",
            f"_Note: {len(impact['unindexed_files'])} changed file(s) are not "
            "in the index (new or unindexed files); their blast radius is "
            "unknown._",
        ]
    usage = result.get("usage") or {}
    usage_txt = (
        f" · tokens: {usage.get('total_tokens')}" if usage.get("total_tokens") else ""
    )
    lines += [
        "",
        f"---",
        f"_GraphReview · backend: {result['backend']}{usage_txt} · "
        f"head: `{pr['head_sha'][:12]}` · "
        "findings are kept only when their evidence symbol and location "
        "check out against the repository graph._",
    ]
    return "\n".join(lines) + "\n"


def fetch_authenticated_login(token: str | None) -> str | None:
    """The login the token acts as (GET /user), or None if undeterminable.

    A failed lookup is not fatal: GitHub App installation tokens, for
    example, cannot always resolve /user. Callers fall back to
    marker-only matching in that case rather than breaking the loop.
    """
    if not token:
        return None
    try:
        _, raw = _request("GET", f"{API_BASE}/user", token)
    except GitHubError:
        return None
    return json.loads(raw).get("login") or None


def _is_our_comment(comment: dict, login: str | None) -> bool:
    """True when a comment is GraphReview's own summary comment.

    The HTML marker alone is not trusted: anyone who can comment could
    plant it and have their comment overwritten (or spoof the summary).
    When the authenticated login is known, the comment's author must
    match it. When it isn't (see fetch_authenticated_login), the marker
    is all we have — posting would need a working token anyway.
    """
    if COMMENT_MARKER not in (comment.get("body") or ""):
        return False
    if login is None:
        return True
    return (comment.get("user") or {}).get("login") == login


def _find_own_comment(
    owner: str, repo: str, number: int, token: str | None, login: str | None
) -> dict | None:
    """Scan ALL comment pages for our previous summary comment.

    A busy PR can push the summary past the first 100 comments; without
    pagination a re-review would post a duplicate instead of updating.
    """
    page = 1
    while True:
        _, raw = _request(
            "GET",
            f"{API_BASE}/repos/{owner}/{repo}/issues/{number}/comments"
            f"?per_page=100&page={page}",
            token,
        )
        comments = json.loads(raw)
        for c in comments:
            if _is_our_comment(c, login):
                return c
        if len(comments) < 100:
            return None
        page += 1


def post_or_update_comment(
    owner: str, repo: str, number: int, body_text: str, token: str | None
) -> tuple[str, str]:
    """Post the summary comment, or update GraphReview's previous one.

    Returns (action, comment_url) with action "created" or "updated".
    """
    login = fetch_authenticated_login(token)
    existing = _find_own_comment(owner, repo, number, token, login)
    if existing is not None:
        _, raw = _request(
            "PATCH",
            f"{API_BASE}/repos/{owner}/{repo}/issues/comments/{existing['id']}",
            token,
            body={"body": body_text},
        )
        return "updated", json.loads(raw).get("html_url", "")
    _, raw = _request(
        "POST",
        f"{API_BASE}/repos/{owner}/{repo}/issues/{number}/comments",
        token,
        body={"body": body_text},
    )
    return "created", json.loads(raw).get("html_url", "")
