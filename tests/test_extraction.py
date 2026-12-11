"""Extraction/resolution nits: nested defs, lambdas, dynamic imports,
export *, tsconfig paths."""

from graphreview import graphstore
from graphreview.indexer import index_repository


def _index(tmp_path, files: dict[str, str]):
    repo = tmp_path / "repo"
    repo.mkdir()
    for rel, content in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    db = str(tmp_path / "g.db")
    index_repository(str(repo), db)
    return graphstore.connect(db)


def _symbols(conn):
    return {
        (r["qualified_name"], r["kind"])
        for r in conn.execute("SELECT qualified_name, kind FROM symbols")
    }


def test_nested_function_is_not_a_class_method(tmp_path):
    conn = _index(tmp_path, {
        "a.py": (
            "class Outer:\n"
            "    def method(self):\n"
            "        def inner():\n"
            "            return 1\n"
            "        return inner()\n"
        )
    })
    syms = _symbols(conn)
    assert ("Outer.method", "method") in syms
    assert ("inner", "function") in syms
    assert ("Outer.inner", "method") not in syms


def test_lambda_assignment_is_a_symbol(tmp_path):
    conn = _index(tmp_path, {
        "a.py": "handler = lambda x: x + 1\n\n\ndef main():\n    return handler(1)\n"
    })
    syms = _symbols(conn)
    assert ("handler", "function") in syms
    callers = graphstore.callers(conn, "handler")
    assert any(c["caller"] == "main" for c in callers)


def test_bare_import_module_needs_importlib_binding(tmp_path):
    conn = _index(tmp_path, {
        "a.py": (
            "def import_module(name):\n"
            "    return None\n\n\n"
            "x = import_module('os')\n"
        ),
        "b.py": (
            "from importlib import import_module\n\n\n"
            "y = import_module('json')\n"
        ),
    })
    rows = {
        (r["file"], r["module"])
        for r in conn.execute(
            "SELECT f.path AS file, i.module FROM imports i"
            " JOIN files f ON f.id = i.file_id"
        )
    }
    assert ("b.py", "json") in rows
    assert ("a.py", "os") not in rows


def test_export_star_barrel_resolution(tmp_path):
    conn = _index(tmp_path, {
        "impl.ts": "export function foo(): number { return 1; }\n",
        "barrel.ts": "export * from './impl';\n",
        "app.ts": "import { foo } from './barrel';\nexport const y = foo();\n",
    })
    callers = graphstore.callers(conn, "foo")
    assert any(c["confidence"] == "import" for c in callers), callers


def test_tsconfig_paths_alias(tmp_path):
    conn = _index(tmp_path, {
        "tsconfig.json": (
            '{\n  // monorepo aliases\n'
            '  "compilerOptions": {\n'
            '    "baseUrl": ".",\n'
            '    "paths": { "@repo/*": ["packages/*"] }\n'
            "  }\n}\n"
        ),
        "packages/ui/index.ts": "export function widget(): number { return 7; }\n",
        "src/app.ts": "import { widget } from '@repo/ui';\nexport const z = widget();\n",
    })
    callers = graphstore.callers(conn, "widget")
    assert any(c["confidence"] == "import" for c in callers), callers


def test_jsonc_string_with_slashes_survives(tmp_path):
    from graphreview.indexer.resolve import load_tsconfig_aliases

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "tsconfig.json").write_text(
        '{\n'
        '  "homepage": "https://example.com//docs",\n'
        '  "compilerOptions": {\n'
        '    "baseUrl": ".",\n'
        '    "paths": { "@app/*": ["src/*"] }\n'
        "  }\n}\n"
    )
    aliases = load_tsconfig_aliases(str(repo), {"tsconfig.json"})
    assert ("@app/*", ["src/*"]) in aliases, aliases
