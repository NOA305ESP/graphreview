# Proof 5 — correctness nits cleared (2026-12-11)

Third fix pass from the two external reviews. 21 unit tests pass (5 new);
no regressions on the standing proofs (Redeemly re-indexed: 582 files,
1,407 symbols; `transitionWalletPassStatus` still has exactly 18 callers;
the breaking-change impact and the mock review behave as recorded).

## Extraction

- **Nested Python functions are no longer class methods.** A `def` inside
  a method body was recorded as `Outer.inner` (method of the enclosing
  class) because the class context was passed into function bodies. It is
  now a plain function; tested.
- **Lambdas are symbols.** `name = lambda ...:` (module level or class
  attribute) is extracted with its signature, matching how TS arrow
  functions were already handled; calls to it resolve. Tested.
- **Bare `import_module(...)` is no longer assumed to be importlib.** It
  counts as the dynamic-import loader only when the file binds the name
  via `from importlib import import_module`; a local function of the same
  name no longer creates phantom imports. Tested both ways.

## Resolution

- **`export * from "..."` is extracted** as a wildcard re-export (plus
  `export * as ns from`), and lookup follows wildcard targets — calls
  through a `export *` barrel now resolve at `import` confidence. Tested.
- **tsconfig/jsconfig `paths` aliases resolve.** Root-level
  tsconfig.json / tsconfig.base.json / jsconfig.json are parsed
  (JSONC-tolerant) for `compilerOptions.baseUrl` + `paths`, and patterns
  like `@repo/*` → `packages/*` feed import resolution alongside the
  built-in `@/` rule. Tested with a monorepo-shaped fixture. Known gap:
  per-package tsconfig files are not read yet.
- **Multiple bindings per local name are kept.** `imports_by_file` stored
  only the last binding for a name, so a barrel that both imports and
  re-exports a name lost one path. All bindings are kept and tried in
  order at every consumer.

## Dedup (one implementation each)

- Symbol matching: `graphstore._matching_symbols` is the single SQL
  implementation; `query.matching_symbols` delegates to it.
- By-id neighbourhood: the SQL lives in `graphstore.callers_of` /
  `callees_of`; `graphstore.callers`/`callees` and
  `query.direct_callers`/`direct_callees` are projections over them.
- Pack budget logic: `query.PackBuilder` is shared by `context_pack` and
  the review orchestrator (the identical `try_add` closures are gone).
  As a side effect, `context_pack`'s budget-drop notice is now counted
  in `tokens_used`, same as the review pack's.

## Still open

- GitHub PR loop (polling mode first), then webhook/App.
- Incremental indexing; per-package tsconfig files; more languages.
- A live end-to-end model run (needs an endpoint decision).
