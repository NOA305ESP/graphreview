# Pass 2 proof — query API, dynamic imports, review loop

Date: 2026-12-11. GraphReview 0.2.0. Builds on docs/PROOF.md (pass 1:
indexer). All commands run from `~/workspace/graphreview` with the repo's
`.venv`. The two indexes were rebuilt during this pass; the shipped DBs
(`graphreview-redeemly.db`, `graphreview-pragent.db`) are the post-pass-2
indexes.

## 1. Graph query API

### context

```bash
.venv/bin/python -m graphreview --db graphreview-redeemly.db context redeemVoucher --hops 1 --budget 3000
```

Pack: definition of `redeemVoucher` at `src/services/vouchers.ts:166-195`
with full source (signature `redeemVoucher(auth, token, input)` — matches
the source file), followed by its callers and importing files. Post-pass-2
index: 34 items, 1,290/3,000 tokens, 0 dropped. The caller entries are the
same 17 call sites verified in PROOF.md (16 in tests + the route caller).

Budget behaviour is deterministic and reported in-band:

```bash
.venv/bin/python -m graphreview --db graphreview-redeemly.db context apiFetch --hops 1 --budget 200
# -> pack footer: "# Dropped by budget: 82 item(s) (2388 tokens over)"
```

Items are considered in a fixed priority order (definitions, then per hop:
callers, callees, then importers); an item that does not fit the remaining
budget is dropped and recorded, and smaller later items may still fit.

### related-tests

```bash
.venv/bin/python -m graphreview --db graphreview-redeemly.db related-tests redeemVoucher
```

| Test file | Call sites (tool) | Call sites (grep `redeemVoucher(`) |
|---|---|---|
| `__tests__/boundary-wallet-redeem.test.ts` | 8 | 8 |
| `__tests__/wallet-platform-adapters.test.ts` | 3 | 3 |
| `__tests__/boundary-idempotency.test.ts` | 2 | 2 |
| `__tests__/boundary-wallet-claim.test.ts` | 1 | 1 |
| `__tests__/phase-11-hardening.test.ts` | 1 | 1 |
| `__tests__/pos-authorize-route.test.ts` | 1 | 1 |

Exact match. For `apiFetch` the tool reports
`__tests__/portal-api-client.test.ts` (2 sites — verified by reading the
file: it statically imports the real `apiFetch` from
`@/lib/api/api-client` and calls it twice) and
`__tests__/posm-basket-flow.integration.test.ts` (10 sites). Caveat: the
posm file defines its *own* local `apiFetch` (line 46) and its 10 calls go
to that namesake. Lookup is name-based — the same semantics as the pass-1
`callers` command — so namesakes are merged unless distinguished by hand.

### impact

Scratch proof (original repo never modified; see scratch/README.md):
a copy of Redeemly-main was edited to add a required parameter
`actor: string` to `transitionWalletPassStatus`
(`packages/wallet/src/index.ts`), and the diff captured in
`scratch/breaking-change.patch`.

```bash
.venv/bin/python -m graphreview --db graphreview-redeemly.db impact --diff scratch/breaking-change.patch
```

