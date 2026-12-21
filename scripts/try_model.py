import asyncio
import subprocess
import sys
from pathlib import Path

from app.config import get_settings
from worker.edits import (
    InvalidEdit,
    drop_unchanged,
    make_patch,
    parse_file_edits,
    read_source_files,
    validate_edits,
)
from worker.model_client import OpenAICompatibleClient
from worker.prompt import SYSTEM_PROMPT, build_user_prompt

REPO = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("evals/tasks/001-slugify-trailing-dash/repo")


async def main() -> None:
    settings = get_settings()
    client = OpenAICompatibleClient(
        settings.llm_base_url,
        settings.llm_api_key.get_secret_value(),
        settings.llm_model,
        settings.llm_timeout_seconds,
    )

    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q"],
        cwd=REPO, capture_output=True, text=True, timeout=60,
    )
    files = read_source_files(REPO)
    reply = await client.complete(SYSTEM_PROMPT, build_user_prompt(files, result.stdout))
    await client.aclose()

    print("=== Raw reply ===")
    print(reply.text)
    print(f"\n=== {reply.tokens_in} tokens in, {reply.tokens_out} out, {reply.latency_ms} ms ===\n")

    try:
        edits = parse_file_edits(reply.text)
        edits = drop_unchanged(edits, files)
        validate_edits(edits, set(files))
        print("=== Patch ===")
        print(make_patch(files, edits))
    except InvalidEdit as e:
        print(f"=== Unusable reply: {e} ===")


asyncio.run(main())
