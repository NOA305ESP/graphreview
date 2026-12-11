"""Verification: new-code grounding and evidence/location binding."""

import pytest

from graphreview import graphstore, query
from graphreview.indexer import index_repository
from graphreview.review.orchestrator import build_context_pack, verify_findings

SRC = '''\
def helper():
    return 1


def main():
    return helper()
'''

# Adds a brand-new function load_config (not in the pre-change index) and
# touches main's body.
DIFF = """\
--- a/mod.py
+++ b/mod.py
@@ -5,2 +5,6 @@
 def main():
-    return helper()
+    return helper() + 1
+
+
+def load_config():
+    return {}
"""


def _setup(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "mod.py").write_text(SRC)
    db = str(tmp_path / "g.db")
    index_repository(str(repo), db)
    conn = graphstore.connect(db)
    pack = build_context_pack(conn, str(repo), DIFF)
    return conn, pack


def test_finding_about_new_symbol_survives(tmp_path):
    conn, pack = _setup(tmp_path)
    assert "load_config" in pack["diff_symbols"]
    finding = {
        "file": "mod.py",
        "line": pack["diff_symbols"]["load_config"]["line"],
        "severity": "medium",
        "claim": "load_config returns a dict literal; callers may mutate shared state.",
        "evidence": "load_config",
    }
    kept, dropped = verify_findings(
        conn, [finding], pack["grounded_lines"],
        symbol_lines=pack["symbol_lines"], diff_symbols=pack["diff_symbols"],
    )
    assert kept == [finding], dropped


def test_real_symbol_with_unrelated_location_is_dropped(tmp_path):
    conn, pack = _setup(tmp_path)
    # 'helper' exists in the graph and the cited line is grounded (it is in
    # the diff) — but it is not associated with 'helper'.
    bad_line = pack["diff_symbols"]["load_config"]["line"]
    finding = {
        "file": "mod.py",
        "line": bad_line,
        "severity": "low",
        "claim": "helper is misused here.",
        "evidence": "helper",
    }
    kept, dropped = verify_findings(
        conn, [finding], pack["grounded_lines"],
        symbol_lines=pack["symbol_lines"], diff_symbols=pack["diff_symbols"],
    )
    assert kept == []
    assert "not associated" in dropped[0]["reason"]


def test_budget_validation(tmp_path):
    conn, _ = _setup(tmp_path)
    with pytest.raises(ValueError):
        build_context_pack(conn, ".", DIFF, budget=5)
    with pytest.raises(ValueError):
        build_context_pack(conn, ".", DIFF, hops=9)


MODULE_SRC = '''\
CONSTANT = 1


def helper():
    return CONSTANT


print(helper())
'''

MODULE_DIFF = """\
--- a/mod.py
+++ b/mod.py
@@ -1,1 +1,1 @@
-CONSTANT = 1
+CONSTANT = 2
"""


def test_module_change_pack_has_neighbourhood_no_empty_definition(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "mod.py").write_text(MODULE_SRC)
    db = str(tmp_path / "g.db")
    index_repository(str(repo), db)
    conn = graphstore.connect(db)
    pack = build_context_pack(conn, str(repo), MODULE_DIFF)
    texts = [it["text"] for it in pack["items"]]
    # No degenerate "<module> at mod.py:0-0" definition item...
    assert not any("0-0" in t and "Changed symbol" in t for t in texts), texts
    # ...but the module's callees (the top-level call to helper) are in.
    assert any("Callee:" in t and "helper" in t for t in texts), texts


def test_diff_defined_symbols_are_scoped_to_their_own_hunk(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "mod.py").write_text("x = 1\n" * 30)
    db = str(tmp_path / "g.db")
    index_repository(str(repo), db)
    conn = graphstore.connect(db)
    diff = (
        "--- a/mod.py\n+++ b/mod.py\n"
        "@@ -1,2 +1,5 @@\n x = 1\n x = 1\n+\n+def foo():\n+    return 1\n"
        "@@ -28,3 +31,6 @@\n x = 1\n x = 1\n x = 1\n+\n+def bar():\n+    return 2\n"
    )
    pack = build_context_pack(conn, str(repo), diff)
    assert "foo" in pack["diff_symbols"] and "bar" in pack["diff_symbols"]
    bar_line = pack["diff_symbols"]["bar"]["line"]
    finding = {
        "file": "mod.py", "line": bar_line, "severity": "low",
        "claim": "foo does something questionable here.",
        "evidence": "foo",
    }
    kept, dropped = verify_findings(
        conn, [finding], pack["grounded_lines"],
        symbol_lines=pack["symbol_lines"], diff_symbols=pack["diff_symbols"],
    )
    assert kept == []
    assert "not associated" in dropped[0]["reason"]
