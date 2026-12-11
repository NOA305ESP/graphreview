"""Minimal unified-diff parser.

Produces, per file, the list of hunks with per-line old/new line numbers so
callers can map a change onto indexed symbols (whose line ranges are in
pre-change, i.e. old-side, coordinates).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


@dataclass
class DiffLine:
    kind: str  # "context" | "add" | "del"
    text: str
    old_lineno: int | None  # None for added lines
    new_lineno: int | None  # None for deleted lines


@dataclass
class Hunk:
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    lines: list[DiffLine] = field(default_factory=list)

    def touched_old_lines(self) -> list[int]:
        """Old-side line numbers this hunk changes.

        Deleted lines contribute their own old number. Added lines have no
        old number; they anchor to the preceding old line in the hunk (or
        the hunk's first old line when the hunk starts with an insertion),
        which is the line whose enclosing symbol the insertion belongs to.
        """
        touched: list[int] = []
        anchor = self.old_start
        for ln in self.lines:
            if ln.kind == "del":
                touched.append(ln.old_lineno)
                anchor = ln.old_lineno
            elif ln.kind == "add":
                touched.append(anchor)
            else:  # context
                anchor = ln.old_lineno
        return touched

    def new_lines(self) -> list[int]:
        """All new-side line numbers present in the hunk (context + added)."""
        return [ln.new_lineno for ln in self.lines if ln.new_lineno is not None]


@dataclass
class FileDiff:
    path: str  # repo-relative path (new side; old side for deletions)
    old_path: str | None = None
    deleted: bool = False
    hunks: list[Hunk] = field(default_factory=list)

    def touched_old_lines(self) -> list[int]:
        out: list[int] = []
        for h in self.hunks:
            out.extend(h.touched_old_lines())
        return out


def _strip_prefix(p: str) -> str:
    p = p.strip()
    # Plain `diff -u` headers append a tab + timestamp: `--- path\t2026-01-01`.
    p = p.split("\t")[0].strip()
    if p.startswith('"') and p.endswith('"'):
        p = p[1:-1]
    if p[:2] in ("a/", "b/"):
        p = p[2:]
    return p


def parse_unified_diff(text: str) -> list[FileDiff]:
    """Parse unified diff text into FileDiff records.

    Handles git-style diffs (``diff --git`` headers, ``---``/``+++`` lines)
    and plain ``diff -u`` output. Binary files and pure renames produce a
    FileDiff with no hunks.
    """
    files: list[FileDiff] = []
    current: FileDiff | None = None
    hunk: Hunk | None = None
    old_left = new_left = 0

    def flush_hunk():
        nonlocal hunk
        if current is not None and hunk is not None:
            current.hunks.append(hunk)
        hunk = None

    for raw in text.splitlines():
        # Inside an active hunk (line counts not yet exhausted), every line
        # is a body line — even one starting with "--- " or "+++ " (a deleted
        # line whose content begins "-- ", an added line beginning "++ ").
        # Header patterns are only recognised between hunks.
        if hunk is not None and (old_left > 0 or new_left > 0):
            if raw.startswith("\\"):
                continue  # "\ No newline at end of file"
            tag = raw[:1]
            body = raw[1:] if tag in (" ", "+", "-") else raw
            if tag == "-":
                hunk.lines.append(
                    DiffLine("del", body, hunk.old_start + (hunk.old_count - old_left), None)
                )
                old_left -= 1
            elif tag == "+":
                hunk.lines.append(
                    DiffLine("add", body, None, hunk.new_start + (hunk.new_count - new_left))
                )
                new_left -= 1
            else:
                hunk.lines.append(
                    DiffLine(
                        "context",
                        body,
                        hunk.old_start + (hunk.old_count - old_left),
                        hunk.new_start + (hunk.new_count - new_left),
                    )
                )
                old_left -= 1
                new_left -= 1
            if old_left <= 0 and new_left <= 0:
                flush_hunk()
            continue
        if raw.startswith("diff --git "):
            flush_hunk()
            parts = raw.split()
            path = _strip_prefix(parts[3]) if len(parts) >= 4 else ""
            current = FileDiff(path=path, old_path=_strip_prefix(parts[2]) if len(parts) >= 4 else None)
            files.append(current)
            continue
        if raw.startswith("--- "):
            if current is None or current.hunks:
                flush_hunk()
                current = FileDiff(path="")
                files.append(current)
            current.old_path = None if raw[4:].strip() == "/dev/null" else _strip_prefix(raw[4:])
            continue
        if raw.startswith("+++ "):
            if current is None:
                current = FileDiff(path="")
                files.append(current)
            newp = raw[4:].strip()
            if newp == "/dev/null":
                current.deleted = True
                current.path = current.old_path or ""
            else:
                current.path = _strip_prefix(newp)
            continue
        m = _HUNK_RE.match(raw)
        if m and current is not None:
            flush_hunk()
            hunk = Hunk(
                old_start=int(m.group(1)),
                old_count=int(m.group(2) or 1),
                new_start=int(m.group(3)),
                new_count=int(m.group(4) or 1),
            )
            old_left, new_left = hunk.old_count, hunk.new_count
            continue
        # Any other header line (index, rename, Binary files, ...) is ignored.
    flush_hunk()
    # Drop placeholder records created for stray --- lines with no path/hunks.
    return [f for f in files if f.path or f.hunks]
