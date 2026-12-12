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


BOT_LOGIN = "gr-bot"


class FakeGitHub:
    def __init__(self):
        self.comments = []
        self.posts = []
        self.patches = []
        self.base_sha = META["base"]["sha"]

    def urlopen(self, req, timeout=None):
        url, method = req.full_url, req.method
        accept = req.get_header("Accept") or ""
        if url.endswith("/user"):
            return FakeResp(json.dumps({"login": BOT_LOGIN}).encode())
        if url.endswith("/pulls/7") and "diff" in accept:
            return FakeResp(DIFF.encode())
        if url.endswith("/pulls/7"):
            meta = dict(META, base={"sha": self.base_sha})
            return FakeResp(json.dumps(meta).encode())
        if "/issues/7/comments" in url and method == "GET":
            page = 1
            if "page=" in url:
                page = int(url.rsplit("page=", 1)[1].split("&")[0])
            chunk = self.comments[(page - 1) * 100: page * 100]
            return FakeResp(json.dumps(chunk).encode())
        if "/issues/7/comments" in url and method == "POST":
            body = json.loads(req.data.decode())
            self.posts.append(body)
            self.comments = self.comments + [
                {
                    "id": 1000 + len(self.posts),
                    "body": body["body"],
                    "user": {"login": BOT_LOGIN},
                }
            ]
            return FakeResp(json.dumps(
                {"html_url": "https://github.com/acme/widgets/pull/7#issuecomment-1"}
            ).encode())
        if "/issues/comments/" in url and method == "PATCH":
            body = json.loads(req.data.decode())
            self.patches.append(body)
            cid = int(url.rsplit("/issues/comments/", 1)[1])
            self.comments = [
                dict(c, body=body["body"]) if c["id"] == cid else c
                for c in self.comments
            ]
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


def _indexed_repo(tmp_path):
    repo = tmp_path / "widgets"
    repo.mkdir()
    (repo / "mod.py").write_text(SRC)
    db = str(tmp_path / "g.db")
    index_repository(str(repo), db)
    return db


def test_spoofed_marker_comment_is_not_overwritten(tmp_path, monkeypatch):
    """A marker planted by another user must not be PATCHed (round-3 #1)."""
    db = _indexed_repo(tmp_path)
    fake = FakeGitHub()
    fake.comments = [
        {
            "id": 55,
            "body": "<!-- graphreview -->\n## GraphReview\nfake summary",
            "user": {"login": "mallory"},
        }
    ]
    monkeypatch.setattr("urllib.request.urlopen", fake.urlopen)
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")

    rc = cli.main(["--db", db, "review-pr", "acme/widgets#7", "--backend", "mock"])
    assert rc == 0
    assert len(fake.posts) == 1 and not fake.patches  # posted our own
    assert fake.comments[0]["user"]["login"] == "mallory"  # spoof untouched


def test_own_comment_found_beyond_first_page(tmp_path, monkeypatch):
    """The upsert scan paginates: our comment at #101 is updated (round-3 #2)."""
    db = _indexed_repo(tmp_path)
    fake = FakeGitHub()
    fake.comments = [
        {"id": i, "body": "discussion", "user": {"login": "dev"}}
        for i in range(1, 101)
    ] + [
        {
            "id": 101,
            "body": "<!-- graphreview -->\nold summary",
            "user": {"login": BOT_LOGIN},
        }
    ]
    monkeypatch.setattr("urllib.request.urlopen", fake.urlopen)
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")

    rc = cli.main(["--db", db, "review-pr", "acme/widgets#7", "--backend", "mock"])
    assert rc == 0
    assert len(fake.patches) == 1 and not fake.posts  # updated, no duplicate


def _git_repo(tmp_path):
    import shutil
    import subprocess

    if not shutil.which("git"):
        pytest.skip("git not available")
    repo = tmp_path / "widgets"
    repo.mkdir()
    (repo / "mod.py").write_text(SRC)
    env = {
        "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@t",
        "PATH": "/usr/bin:/bin:/usr/local/bin",
    }
    subprocess.run(["git", "init", "-q"], cwd=repo, env=env, check=True)
    subprocess.run(["git", "add", "."], cwd=repo, env=env, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, env=env, check=True)
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, env=env,
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    return repo, head


def test_index_records_git_commit(tmp_path):
    """Indexing a git checkout records HEAD in the meta (round-3 #3)."""
    from graphreview import graphstore

    repo, head = _git_repo(tmp_path)
    db = str(tmp_path / "g.db")
    index_repository(str(repo), db)
    conn = graphstore.connect(db)
    try:
        assert graphstore.stats(conn)["repo_commit"] == head
    finally:
        conn.close()


def test_stale_index_warns_and_matching_base_does_not(tmp_path, monkeypatch, capsys):
    repo, head = _git_repo(tmp_path)
    db = str(tmp_path / "g.db")
    index_repository(str(repo), db)

    fake = FakeGitHub()  # base_sha "aaa..." != head
    monkeypatch.setattr("urllib.request.urlopen", fake.urlopen)
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    rc = cli.main(["--db", db, "review-pr", "acme/widgets#7", "--backend", "mock"])
    assert rc == 0
    assert "STALE INDEX" in capsys.readouterr().err

    fake2 = FakeGitHub()
    fake2.base_sha = head  # index matches the PR base: no warning
    monkeypatch.setattr("urllib.request.urlopen", fake2.urlopen)
    rc = cli.main(["--db", db, "review-pr", "acme/widgets#7", "--backend", "mock"])
    assert rc == 0
    assert "STALE INDEX" not in capsys.readouterr().err
