# PROOF8 — Fix pass 5: PR-loop trust hardening (round-3 review)

A third-round external review of `main` @ d7b3e2d verified all round-2
fixes live and raised three new findings in the PR loop, all in the
"measured trust" category. This pass closes all three.

## 1. Comment upsert trusted the marker, not the author

`post_or_update_comment` PATCHed the first comment containing
`<!-- graphreview -->`, whoever wrote it — anyone able to comment could
plant the marker and have their comment overwritten or spoof the
summary's slot.

**Fix** (`github/pr.py`): the token's login is resolved once via
`GET /user` (`fetch_authenticated_login`), and a comment counts as ours
only when the marker is present **and** the comment's author matches
that login (`_is_our_comment`). If the login cannot be determined
(no token, or a token type that cannot resolve `/user` — e.g. some
GitHub App installation tokens), matching falls back to the marker
alone rather than breaking the loop; posting itself still requires a
working token.

**Proof**: `test_spoofed_marker_comment_is_not_overwritten` — a marker
comment authored by another user is left untouched and GraphReview
posts its own comment instead (no PATCH).

## 2. Comment scan was first-page only

The scan used a single `per_page=100` GET. On a PR with 100+ comments,
a re-review would miss its own summary and post a duplicate.

**Fix**: `_find_own_comment` paginates (`page=1, 2, …`) until the
summary is found or a short page ends the scan.

**Proof**: `test_own_comment_found_beyond_first_page` — with 100
filler comments ahead of it, our comment (#101) is found and updated
in place; no duplicate POST.

## 3. No staleness check between the index and the PR base

The loop warned on a repo-name mismatch but silently accepted an index
built from an old checkout. (`fetch_pr` already retrieved `base_sha`;
nothing used it.)

**Fix**:
- The indexer records the checkout's HEAD commit in the index meta
  (`repo_commit`, via `git rev-parse HEAD`; empty when the tree is not
  a git checkout — `indexer/pipeline.py`, `graphstore.write_index`).
  `stats` exposes it and the CLI `stats` output shows it.
- `review-pr` compares `repo_commit` with the PR's `base_sha` and
  prints a loud `STALE INDEX` warning to stderr when they diverge
  (the review still runs — the operator decides). An index with no
  recorded commit gets a warning that staleness cannot be checked.

**Proof**: `test_index_records_git_commit` (a real temp git repo's
HEAD lands in the meta) and
`test_stale_index_warns_and_matching_base_does_not` (divergent base →
warning; matching base → no warning).

## Regression

Full suite: **30 tests, all passing** (26 before, +4 new). The
existing post-then-update cycle test is unchanged in behaviour; its
fake GitHub now models comment authors, `/user`, and pagination
faithfully, and appends on POST instead of replacing the comment list.

Not in this pass (round-3 "minor" items, deliberately left): the
`owner/repo:123` regex quirk (harmless), a ruff lint step in CI, and
`fetch_pr`'s two calls to the same URL (cosmetic).
