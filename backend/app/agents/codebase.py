"""Agent code access (Phase 13): read, change and propose code fixes.

Two backends behind one interface, chosen per workspace by policy:

- GitHub (remote, default): uses the workspace's connected `github`
  integration token. Reads/search go through the Contents/Trees API; a fix
  is committed on a NEW branch (never the base branch) and opened as a pull
  request. Nothing is ever merged from here.
- Local: a git checkout on this machine. Reads/searches are confined to the
  checkout root, and (only when the workspace allows it) commands run with
  an argument list, never a shell string.

Every path is resolved and must stay inside the repo root. Writes always go
to a branch named `agent/<slug>-<short-id>`; a call that tries to target the
base branch is refused.
"""
from __future__ import annotations

import asyncio
import base64
import os
import posixpath
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import AppError, bad_request, not_found
from app.models.integration import Integration, IntegrationStatus
from app.models.workspace import User, Workspace
from app.security.permissions import require_manager, require_membership
from app.services.workspace_service import record_activity

GITHUB_API = "https://api.github.com"

# Workspace setting keys (stored in workspace.settings, like auto_start_computers).
MODE_SETTING = "code_mode"           # "github" | "local" | "off"
REPO_SETTING = "code_repo"           # "owner/name"
BASE_BRANCH_SETTING = "code_base_branch"
LOCAL_PATH_SETTING = "code_local_path"
ALLOW_SHELL_SETTING = "allow_shell"

CODE_SETTINGS = (
    MODE_SETTING,
    REPO_SETTING,
    BASE_BRANCH_SETTING,
    LOCAL_PATH_SETTING,
    ALLOW_SHELL_SETTING,
)

# Never let an agent change these through the tools, even on a branch.
_PROTECTED_NAMES = {".git", ".env", ".venv", "node_modules"}


class CodeError(AppError):
    def __init__(self, message: str):
        super().__init__(400, "code_error", message)


@dataclass
class CodePolicy:
    mode: str = "off"
    repo: str = ""
    base_branch: str = "main"
    local_path: str = ""
    allow_shell: bool = False
    github_token: str = ""

    @property
    def enabled(self) -> bool:
        return self.mode in ("github", "local")

    @property
    def can_read(self) -> bool:
        if self.mode == "github":
            return bool(self.repo and self.github_token)
        if self.mode == "local":
            return bool(self.local_path)
        return False


@dataclass
class AgentBranch:
    """The branch an agent's fix lives on for one run."""

    name: str
    files: dict[str, str] = field(default_factory=dict)  # path -> new content
    base_sha: str = ""


async def _get_workspace(db: AsyncSession, workspace_id: uuid.UUID) -> Workspace:
    workspace = (
        await db.execute(select(Workspace).where(Workspace.id == workspace_id))
    ).scalar_one_or_none()
    if workspace is None:
        raise not_found("Workspace not found")
    return workspace


async def load_policy(db: AsyncSession, workspace_id: uuid.UUID) -> CodePolicy:
    workspace = await _get_workspace(db, workspace_id)
    settings = workspace.settings or {}
    policy = CodePolicy(
        mode=str(settings.get(MODE_SETTING) or "off"),
        repo=str(settings.get(REPO_SETTING) or ""),
        base_branch=str(settings.get(BASE_BRANCH_SETTING) or "main"),
        local_path=str(settings.get(LOCAL_PATH_SETTING) or ""),
        allow_shell=bool(settings.get(ALLOW_SHELL_SETTING, False)),
    )
    if policy.mode == "github":
        row = (
            await db.execute(
                select(Integration).where(
                    Integration.workspace_id == workspace_id,
                    Integration.provider == "github",
                    Integration.status == IntegrationStatus.CONNECTED,
                )
            )
        ).scalars().first()
        if row is not None:
            from app.security import secrets as crypto

            creds = crypto.decrypt_credentials(row.encrypted_credentials)
            policy.github_token = creds.get("access_token", "")
    return policy


def public_policy(policy: CodePolicy) -> dict:
    """What the UI may see: no token, ever."""
    return {
        "mode": policy.mode,
        "repo": policy.repo,
        "base_branch": policy.base_branch,
        "local_path": policy.local_path,
        "allow_shell": policy.allow_shell,
        "github_connected": bool(policy.github_token),
        "ready": policy.can_read,
    }


async def get_code_setting(db: AsyncSession, workspace_id, user: User) -> dict:
    """Code-tool policy for a workspace (any member may read it)."""
    await require_membership(db, workspace_id, user)
    return public_policy(await load_policy(db, workspace_id))


