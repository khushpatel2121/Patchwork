import asyncio
import io
import os
import tarfile
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import create_async_engine

from app.config import get_settings
from app.storage import LocalStorage
from worker.main import process_next_run
from worker.model_client import FakeModelClient, ModelError
from worker.test_runner import UnsafeCommand, build_argv, parse_counts

TASK = Path(__file__).resolve().parent.parent / "evals/tasks/001-slugify-trailing-dash/repo"
BUGGY = (TASK / "slugify.py").read_text()
FIXED = BUGGY.replace("    return text\n", '    return text.strip("-")\n')
HALF_FIXED = BUGGY.replace("    return text\n", '    return text.rstrip("-")\n')
TEST_FILE = (TASK / "test_slugify.py").read_text()


def block(path: str, content: str) -> str:
    return f"FILE: {path}\n```python\n{content}```\n"


def task_archive(slugify_source: str = BUGGY) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, content in {"slugify.py": slugify_source, "test_slugify.py": TEST_FILE}.items():
            data = content.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class ScriptedModel(FakeModelClient):
    """Gives a different reply each round; repeats the last one after that."""

    def __init__(self, replies: list[str]) -> None:
        super().__init__("")
        self.replies = replies

    async def complete(self, system, user):
        self.reply_text = self.replies[min(len(self.calls), len(self.replies) - 1)]
        return await super().complete(system, user)


class BrokenModel(FakeModelClient):
    async def complete(self, system, user):
        raise ModelError("Model request failed: connection refused")


def create_run(client, make_user, archive: bytes) -> str:
    h = make_user()
    repo = client.post(
        "/repos",
        headers=h,
        data={"name": "slugify"},
        files={"file": ("task.tar.gz", archive, "application/gzip")},
    ).json()
    task = client.post(
        "/tasks",
        headers=h,
        json={"repo_id": repo["id"], "title": "Fix slugify", "test_command": "pytest -q"},
    ).json()
    return client.post(f"/tasks/{task['id']}/runs", headers=h).json()["id"]


def run_worker_once(model) -> str | None:
    async def go():
        settings = get_settings()
        engine = create_async_engine(settings.database_url.get_secret_value())
        try:
            return await process_next_run(
                engine, LocalStorage(settings.storage_dir), model, settings, "test-worker"
            )
        finally:
            await engine.dispose()

    return asyncio.run(go())


def fetch_run(run_id: str) -> tuple[dict, list[str]]:
    engine = create_engine(os.environ["DATABASE_URL"])
    with engine.connect() as conn:
        run = conn.execute(
            text("SELECT status, error_message, patch_s3_key FROM runs WHERE id = :id"),
            {"id": run_id},
        ).mappings().one()
        kinds = conn.execute(
            text("SELECT kind FROM run_steps WHERE run_id = :id ORDER BY step_no"),
            {"id": run_id},
        ).scalars().all()
    engine.dispose()
    return dict(run), list(kinds)


def test_correct_fix_passes(client, make_user):
    run_id = create_run(client, make_user, task_archive())
    assert run_worker_once(FakeModelClient(block("slugify.py", FIXED))) == "passed"

    run, kinds = fetch_run(run_id)
    assert run["status"] == "passed"
    assert kinds == ["setup", "run_tests", "model_call", "apply_patch", "run_tests", "finish"]

    patch = (get_settings().storage_dir / run["patch_s3_key"]).read_text()
    assert '+    return text.strip("-")' in patch


def test_second_round_fixes_what_the_first_missed(client, make_user):
    run_id = create_run(client, make_user, task_archive())
    model = ScriptedModel([block("slugify.py", HALF_FIXED), block("slugify.py", FIXED)])
    assert run_worker_once(model) == "passed"

    _, kinds = fetch_run(run_id)
    assert kinds.count("model_call") == 2
    assert "Note:" in model.calls[1][1]


def test_wrong_fix_fails_after_all_rounds(client, make_user):
    run_id = create_run(client, make_user, task_archive())
    assert run_worker_once(FakeModelClient(block("slugify.py", HALF_FIXED))) == "failed"
    assert fetch_run(run_id)[0]["status"] == "failed"


def test_editing_the_test_file_fails(client, make_user):
    run_id = create_run(client, make_user, task_archive())
    reply = block("test_slugify.py", "def test_x():\n    assert True\n")
    assert run_worker_once(FakeModelClient(reply)) == "failed"
    assert fetch_run(run_id)[0]["patch_s3_key"] is None


def test_echoing_files_unchanged_fails(client, make_user):
    create_run(client, make_user, task_archive())
    reply = block("slugify.py", BUGGY) + block("test_slugify.py", TEST_FILE)
    assert run_worker_once(FakeModelClient(reply)) == "failed"


def test_model_down_is_an_error(client, make_user):
    run_id = create_run(client, make_user, task_archive())
    assert run_worker_once(BrokenModel("")) == "error"
    assert "connection refused" in fetch_run(run_id)[0]["error_message"]


def test_task_that_already_passes_is_an_error(client, make_user):
    run_id = create_run(client, make_user, task_archive(FIXED))
    assert run_worker_once(FakeModelClient(block("slugify.py", FIXED))) == "error"
    assert "already pass" in fetch_run(run_id)[0]["error_message"]


def test_nothing_queued_returns_none(client):
    assert run_worker_once(FakeModelClient("")) is None


def test_shell_characters_stay_plain_text():
    argv = build_argv("pytest -q x;echo")
    assert argv[1:3] == ["-m", "pytest"]
    assert argv[-1] == "x;echo"


def test_non_pytest_commands_are_rejected():
    with pytest.raises(UnsafeCommand):
        build_argv("rm -rf /")


def test_parse_counts_reads_the_summary_line():
    assert parse_counts("...\n2 failed, 1 passed in 0.02s\n") == {"passed": 1, "failed": 2, "errors": 0}
    assert parse_counts("...\n1 error in 0.01s\n") == {"passed": 0, "failed": 0, "errors": 1}
