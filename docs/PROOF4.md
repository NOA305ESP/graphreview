# Proof 4 — review-loop robustness & grounding (2026-12-11)

Second fix pass from the two external reviews (see PROOF3 for the first).
16 unit tests pass (8 new this pass); the Proof 2 mock-review regression
still behaves exactly: 3 findings in, 2 dropped, 1 grounded finding out.

## Model layer (`review/model.py`)

- **Parsing**: the greedy `\[.*\]` regex is gone. Findings are extracted
  by balanced-bracket scanning that respects strings, and a candidate is
  accepted only if it is an empty array or contains finding objects — so
  prose like `x = items[0]` before the JSON no longer silently yields
  "zero findings" (there is a regression test with exactly that input).
- **Failure is no longer disguised as success**: an unparseable response
  raises `ModelResponseError`; endpoint failures (after 2 retries with
  backoff on 5xx/429/network errors) raise `ModelError`. The CLI prints a
  clean `error: ...` and exits 2 — no tracebacks, and a broken review is
  never reported as a clean one. A literal `[]` from the model remains a
  valid "nothing to report".
- `content: null` and other non-text content raise `ModelResponseError`
  instead of a `TypeError`.
- Requests now set `max_tokens` (env `GRAPHREVIEW_MAX_TOKENS`, default
  4096) and the response `usage` block is captured on the backend and
  surfaced in the review result / CLI stderr.
- **No silent mock**: with no base URL configured, `review` now errors
  and explains, instead of quietly running the demo backend (which emits
  a canned critical finding). Mock requires explicit `--backend mock`.
- `load_env` strips `export ` prefixes and surrounding quotes;
  `docker-compose.yml` uses the current `GRAPHREVIEW_BASE_URL` /
  `GRAPHREVIEW_API_KEY` names.

## Grounding (`review/orchestrator.py`)

- **New-code grounding**: symbols a diff introduces are extracted from its
  added lines (`diff_defined_symbols`) and findings about them can now
  survive verification, grounded in the hunk that introduces them. The
  reviewer's example shape — a correct finding about a just-added
  function being dropped as "not in graph" — is covered by a test.
- **Evidence/location binding**: verification now requires the cited
  location to be associated with the evidence symbol in the pack (its
  definition range, a call site of it, or its introducing hunk). A real
  symbol cited at an unrelated grounded line is dropped with that reason
  (tested). For changed symbols, the diff's new-side lines in the same
  file count as associated, which addresses the old/new coordinate mix
  for the common case.
- **Validation**: `--budget` below 100 or `--hops` outside 0–5 is a clean
  error, and the budget-drop notice is now counted in `tokens_used`
  instead of appended for free.

## Still open

- GitHub PR loop (polling mode first: `review <pr-url>` → summary
  comment), then webhook/App.
- Dedup of `try_add` / symbol-matching helpers; nested Python functions
  recorded as class methods; bare `import_module` false positives;
  tsconfig `paths` aliases beyond `@/`; `export * from`; Python lambdas.
- Incremental indexing; more languages.
- A live end-to-end run still needs a model endpoint (hosted key or
  Ollama on the Mac mini) — the OpenAI-compatible backend remains
  unproven against a live endpoint.
