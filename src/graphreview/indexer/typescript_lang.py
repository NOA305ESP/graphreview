"""TypeScript / TSX extraction using tree-sitter-typescript.

Extracts function/class/method definitions (including arrow functions bound
to variables or class properties), import statements and call sites from one
.ts or .tsx file. Resolution across files lives in resolve.py.
"""

from __future__ import annotations

import tree_sitter_typescript as tsts
from tree_sitter import Language, Parser

from graphreview.indexer.model import (
    CallSite,
    FileExtraction,
    ImportRec,
    SymbolDef,
    enclosing_symbol,
)

_TS_LANGUAGE = Language(tsts.language_typescript())
_TSX_LANGUAGE = Language(tsts.language_tsx())

_FUNCTION_VALUES = {"arrow_function", "function_expression", "function"}


def _text(node, src: bytes) -> str:
    return src[node.start_byte : node.end_byte].decode("utf-8", "replace")


def _collapse(s: str) -> str:
    return " ".join(s.split())


def extract_typescript(relpath: str, source: bytes, tsx: bool) -> FileExtraction:
    parser = Parser(_TSX_LANGUAGE if tsx else _TS_LANGUAGE)
    tree = parser.parse(source)
    root = tree.root_node
    ex = FileExtraction(file=relpath, language="tsx" if tsx else "typescript")
    if root.has_error:
        ex.parse_error = "tree-sitter reported syntax errors"

    module_sym = SymbolDef(
        name="<module>", kind="module", file=relpath, start_line=0, end_line=0
    )
    ex.symbols.append(module_sym)

    _collect_symbols(root, source, relpath, None, ex.symbols)
    _collect_imports(root, source, relpath, ex.imports)
    _collect_dynamic_imports(root, source, relpath, ex.imports)
    _collect_calls(root, source, relpath, ex, module_sym)
    return ex


def _add_symbol(out, name, kind, node, src, relpath, parent, params_node=None):
    sig = ""
    if params_node is not None:
        sig = f"{name}{_collapse(_text(params_node, src))}"[:160]
    out.append(
        SymbolDef(
            name=name,
            kind=kind,
            file=relpath,
            start_line=node.start_point[0] + 1,
            end_line=node.end_point[0] + 1,
            signature=sig,
            parent=parent,
        )
    )


def _collect_symbols(node, src, relpath, current_class, out: list[SymbolDef]) -> None:
    for child in node.children:
        t = child.type
        if t in ("class_declaration", "abstract_class_declaration"):
            name_node = child.child_by_field_name("name")
            if name_node is None:
                continue
            cname = _text(name_node, src)
            _add_symbol(out, cname, "class", child, src, relpath, None)
            body = child.child_by_field_name("body")
            if body is not None:
                _collect_symbols(body, src, relpath, cname, out)
        elif t in ("function_declaration", "generator_function_declaration"):
            name_node = child.child_by_field_name("name")
            if name_node is None:
                continue
            _add_symbol(
                out,
                _text(name_node, src),
                "function",
                child,
                src,
                relpath,
                None,
                child.child_by_field_name("parameters"),
            )
            body = child.child_by_field_name("body")
            if body is not None:
                _collect_symbols(body, src, relpath, current_class, out)
        elif t == "method_definition":
            name_node = child.child_by_field_name("name")
            if name_node is None:
                continue
            _add_symbol(
                out,
                _text(name_node, src),
                "method" if current_class else "function",
                child,
                src,
                relpath,
                current_class,
                child.child_by_field_name("parameters"),
            )
            body = child.child_by_field_name("body")
            if body is not None:
                _collect_symbols(body, src, relpath, current_class, out)
        elif t == "variable_declarator":
            name_node = child.child_by_field_name("name")
            value_node = child.child_by_field_name("value")
            if (
                name_node is not None
                and name_node.type == "identifier"
                and value_node is not None
                and value_node.type in _FUNCTION_VALUES
            ):
                _add_symbol(
                    out,
                    _text(name_node, src),
                    "function",
                    child,
                    src,
                    relpath,
                    None,
                    value_node.child_by_field_name("parameters"),
                )
            _collect_symbols(child, src, relpath, current_class, out)
        elif t == "public_field_definition":
            name_node = child.child_by_field_name("name")
            value_node = child.child_by_field_name("value")
            if (
                name_node is not None
                and value_node is not None
                and value_node.type in _FUNCTION_VALUES
                and current_class
            ):
                _add_symbol(
                    out,
                    _text(name_node, src),
                    "method",
                    child,
                    src,
                    relpath,
                    current_class,
                    value_node.child_by_field_name("parameters"),
                )
            _collect_symbols(child, src, relpath, current_class, out)
        else:
            _collect_symbols(child, src, relpath, current_class, out)


