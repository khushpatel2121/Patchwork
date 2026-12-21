import asyncio
import json
import time
from collections.abc import AsyncIterator
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.deps import CurrentUser, SessionDep, SettingsDep, authenticate, oauth2_scheme
from app.schemas import RunOut

router = APIRouter(tags=["runs"])

TERMINAL_STATUSES = {"passed", "failed", "error"}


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


@router.get("/runs/{run_id}/stream")
async def stream_run(
    run_id: UUID,
    request: Request,
    token: Annotated[str, Depends(oauth2_scheme)],
    settings: SettingsDep,
    last_event_id: Annotated[str | None, Header()] = None,
):
    """Server-Sent Events: pushes each run step as it's written, then an `end` event.

    Deliberately doesn't use SessionDep/CurrentUser: a dependency's session can stay
    open until the response ends, and a stream can last minutes. Instead it opens a
    short session for the auth check and for each poll.
    """
    sessionmaker: async_sessionmaker = request.app.state.sessionmaker
    async with sessionmaker() as session:
        user_id = await authenticate(token, settings, session)
        owns_run = await session.scalar(
            text("""
                SELECT 1
                FROM runs ru
                JOIN tasks t ON t.id = ru.task_id
                JOIN repos r ON r.id = t.repo_id
                WHERE ru.id = :run_id AND r.owner_id = :user_id
            """),
            {"run_id": run_id, "user_id": user_id},
        )
    if owns_run is None:
        raise HTTPException(404, "Run not found")

    try:
        after = max(int(last_event_id or 0), 0)
    except ValueError:
        after = 0

    return StreamingResponse(
        _run_events(request, sessionmaker, run_id, after, settings.stream_poll_seconds,
                    settings.stream_keepalive_seconds),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def _run_events(
    request: Request,
    sessionmaker: async_sessionmaker,
    run_id: UUID,
    after: int,
    poll_seconds: float,
    keepalive_seconds: float,
) -> AsyncIterator[str]:
    last_sent = time.monotonic()
    while True:
        if await request.is_disconnected():
            return

        async with sessionmaker() as session:
            # Status first, then steps: the worker saves the final status and the
            # `finish` step in one transaction, so if we see a final status here,
            # the steps query below is guaranteed to include every step.
            status = await session.scalar(
                text("SELECT status FROM runs WHERE id = :run_id"), {"run_id": run_id}
            )
            steps = (
                await session.execute(
                    text("""
                        SELECT step_no, kind, detail, created_at
                        FROM run_steps
                        WHERE run_id = :run_id AND step_no > :after
                        ORDER BY step_no
                    """),
                    {"run_id": run_id, "after": after},
                )
            ).mappings().all()

        for step in steps:
            data = json.dumps(dict(step), default=str)
            yield f"id: {step['step_no']}\nevent: step\ndata: {data}\n\n"
            after = step["step_no"]
            last_sent = time.monotonic()

        if status is None or status in TERMINAL_STATUSES:
            yield f"event: end\ndata: {json.dumps({'status': status})}\n\n"
            return

        if time.monotonic() - last_sent >= keepalive_seconds:
            yield ": keep-alive\n\n"
            last_sent = time.monotonic()

        await asyncio.sleep(poll_seconds)
