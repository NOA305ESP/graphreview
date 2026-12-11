"""Python extraction using tree-sitter-python.

Extracts function/class/method definitions, import statements and call
sites from one .py file. Resolution across files lives in resolve.py.
"""

from __future__ import annotations

import tree_sitter_python as tspython
from tree_sitter import Language, Parser

from graphreview.indexer.model import (
    CallSite,
    FileExtraction,
    ImportRec,
    SymbolDef,
    enclosing_symbol,
)

_LANGUAGE = Language(tspython.language())


def _text(node, src: bytes) -> str:
    return src[node.start_byte : node.end_byte].decode("utf-8", "replace")


def _collapse(s: str) -> str:
    return " ".join(s.split())


def extract_python(relpath: str, source: bytes) -> FileExtraction:
    parser = Parser(_LANGUAGE)
    tree = parser.parse(source)
    root = tree.root_node
    ex = FileExtraction(file=relpath, language="python")
    if root.has_error:
        ex.parse_error = "tree-sitter reported syntax errors"

    module_sym = SymbolDef(
        name="<module>", kind="module", file=relpath, start_line=0, end_line=0
    )
    ex.symbols.append(module_sym)

    _collect_symbols(root, source, relpath, None, ex.symbols)
    _collect_imports(root, source, relpath, ex.imports)
    # A bare `import_module(...)` call only counts as the importlib loader
    # when the file actually binds that name from importlib — otherwise it
    # is some local function that happens to share the name.
    bare_loader_ok = any(
        i.module == "importlib" and i.imported_name == "import_module"
        for i in ex.imports
    )
    _collect_dynamic_imports(root, source, relpath, ex.imports, bare_loader_ok)
    _collect_calls(root, source, relpath, ex, module_sym)
    return ex


def _collect_symbols(node, src, relpath, current_class, out: list[SymbolDef]) -> None:
    for child in node.children:
        t = child.type
        if t == "class_definition":
            name_node = child.child_by_field_name("name")
            if name_node is None:
                continue
            cname = _text(name_node, src)
            out.append(
                SymbolDef(
                    name=cname,
                    kind="class",
                    file=relpath,
                    start_line=child.start_point[0] + 1,
                    end_line=child.end_point[0] + 1,
                )
            )
            body = child.child_by_field_name("body")
            if body is not None:
                _collect_symbols(body, src, relpath, cname, out)
        elif t == "function_definition":
            name_node = child.child_by_field_name("name")
            if name_node is None:
                continue
            fname = _text(name_node, src)
            params = child.child_by_field_name("parameters")
            sig = f"{fname}{_collapse(_text(params, src)) if params is not None else '()'}"
            out.append(
                SymbolDef(
                    name=fname,
                    kind="method" if current_class else "function",
                    file=relpath,
                    start_line=child.start_point[0] + 1,
                    end_line=child.end_point[0] + 1,
                    signature=sig[:160],
                    parent=current_class,
                )
            )
            body = child.child_by_field_name("body")
            if body is not None:
                # A function body resets the class context: a def nested
                # inside a method is a local function, not a method of the
                # enclosing class.
                _collect_symbols(body, src, relpath, None, out)
        elif t == "assignment":
            # `name = lambda ...:` is a function definition in effect.
            left = child.child_by_field_name("left")
            right = child.child_by_field_name("right")
            if (
                left is not None
                and left.type == "identifier"
                and right is not None
                and right.type == "lambda"
            ):
                lname = _text(left, src)
                params = right.child_by_field_name("parameters")
                sig = f"{lname}{_collapse(_text(params, src)) if params is not None else '()'}"
                out.append(
                    SymbolDef(
                        name=lname,
                        kind="method" if current_class else "function",
                        file=relpath,
                        start_line=child.start_point[0] + 1,
                        end_line=child.end_point[0] + 1,
                        signature=sig[:160],
                        parent=current_class,
                    )
                )
            _collect_symbols(child, src, relpath, current_class, out)
        else:
            # Covers decorated_definition, if/try/with blocks, etc.
            _collect_symbols(child, src, relpath, current_class, out)