def _collect_imports(node, src, relpath, out: list[ImportRec]) -> None:
    for child in node.children:
        if child.type == "export_statement":
            # Re-export: `export { a, b as c } from "./mod"` — record it like
            # an import so resolution can follow barrel files one hop.
            source_node = child.child_by_field_name("source")
            if source_node is not None:
                raw = _text(source_node, src)
                module = raw[1:-1] if len(raw) >= 2 and raw[0] in "\"'`" else raw
                recorded = False
                for c in child.children:
                    if c.type == "namespace_export":
                        # `export * as ns from "./mod"`
                        for sub in c.children:
                            if sub.type == "identifier":
                                out.append(
                                    ImportRec(
                                        file=relpath,
                                        module=module,
                                        imported_name="*",
                                        local_name=_text(sub, src),
                                    )
                                )
                                recorded = True
                        continue
                    if c.type != "export_clause":
                        continue
                    for spec in c.children:
                        if spec.type != "export_specifier":
                            continue
                        name_node = spec.child_by_field_name("name")
                        alias_node = spec.child_by_field_name("alias")
                        if name_node is None:
                            continue
                        imported = _text(name_node, src)
                        local = _text(alias_node, src) if alias_node is not None else imported
                        out.append(
                            ImportRec(
                                file=relpath,
                                module=module,
                                imported_name=imported,
                                local_name=local,
                            )
                        )
                        recorded = True
                if not recorded:
                    # `export * from "./mod"` — a wildcard re-export: the
                    # barrel's namespace includes everything the target
                    # defines, which is what resolution needs to follow.
                    out.append(
                        ImportRec(
                            file=relpath,
                            module=module,
                            imported_name="*",
                            local_name="*",
                        )
                    )
        if child.type == "import_statement":
            source_node = child.child_by_field_name("source")
            module = ""
            if source_node is not None:
                raw = _text(source_node, src)
                module = raw[1:-1] if len(raw) >= 2 and raw[0] in "\"'`" else raw
            clause = None
            for c in child.children:
                if c.type == "import_clause":
                    clause = c
                    break
            if clause is not None:
                for c in clause.children:
                    if c.type == "identifier":
                        out.append(
                            ImportRec(
                                file=relpath,
                                module=module,
                                imported_name="default",
                                local_name=_text(c, src),
                            )
                        )
                    elif c.type == "namespace_import":
                        for sub in c.children:
                            if sub.type == "identifier":
                                out.append(
                                    ImportRec(
                                        file=relpath,
                                        module=module,
                                        imported_name="*",
                                        local_name=_text(sub, src),
                                    )
                                )
                    elif c.type == "named_imports":
                        for spec in c.children:
                            if spec.type != "import_specifier":
                                continue
                            name_node = spec.child_by_field_name("name")
                            alias_node = spec.child_by_field_name("alias")
                            if name_node is None:
                                continue
                            imported = _text(name_node, src)
                            local = (
                                _text(alias_node, src) if alias_node is not None else imported
                            )
                            out.append(
                                ImportRec(
                                    file=relpath,
                                    module=module,
                                    imported_name=imported,
                                    local_name=local,
                                )
                            )
            else:
                # Side-effect import: `import "./x"`
                out.append(
                    ImportRec(file=relpath, module=module, imported_name="", local_name="")
                )
        _collect_imports(child, src, relpath, out)


def _dynamic_import_module(call_node, src) -> str | None:
    """Module specifier if `call_node` is `import("<literal>")`, else None."""
    if call_node.type != "call_expression":
        return None
    fn = call_node.child_by_field_name("function")
    if fn is None or fn.type != "import":
        return None
    args = call_node.child_by_field_name("arguments")
    if args is None:
        return None
    for a in args.children:
        if a.type == "string":
            raw = _text(a, src)
            return raw[1:-1] if len(raw) >= 2 and raw[0] in "\"'`" else raw
        if a.type not in ("(", ")", ","):
            return None  # first argument is not a string literal
    return None


