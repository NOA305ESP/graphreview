# Indexer proof — measured on two real codebases

Date: 2026-12-11. Indexer: GraphReview 0.1.0 (tree-sitter 0.27.0,
tree-sitter-python 0.25.0, tree-sitter-typescript 0.23.2, Python 3.12).

Method: index each repo, pick non-trivial symbols with cross-file callers,
then compare the indexer's reported call sites against ground truth
established independently with `grep -rnF "<name>("` over the source tree.
Every grep hit was classified by reading the line: real call, definition,
comment/docstring, or a call to a *different* same-named symbol. Precision =
reported sites that are real calls to the symbol; recall = real call sites
the indexer found.

Reproduce:

```bash
cd ~/workspace/graphreview
.venv/bin/python -m graphreview --db graphreview-redeemly.db index ~/workspace/redeemly-audit/Redeemly-main
.venv/bin/python -m graphreview --db graphreview-pragent.db  index /tmp/pr-agent
.venv/bin/python -m graphreview --db graphreview-pragent.db  callers sort_files_by_main_languages
```

## Index stats

### Redeemly-main (TypeScript/TSX, Next.js)

| | |
|---|---|
| Files parsed | 582 (403 .ts, 179 .tsx); 343 skipped (unsupported/.d.ts/oversize), 10 with parse errors |
| Symbols | 1,407 (1,361 functions, 21 classes, 25 methods) |
| Imports | 3,225 (1,765 resolved to a repo file) |
| Call edges | 25,801 |
| — same-file | 2,508 |
| — import | 2,305 |
| — global-unique | 415 |
| — unresolved | 20,573 (79.7%) |

### pr-agent (Python)

| | |
|---|---|
| Files parsed | 616; 215 skipped (unsupported) |
| Symbols | 16,414 (9,008 functions, 6,145 methods, 1,261 classes) |
| Imports | 7,561 (3,958 resolved to a repo file) |
| Call edges | 89,559 |
| — same-file | 13,760 |
| — import | 12,658 |
| — global-unique | 4,087 |
| — unresolved | 59,054 (65.9%) |

The unresolved share is dominated by calls to code that is *not in the
repo*: the most common unresolved callees are `expect` (2,774), `it` (967),
`useState` (376), `db.query`, `supabase.from`, `z.string` in Redeemly, and
`monkeypatch.setattr` (3,676), `pytest.mark.parametrize` (2,532), `len`
(2,127), `SimpleNamespace`, `MagicMock`, `isinstance` in pr-agent — test
frameworks, libraries and builtins. The remainder are mostly method calls on
local variables, which v1 cannot resolve without type inference.

## Caller verification (6 symbols, 110 call sites)

| Symbol (defined in) | Reported | Real call sites | Precision | Recall |
|---|---|---|---|---|
| `sort_files_by_main_languages` (pr_agent/algo/language_handler.py) | 21 | 21 | 21/21 | 21/21 |
| `filter_ignored_with_status` (pr_agent/algo/file_filter.py) | 19 | 19 | 19/19 | 19/19 |
| `AttemptTokenBudget.available_tokens` (pr_agent/algo/token_budget.py) | 19 | 19 | 19/19 | 19/19 |
| `redeemVoucher` (src/services/vouchers.ts) | 17 | 17 | 17/17 | 17/17 |
| `apiFetch` (src/lib/api/api-client.ts) | 16 | 16 | 16/16 | 16/16 |
| `transitionWalletPassStatus` (packages/wallet/src/index.ts) | 18 | 18 | 18/18 | 18/18 |
| **Total** | **110** | **110** | **110/110** | **110/110** |

Notes on individual cases:

- **sort_files_by_main_languages** — grep returned 30 hits: 21 real calls,
  1 definition, 6 comments/docstrings, 2 test-function *names* containing
  the string. One real call (`pr_processing.sort_files_by_main_languages()`
  in a test, via a submodule imported with `from pr_agent.algo import
  pr_processing`) was initially missed; found by this proof, fixed by
  following one hop of re-export/import when resolving module-attribute
  calls, re-verified at 21/21.
- **available_tokens** — resolved mostly via `global-unique` (it is the only
  method of that name in the repo). Receivers at the reported sites were
  spot-checked in source (e.g. `budget = AttemptTokenBudget.for_attempt(...)`
  then `budget.available_tokens(...)`) and are genuine; but with no type
  inference this confidence class is a well-founded bet, not a proof, for
  any given site.
- **apiFetch** — a second, unrelated `apiFetch` is defined locally in
  `__tests__/posm-basket-flow.integration.test.ts` and called 10 times
  there. Those calls were correctly attributed to the test-local symbol
  (same-file), not to `src/lib/api/api-client.ts`. Same-name disambiguation
  works.
- **transitionWalletPassStatus** — grep also hit
  `packages/wallet/dist/index.d.ts` (a generated declaration in `dist/`,
  correctly not indexed) and the definition line; neither is a call.
- **redeemVoucher / transitionWalletPassStatus test callers** — the call
  sites are all found, but two caveats apply: (a) callers inside anonymous
  callbacks (vitest `it(...)` blocks) are attributed to the `<module>`
  pseudo-symbol, since there is no named enclosing function; (b) the test
  files bind these functions via dynamic `await import('@/services/vouchers')`,
  which v1 does not extract, so those edges carry `global-unique` rather
  than `import` confidence.

## Bugs this proof caught and fixed during development

1. **Builtin-method misattribution.** `list.append()`-style calls were being
   attributed to the one repo class that defines an `append` method
   (1,681 edges to a single test-helper class in pr-agent; 3,442 suspect
   edges across both repos). Fix: a `COMMON_METHOD_NAMES` guard — the
   global-unique strategy never applies to ubiquitous builtin/container
   method names (`append`, `get`, `set`, `split`, `then`, ...). Those
   edges are now honestly `unresolved`.
2. **Module-attribute calls through re-exports** (the
   `sort_files_by_main_languages` miss above). Fix: one-hop import
   following in `_lookup_in_file`, plus extraction of TS
   `export { x } from "..."` re-exports so barrel files can be followed.
   This also raised pr-agent `import`-confidence edges from 10,781 to
   12,658.

## Known limitations of v1 resolution

- No type inference: `obj.method()` on a local variable resolves only via
  self/this, an imported base, or a distinctive repo-unique method name.
- Dynamic imports (`await import(...)`, Python `importlib`) are not
  extracted; bindings created that way fall back to weaker confidence.
- Re-export following is one hop deep.
- TS `default` imports resolve by trying the local name in the target file;
  there is no default-export tracking.
- Calls inside anonymous callbacks are attributed to `<module>`, not to a
  named caller.
- Only `.py`, `.ts`, `.tsx` are parsed; `.js`/`.jsx` files are skipped
  (their symbols and call sites are absent from the graph).
- One database holds one repository; re-indexing replaces the whole index.