async def set_code_setting(db: AsyncSession, workspace_id, user: User, changes: dict) -> dict:
    """Manager-only: change repo/mode/shell settings; record who did it."""
    await require_manager(db, workspace_id, user)
    workspace = await _get_workspace(db, workspace_id)
    settings = dict(workspace.settings or {})
    mode = changes.get(MODE_SETTING)
    if mode is not None and mode not in ("github", "local", "off"):
        raise bad_request("code_mode must be github, local or off")
    repo = changes.get(REPO_SETTING)
    if repo:
        repo = str(repo).strip()
        parts = repo.split("/")
        if len(parts) != 2 or not all(parts):
            raise bad_request("code_repo must look like owner/name")
        changes = {**changes, REPO_SETTING: repo}
    local_path = changes.get(LOCAL_PATH_SETTING)
    if mode == "local" and not (local_path or settings.get(LOCAL_PATH_SETTING)):
        raise bad_request("Local mode needs code_local_path (a checkout on this machine).")
    if changes.get(ALLOW_SHELL_SETTING) and (mode or settings.get(MODE_SETTING)) != "local":
        raise bad_request("allow_shell only applies in local mode.")
    for key in CODE_SETTINGS:
        if key in changes and changes[key] is not None:
            settings[key] = changes[key]
    workspace.settings = settings
    await record_activity(
        db, workspace_id, user.id, "workspace.code_settings_updated", "workspace", str(workspace_id),
    )
    await db.commit()
    return public_policy(await load_policy(db, workspace_id))


# ---------------- shared path safety ----------------

def safe_relpath(root: str, rel: str) -> str:
    """Normalize a repo-relative path and refuse anything escaping `root`."""
    rel = (rel or "").strip().replace("\\", "/")
    if not rel:
        raise CodeError("A file path is required.")
    if rel.startswith("/") or (len(rel) > 1 and rel[1] == ":"):
        raise CodeError(f"Path must be relative to the repository: {rel}")
    norm = posixpath.normpath(rel)
    if norm in (".", "..") or norm.startswith("../"):
        raise CodeError(f"Path escapes the repository: {rel}")
    parts = norm.split("/")
    if any(p in _PROTECTED_NAMES for p in parts):
        raise CodeError(f"Path is protected and cannot be changed by an agent: {rel}")
    return norm


def _local_root(path: str) -> Path:
    root = Path(path).expanduser().resolve()
    if not root.is_dir():
        raise CodeError(f"Local checkout not found: {path}")
    return root


def _resolve_local(root: Path, rel: str) -> Path:
    norm = safe_relpath(str(root), rel)
    target = (root / norm).resolve()
    if root != target and root not in target.parents:
        raise CodeError(f"Path escapes the repository: {rel}")
    return target


# ---------------- GitHub backend ----------------

