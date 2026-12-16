from fastapi import APIRouter, HTTPException
from sqlalchemy import text

from app.deps import CurrentUser, SessionDep
from app.schemas import TaskCreate, TaskOut

router = APIRouter(prefix="/tasks", tags=["tasks"])


@router.post("", response_model=TaskOut, status_code=201)
async def create_task(body: TaskCreate, user_id: CurrentUser, session: SessionDep):
    owns_repo = await session.scalar(
        text("SELECT 1 FROM repos WHERE id = :repo_id AND owner_id = :user_id"),
        {"repo_id": body.repo_id, "user_id": user_id},
    )
    if owns_repo is None:
        raise HTTPException(404, "Repo not found")

    result = await session.execute(
        text("""
            INSERT INTO tasks (repo_id, title, test_command)
            VALUES (:repo_id, :title, :test_command)
            RETURNING id, repo_id, title, test_command, created_at
        """),
        body.model_dump(),
    )
    task = result.mappings().one()
    await session.commit()
    return dict(task)
