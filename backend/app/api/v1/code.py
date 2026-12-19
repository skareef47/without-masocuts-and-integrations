"""Phase 13 API: workspace code-access settings for the code-fixing agents.

Route shape:
  GET /api/v1/workspaces/{ws}/code-settings   (members)
  PUT /api/v1/workspaces/{ws}/code-settings   (Manager)

The GitHub token is never part of any response (see public_policy).
"""
import uuid

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import codebase
from app.database.session import get_db
from app.models.workspace import User
from app.security.identity import get_current_user

router = APIRouter(tags=["code-tools"])


class CodeSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="ignore")

    code_mode: str | None = None
    code_repo: str | None = None
    code_base_branch: str | None = None
    code_local_path: str | None = None
    allow_shell: bool | None = None


@router.get("/workspaces/{workspace_id}/code-settings")
async def get_code_settings(
    workspace_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await codebase.get_code_setting(db, workspace_id, current_user)


@router.put("/workspaces/{workspace_id}/code-settings")
async def set_code_settings(
    workspace_id: uuid.UUID,
    payload: CodeSettingsUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Manager-only: configure repo, mode and whether commands may run."""
    return await codebase.set_code_setting(
        db, workspace_id, current_user, payload.model_dump(exclude_none=True)
    )
