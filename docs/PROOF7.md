# Proof 7 — the GitHub PR loop, polling mode (2026-12-11)

The top product gap from both external reviews is closed in its first
form: GraphReview now lives in the PR.

## What shipped

`graphreview review-pr <pr>` (PR URL or `owner/repo#123`), implemented in
`src/graphreview/github/pr.py`:

1. Fetches the PR's metadata and unified diff from the GitHub API.
2. Reviews the diff against the local graph index (the caller builds the
   index from a checkout of the base repo; a warning is printed when the
   indexed root's name doesn't match the PR's repo).
3. Formats ONE summary comment: verified findings sorted by severity,
   blast-radius counts (changed symbols, caller sites, related tests),
   the dropped findings in a collapsed details section with their drop
   reasons, and a backend/usage/head-SHA footer.
4. Posts it — or **updates GraphReview's previous comment in place**
   (found via an HTML-comment marker) when the PR is re-reviewed, so
   re-runs never spam the thread.

Auth is `GITHUB_TOKEN` / `GH_TOKEN` from the environment. API failures
raise `GitHubError` with a readable message (401/403/404 hints included);
`--dry-run` fetches and reviews but only prints the comment. The webhook
receiver and FastAPI service remain stubs, as documented.

## Proof

- **Unit/integration tests** (26 total, all passing): PR-ref parsing in
  all accepted forms; a full post-then-update cycle against a fake
  GitHub API at the urllib layer — first run POSTs one marked comment,
  second run PATCHes it, and the mock's bogus frobnicate finding appears
  only inside the dropped section, never as a finding.
- **Live run**: PR
  [#1](https://github.com/NOA305ESP/graphreview/pull/1) was opened on
  this repo (one-line docstring change to `estimate_tokens`).
  `review-pr --dry-run --backend mock` fetched the real diff from the
  GitHub API, computed the blast radius (1 changed symbol, 7 caller call
  sites), and produced the comment: 1 verified finding, 2 dropped with
  the correct reasons. That exact comment body is posted on PR #1.
- **One honest caveat**: the live comment was posted through the repo
  owner's connected GitHub account rather than the loop's own HTTP POST,
  because this environment holds no `GITHUB_TOKEN` for the CLI to use.
  The loop's own post/update path is the code covered by the fake-API
  test above; in a real deployment the token comes from the environment
  (e.g. a CI workflow's `GITHUB_TOKEN`).

## Still open

- Webhook/App mode and the FastAPI service (stubs).
- Incremental indexing; per-package tsconfigs; more languages.
- A live run with a real model (needs an endpoint decision) — the loop
  above ran on the deterministic mock backend by design.