def _collect_imports(node, src, relpath, out: list[ImportRec]) -> None:
    for child in node.children:
        if child.type == "import_statement":
            for name_node in child.children_by_field_name("name"):
                if name_node.type == "aliased_import":
                    mod = name_node.child_by_field_name("name")
                    alias = name_node.child_by_field_name("alias")
                    if mod is not None and alias is not None:
                        out.append(
                            ImportRec(
                                file=relpath,
                                module=_text(mod, src),
                                imported_name="",
                                local_name=_text(alias, src),
                            )
                        )
                elif name_node.type == "dotted_name":
                    module = _text(name_node, src)
                    out.append(
                        ImportRec(
                            file=relpath,
                            module=module,
                            imported_name="",
                            local_name=module.split(".")[0],
                        )
                    )
        elif child.type == "import_from_statement":
            module, level = "", 0
            mod_node = child.child_by_field_name("module_name")
            if mod_node is not None:
                if mod_node.type == "relative_import":
                    prefix = mod_node.children[0] if mod_node.children else None
                    if prefix is not None:
                        level = _text(prefix, src).count(".")
                    if len(mod_node.children) > 1:
                        module = _text(mod_node.children[-1], src)
                else:
                    module = _text(mod_node, src)
            for name_node in child.children_by_field_name("name"):
                if name_node.type == "aliased_import":
                    nm = name_node.child_by_field_name("name")
                    alias = name_node.child_by_field_name("alias")
                    if nm is not None and alias is not None:
                        out.append(
                            ImportRec(
                                file=relpath,
                                module=module,
                                imported_name=_text(nm, src),
                                local_name=_text(alias, src),
                                level=level,
                            )
                        )
                elif name_node.type == "wildcard_import":
                    out.append(
                        ImportRec(
                            file=relpath,
                            module=module,
                            imported_name="*",
                            local_name="*",
                            level=level,
                        )
                    )
                else:  # dotted_name / identifier
                    nm = _text(name_node, src)
                    out.append(
                        ImportRec(
                            file=relpath,
                            module=module,
                            imported_name=nm,
                            local_name=nm.split(".")[-1],
                            level=level,
                        )
                    )
        _collect_imports(child, src, relpath, out)


def _string_literal(node, src) -> str | None:
    """Value of a plain (non-interpolated) string literal node, else None."""
    if node is None or node.type != "string":
        return None
    parts = [c for c in node.children if c.type == "string_content"]
    others = [
        c
        for c in node.children
        if c.type not in ("string_content", "string_start", "string_end")
    ]
    if others or len(parts) != 1:
        return None  # f-string / interpolation / concatenation: not a literal
    return _text(parts[0], src)


def _dynamic_import_module(call_node, src, bare_loader_ok: bool = False) -> str | None:
    """Module name if `call_node` is importlib.import_module / __import__
    called with a string-literal first argument, else None."""
    if call_node.type != "call":
        return None
    fn = call_node.child_by_field_name("function")
    if fn is None:
        return None
    is_loader = False
    if fn.type == "identifier" and _text(fn, src) == "__import__":
        is_loader = True
    elif (
        fn.type == "identifier"
        and _text(fn, src) == "import_module"
        and bare_loader_ok
    ):
        is_loader = True
    elif fn.type == "attribute":
        attr = fn.child_by_field_name("attribute")
        obj = fn.child_by_field_name("object")
        if (
            attr is not None
            and obj is not None
            and obj.type == "identifier"
            and _text(attr, src) == "import_module"
            and _text(obj, src) == "importlib"
        ):
            is_loader = True
    if not is_loader:
        return None
    args = call_node.child_by_field_name("arguments")
    if args is None:
        return None
    for a in args.children:
        if a.type in ("(", ")", ","):
            continue
        if a.type == "keyword_argument":
            return None  # first positional arg absent; name= kwarg not handled
        return _string_literal(a, src)
    return None


def _collect_dynamic_imports(node, src, relpath, out: list[ImportRec], bare_loader_ok: bool = False) -> None:
    """Extract bindings from importlib.import_module("...") / __import__("...")
    with a string-literal target.

    `name = importlib.import_module("pkg.mod")` binds `name` as a module
    object (imported_name ""), which the resolver treats like a plain module
    import. Unbound calls are recorded as side-effect imports, deduped per
    module. Non-literal targets (variables, f-strings) are skipped.
    """
    seen_side_effect: set[str] = set()

    def walk(n) -> None:
        if n.type == "call":
            module = _dynamic_import_module(n, src, bare_loader_ok)
            if module is not None:
                local = ""
                parent = n.parent
                if parent is not None and parent.type == "assignment":
                    right = parent.child_by_field_name("right")
                    left = parent.child_by_field_name("left")
                    if (
                        right is not None
                        and right.id == n.id
                        and left is not None
                        and left.type == "identifier"
                    ):
                        local = _text(left, src)
                if local:
                    out.append(
                        ImportRec(
                            file=relpath, module=module, imported_name="", local_name=local
                        )
                    )
                elif module not in seen_side_effect:
                    seen_side_effect.add(module)
                    out.append(
                        ImportRec(file=relpath, module=module, imported_name="", local_name="")
                    )
        for c in n.children:
            walk(c)

    walk(node)


def _collect_calls(node, src, relpath, ex: FileExtraction, module_sym) -> None:
    for child in node.children:
        if child.type == "call":
            fn = child.child_by_field_name("function")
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
    if fn.type == "attribute":
        written = _collapse(_text(fn, src))
        attr_node = fn.child_by_field_name("attribute")
        attr = _text(attr_node, src) if attr_node is not None else ""
        obj = fn.child_by_field_name("object")
        base = _text(obj, src) if obj is not None and obj.type == "identifier" else (
            _collapse(_text(obj, src))[:80] if obj is not None else ""
        )
        return written, base, attr, False
    # Calls on subscripts, call results, lambdas, etc.
    written = _collapse(_text(fn, src))[:80]
    return written, written, None, False
