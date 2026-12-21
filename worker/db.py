import json
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine


@dataclass
class ClaimedRun:
    run_id: UUID
    attempt: int
    test_command: str
    archive_key: str


async def claim_next_run(engine: AsyncEngine, worker_id: str) -> ClaimedRun | None:
    async with engine.begin() as conn:
        row = (
            await conn.execute(
                text("""
                    UPDATE runs
                    SET status = 'running',
                        locked_by = :worker_id,
                        locked_at = now(),
                        started_at = now(),
                        attempts = attempts + 1
                    WHERE id = (
                        SELECT id FROM runs
                        WHERE status = 'queued'
                        ORDER BY created_at
                        LIMIT 1
                        FOR UPDATE SKIP LOCKED
                    )
                    RETURNING id, attempts, task_id
                """),
                {"worker_id": worker_id},
            )
        ).mappings().first()
        if row is None:
            return None

        details = (
            await conn.execute(
                text("""
                    SELECT t.test_command, r.s3_key
                    FROM tasks t
                    JOIN repos r ON r.id = t.repo_id
                    WHERE t.id = :task_id
                """),
                {"task_id": row["task_id"]},
            )
        ).mappings().one()

    return ClaimedRun(row["id"], row["attempts"], details["test_command"], details["s3_key"])


async def add_step(engine: AsyncEngine, run_id: UUID, kind: str, detail: dict) -> int:
    async with engine.begin() as conn:
        return await conn.scalar(
            text("""
                INSERT INTO run_steps (run_id, step_no, kind, detail)
                SELECT :run_id, COALESCE(MAX(step_no), 0) + 1, :kind, CAST(:detail AS jsonb)
                FROM run_steps
                WHERE run_id = :run_id
                RETURNING step_no
            """),
            {"run_id": run_id, "kind": kind, "detail": json.dumps(detail)},
        )


async def finish_run(
    engine: AsyncEngine,
    run_id: UUID,
    *,
    status: str,
    tokens_in: int,
    tokens_out: int,
    patch_key: str | None,
    error_message: str | None,
) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text("""
                UPDATE runs
                SET status = :status,
                    finished_at = now(),
                    tokens_in = :tokens_in,
                    tokens_out = :tokens_out,
                    patch_s3_key = :patch_key,
                    error_message = :error_message,
                    locked_by = NULL,
                    locked_at = NULL
                WHERE id = :run_id AND status = 'running'
            """),
            {
                "run_id": run_id,
                "status": status,
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
                "patch_key": patch_key,
                "error_message": error_message,
            },
        )
