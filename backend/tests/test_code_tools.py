"""Code-fixing tools: repo read, staged fix, PR on a new branch, shell gating.

GitHub is faked at the HTTP boundary with httpx.MockTransport (no live calls).
Local mode runs against a real temporary git checkout. The tools and the API
execute for real against the test DB.
"""
import json
import subprocess

import httpx
import pytest
from sqlalchemy import select

from app.agents import codebase


# ---------------- path safety ----------------

@pytest.mark.parametrize("bad", ["../secret", "/etc/passwd", "a/../../x", ".env", "sub/.git/config", ""])
def test_safe_relpath_rejects_escapes_and_protected(bad):
    with pytest.raises(codebase.CodeError):
        codebase.safe_relpath("", bad)


def test_safe_relpath_normalizes():
    assert codebase.safe_relpath("", "./frontend//app.js") == "frontend/app.js"


# ---------------- GitHub backend (fake HTTP) ----------------

class FakeGitHub:
    """Minimal GitHub Git Data + Pulls API, enough for one PR."""

    def __init__(self):
        self.calls = []
        self.base_sha = "base-commit"
        self.created_pr = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append((request.method, path))
        if path == "/repos/o/r/git/ref/heads/main":
            return httpx.Response(200, json={"object": {"sha": self.base_sha}})
        if path == f"/repos/o/r/git/commits/{self.base_sha}":
            return httpx.Response(200, json={"tree": {"sha": "base-tree"}})
        if path == "/repos/o/r/git/refs":
            return httpx.Response(201, json={"ref": "refs/heads/agent/x"})
        if path == "/repos/o/r/git/blobs":
            return httpx.Response(201, json={"sha": "blob-1"})
        if path == "/repos/o/r/git/trees":
            return httpx.Response(201, json={"sha": "new-tree"})
        if path == "/repos/o/r/git/commits":
            return httpx.Response(201, json={"sha": "new-commit"})
        if path.startswith("/repos/o/r/git/refs/heads/"):
            return httpx.Response(200, json={"object": {"sha": "new-commit"}})
        if path == "/repos/o/r/pulls":
            body = json.loads(request.content)
            self.created_pr = body
            return httpx.Response(201, json={"html_url": "https://github.com/o/r/pull/7", "number": 7})
        return httpx.Response(404, json={"message": "not found"})


async def test_github_open_pr_never_uses_base_branch():
    fake = FakeGitHub()
    client = httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))
    policy = codebase.CodePolicy(mode="github", repo="o/r", base_branch="main", github_token="tok")
    branch = codebase.AgentBranch(name="agent/fixer-abc123", files={"frontend/app.js": "fixed"})
    result = await codebase.open_fix_pr(policy, branch, "Fix login", "what/why", client=client)
    assert result["pr_url"] == "https://github.com/o/r/pull/7"
    assert fake.created_pr["head"] == "agent/fixer-abc123"
    assert fake.created_pr["base"] == "main"
    # The branch ref was created from the base commit and updated, never main.
    assert ("POST", "/repos/o/r/git/refs") in fake.calls
    assert ("PATCH", "/repos/o/r/git/refs/heads/agent/fixer-abc123") in fake.calls
    assert not any(m == "PATCH" and p.endswith("/main") for m, p in fake.calls)


async def test_github_open_pr_refuses_base_branch():
    policy = codebase.CodePolicy(mode="github", repo="o/r", base_branch="main", github_token="tok")
    branch = codebase.AgentBranch(name="main", files={"a.py": "x"})
    with pytest.raises(codebase.CodeError):
        await codebase.open_fix_pr(policy, branch, "t", "b")


async def test_github_open_pr_refuses_empty_changes():
    policy = codebase.CodePolicy(mode="github", repo="o/r", base_branch="main", github_token="tok")
    with pytest.raises(codebase.CodeError):
        await codebase.open_fix_pr(policy, codebase.AgentBranch(name="agent/x"), "t", "b")


def test_public_policy_hides_token():
    policy = codebase.CodePolicy(mode="github", repo="o/r", github_token="secret-token")
    data = codebase.public_policy(policy)
    assert "secret-token" not in json.dumps(data)
    assert data["github_connected"] is True


