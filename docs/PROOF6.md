# Proof 6 — second-round review fixes (2026-12-11)

A second-round external review verified all round-1 fixes live and raised
six new items. All six are addressed here. 24 unit tests pass (3 new);
the standing mock-review regression is unchanged.

1. **CI workflow claimed but not committed.** PROOF3 described
   `.github/workflows/ci.yml` as running, but the file was only local:
   the GitHub App integration used for pushes lacks the `workflows`
   permission, so its create call was rejected (403) while every other
   file landed. The workflow is now committed to `main` through the
   GitHub web UI (commit `8031f52`) and CI run #1 triggered. The README
   status table now lists the suite + CI as working — true as of that
   commit, not before.
2. **Top-level changes produced a degenerate pack.** `impact` mapped
   top-level edits to the `<module>` symbol (PROOF3), but the pack
   builder dropped it: `matching_symbols` filters module kind, so the
   pack got an empty `0-0` definition item and lost the module's
   neighbourhood. The builder now fetches the module row directly, skips
   the definition item, and still expands its callers/callees — top-level
   call sites (the module's callees) are in the pack. Tested.
3. **Evidence binding was per-file; now per-hunk.** A diff-defined symbol
   is associated only with the new-side lines of the hunk that introduces
   it, and a changed symbol only with the hunks that touch its range.
   PROOF4's "its introducing hunk" wording is now literally true. Tested:
   a finding citing `foo` at a line inside `bar`'s hunk is dropped as
   not associated.
4. **`_parse_jsonc` corrupted strings containing `//`.** Comment
   stripping is now a string-aware scanner; a config whose values contain
   `//` (e.g. a URL) parses and yields its aliases. Tested.
5. **Doc staleness.** CONTRIBUTING's setup now installs
   `requirements-dev.txt` and shows the pytest command (its "orchestrator
   is a stub" wording was already corrected in the first fix pass); the
   README status table mentions the test suite, and the review CLI help
   documents `--force` behaviour where relevant.
6. **Tail-matching is now documented** in `verify_findings`' docstring as
   a deliberate choice, with the association check named as the real
   guard, so a future contributor doesn't tighten it blindly.

## Still the top product gaps (unchanged)

- GitHub PR loop (polling mode first), then webhook/App.
- Incremental indexing; language breadth beyond Python + TS/TSX.
- A live end-to-end model run (needs an endpoint decision).
