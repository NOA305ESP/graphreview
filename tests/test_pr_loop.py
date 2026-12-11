"""GitHub PR loop: ref parsing, comment formatting, post/update cycle.

The GitHub API is faked at the urllib layer — no network, no token.
"""

import io
import json

import pytest

from graphreview import cli
from graphreview.github import pr as pr_mod
from graphreview.indexer import index_repository

SRC = '''\
def helper():
    return 1


def main():
    return helper()
'''

DIFF = """\
--- a/mod.py
+++ b/mod.py
@@ -5,2 +5,2 @@
 def main():
-    return helper()
+    return helper() + 1
"""

META = {
    "title": "Tweak main",
    "html_url": "https://github.com/acme/widgets/pull/7",
    "base": {"sha": "a" * 40},
    "head": {"sha": "b" * 40},
}


class FakeResp(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeGitHub:
    def __init__(self):
        self.comments = []
        self.posts = []
        self.patches = []

    def urlopen(self, req, timeout=None):
        url, method = req.full_url, req.method
        accept = req.get_header("Accept") or ""
        if url.endswith("/pulls/7") and "diff" in accept:
            return FakeResp(DIFF.encode())
        if url.endswith("/pulls/7"):
            return FakeResp(json.dumps(META).encode())
        if "/issues/7/comments" in url and method == "GET":
            return FakeResp(json.dumps(self.comments).encode())
        if "/issues/7/comments" in url and method == "POST":
            body = json.loads(req.data.decode())
            self.posts.append(body)
            self.comments = [{"id": 99, "body": body["body"]}]
            return FakeResp(json.dumps(
                {"html_url": "https://github.com/acme/widgets/pull/7#issuecomment-1"}
            ).encode())
        if "/issues/comments/99" in url and method == "PATCH":
            body = json.loads(req.data.decode())
            self.patches.append(body)
            self.comments = [{"id": 99, "body": body["body"]}]
            return FakeResp(json.dumps(
                {"html_url": "https://github.com/acme/widgets/pull/7#issuecomment-1"}
            ).encode())
        raise AssertionError(f"unexpected request: {method} {url}")


def test_parse_pr_ref_forms():
    assert pr_mod.parse_pr_ref("https://github.com/acme/widgets/pull/7") == ("acme", "widgets", 7)
    assert pr_mod.parse_pr_ref("acme/widgets#7") == ("acme", "widgets", 7)
    assert pr_mod.parse_pr_ref("acme/widgets/7") == ("acme", "widgets", 7)
    with pytest.raises(ValueError):
        pr_mod.parse_pr_ref("not a pr")


def test_review_pr_posts_once_then_updates(tmp_path, monkeypatch):
    repo = tmp_path / "widgets"
    repo.mkdir()
    (repo / "mod.py").write_text(SRC)
    db = str(tmp_path / "g.db")
    index_repository(str(repo), db)

    fake = FakeGitHub()
    monkeypatch.setattr("urllib.request.urlopen", fake.urlopen)
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")

    rc = cli.main(["--db", db, "review-pr", "acme/widgets#7", "--backend", "mock"])
    assert rc == 0
    assert len(fake.posts) == 1 and not fake.patches
    body = fake.posts[0]["body"]
    assert body.startswith("<!-- graphreview -->")
    assert "verified finding" in body
    # The bogus frobnicate finding is not a verified finding; it may only
    # appear inside the dropped-by-verification details section.
    head, _, dropped_section = body.partition("<summary>")
    assert "frobnicate" not in head
    assert "frobnicate" in dropped_section

    rc = cli.main(["--db", db, "review-pr", "acme/widgets#7", "--backend", "mock"])
    assert rc == 0
    assert len(fake.posts) == 1 and len(fake.patches) == 1  # updated in place
