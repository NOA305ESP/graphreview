# Contributing to GraphReview

Thanks for your interest. GraphReview is in early development; the indexer
and graph store work today, the review orchestrator and GitHub integration
are stubs (see README status table and `docs/architecture.md`).

## Development setup

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

Run the CLI from the source tree:

```bash
.venv/bin/python -m graphreview index /path/to/repo
.venv/bin/python -m graphreview stats
```

## Ground rules

- **Honesty over breadth.** Stubs raise `NotImplementedError` with a pointer
  to the design doc; never fake an implementation. Docs must not claim
  features that do not exist.
- **Measure the graph.** Changes to extraction or resolution should be
  verified against a real codebase (see `docs/PROOF.md` for the method):
  pick real symbols, compare `callers` output against grep ground truth,
  and report precision/recall samples with the change.
- **Confidence is data.** If you add a resolution strategy, give it a
  confidence label and record it on the edge; don't silently upgrade trust.
- Keep dependencies minimal and pinned. The indexer must run fully offline.

## Pull requests

- One topic per PR; describe how you verified the change.
- New language support = one extractor module under
  `src/graphreview/indexer/` plus proof results on a real repo in that
  language.
