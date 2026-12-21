import logging
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncEngine

from app.config import Settings
from app.storage import LocalStorage
from worker.db import ClaimedRun, add_step, finish_run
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
    state = RunState()
    try:
        status, message = await _execute(engine, storage, model, run, settings, state)
    except (RunError, WorkspaceError, UnsafeCommand) as e:
        status, message = "error", str(e)
    except Exception as e:
        log.exception("Unexpected error in run %s", run.run_id)
        status, message = "error", f"Unexpected worker error: {e}"

    await add_step(engine, run.run_id, "finish", {"result": status, "message": message})
    await finish_run(
        engine,
        run.run_id,
        status=status,
        tokens_in=state.tokens_in,
        tokens_out=state.tokens_out,
        patch_key=state.patch_key,
        error_message=message if status == "error" else None,
    )
    return status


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
        await add_step(engine, run.run_id, "setup", {"attempt": run.attempt, "files": len(original)})

        before = await run_tests(run.test_command, folder, timeout)
        await add_step(engine, run.run_id, "run_tests", {"stage": "before", **before.as_detail()})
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
            await add_step(engine, run.run_id, "model_call", {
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
                await add_step(engine, run.run_id, "apply_patch", {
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
            await add_step(engine, run.run_id, "apply_patch", {
                "round": round_no,
                "applied": True,
                "files_changed": sorted(edits),
                "lines_changed": count_changed_lines(patch),
            })

            after = await run_tests(run.test_command, folder, timeout)
            await add_step(engine, run.run_id, "run_tests", {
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
