"""Model layer for the review loop.

Backends speak to the orchestrator through `generate(prompt, pack)`, which
returns a list of raw finding dicts ({file, line, severity, claim,
evidence}). Two backends:

- ``mock`` — deterministic, no network. Builds canned findings from the
  context pack itself: one genuinely grounded finding (when the diff has a
  changed symbol with callers) plus deliberately bogus findings — one
  citing a non-existent evidence symbol, one citing a location outside the
  pack — so the verification pass demonstrably has something to kill.
- ``openai`` — any OpenAI-compatible HTTP endpoint (Ollama, LM Studio,
  vLLM, OpenAI, Anthropic's compatible endpoint, ...), configured via
  environment: GRAPHREVIEW_BASE_URL / GRAPHREVIEW_API_KEY /
  GRAPHREVIEW_MODEL (the older GRAPHREVIEW_MODEL_BASE_URL /
  GRAPHREVIEW_MODEL_API_KEY names are honoured as fallbacks). A `.env`
  file in the working directory is read if present.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request


class ModelError(Exception):
    """The model endpoint could not be reached or returned an error."""


class ModelResponseError(ModelError):
    """The model responded, but its output could not be parsed as findings.

    Kept distinct from "the model found nothing": an unparseable response
    must never be reported as a clean review.
    """


def load_env() -> dict:
    """Environment config: real environment first, then a local .env file."""
    cfg = dict(os.environ)
    for candidate in (os.path.join(os.getcwd(), ".env"),):
        try:
            with open(candidate, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if line.startswith("export "):
                        line = line[len("export "):].lstrip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    key, _, value = line.partition("=")
                    value = value.strip()
                    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                        value = value[1:-1]
                    cfg.setdefault(key.strip(), value)
        except OSError:
            pass
    return cfg


def _first_caller(pack: dict):
    """First (changed symbol, caller site) pair in deterministic order."""
    impact = pack["impact"]
    by_callee: dict[str, list] = {}
    for f, sites in impact["callers_by_file"].items():
        for s in sites:
            by_callee.setdefault(s["callee"], []).append((f, s))
    for sym in impact["changed_symbols"]:
        sites = by_callee.get(sym["qualified_name"])
        if sites:
            sites.sort(key=lambda t: (t[0], t[1]["line"]))
            return sym, sites[0]
    return None, None


class MockBackend:
    name = "mock"

    def generate(self, prompt: str, pack: dict) -> list[dict]:
        impact = pack["impact"]
        findings: list[dict] = []
        sym, site = _first_caller(pack)
        if sym is not None:
            call_file, s = site
            findings.append(
                {
                    "file": call_file,
                    "line": s["line"],
                    "severity": "high",
                    "claim": (
                        f"This call site passes arguments to {sym['qualified_name']},"
                        " whose definition changed in this diff; if the signature"
                        " changed, this caller breaks."
                    ),
                    "evidence": sym["qualified_name"],
                }
            )
        elif impact["changed_symbols"]:
            sym = impact["changed_symbols"][0]
            findings.append(
                {
                    "file": sym["file"],
                    "line": sym["start_line"],
                    "severity": "medium",
                    "claim": (
                        f"{sym['qualified_name']} changed in this diff and has no"
                        " indexed callers; check for dynamic or external callers."
                    ),
                    "evidence": sym["qualified_name"],
                }
            )
        # Deliberately bogus #1: grounded location, but the evidence symbol
        # does not exist in the graph — verification must drop it for that.
        if impact["changed_symbols"]:
            sym = impact["changed_symbols"][0]
            findings.append(
                {
                    "file": sym["file"],
                    "line": sym["start_line"],
                    "severity": "critical",
                    "claim": "This change corrupts the frobnicate cache invalidation path.",
                    "evidence": "frobnicateCacheInvalidator",
                }
            )
        # Deliberately bogus #2: real evidence symbol, location outside the pack.
        if impact["changed_symbols"]:
            sym = impact["changed_symbols"][0]
            findings.append(
                {
                    "file": sym["file"],
                    "line": 999999,
                    "severity": "low",
                    "claim": f"{sym['qualified_name']} is misused at this location.",
                    "evidence": sym["qualified_name"],
                }
            )
        return findings


class OpenAICompatibleBackend:
    name = "openai"

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        timeout: int = 300,
        max_tokens: int = 4096,
        retries: int = 2,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self.max_tokens = max_tokens
        self.retries = retries
        self.last_usage: dict | None = None

    def generate(self, prompt: str, pack: dict) -> list[dict]:
        body = {
            "model": self.model,
            "temperature": 0,
            "max_tokens": self.max_tokens,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are GraphReview, a code reviewer with access to a"
                        " whole-repository call graph. Review the diff using the"
                        " supplied graph context. Return ONLY a JSON array of"
                        " findings, each an object {\"file\", \"line\","
                        " \"severity\", \"claim\", \"evidence\"}. 'evidence'"
                        " must be the exact name of a symbol that appears in"
                        " the context and supports the claim; 'file'/'line'"
                        " must be a location shown in the diff or context."
                        " If there is nothing to report, return []."
                    ),
                },
                {"role": "user", "content": prompt},
            ],
        }
        req = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
            method="POST",
        )
        payload = self._post_with_retry(req)
        self.last_usage = payload.get("usage")
        try:
            content = payload["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ModelResponseError(
                f"unexpected response shape from {self.base_url}: {exc}"
            ) from exc
        if not isinstance(content, str):
            raise ModelResponseError(
                f"model returned non-text content ({type(content).__name__})"
            )
        return extract_findings(content)

    def _post_with_retry(self, req: urllib.request.Request) -> dict:
        """POST with bounded retries on transient failures (5xx, network).

        Raises ModelError with a readable message — never a raw traceback
        and never a silent empty result.
        """
        last_exc: Exception | None = None
        for attempt in range(self.retries + 1):
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                last_exc = exc
                if exc.code < 500 and exc.code != 429:
                    raise ModelError(
                        f"model endpoint returned HTTP {exc.code} ({self.base_url})"
                    ) from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_exc = exc
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise ModelResponseError(
                    f"model endpoint returned a non-JSON response: {exc}"
                ) from exc
            if attempt < self.retries:
                time.sleep(2**attempt)
        raise ModelError(
            f"model endpoint unreachable after {self.retries + 1} attempts "
            f"({self.base_url}): {last_exc}"
        )


def _balanced_array(text: str, start: int) -> str | None:
    """The balanced [...] slice starting at `start`, respecting strings."""
    depth = 0
    in_str = False
    escaped = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    return None


def extract_findings(content: str) -> list[dict]:
    """Extract the findings JSON array from a model response.

    Scans for a balanced [...] array (a greedy regex breaks on prose that
    contains brackets, e.g. ``x = items[0]`` before the JSON — that used to
    silently yield zero findings). A response with no parseable array
    raises ModelResponseError so a broken review is never mistaken for a
    clean one; a literal ``[]`` from the model is a valid empty result.
    """
    if not isinstance(content, str):
        raise ModelResponseError(
            f"model content is not text ({type(content).__name__})"
        )
    for start, ch in enumerate(content):
        if ch != "[":
            continue
        candidate = _balanced_array(content, start)
        if candidate is None:
            continue
        try:
            data = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        # A bracketed non-findings fragment in prose (e.g. `items[0]`) also
        # parses as JSON — accept a candidate only if it is an empty array
        # or contains at least one finding object.
        if isinstance(data, list) and (not data or any(isinstance(d, dict) for d in data)):
            return [d for d in data if isinstance(d, dict)]
    raise ModelResponseError(
        "no JSON findings array found in the model response "
        f"(first 200 chars: {content[:200]!r})"
    )


def get_backend(name: str | None = None):
    """Resolve a backend by name, or from the environment when name is None.

    Default: the OpenAI-compatible backend when a base URL is configured.
    There is deliberately NO silent mock fallback — the mock emits canned
    findings (including a fake critical one) for demonstrating the
    verification pass, so it must be requested explicitly with
    ``--backend mock``.
    """
    cfg = load_env()
    base_url = cfg.get("GRAPHREVIEW_BASE_URL") or cfg.get("GRAPHREVIEW_MODEL_BASE_URL")
    if name is None:
        if not base_url:
            raise ValueError(
                "no model configured: set GRAPHREVIEW_BASE_URL / "
                "GRAPHREVIEW_MODEL, or pass --backend mock to run the "
                "deterministic demo backend"
            )
        name = "openai"
    if name == "mock":
        return MockBackend()
    if name == "openai":
        if not base_url:
            raise ValueError(
                "GRAPHREVIEW_BASE_URL is not set — cannot use the openai backend"
            )
        api_key = (
            cfg.get("GRAPHREVIEW_API_KEY")
            or cfg.get("GRAPHREVIEW_MODEL_API_KEY")
            or "not-needed"
        )
        model = cfg.get("GRAPHREVIEW_MODEL", "")
        if not model:
            raise ValueError("GRAPHREVIEW_MODEL is not set")
        max_tokens = int(cfg.get("GRAPHREVIEW_MAX_TOKENS", "4096"))
        return OpenAICompatibleBackend(base_url, api_key, model, max_tokens=max_tokens)
    raise ValueError(f"unknown backend: {name}")
