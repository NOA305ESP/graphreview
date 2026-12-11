"""In-memory extraction records produced by the language extractors.

These are plain data holders. The pipeline (pipeline.py) collects them for a
whole repository, runs resolution (resolve.py), and writes the result to the
graph store.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class SymbolDef:
    name: str  # plain name, e.g. "get_user" or "render"
    kind: str  # "function" | "class" | "method" | "module"
    file: str  # repo-relative path
    start_line: int  # 1-based (0 for the per-file module pseudo-symbol)
    end_line: int  # 1-based
    signature: str = ""
    parent: str | None = None  # enclosing class name for methods

    @property
    def qualified_name(self) -> str:
        return f"{self.parent}.{self.name}" if self.parent else self.name

    @property
    def key(self) -> tuple[str, str, int]:
        """Identity used to map a SymbolDef to its database row."""
        return (self.file, self.qualified_name, self.start_line)


@dataclass
class ImportRec:
    file: str  # repo-relative path of the importing file
    module: str  # module specifier as written, e.g. "os.path", "./utils", "react"
    imported_name: str  # name imported ("*" namespace/wildcard, "default", "" plain module import)
    local_name: str  # name bound in the importing file
    level: int = 0  # Python relative-import dots; 0 = absolute


@dataclass
class CallSite:
    file: str  # repo-relative path
    caller_key: tuple[str, str, int]  # SymbolDef.key of the enclosing symbol
    caller_name: str  # qualified caller name, e.g. "UserService.get" or "<module>"
    callee_written: str  # callee exactly as written, e.g. "foo", "obj.method", "a.b.c"
    base_name: str  # first component, e.g. "obj" ("self"/"this" possible)
    attr_name: str | None  # last component for attribute calls, else None
    is_plain: bool  # True when the callee is a bare name
    line: int  # 1-based


@dataclass
class FileExtraction:
    file: str  # repo-relative path
    language: str  # "python" | "typescript" | "tsx"
    symbols: list[SymbolDef] = field(default_factory=list)
    imports: list[ImportRec] = field(default_factory=list)
    calls: list[CallSite] = field(default_factory=list)
    parse_error: str | None = None


def enclosing_symbol(symbols: list[SymbolDef], line: int) -> SymbolDef | None:
    """Innermost real symbol whose line range contains `line` (or None).

    The per-file module pseudo-symbol (kind "module") is excluded here;
    callers fall back to it explicitly when this returns None.
    """
    best: SymbolDef | None = None
    for sym in symbols:
        if sym.kind == "module":
            continue
        if sym.start_line <= line <= sym.end_line:
            if best is None or (sym.end_line - sym.start_line) < (
                best.end_line - best.start_line
            ):
                best = sym
    return best