Result: changed symbol = `transitionWalletPassStatus` only (the added line
anchors to old line 257, inside the symbol's 256–270 range). Blast radius
= **18 caller call sites**, grouped:

| File | Sites (tool) | Sites (grep) |
|---|---|---|
| `__tests__/boundary-wallet-redeem.test.ts` | 8 | 8 |
| `__tests__/wallet.test.ts` | 7 | 7 |
| `__tests__/wallet-wiring.test.ts` | 2 | 2 |
| `__tests__/phase-11-hardening.test.ts` | 1 | 1 |

Every true caller appears; there are no extras. Related tests reported =
the same four files.

## 2. Dynamic-import extraction

Extractors now record TS `import("...")` bindings (destructured, aliased,
namespace, and bare/side-effect) and Python
`importlib.import_module("...")` / `__import__("...")` bindings, for
string-literal targets only. TS `import()` expressions are also no longer
recorded as call sites. Both repos re-indexed; deltas vs the PROOF.md
baseline:

### Redeemly (TypeScript)

| | Before | After | Δ |
|---|---|---|---|
| Import records | 3,225 | 3,357 | +132 |
| Imports resolved to a repo file | 1,765 | 1,861 | +96 |
| Call edges (total) | 25,801 | 25,717 | −84 (removed `import()` pseudo-calls) |
| — import | 2,305 | 2,451 | **+146** |
| — global-unique | 415 | 284 | **−131** |
| — unresolved | 20,573 | 20,474 | −99 (−84 pseudo-calls, −15 moved) |

Of the +146 import-confidence edges, 131 moved from global-unique and 15
from unresolved — i.e. 146 call sites that pass 1 could only guess at are
now backed by an actual import binding, most of them in the test files
that bind via `await import(...)`.

### pr-agent (Python)

| | Before | After | Δ |
|---|---|---|---|
| Import records | 7,561 | 7,569 | +8 |
| Imports resolved | 3,958 | 3,963 | +5 |
| Call edges — import | 12,658 | 12,659 | +1 |
| Call edges — unresolved | 59,054 | 59,053 | −1 |

Small effect on this codebase, reported as measured: pr-agent's literal
dynamic imports are few, bind whole modules, and mostly feed attribute
access that was already resolved (or stays unresolved for other reasons).

### Regression check (two of the original six verifications, re-run)

- `callers redeemVoucher`: **17 sites** (unchanged), now **17/17 at
  `import` confidence** — pass 1 had 1 import + 16 global-unique. The
  PROOF.md caveat about these edges is closed.
- `callers sort_files_by_main_languages`: **21 sites** (unchanged).
- Spot check: `callers transitionWalletPassStatus` still 18.

## 3. Review loop v1

```bash
.venv/bin/python -m graphreview --db graphreview-redeemly.db review --diff scratch/breaking-change.patch --backend mock
```

Findings in: **3** (the mock backend builds them from the pack itself):

1. Grounded — `__tests__/boundary-wallet-redeem.test.ts:224`, evidence
   `transitionWalletPassStatus`: a real caller of the changed symbol at a
   real call site.
2. Bogus — `packages/wallet/src/index.ts:256`, evidence
   `frobnicateCacheInvalidator` (does not exist).
3. Bogus — `packages/wallet/src/index.ts:999999`, evidence
   `transitionWalletPassStatus` (real symbol, impossible location).

Dropped by verification: **2**, with the intended distinct reasons:

- `evidence symbol 'frobnicateCacheInvalidator' not in graph`
- `cited location packages/wallet/src/index.ts:999999 not in diff or context pack`

Findings out: **1** — the grounded caller finding survives.

```bash
.venv/bin/python -m graphreview --db graphreview-redeemly.db review --diff scratch/breaking-change.patch --dry-run
```

Prints the assembled prompt (diff + definition + 18 caller items +
callees + related tests): **pack items=22, tokens 897/12,000, dropped 0**;
no model is called.

**Live LLM run: not performed.** No API key is provisioned in this
environment and no Ollama was reachable at `localhost:11434` (checked).
The OpenAI-compatible backend (`review/model.py`) is implemented —
chat-completions POST, JSON-array extraction — but is **unproven against
a live endpoint**. Only the mock path is verified end-to-end.

## Limitations of this pass

- Line mapping uses pre-change coordinates throughout: a diff must be
  reviewed against an index of its *base* revision.
- `impact` anchors added lines to the preceding old line; an insertion
  exactly on a symbol boundary can attribute to the neighbouring symbol.
- `context` / `related-tests` / `impact` are name-based: same-named
  symbols (the `apiFetch` namesake) are merged. Qualified `Class.method`
  names disambiguate methods only.
- Dynamic imports: string-literal targets only; `.then(ns => ...)`
  bindings, non-literal specifiers and Python's `name=` keyword form are
  not extracted.
- Verification checks that a finding's evidence symbol exists and its
  location is grounded. It does not — cannot — check that the claim is
  true, and severity is taken on trust from the model.
- The review loop runs one model pass; multi-agent review, duplicate
  suppression and GitHub posting remain unbuilt (webhook is still a stub).
