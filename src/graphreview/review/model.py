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
import re
import urllib.request


def load_env() -> dict:
    """Environment config: real environment first, then a local .env file."""
    cfg = dict(os.environ)
    for candidate in (os.path.join(os.getcwd(), ".env"),):
        try:
            with open(candidate, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    key, _, value = line.partition("=")
                    cfg.setdefault(key.strip(), value.strip())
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

    def __init__(self, base_url: str, api_key: str, model: str, timeout: int = 300):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout

    def generate(self, prompt: str, pack: dict) -> list[dict]:
        body = {
            "model": self.model,
            "temperature": 0,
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
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        content = payload["choices"][0]["message"]["content"]
        return extract_findings(content)


def extract_findings(content: str) -> list[dict]:
    """Pull the first JSON array out of a model response; [] if none parses."""
    m = re.search(r"\[.*\]", content, re.DOTALL)
    if not m:
        return []
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError:
        return []
    return [d for d in data if isinstance(d, dict)]


def get_backend(name: str | None = None):
    """Resolve a backend by name, or from the environment when name is None.

    Default: the OpenAI-compatible backend when a base URL is configured,
    otherwise the deterministic mock.
    """
    cfg = load_env()
    base_url = cfg.get("GRAPHREVIEW_BASE_URL") or cfg.get("GRAPHREVIEW_MODEL_BASE_URL")
    if name is None:
        name = "openai" if base_url else "mock"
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
        return OpenAICompatibleBackend(base_url, api_key, model)
    raise ValueError(f"unknown backend: {name}")
