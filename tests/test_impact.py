"""Impact mapping: innermost symbol per line; top-level -> module symbol."""

from graphreview import graphstore, query
from graphreview.indexer import index_repository

SRC = '''\
CONSTANT = 1


def helper():
    return CONSTANT


class Service:
    def method(self):
        return helper()

    def other(self):
        return 2
'''


def _setup(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "mod.py").write_text(SRC)
    db = str(tmp_path / "g.db")
    index_repository(str(repo), db)
    return graphstore.connect(db)


def _diff(old_start, old_count, new_count, body):
    return (
        "--- a/mod.py\n+++ b/mod.py\n"
        f"@@ -{old_start},{old_count} +{old_start},{new_count} @@\n" + body
    )


def test_method_edit_marks_method_not_class(tmp_path):
    conn = _setup(tmp_path)
    # Line 9 is `return helper()` inside Service.method (lines 8-10 in file:
    # 1 CONSTANT, 4-5 helper, 8 class, 9-10 method... computed from SRC).
    lines = SRC.splitlines()
    method_line = next(i + 1 for i, ln in enumerate(lines) if "return helper()" in ln)
    diff = _diff(method_line, 1, 1, "-        return helper()\n+        return helper() + 1\n")
    result = query.impact(conn, diff)
    names = {s["qualified_name"] for s in result["changed_symbols"]}
    assert names == {"Service.method"}


def test_top_level_change_maps_to_module(tmp_path):
    conn = _setup(tmp_path)
    diff = _diff(1, 1, 1, "-CONSTANT = 1\n+CONSTANT = 2\n")
    result = query.impact(conn, diff)
    names = {s["qualified_name"] for s in result["changed_symbols"]}
    assert "<module>" in names or any(s["kind"] == "module" for s in result["changed_symbols"])
