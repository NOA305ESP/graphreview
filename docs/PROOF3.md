# Proof 3 — external-review fix pass (2026-12-11)

Two independent external reviews of this repository were received on
2026-12-11. Every code-level claim was checked against the source before
acting; the reproduced bugs below were confirmed in the code as shipped at
`3b4773d`. This pass fixes review items 1–3 of the second review's suggested
order and starts the test suite both reviews asked for.

## Fixed

1. **`index` could silently wipe the database.** `index_repository` never
   validated the path: a typo made `os.walk` yield nothing and
   `write_index` deleted every row, exiting 0. Now: a non-directory path
   raises `ValueError` (CLI prints a clean error, exit 2), and replacing a
   non-empty index with an empty one is refused unless `--force` is passed.
2. **Diff parser mistook hunk body lines for file headers.** The `--- ` /
   `+++ ` header checks ran before hunk-body handling, so a deleted line
   whose content starts `-- ` (SQL/Lua comments, Markdown front matter) or
   an added line starting `++ ` corrupted the file record and dropped the
   change. Header patterns are now only recognised between hunks; inside a
   hunk, the `@@` line counts are authoritative.
3. **Plain `diff -u` timestamps stayed in paths.** `_strip_prefix` now
   splits on the tab separator, so `--- path\t2026-01-01` yields `path`
   and `impact` matches the file against the index.
4. **Top-level changes mapped to nothing.** `impact` excluded `module`
   symbols, so edits to module constants, imports or registration code
   reported no changed symbols. Touched lines covered by no concrete
   symbol now map to the file's module symbol.
5. **Method edits marked the whole class as changed.** `impact` now picks
   the innermost containing symbol per touched line.
6. `graphstore.connect` enables `PRAGMA foreign_keys = ON`.

## Tests (new)

`tests/` with pytest (8 tests, all passing): diff-parser header/body
confusion, `diff -u` timestamps, deleted files, hunk line-number math,
the index guards (bad path, empty overwrite, `--force`), and impact
mapping (method-not-class, top-level-to-module). A CI workflow
(`.github/workflows/ci.yml`) runs the suite plus a self-index smoke test.

## Regression check

After the fixes, Redeemly was re-indexed (582 files, 1,407 symbols) and
the Proof 2 checks re-run: `impact` on `scratch/breaking-change.patch`
still finds exactly `transitionWalletPassStatus` with its 18 callers, and
the mock review still drops 2 of 3 findings for the recorded reasons.

## Still open (from the two reviews, in suggested order)

- Model/file error handling: raw tracebacks, `content: null` TypeError,
  and unparseable model output indistinguishable from "0 findings";
  the greedy `\[.*\]` extraction regex; no retry/`max_tokens`/usage log.
- Grounding coordinates: verification mixes old-side (index) and new-side
  (diff) line numbers; evidence symbol and cited location are checked
  independently rather than against each other.
- New-code grounding: findings about symbols introduced by the diff fail
  the evidence check (index is pre-change).
- Mock backend is the silent default when no base URL is set.
- Budget/flag validation (`--budget`, `--hops`); truncation notice can
  push a pack over budget.
- Nested Python functions recorded as class methods; bare `import_module`
  false positives; tsconfig `paths` aliases beyond `@/`; `export * from`
  not extracted; Python lambdas not extracted as symbols.
- Dedup: `try_add` and symbol-matching exist in two places each.
- Incremental indexing; more languages (Go/Rust/Java).
- GitHub PR loop (polling mode first), then webhook/App.
- `load_env` quote/`export` handling; docker-compose env var names.