# ---------------- local backend (real temp git repo) ----------------

def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def local_repo(tmp_path):
    _git(tmp_path, "init", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@t.t")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "app.js").write_text("console.log('bug')\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "init")
    return tmp_path


async def test_local_read_and_search(local_repo):
    repo = codebase.LocalRepo(str(local_repo), "main")
    assert "bug" in await repo.read_file("app.js")
    hits = await repo.search("bug")
    assert hits and hits[0]["path"] == "app.js"
    names = [f["path"] for f in await repo.list_files()]
    assert "app.js" in names


async def test_local_read_rejects_escape(local_repo):
    repo = codebase.LocalRepo(str(local_repo), "main")
    with pytest.raises(codebase.CodeError):
        await repo.read_file("../outside.txt")


async def test_local_commit_lands_on_new_branch_not_main(local_repo):
    policy = codebase.CodePolicy(mode="local", local_path=str(local_repo), base_branch="main")
    branch = codebase.AgentBranch(name="agent/fixer-1", files={"app.js": "console.log('fixed')\n"})
    result = await codebase.open_fix_pr(policy, branch, "Fix bug", "body")
    assert result["branch"] == "agent/fixer-1"
    current = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=local_repo, capture_output=True, text=True
    ).stdout.strip()
    assert current == "agent/fixer-1"
    assert (local_repo / "app.js").read_text(encoding="utf-8") == "console.log('fixed')\n"
    main_content = subprocess.run(
        ["git", "show", "main:app.js"], cwd=local_repo, capture_output=True, text=True
    ).stdout
    assert "bug" in main_content  # main was not changed


async def test_local_commit_refuses_base_branch(local_repo):
    policy = codebase.CodePolicy(mode="local", local_path=str(local_repo), base_branch="main")
    with pytest.raises(codebase.CodeError):
        await codebase.open_fix_pr(policy, codebase.AgentBranch(name="main", files={"a": "b"}), "t", "b")


# ---------------- shell gating ----------------

async def test_shell_refused_when_not_allowed(local_repo):
    policy = codebase.CodePolicy(mode="local", local_path=str(local_repo), allow_shell=False)
    with pytest.raises(codebase.CodeError):
        await codebase.run_shell(policy, "echo hi")


async def test_shell_refused_outside_local_mode(local_repo):
    policy = codebase.CodePolicy(mode="github", local_path=str(local_repo), allow_shell=True)
    with pytest.raises(codebase.CodeError):
        await codebase.run_shell(policy, "echo hi")


async def test_shell_runs_when_allowed(local_repo):
    policy = codebase.CodePolicy(mode="local", local_path=str(local_repo), allow_shell=True)
    out = await codebase.run_shell(policy, "git rev-parse --abbrev-ref HEAD")
    assert out["exit_code"] == 0
    assert "main" in out["output"]


# ---------------- settings API ----------------

async def _ws(client):
    r = await client.post("/api/v1/workspaces", json={"name": "Frontend"})
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def test_code_settings_roundtrip(client):
    ws = await _ws(client)
    r = await client.put(
        f"/api/v1/workspaces/{ws}/code-settings",
        json={"code_mode": "github", "code_repo": "skareef47/without-masocuts-and-integrations"},
    )
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["mode"] == "github"
    assert data["repo"] == "skareef47/without-masocuts-and-integrations"
    assert "github_connected" in data

    r = await client.get(f"/api/v1/workspaces/{ws}/code-settings")
    assert r.status_code == 200
    assert r.json()["repo"] == "skareef47/without-masocuts-and-integrations"


async def test_code_settings_validates(client):
    ws = await _ws(client)
    r = await client.put(f"/api/v1/workspaces/{ws}/code-settings", json={"code_repo": "not-a-repo"})
    assert r.status_code == 400
    r = await client.put(f"/api/v1/workspaces/{ws}/code-settings", json={"code_mode": "bogus"})
    assert r.status_code == 400
    r = await client.put(f"/api/v1/workspaces/{ws}/code-settings", json={"code_mode": "local"})
    assert r.status_code == 400  # no local path yet
    r = await client.put(f"/api/v1/workspaces/{ws}/code-settings", json={"allow_shell": True})
    assert r.status_code == 400  # shell only in local mode