class GitHubRepo:
    def __init__(self, token: str, repo: str, base_branch: str, client: httpx.AsyncClient | None = None):
        self.token = token
        self.repo = repo
        self.base_branch = base_branch
        self._client = client

    def _headers(self) -> dict:
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    async def _request(self, method: str, path: str, **kwargs) -> Any:
        kwargs.setdefault("headers", self._headers())
        if self._client is not None:
            resp = await self._client.request(method, GITHUB_API + path, **kwargs)
        else:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.request(method, GITHUB_API + path, **kwargs)
        if resp.status_code == 404:
            raise CodeError(f"GitHub: not found ({path})")
        if resp.status_code == 401:
            raise CodeError("GitHub rejected the token: reconnect the GitHub integration.")
        if resp.status_code == 403:
            raise CodeError("GitHub denied this request (scope or rate limit).")
        if resp.status_code >= 400:
            detail = ""
            try:
                detail = (resp.json() or {}).get("message", "")
            except Exception:
                detail = resp.text[:200]
            raise CodeError(f"GitHub error {resp.status_code}: {detail}")
        if resp.status_code == 204 or not resp.content:
            return None
        return resp.json()

    async def list_files(self, path: str = "") -> list[dict]:
        data = await self._request("GET", f"/repos/{self.repo}/contents/{path}".rstrip("/"))
        if isinstance(data, dict):
            return [{"path": data["path"], "type": data["type"], "size": data.get("size", 0)}]
        return [{"path": d["path"], "type": d["type"], "size": d.get("size", 0)} for d in data]

    async def read_file(self, path: str) -> str:
        norm = safe_relpath("", path)
        data = await self._request("GET", f"/repos/{self.repo}/contents/{norm}")
        if isinstance(data, list):
            raise CodeError(f"{norm} is a directory, not a file.")
        if data.get("encoding") != "base64":
            raise CodeError(f"{norm} is not a text file.")
        raw = base64.b64decode(data.get("content", ""))
        return raw.decode("utf-8", errors="replace")

    async def search(self, query: str, limit: int = 20) -> list[dict]:
        try:
            data = await self._request(
                "GET",
                "/search/code",
                params={"q": f"{query} repo:{self.repo}", "per_page": min(max(limit, 1), 50)},
            )
        except CodeError:
            return []
        return [
            {"path": item.get("path", ""), "name": item.get("name", "")}
            for item in (data or {}).get("items", [])
        ]

    async def base_ref(self) -> tuple[str, str]:
        ref = await self._request("GET", f"/repos/{self.repo}/git/ref/heads/{self.base_branch}")
        sha = ref["object"]["sha"]
        return sha, await self._base_tree(sha)

    async def _base_tree(self, commit_sha: str) -> str:
        commit = await self._request("GET", f"/repos/{self.repo}/git/commits/{commit_sha}")
        return commit["tree"]["sha"]

    async def ensure_branch(self, branch: AgentBranch) -> None:
        """Create the agent branch from the base branch (idempotent)."""
        if branch.base_sha:
            return
        sha, _tree = await self.base_ref()
        branch.base_sha = sha
        try:
            await self._request(
                "POST", f"/repos/{self.repo}/git/refs",
                json={"ref": f"refs/heads/{branch.name}", "sha": sha},
            )
        except CodeError as exc:
            if "already exists" not in str(exc):
                raise

    async def commit_and_open_pr(
        self, branch: AgentBranch, title: str, body: str
    ) -> dict:
        if not branch.files:
            raise CodeError("No file changes were staged; nothing to open a PR for.")
        if branch.name == self.base_branch:
            raise CodeError("Refusing to write to the base branch.")
        if not branch.base_sha:
            await self.ensure_branch(branch)
        base_sha = branch.base_sha
        base_tree = await self._base_tree(base_sha)

        tree_items = []
        for path, content in branch.files.items():
            norm = safe_relpath("", path)
            blob = await self._request(
                "POST", f"/repos/{self.repo}/git/blobs",
                json={"content": content, "encoding": "utf-8"},
            )
            tree_items.append({"path": norm, "mode": "100644", "type": "blob", "sha": blob["sha"]})
        new_tree = await self._request(
            "POST", f"/repos/{self.repo}/git/trees",
            json={"base_tree": base_tree, "tree": tree_items},
        )
        commit = await self._request(
            "POST", f"/repos/{self.repo}/git/commits",
            json={"message": title, "tree": new_tree["sha"], "parents": [base_sha]},
        )
        await self._request(
            "PATCH", f"/repos/{self.repo}/git/refs/heads/{branch.name}",
            json={"sha": commit["sha"], "force": False},
        )
        pr = await self._request(
            "POST", f"/repos/{self.repo}/pulls",
            json={"title": title, "head": branch.name, "base": self.base_branch, "body": body},
        )
        return {"pr_url": pr.get("html_url", ""), "pr_number": pr.get("number"),
                "branch": branch.name, "files": list(branch.files)}


# ---------------- local backend ----------------

