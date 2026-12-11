# GraphReview architecture

## Design goals

1. **Context before comments.** A review is only as good as the context behind
   it. GraphReview builds a whole-repo code graph first, so review findings can
   cite callers, callees and import paths outside the diff.
2. **Measured trust.** Every call edge records *how* it was resolved
   (same-file, via an import, unique global name, or unresolved). Downstream
   consumers — humans and agents — can weight findings accordingly instead of
   treating the graph as ground truth.
3. **Low noise by construction.** Findings must survive a verification pass
   against the graph before they are posted. A claim like "this change breaks
   caller X" is checkable, and unchecked claims are dropped.
4. **Local-first models.** The model layer speaks the OpenAI-compatible API so
   Ollama, LM Studio, vLLM, OpenAI and Anthropic-compatible endpoints are all
   configuration, not code.
5. **Boring storage.** SQLite. One file, no services, good enough to millions
   of edges; replaceable later if that stops being true.

## Pipeline

### 1. Indexer (`src/graphreview/indexer/`) — implemented

- Walks a repo, skipping VCS/vendor/build directories.
- Parses Python (`.py`) and TypeScript/TSX (`.ts`, `.tsx`) with tree-sitter.
  Other files are counted and skipped.
- Extracts per file:
  - **symbols** — functions, classes, methods (name, kind, file, line range,
    signature where cheap, enclosing class for methods);
  - **imports** — module specifier, imported name, local alias, relative level;
  - **call sites** — enclosing symbol → called name as written, file, line.
- Dynamic imports with a string-literal target are extracted as ordinary
  import records: TS `const { a, b: c } = await import("m")` (named
  bindings), `const ns = await import("m")` (namespace binding) and bare
  `import("m")` (side-effect record); Python
  `name = importlib.import_module("pkg.mod")` / `__import__("pkg.mod")`
  (module binding) and unbound calls (side-effect record). Non-literal
  targets and callback-parameter bindings (`.then(ns => ...)`) are not
  extracted. See docs/PROOF2.md for the measured confidence shift.
- A resolution pass then links call sites to target symbols:
  1. symbol defined in the same file → `same-file`;
  2. name imported by the caller's file, resolved by following the import to
     its defining file (relative TS imports, Python module/relative imports,
     `@/` path alias) → `import`;
  3. exactly one symbol with that name in the whole repo → `global-unique`;
  4. otherwise the edge is stored with its written name and `unresolved`.
- Method calls (`obj.method()`) resolve `self`/`this` calls to the enclosing
  class where possible; other attribute calls fall back to a unique method of
  that name repo-wide, else `unresolved`. v1 does no type inference — see
  PROOF.md for measured accuracy and known limits.
- Re-indexing a repo replaces its previous index in one transaction.

### 2. Graph store (`src/graphreview/graphstore.py`) — implemented

SQLite schema:

- `meta(key, value)` — indexed repo root, indexer version, timestamps.
- `files(id, path, language)`
- `symbols(id, file_id, name, qualified_name, kind, start_line, end_line, signature)`
- `imports(id, file_id, module, imported_name, local_name, level, resolved_file_id)`
- `edges(id, caller_symbol_id, callee_symbol_id, callee_name, kind, confidence, file_id, line)`

Query surface today: `callers(name)`, `callees(name)`, `stats()` in
graphstore.py, plus the query API in `src/graphreview/query.py`:

- `context_pack(name, hops, budget)` — bounded neighbourhood export: the
  symbol's definition (source text), its callers and callees within N hops,
  and files importing its file, each with file:line. Items are added in a
  fixed priority order; an item that does not fit the remaining token
  budget (~4 chars/token estimate) is dropped, recorded, and reported.
- `related_tests(name)` — test files that call the symbol or import its
  file, ranked by number of call sites.
- `impact(diff)` — blast radius of a unified diff: changed hunks are
  mapped to indexed symbols via old-side line numbers (deleted lines use
  their own number; added lines anchor to the preceding old line), then
  all callers of the changed symbols grouped by file, plus related tests.

All three are exposed via the CLI (`context`, `related-tests`, `impact`).
A read-only HTTP graph query API over the same functions is planned with
the service layer.

### 3. Review orchestrator (`src/graphreview/review/`) — implemented (CLI-first)

Implemented flow (`graphreview review --diff <patchfile>`):

1. Take a unified diff; map changed lines to indexed symbols (query.impact).
2. Assemble a context pack: the diff, changed-symbol definitions, caller
   neighbourhood (BFS to `--hops`), hop-1 callees and related tests —
   bounded by a token budget with deterministic dropping.
3. Call one model backend over (pack + prompt). Backends
   (`review/model.py`): an OpenAI-compatible HTTP endpoint configured via
   `GRAPHREVIEW_BASE_URL` / `GRAPHREVIEW_API_KEY` / `GRAPHREVIEW_MODEL`,
   and a deterministic `mock` backend for offline runs and tests.
   `--dry-run` prints the pack + prompt without calling a model.
   Specialised multi-agent review (correctness, security, tests) is later
   work; v1 runs a single pass.
4. **Verification/filter pass:** a finding survives only if its `evidence`
   names a symbol that exists in the graph AND its cited file:line is
   grounded — a new-side line of the diff, or a line covered by an
   included pack item (definition range, caller/callee call site). Every
   drop is logged with its reason. (Duplicate suppression arrives with
   GitHub posting, where prior comments exist to dedupe against.)
5. Return surviving findings as data. Posting them as PR review comments
   is the GitHub integration's job (section 4, still a stub).

### 4. GitHub integration (`src/graphreview/github/`) — planned (stub)

Webhook receiver for `pull_request` events (opened/synchronise/reopened),
signature verification, job hand-off to the orchestrator, and comment posting
via the GitHub API using a GitHub App identity. A polling/CLI mode
(`graphreview review <pr-url>`) will come first for local trials.

### 5. Service (`src/graphreview/app.py`) — planned (stub)

FastAPI app hosting the webhook receiver and the graph query API, packaged by
the included Dockerfile / docker-compose.yml.

## Model layer

Configuration only, via environment (see `.env.example`):

- `GRAPHREVIEW_BASE_URL` — any OpenAI-compatible endpoint
  (Ollama default: `http://localhost:11434/v1`).
- `GRAPHREVIEW_API_KEY`, `GRAPHREVIEW_MODEL`.
- The older `GRAPHREVIEW_MODEL_BASE_URL` / `GRAPHREVIEW_MODEL_API_KEY`
  names are honoured as fallbacks. With no base URL configured, the review
  CLI falls back to the deterministic mock backend.

LiteLLM-style routing (provider prefixes, fallbacks, per-agent model choice)
is planned so the orchestrator can mix a local model for triage with a hosted
model for deep review.
