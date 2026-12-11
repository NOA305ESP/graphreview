"""Resolution: link extracted call sites to target symbols.

Strategies, in order, each producing a confidence label recorded on the edge:

1. ``same-file``   — the callee name is defined in the caller's file
   (for ``self.``/``this.`` calls: a method of the enclosing class in the
   same file).
2. ``import``      — the callee name (or the base of an attribute call) is
   bound by an import in the caller's file, and the import resolves to a
   file in the repo that defines the target symbol.
3. ``global-unique`` — exactly one symbol with that name exists repo-wide.
4. ``unresolved``  — none of the above; the edge keeps the written name only.

v1 does no type inference: ``obj.method()`` where ``obj`` is a local variable
can only resolve via strategy 1 (self/this), 2 (obj is an imported name), or
3 (unique method name repo-wide).
"""

from __future__ import annotations

import json
import os
import posixpath
import re

from graphreview.indexer.model import CallSite, FileExtraction, ImportRec, SymbolDef


def _strip_jsonc_comments(text: str) -> str:
    """Remove // and /* */ comments without touching string literals.

    A naive regex strip corrupts any string value containing `//` (a URL,
    a path) and the config then fails to parse *silently* — zero aliases.
    This scanner tracks string state, so only real comments are removed.
    """
    out: list[str] = []
    i, n = 0, len(text)
    in_str = False
    escaped = False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
        elif ch == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                i += 1
        elif ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _parse_jsonc(text: str) -> dict:
    """Parse tsconfig-style JSON: // and /* */ comments, trailing commas."""
    text = _strip_jsonc_comments(text)
    text = re.sub(r",(\s*[}\]])", r"\1", text)
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def load_tsconfig_aliases(root: str, all_files: set[str]) -> list[tuple[str, list[str]]]:
    """Path aliases from root-level tsconfig/jsconfig files.

    Returns [(pattern, [target, ...]), ...] with targets repo-relative,
    e.g. ("@repo/*", ["packages/*"]) or ("@/", ["src/"]). Only root-level
    configs are read (tsconfig.json, tsconfig.base.json, jsconfig.json);
    per-package configs in monorepos are a known gap.
    """
    aliases: list[tuple[str, list[str]]] = []
    for name in ("tsconfig.json", "tsconfig.base.json", "jsconfig.json"):
        if name not in all_files:
            continue
        try:
            with open(os.path.join(root, name), encoding="utf-8") as fh:
                cfg = _parse_jsonc(fh.read())
        except OSError:
            continue
        opts = cfg.get("compilerOptions") or {}
        base_url = opts.get("baseUrl") or "."
        base = "" if base_url in (".", "./") else posixpath.normpath(base_url)
        for pattern, targets in (opts.get("paths") or {}).items():
            resolved = []
            for t in targets or []:
                p = posixpath.normpath(posixpath.join(base, t)) if base else posixpath.normpath(t)
                resolved.append(p)
            if resolved:
                aliases.append((pattern, resolved))
    return aliases


# Method names ubiquitously provided by builtin / container / library types
# (list.append, dict.get, Map.set, string.split, promise.then, ...). Without
# type inference, a repo-wide-unique method with one of these names is far
# more likely to be a coincidental namesake than the real target of any given
# `obj.<name>()` call, so the global-unique strategy never applies to them.
# (Measured: this guard removes ~3.4k misattributed edges across the two
# PROOF.md codebases, e.g. 1,681 list.append() calls that had been attributed
# to the one repo class defining an `append` method.)
COMMON_METHOD_NAMES = frozenset({
    "add", "append", "apply", "assign", "bind", "call", "catch", "charAt",
    "clear", "close", "concat", "copy", "count", "decode", "delete", "emit",
    "encode", "endswith", "entries", "error", "exec", "extend", "filter",
    "finally", "find", "forEach", "format", "get", "has", "includes", "index",
    "info", "insert", "items", "join", "keys", "log", "lower", "map", "match",
    "now", "off", "on", "once", "open", "padEnd", "padStart", "parse", "pop",
    "push", "read", "reduce", "reject", "remove", "repeat", "replace",
    "resolve", "reverse", "search", "send", "set", "setdefault", "shift",
    "slice", "sort", "splice", "split", "startswith", "stringify", "strip",
    "substring", "test", "then", "title", "toString", "trim", "unshift",
    "update", "upper", "valueOf", "values", "warn", "write",
})