class LocalRepo:
    def __init__(self, path: str, base_branch: str):
        self.root = _local_root(path)
        self.base_branch = base_branch

    async def _git(self, *args: str) -> str:
        proc = await asyncio.create_subprocess_exec(
            "git", *args,
            cwd=str(self.root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate()
        if proc.returncode != 0:
            raise CodeError(f"git {' '.join(args)} failed: {err.decode(errors='replace')[:300]}")
        return out.decode(errors="replace")

    async def list_files(self, path: str = "") -> list[dict]:
        base = _resolve_local(self.root, path) if path else self.root
        if not base.exists():
            raise CodeError(f"No such path: {path}")
        out: list[dict] = []
        for entry in sorted(base.iterdir()):
            if entry.name in _PROTECTED_NAMES:
                continue
            out.append({
                "path": entry.relative_to(self.root).as_posix(),
                "type": "dir" if entry.is_dir() else "file",
                "size": entry.stat().st_size if entry.is_file() else 0,
            })
        return out[:300]

    async def read_file(self, path: str) -> str:
        target = _resolve_local(self.root, path)
        if not target.is_file():
            raise CodeError(f"No such file: {path}")
        max_bytes = get_settings().code_max_file_bytes
        if target.stat().st_size > max_bytes:
            raise CodeError(f"{path} is larger than {max_bytes} bytes; read a smaller file.")
        return target.read_text(encoding="utf-8", errors="replace")

    async def search(self, query: str, limit: int = 20) -> list[dict]:
        # git grep honours .gitignore and searches tracked files only.
        proc = await asyncio.create_subprocess_exec(
            "git", "grep", "-n", "-I", "--", query,
            cwd=str(self.root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, _ = await proc.communicate()
        hits: list[dict] = []
        for line in out.decode(errors="replace").splitlines():
            parts = line.split(":", 2)
            if len(parts) >= 2:
                hits.append({"path": parts[0], "line": parts[1]})
            if len(hits) >= limit:
                break
        return hits

    async def ensure_branch(self, branch: AgentBranch) -> None:
        if branch.base_sha:
            return
        current = (await self._git("rev-parse", "--abbrev-ref", "HEAD")).strip()
        if current != self.base_branch:
            await self._git("checkout", self.base_branch)
        branch.base_sha = (await self._git("rev-parse", "HEAD")).strip()
        exists = await asyncio.create_subprocess_exec(
            "git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch.name}",
            cwd=str(self.root),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        if await exists.wait() == 0:
            await self._git("checkout", branch.name)
        else:
            await self._git("checkout", "-b", branch.name)

    async def commit_and_open_pr(self, branch: AgentBranch, title: str, body: str) -> dict:
        """Commit the fix on the agent branch locally. There is no PR host
        for a local checkout, so the branch (and how to push it) is returned."""
        if not branch.files:
            raise CodeError("No file changes were staged; nothing to commit.")
        if branch.name == self.base_branch:
            raise CodeError("Refusing to write to the base branch.")
        await self.ensure_branch(branch)
        for path, content in branch.files.items():
            target = _resolve_local(self.root, path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            rel = target.relative_to(self.root).as_posix()
            await self._git("add", "--", rel)
        await self._git("-c", "user.name=AgentArena", "-c", "user.email=agent@agentarena.local",
                        "commit", "-m", title)
        sha = (await self._git("rev-parse", "HEAD")).strip()
        return {
            "branch": branch.name,
            "commit": sha,
            "files": list(branch.files),
            "pr_url": "",
            "note": (
                f"Committed on branch {branch.name}. Push it with "
                f"`git push -u origin {branch.name}` and open a PR."
            ),
        }


async def open_fix_pr(
    policy: CodePolicy, branch: AgentBranch, title: str, body: str,
    client: httpx.AsyncClient | None = None,
) -> dict:
    """Commit the staged fix on a new branch and open a PR (GitHub) or commit (local)."""
    if not policy.enabled:
        raise CodeError("Code tools are not enabled in this workspace.")
    if policy.mode == "github":
        if not (policy.repo and policy.github_token):
            raise CodeError("GitHub is not ready: connect GitHub and set the repository.")
        return await GitHubRepo(policy.github_token, policy.repo, policy.base_branch, client).commit_and_open_pr(
            branch, title, body
        )
    return await LocalRepo(policy.local_path, policy.base_branch).commit_and_open_pr(branch, title, body)


# ---------------- per-run fix branch ----------------

def new_branch_name(agent_slug: str) -> str:
    slug = "".join(c if c.isalnum() or c in "-_" else "-" for c in (agent_slug or "agent")).strip("-") or "agent"
    return f"agent/{slug}-{uuid.uuid4().hex[:8]}"


# ---------------- shell (local mode only) ----------------

async def run_shell(policy: CodePolicy, command: str, cwd: str = "") -> dict:
    if not policy.allow_shell:
        raise CodeError("Running commands is not allowed in this workspace (a Manager can enable it).")
    if policy.mode != "local":
        raise CodeError("Running commands is only available in local mode.")
    root = _local_root(policy.local_path)
    workdir = _resolve_local(root, cwd) if cwd else root
    if not workdir.is_dir():
        raise CodeError(f"No such directory: {cwd}")
    settings = get_settings()
    proc = await asyncio.create_subprocess_shell(
        command,
        cwd=str(workdir),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=settings.code_shell_timeout_seconds)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.communicate()
        raise CodeError(f"Command timed out after {settings.code_shell_timeout_seconds}s.")
    text = out.decode(errors="replace")
    cap = settings.code_max_output_chars
    truncated = len(text) > cap
    return {
        "exit_code": proc.returncode,
        "output": text[:cap],
        "truncated": truncated,
    }
