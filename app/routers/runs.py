from uuid import UUID

from fastapi import APIRouter, HTTPException
from sqlalchemy import text

from app.deps import CurrentUser, SessionDep, SettingsDep
from app.schemas import RunOut

router = APIRouter(tags=["runs"])


@router.post("/tasks/{task_id}/runs", response_model=RunOut, status_code=202)
async def create_run(
    task_id: UUID, user_id: CurrentUser, session: SessionDep, settings: SettingsDep
):
    owns_task = await session.scalar(
        text("""
            SELECT 1
            FROM tasks t
            JOIN repos r ON r.id = t.repo_id
            WHERE t.id = :task_id AND r.owner_id = :user_id
        """),
        {"task_id": task_id, "user_id": user_id},
    )
    if owns_task is None:
        raise HTTPException(404, "Task not found")

    result = await session.execute(
        text("""
            INSERT INTO runs (task_id, model)
            VALUES (:task_id, :model)
            RETURNING id, task_id, status, model, tokens_in, tokens_out,
                      error_message, created_at, started_at, finished_at
        """),
        {"task_id": task_id, "model": settings.llm_model},
    )
    run = result.mappings().one()
    await session.commit()
    return dict(run)


@router.get("/runs/{run_id}", response_model=RunOut)
async def get_run(run_id: UUID, user_id: CurrentUser, session: SessionDep):
    result = await session.execute(
        text("""
            SELECT ru.id, ru.task_id, ru.status, ru.model, ru.tokens_in, ru.tokens_out,
                   ru.error_message, ru.created_at, ru.started_at, ru.finished_at
            FROM runs ru
            JOIN tasks t ON t.id = ru.task_id
            JOIN repos r ON r.id = t.repo_id
            WHERE ru.id = :run_id AND r.owner_id = :user_id
        """),
        {"run_id": run_id, "user_id": user_id},
    )
    run = result.mappings().first()
    if run is None:
        raise HTTPException(404, "Run not found")
    return dict(run)
