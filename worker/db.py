import json
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine


class LostLease(Exception):
    """This worker no longer owns the run. Stop working and write nothing more."""


@dataclass
class ClaimedRun:
    run_id: UUID
    attempt: int
    test_command: str
    archive_key: str
    worker_id: str


# The fence: a write about a run only succeeds if the run is still ours.
# (locked_by, attempts) together identify one claim: every claim raises `attempts`
# and nothing ever lowers it, so no two claims share the same pair.
FENCE = "status = 'running' AND locked_by = :worker_id AND attempts = :attempt"


def _fence_params(run: ClaimedRun) -> dict:
    return {"run_id": run.run_id, "worker_id": run.worker_id, "attempt": run.attempt}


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

    return ClaimedRun(
        row["id"], row["attempts"], details["test_command"], details["s3_key"], worker_id
    )


async def heartbeat(engine: AsyncEngine, run: ClaimedRun) -> bool:
    """Refresh the lease. False means the run is no longer ours."""
    async with engine.begin() as conn:
        updated = await conn.scalar(
            text(f"UPDATE runs SET locked_at = now() WHERE id = :run_id AND {FENCE} RETURNING id"),
            _fence_params(run),
        )
    return updated is not None


async def add_step(engine: AsyncEngine, run: ClaimedRun, kind: str, detail: dict) -> int:
    """Write one step, only if the run is still ours. Raises LostLease otherwise."""
    async with engine.begin() as conn:
        step_no = await conn.scalar(
            text(f"""
                INSERT INTO run_steps (run_id, step_no, kind, detail)
                SELECT r.id,
                       COALESCE((SELECT MAX(s.step_no) FROM run_steps s WHERE s.run_id = r.id), 0) + 1,
                       :kind,
                       CAST(:detail AS jsonb)
                FROM runs r
                WHERE r.id = :run_id AND {FENCE}
                -- Lock the run row while writing: a reaper/claim that changes the run at
                -- the same moment waits for us, or we wait for it and then fail the fence.
                FOR SHARE OF r
                RETURNING step_no
            """),
            {**_fence_params(run), "kind": kind, "detail": json.dumps(detail)},
        )
    if step_no is None:
        raise LostLease(f"Run {run.run_id} is no longer owned by {run.worker_id}")
    return step_no


async def finish_run(
    engine: AsyncEngine,
    run: ClaimedRun,
    *,
    status: str,
    message: str,
    tokens_in: int,
    tokens_out: int,
    patch_key: str | None,
) -> bool:
    """Save the final status and the `finish` step together. False means the run is no longer ours."""
    async with engine.begin() as conn:
        updated = await conn.scalar(
            text(f"""
                UPDATE runs
                SET status = :status,
                    finished_at = now(),
                    tokens_in = :tokens_in,
                    tokens_out = :tokens_out,
                    patch_s3_key = :patch_key,
                    error_message = :error_message,
                    locked_by = NULL,
                    locked_at = NULL
                WHERE id = :run_id AND {FENCE}
                RETURNING id
            """),
            {
                **_fence_params(run),
                "status": status,
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
                "patch_key": patch_key,
                "error_message": message if status == "error" else None,
            },
        )
        if updated is None:
            return False

        # Same transaction: either both the status and the step are saved, or neither.
        await conn.execute(
            text("""
                INSERT INTO run_steps (run_id, step_no, kind, detail)
                SELECT :run_id, COALESCE(MAX(step_no), 0) + 1, 'finish', CAST(:detail AS jsonb)
                FROM run_steps
                WHERE run_id = :run_id
            """),
            {"run_id": run.run_id, "detail": json.dumps({"result": status, "message": message})},
        )
    return True


async def hand_back(engine: AsyncEngine, run: ClaimedRun) -> bool:
    """Return a run to the queue during shutdown so another worker can claim it right away.

    `attempts` is left alone: the next claim becomes a new attempt number, so each
    attempt keeps its own steps and its own patch file.
    """
    async with engine.begin() as conn:
        updated = await conn.scalar(
            text(f"""
                UPDATE runs
                SET status = 'queued',
                    locked_by = NULL,
                    locked_at = NULL,
                    started_at = NULL
                WHERE id = :run_id AND {FENCE}
                RETURNING id
            """),
            _fence_params(run),
        )
    return updated is not None


async def reap_stale_runs(
    engine: AsyncEngine, lease_seconds: float, max_attempts: int
) -> tuple[list[UUID], list[UUID]]:
    """Find runs whose worker stopped heartbeating. Returns (requeued, gave_up).

    Staleness is measured with the database's clock, never a worker's.
    """
    params = {"lease": lease_seconds, "max_attempts": max_attempts}
    stale = "status = 'running' AND locked_at < now() - make_interval(secs => CAST(:lease AS double precision))"

    async with engine.begin() as conn:
        gave_up = (
            await conn.execute(
                text(f"""
                    UPDATE runs
                    SET status = 'error',
                        finished_at = now(),
                        error_message = 'Gave up after ' || attempts || ' attempts: worker stopped responding',
                        locked_by = NULL,
                        locked_at = NULL
                    WHERE {stale} AND attempts >= :max_attempts
                    RETURNING id
                """),
                params,
            )
        ).scalars().all()

        # A separate statement (not a CTE) on purpose: it sees any step that a worker
        # committed while the UPDATE above waited for the row lock, so the `finish`
        # step's number comes after it instead of colliding with it.
        if gave_up:
            await conn.execute(
                text("""
                    INSERT INTO run_steps (run_id, step_no, kind, detail)
                    SELECT r.id,
                           COALESCE((SELECT MAX(s.step_no) FROM run_steps s WHERE s.run_id = r.id), 0) + 1,
                           'finish',
                           jsonb_build_object('result', 'error', 'message', r.error_message)
                    FROM runs r
                    WHERE r.id = ANY(:ids)
                """),
                {"ids": list(gave_up)},
            )

        requeued = (
            await conn.execute(
                text(f"""
                    UPDATE runs
                    SET status = 'queued',
                        locked_by = NULL,
                        locked_at = NULL,
                        started_at = NULL
                    WHERE {stale} AND attempts < :max_attempts
                    RETURNING id
                """),
                params,
            )
        ).scalars().all()

    return list(requeued), list(gave_up)