def _unwrap_await(node):
    while node is not None and node.type == "await_expression":
        node = node.children[-1] if node.children else None
    return node


def _collect_dynamic_imports(node, src, relpath, out: list[ImportRec]) -> None:
    """Extract bindings created by `import("...")` with a literal specifier.

    Handles `const { a, b: c } = await import("m")` (named bindings),
    `const ns = await import("m")` (namespace binding) and bare
    `import("m")` / `import("m").then(...)` (side-effect record, deduped
    per module). Bindings via callback parameters (`import("m").then(ns =>
    ...)`) are not extracted.
    """
    bound_calls: set[int] = set()

    def walk_declarators(n) -> None:
        if n.type == "variable_declarator":
            value = _unwrap_await(n.child_by_field_name("value"))
            module = _dynamic_import_module(value, src) if value is not None else None
            if module is not None:
                bound_calls.add(value.id)
                name_node = n.child_by_field_name("name")
                if name_node is not None:
                    if name_node.type == "identifier":
                        out.append(
                            ImportRec(
                                file=relpath,
                                module=module,
                                imported_name="*",
                                local_name=_text(name_node, src),
                            )
                        )
                    elif name_node.type == "object_pattern":
                        for part in name_node.children:
                            if part.type == "shorthand_property_identifier_pattern":
                                nm = _text(part, src)
                                out.append(
                                    ImportRec(
                                        file=relpath,
                                        module=module,
                                        imported_name=nm,
                                        local_name=nm,
                                    )
                                )
                            elif part.type == "pair_pattern":
                                key = part.child_by_field_name("key")
                                val = part.child_by_field_name("value")
                                if key is not None and val is not None and val.type == "identifier":
                                    out.append(
                                        ImportRec(
                                            file=relpath,
                                            module=module,
                                            imported_name=_text(key, src),
                                            local_name=_text(val, src),
                                        )
                                    )
        for c in n.children:
            walk_declarators(c)

    walk_declarators(node)

    seen_side_effect: set[str] = set()

    def walk_calls(n) -> None:
        if n.type == "call_expression" and n.id not in bound_calls:
            module = _dynamic_import_module(n, src)
            if module is not None and module not in seen_side_effect:
                seen_side_effect.add(module)
                out.append(
                    ImportRec(file=relpath, module=module, imported_name="", local_name="")
                )
        for c in n.children:
            walk_calls(c)

    walk_calls(node)


def _collect_calls(node, src, relpath, ex: FileExtraction, module_sym) -> None:
    for child in node.children:
        fn = None
        if child.type == "call_expression":
            fn = child.child_by_field_name("function")
        elif child.type == "new_expression":
            fn = child.child_by_field_name("constructor")
        if fn is not None and fn.type == "import":
            fn = None  # dynamic import(): not a function call site
        if fn is not None:
            line = child.start_point[0] + 1
            caller = enclosing_symbol(ex.symbols, line) or module_sym
            written, base, attr, is_plain = _describe_callee(fn, src)
            ex.calls.append(
                CallSite(
                    file=relpath,
                    caller_key=caller.key,
                    caller_name=caller.qualified_name,
                    callee_written=written,
                    base_name=base,
                    attr_name=attr,
                    is_plain=is_plain,
                    line=line,
                )
            )
        _collect_calls(child, src, relpath, ex, module_sym)


def _describe_callee(fn, src) -> tuple[str, str, str | None, bool]:
    if fn.type == "identifier":
        name = _text(fn, src)
        return name, name, None, True
    if fn.type == "member_expression":
        written = _collapse(_text(fn, src))
        prop = fn.child_by_field_name("property")
        attr = _text(prop, src) if prop is not None else ""
        obj = fn.child_by_field_name("object")
        if obj is not None and obj.type == "identifier":
            base = _text(obj, src)
        elif obj is not None and obj.type == "this":
            base = "this"
        elif obj is not None:
            base = _collapse(_text(obj, src))[:80]
        else:
            base = ""
        return written, base, attr, False
    if fn.type == "this":
        return "this", "this", None, False
    written = _collapse(_text(fn, src))[:80]
    return written, written, None, False
