import asyncio
import logging
from dataclasses import dataclass

from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.config import Settings
from app.storage import LocalStorage
from worker.db import ClaimedRun, LostLease, add_step, finish_run
from worker.lease import keep_alive, run_with_lease
from worker.edits import (
    InvalidEdit,
    apply_edits,
    drop_unchanged,
    make_patch,
    parse_file_edits,
    read_source_files,
    validate_edits,
)
from worker.model_client import ModelClient, ModelError
from worker.prompt import SYSTEM_PROMPT, build_user_prompt
from worker.test_runner import UnsafeCommand, run_tests
from worker.workspace import WorkspaceError, prepared_workspace

log = logging.getLogger("patchwork.worker")

# Waits between tries when saving the final result fails (database blip).
FINISH_RETRY_DELAYS = (1, 2, 4)


class RunError(Exception):
    """The model never got a fair chance: the task, the repo, or the infrastructure failed."""


@dataclass
class RunState:
    tokens_in: int = 0
    tokens_out: int = 0
    patch_key: str | None = None


def count_changed_lines(patch: str) -> int:
    return sum(
        1
        for line in patch.splitlines()
        if line.startswith(("+", "-")) and not line.startswith(("+++", "---"))
    )


async def process_run(
    engine: AsyncEngine,
    storage: LocalStorage,
    model: ModelClient,
    run: ClaimedRun,
    settings: Settings,
) -> str:
    """Process one claimed run. Returns passed/failed/error, or:
    - "lost": the run stopped being ours, so the result was discarded
    - "abandoned": the database dropped mid-run; the reaper will requeue the run
    - "unsaved": the result couldn't be saved; the reaper will requeue the run
    - "unconfirmed": a save attempt failed, and a retry found the run no longer ours,
      so the failed attempt may in fact have been saved
    """
    state = RunState()
    try:
        status, message = await run_with_lease(
            _execute(engine, storage, model, run, settings, state),
            keep_alive(engine, run, settings.worker_heartbeat_seconds, settings.worker_lease_seconds),
        )
    except LostLease as e:
        log.warning("Lost run %s: %s. Result discarded.", run.run_id, e)
        return "lost"
    except (OperationalError, InterfaceError) as e:
        # A temporary database problem isn't the run's fault, so don't record it as
        # `error`. Write nothing: the heartbeat has stopped, so the reaper requeues the
        # run once the lease expires. The attempt still counts, so a run that keeps
        # hitting database errors still ends after worker_max_attempts.
        log.warning(
            "Database problem during run %s (%s). Leaving it for the reaper.",
            run.run_id, str(e.orig or e).splitlines()[0],
        )
        return "abandoned"
    except (RunError, WorkspaceError, UnsafeCommand) as e:
        status, message = "error", str(e)
    except Exception as e:
        log.exception("Unexpected error in run %s", run.run_id)
        status, message = "error", f"Unexpected worker error: {e}"

    return await _finish_with_retry(engine, run, state, status, message)


async def _finish_with_retry(
    engine: AsyncEngine, run: ClaimedRun, state: RunState, status: str, message: str
) -> str:
    for try_no, delay in enumerate((0, *FINISH_RETRY_DELAYS), start=1):
        if delay:
            await asyncio.sleep(delay)
        try:
            saved = await finish_run(
                engine,
                run,
                status=status,
                message=message,
                tokens_in=state.tokens_in,
                tokens_out=state.tokens_out,
                patch_key=state.patch_key,
            )
        except Exception as e:
            log.warning("Could not save the result of run %s (try %d): %s", run.run_id, try_no, e)
            continue
        if not saved:
            if try_no > 1:
                # The earlier try may have committed and only lost the reply, which
                # would also make this retry miss the fence. We can't tell which.
                log.warning(
                    "Could not confirm the result of run %s was saved (it may have been). "
                    "If not, the reaper will requeue the run.",
                    run.run_id,
                )
                return "unconfirmed"
            log.warning("Lost run %s before saving its result. Result discarded.", run.run_id)
            return "lost"
        return status

    log.error("Gave up saving run %s. The reaper will requeue it.", run.run_id)
    return "unsaved"


async def _execute(
    engine: AsyncEngine,
    storage: LocalStorage,
    model: ModelClient,
    run: ClaimedRun,
    settings: Settings,
    state: RunState,
) -> tuple[str, str]:
    timeout = settings.worker_test_timeout_seconds

    async with prepared_workspace(storage, run.archive_key) as folder:
        original = read_source_files(folder)
        await add_step(engine, run, "setup", {"attempt": run.attempt, "files": len(original)})

        before = await run_tests(run.test_command, folder, timeout)
        await add_step(engine, run, "run_tests", {"stage": "before", **before.as_detail()})
        if before.timed_out:
            raise RunError("Tests timed out before any fix: the task is broken")
        if before.exit_code == 0:
            raise RunError("Tests already pass before any fix: nothing to fix")
        if before.exit_code != 1:
            raise RunError(f"Tests could not run before the fix (pytest exit code {before.exit_code})")

        latest_output = before.output
        feedback: str | None = None

        for round_no in range(1, settings.worker_max_rounds + 1):
            files = read_source_files(folder)
            try:
                reply = await model.complete(SYSTEM_PROMPT, build_user_prompt(files, latest_output, feedback))
            except ModelError as e:
                raise RunError(str(e)) from e

            state.tokens_in += reply.tokens_in
            state.tokens_out += reply.tokens_out
            await add_step(engine, run, "model_call", {
                "round": round_no,
                "tokens_in": reply.tokens_in,
                "tokens_out": reply.tokens_out,
                "latency_ms": reply.latency_ms,
            })

            try:
                edits = parse_file_edits(reply.text)
                edits = drop_unchanged(edits, files)
                validate_edits(edits, set(files))
            except InvalidEdit as e:
                await add_step(engine, run, "apply_patch", {
                    "round": round_no, "applied": False, "reason": str(e),
                })
                feedback = f"Your previous reply could not be used: {e}. Follow the reply format exactly."
                continue

            apply_edits(folder, edits)
            current = read_source_files(folder)
            changed = {path: text for path, text in current.items() if original.get(path) != text}
            patch = make_patch(original, changed)

            state.patch_key = f"patches/{run.run_id}/attempt-{run.attempt}.patch"
            await storage.save(state.patch_key, patch.encode())
            await add_step(engine, run, "apply_patch", {
                "round": round_no,
                "applied": True,
                "files_changed": sorted(edits),
                "lines_changed": count_changed_lines(patch),
            })

            after = await run_tests(run.test_command, folder, timeout)
            await add_step(engine, run, "run_tests", {
                "stage": "after", "round": round_no, **after.as_detail(),
            })
            if after.exit_code == 0:
                return "passed", f"Tests pass after round {round_no}"

            latest_output = after.output
            feedback = (
                "Your previous changes are already applied to the files below, "
                "but tests still fail. Fix the remaining problem."
            )

        return "failed", f"Tests still fail after {settings.worker_max_rounds} rounds"
