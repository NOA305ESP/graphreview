# GraphReview

**Full-codebase code review, self-hosted.**

Most AI reviewers read only the diff in front of them. GraphReview indexes the
*whole repository* first — every function, class, method, import and call site —
into a queryable code graph. When a change arrives, the reviewer can ask the
graph the questions a diff cannot answer: *who calls this? what breaks if this
signature changes? which tests touch this path?* Review comments are then
grounded in cross-file evidence, and a verification pass filters out findings
the graph cannot support — depth without the noise.

## Vision

- **Full codebase graph indexing** — tree-sitter based extraction of symbols,
  imports and call edges into SQLite, with recorded resolution confidence.
- **Multi-agent review with low noise** — a review orchestrator that retrieves
  graph context around a diff, runs reviewing agent(s), then verifies each
  finding against the graph before posting.
- **Local models first** — Ollama or any OpenAI-compatible endpoint; hosted
  models (Anthropic, OpenAI) are config, not code changes. Your code never has
  to leave your network.
- **Self-hosted** — one Docker Compose stack; no SaaS dependency.

## Status

| Piece | State |
|---|---|
| Indexer (Python + TypeScript/TSX) | **Working** — see [docs/PROOF.md](docs/PROOF.md) |
| Dynamic-import extraction (TS `import()`, Python `importlib`) | **Working** — see [docs/PROOF2.md](docs/PROOF2.md) |
| SQLite graph store + queries | **Working** (via the CLI below) |
| Graph query API (context packs, related tests, diff impact) | **Working** (library + CLI; HTTP API planned) — see [docs/PROOF2.md](docs/PROOF2.md) |
| Review orchestrator (CLI-first, verification pass) | **Working** with mock + OpenAI-compatible backends — see [docs/PROOF2.md](docs/PROOF2.md) |
| Test suite (pytest) + CI workflow | **Working** — suite in `tests/`; CI runs it plus a self-index smoke test on push/PR |
| GitHub PR loop (polling: `review-pr <pr-url>`) | **Working** — fetches the PR diff via the API, reviews it, posts/updates one summary comment (`GITHUB_TOKEN`); upsert is author-verified and paginated, and a stale index (built from a different commit than the PR base) warns loudly — see [docs/PROOF7.md](docs/PROOF7.md), [docs/PROOF8.md](docs/PROOF8.md) |
| GitHub webhook / App | Stub — not implemented |
| FastAPI service | Stub — not implemented |

## Quickstart

Requires Python 3.11+.

```bash
git clone <this repo> graphreview
cd graphreview
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/pip install -e .

# Index a repository (creates graphreview.db in the current directory):
.venv/bin/python -m graphreview index /path/to/repo

# Ask the graph questions:
.venv/bin/python -m graphreview callers  some_function_name
.venv/bin/python -m graphreview callees some_function_name
.venv/bin/python -m graphreview stats

# Bounded neighbourhood export (definition + callers/callees + importers),
# with a token budget that drops items deterministically:
.venv/bin/python -m graphreview context some_function_name --hops 2 --budget 8000

# Test files that call the symbol or import its file, ranked by call sites:
.venv/bin/python -m graphreview related-tests some_function_name

# Blast radius of a change: changed symbols + their callers + related tests:
.venv/bin/python -m graphreview impact --diff change.patch

# Review a diff against the graph. The verification pass drops any finding
# whose evidence symbol is not in the graph or whose cited location is not
# in the diff/context pack. With no model configured this uses a
# deterministic mock backend; set GRAPHREVIEW_BASE_URL / GRAPHREVIEW_API_KEY
# / GRAPHREVIEW_MODEL (see .env.example) for a real model:
.venv/bin/python -m graphreview review --diff change.patch --dry-run   # pack + prompt only
.venv/bin/python -m graphreview review --diff change.patch             # full loop

# Use a specific database file (indexes are local build artifacts — *.db is
# gitignored; the two indexes behind docs/PROOF.md were built this way):
.venv/bin/python -m graphreview --db graphreview-pragent.db callers get_pr_diff
```

`callers`/`callees` accept a plain symbol name (`get_user`) or a qualified
method name (`UserService.get_user`). Every reported edge carries its
resolution confidence — `same-file`, `import`, `global-unique`, or
`unresolved` — so you can see how much to trust it.

Other languages are skipped gracefully; only `.py`, `.ts` and `.tsx` files are
parsed in v1.

## How it works

```
repo ──► indexer (tree-sitter) ──► SQLite graph store ──► graph queries
                                                              │
PR diff ──► review orchestrator (diff + graph context ──► model
            ──► verification/filter pass) ──► findings        [working, CLI]
                                          ──► GitHub comments   [planned]
```

See [docs/architecture.md](docs/architecture.md) for the design,
[docs/PROOF.md](docs/PROOF.md) for measured indexer accuracy on two real
codebases, and [docs/PROOF2.md](docs/PROOF2.md) for the query API,
dynamic-import and review-loop verification.

## Docker

`Dockerfile` and `docker-compose.yml` describe the future review service.
The HTTP service itself is still a stub today; the review orchestrator
runs from the CLI (above) until the webhook/service layer lands.

## License

MIT — see [LICENSE](LICENSE).
