"""Unit tests for the unified-diff parser (graphreview.diffparse)."""

from graphreview.diffparse import parse_unified_diff

GIT_DIFF = """\
diff --git a/src/app.py b/src/app.py
--- a/src/app.py
+++ b/src/app.py
@@ -1,4 +1,4 @@
 import os
--- legacy comment line
+++ new comment line
 x = 1
"""


def test_deleted_line_starting_with_dashes_stays_a_body_line():
    files = parse_unified_diff(GIT_DIFF)
    assert len(files) == 1
    assert files[0].path == "src/app.py"
    lines = files[0].hunks[0].lines
    kinds = [(ln.kind, ln.text) for ln in lines]
    assert ("del", "-- legacy comment line") in kinds
    assert ("add", "++ new comment line") in kinds


def test_plain_diff_u_timestamps_are_stripped():
    text = (
        "--- src/util.py\t2026-01-01 10:00:00\n"
        "+++ src/util.py\t2026-01-01 10:00:01\n"
        "@@ -1,2 +1,2 @@\n"
        " a = 1\n"
        "-b = 2\n"
        "+b = 3\n"
    )
    files = parse_unified_diff(text)
    assert len(files) == 1
    assert files[0].path == "src/util.py"
    assert files[0].old_path == "src/util.py"


def test_deleted_file_uses_old_path():
    text = (
        "diff --git a/gone.py b/gone.py\n"
        "--- a/gone.py\n"
        "+++ /dev/null\n"
        "@@ -1,1 +0,0 @@\n"
        "-x = 1\n"
    )
    files = parse_unified_diff(text)
    assert len(files) == 1
    assert files[0].deleted is True
    assert files[0].path == "gone.py"


def test_hunk_line_numbers():
    files = parse_unified_diff(GIT_DIFF)
    hunk = files[0].hunks[0]
    assert hunk.touched_old_lines() == [2, 2]  # del line 2, add anchored at 2
    assert hunk.new_lines() == [1, 2, 3]