class ResolvedEdge:
    __slots__ = ("caller", "callee", "callee_name", "confidence", "file", "line")

    def __init__(self, caller, callee, callee_name, confidence, file, line):
        self.caller: SymbolDef = caller
        self.callee: SymbolDef | None = callee
        self.callee_name: str = callee_name
        self.confidence: str = confidence
        self.file: str = file
        self.line: int = line


class Resolver:
    def __init__(
        self,
        extractions: list[FileExtraction],
        all_files: set[str],
        path_aliases: list[tuple[str, list[str]]] | None = None,
    ):
        self.all_files = all_files
        self.path_aliases = path_aliases or []
        self.symbols: list[SymbolDef] = []
        self.by_key: dict[tuple[str, str, int], SymbolDef] = {}
        self.by_file_name: dict[tuple[str, str], list[SymbolDef]] = {}
        self.by_name: dict[str, list[SymbolDef]] = {}
        # A local name can be bound more than once in a file (an import and
        # a re-export of the same name in a barrel, shadowing, ...). Keep
        # every binding; consumers try each until one resolves.
        self.imports_by_file: dict[str, dict[str, list[ImportRec]]] = {}
        self._import_file_cache: dict[tuple[str, str, int, str], list[str]] = {}

        for ex in extractions:
            for sym in ex.symbols:
                self.symbols.append(sym)
                self.by_key[sym.key] = sym
                self.by_file_name.setdefault((sym.file, sym.name), []).append(sym)
                self.by_name.setdefault(sym.name, []).append(sym)
            fmap: dict[str, list[ImportRec]] = {}
            for imp in ex.imports:
                if imp.local_name:
                    fmap.setdefault(imp.local_name, []).append(imp)
            self.imports_by_file[ex.file] = fmap

    def _imports_for(self, file: str, name: str) -> list[ImportRec]:
        return self.imports_by_file.get(file, {}).get(name, [])

    # -- import -> file resolution -------------------------------------------

    def import_target_files(self, imp: ImportRec) -> list[str]:
        key = (imp.file, imp.module, imp.level, imp.imported_name)
        if key in self._import_file_cache:
            return self._import_file_cache[key]
        result = self._import_target_files(imp)
        self._import_file_cache[key] = result
        return result

    def _import_target_files(self, imp: ImportRec) -> list[str]:
        if imp.file.endswith(".py"):
            return self._python_import_files(imp)
        return self._ts_import_files(imp)

    def _python_import_files(self, imp: ImportRec) -> list[str]:
        parts = [p for p in imp.module.split(".") if p]
        bases: list[str] = []
        file_dir = posixpath.dirname(imp.file)
        if imp.level > 0:
            base = file_dir
            for _ in range(imp.level - 1):
                base = posixpath.dirname(base)
            bases.append(base)
        else:
            # Repo root first, then each ancestor directory of the importing
            # file (covers src-layout and same-package absolute imports).
            bases.append("")
            d = file_dir
            while True:
                bases.append(d)
                if not d:
                    break
                d = posixpath.dirname(d)

        candidates: list[str] = []
        for base in bases:
            stem = posixpath.join(base, *parts) if parts else base
            if stem:
                candidates.append(stem + ".py")
                candidates.append(posixpath.join(stem, "__init__.py"))
            else:
                candidates.append("__init__.py")
            # `from . import name` / `from pkg import submodule`:
            # the imported name itself may be a submodule file.
            if imp.imported_name and imp.imported_name not in ("*",):
                sub = (
                    posixpath.join(stem, imp.imported_name + ".py")
                    if stem
                    else imp.imported_name + ".py"
                )
                candidates.append(sub)
                candidates.append(
                    posixpath.join(stem, imp.imported_name, "__init__.py")
                    if stem
                    else posixpath.join(imp.imported_name, "__init__.py")
                )
        seen: list[str] = []
        for c in candidates:
            c = posixpath.normpath(c)
            if c in self.all_files and c not in seen:
                seen.append(c)
        return seen

    def _ts_import_files(self, imp: ImportRec) -> list[str]:
        module = imp.module
        stems: list[str] = []
        if module.startswith("."):
            base = posixpath.normpath(
                posixpath.join(posixpath.dirname(imp.file), module)
            )
            stems.append(base)
        elif module.startswith("@/"):
            rest = module[2:]
            stems.append(posixpath.join("src", rest))
            stems.append(rest)
        else:
            # tsconfig/jsconfig `paths` aliases (e.g. "@repo/ui", "#internal")
            for pattern, targets in self.path_aliases:
                if "*" in pattern:
                    pre, _, post = pattern.partition("*")
                    if module.startswith(pre) and module.endswith(post) and len(module) >= len(pre) + len(post):
                        middle = module[len(pre): len(module) - len(post) if post else None]
                        for t in targets:
                            stems.append(t.replace("*", middle))
                elif module == pattern:
                    stems.extend(targets)
            if not stems:
                return []  # bare specifier: external package, not in this repo

        candidates: list[str] = []
        for stem in stems:
            if stem.endswith((".ts", ".tsx", ".js", ".jsx", ".mts", ".cts")):
                candidates.append(stem)
            for ext in (".ts", ".tsx", ".js", ".jsx"):
                candidates.append(stem + ext)
            for ext in (".ts", ".tsx", ".js", ".jsx"):
                candidates.append(posixpath.join(stem, "index" + ext))
        seen: list[str] = []
        for c in candidates:
            c = posixpath.normpath(c)
            if c in self.all_files and c not in seen:
                seen.append(c)
        return seen

    # -- call resolution ------------------------------------------------------

    def resolve_all(self, extractions: list[FileExtraction]) -> list[ResolvedEdge]:
        edges: list[ResolvedEdge] = []
        for ex in extractions:
            for site in ex.calls:
                edges.append(self.resolve_call(site))
        return edges

    def resolve_call(self, site: CallSite) -> ResolvedEdge:
        caller = self.by_key.get(site.caller_key)
        if caller is None:  # should not happen; extraction guarantees the key
            caller = SymbolDef(
                name=site.caller_name, kind="module", file=site.file,
                start_line=0, end_line=0,
            )
        if site.is_plain:
            callee, conf = self._resolve_plain(site, site.callee_written)
        else:
            callee, conf = self._resolve_attribute(site, caller)
        return ResolvedEdge(
            caller=caller,
            callee=callee,
            callee_name=site.callee_written,
            confidence=conf,
            file=site.file,
            line=site.line,
        )

    def _first(self, syms: list[SymbolDef] | None) -> SymbolDef | None:
        if not syms:
            return None
        return sorted(syms, key=lambda s: s.start_line)[0]

    def _resolve_plain(self, site: CallSite, name: str):
        # 1. same file
        sym = self._first(
            [s for s in self.by_file_name.get((site.file, name), []) if s.kind != "module"]
        )
        if sym is not None:
            return sym, "same-file"
        # 2. import
        for imp in self._imports_for(site.file, name):
            sym = self._via_import(imp, name)
            if sym is not None:
                return sym, "import"
        # 3. global unique
        g = [s for s in self.by_name.get(name, []) if s.kind != "module"]
        if len(g) == 1:
            return g[0], "global-unique"
        return None, "unresolved"

    def _lookup_in_file(
        self, file: str, name: str, kinds: tuple[str, ...] | None = None, depth: int = 0
    ) -> SymbolDef | None:
        """Find `name` as defined in `file`, following one hop of re-export.

        A module's namespace includes names it imports itself (Python
        `from x import y` inside a package module, TS barrel re-exports), so
        if `file` does not define `name` but imports it, follow that import
        once. Deeper chains are not followed in v1.
        """
        syms = [s for s in self.by_file_name.get((file, name), []) if s.kind != "module"]
        if kinds:
            syms = [s for s in syms if s.kind in kinds]
        if syms:
            return self._first(syms)
        if depth < 1:
            for imp in self._imports_for(file, name):
                sym = self._via_import(imp, name, depth=depth + 1)
                if sym is not None:
                    return sym
            # Wildcard re-exports (`export * from`, `from x import *`):
            # the name may be defined in any wildcard target file.
            for bindings in self.imports_by_file.get(file, {}).values():
                for imp in bindings:
                    if imp.imported_name == "*" and imp.local_name in ("*", ""):
                        for tf in self.import_target_files(imp):
                            sym = self._lookup_in_file(tf, name, kinds, depth=depth + 1)
                            if sym is not None:
                                return sym
        return None

    def _via_import(self, imp: ImportRec, local_name: str, depth: int = 0) -> SymbolDef | None:
        targets = self.import_target_files(imp)
        wanted = imp.imported_name
        for tf in targets:
            if wanted and wanted not in ("*", "default"):
                sym = self._lookup_in_file(tf, wanted, depth=depth)
                if sym is not None:
                    return sym
            elif wanted == "*":
                continue  # namespace import: handled on the attribute path
            else:
                # Plain module import or TS default import: try the local
                # name in the target file, then a submodule file named by it.
                sym = self._lookup_in_file(tf, local_name, depth=depth)
                if sym is not None:
                    return sym
        return None

    def _resolve_attribute(self, site: CallSite, caller: SymbolDef):
        attr = site.attr_name
        base = site.base_name
        if not attr:
            return None, "unresolved"

        # 1. self./this. -> method of the enclosing class, same file
        if base in ("self", "this"):
            cls = caller.parent or (caller.name if caller.kind == "class" else None)
            if cls:
                sym = self._first(
                    [
                        s
                        for s in self.by_file_name.get((site.file, attr), [])
                        if s.kind == "method" and s.parent == cls
                    ]
                )
                if sym is not None:
                    return sym, "same-file"

        # 2. base is an imported name (try each binding of that name)
        for imp in self._imports_for(site.file, base):
            targets = self.import_target_files(imp)
            if imp.imported_name in ("", "*"):
                # Module / namespace object: attr is a symbol of that module.
                for tf in targets:
                    sym = self._lookup_in_file(tf, attr)
                    if sym is not None:
                        return sym, "import"
            elif imp.imported_name == "default":
                for tf in targets:
                    sym = self._first(
                        [
                            s
                            for s in self.by_file_name.get((tf, attr), [])
                            if s.kind == "method" and s.parent == base
                        ]
                    )
                    if sym is not None:
                        return sym, "import"
            else:
                # Base is an imported class/object: attr is its method.
                for tf in targets:
                    sym = self._first(
                        [
                            s
                            for s in self.by_file_name.get((tf, attr), [])
                            if s.kind == "method" and s.parent == imp.imported_name
                        ]
                    )
                    if sym is not None:
                        return sym, "import"
                # Or base is an imported submodule used as a module object
                # (`from pkg import mod` then `mod.func()`): attr is a
                # top-level symbol of that module file.
                for tf in targets:
                    sym = self._lookup_in_file(tf, attr, kinds=("function", "class"))
                    if sym is not None:
                        return sym, "import"

        # 3. global unique method name (never for ubiquitous builtin names)
        if attr in COMMON_METHOD_NAMES:
            return None, "unresolved"
        g = [s for s in self.by_name.get(attr, []) if s.kind == "method"]
        if len(g) == 1:
            return g[0], "global-unique"
        return None, "unresolved"
