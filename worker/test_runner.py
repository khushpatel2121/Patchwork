import asyncio
import os
import re
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path

DETAIL_OUTPUT_CHARS = 1500
SUMMARY_COUNT = re.compile(r"(\d+) (passed|failed|errors?)")


class UnsafeCommand(ValueError):
    """The test command is not a plain pytest command."""


@dataclass
class TestResult:
    exit_code: int | None
    passed: int
    failed: int
    errors: int
    timed_out: bool
    output: str

    def as_detail(self) -> dict:
        return {
            "exit_code": self.exit_code,
            "passed": self.passed,
            "failed": self.failed,
            "errors": self.errors,
            "timed_out": self.timed_out,
            "output_tail": self.output[-DETAIL_OUTPUT_CHARS:],
        }


def build_argv(test_command: str) -> list[str]:
    words = shlex.split(test_command)
    if not words or words[0] != "pytest":
        raise UnsafeCommand(f"Not a pytest command: {test_command!r}")
    return [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", *words[1:]]


def parse_counts(output: str) -> dict[str, int]:
    counts = {"passed": 0, "failed": 0, "errors": 0}
    for line in reversed(output.strip().splitlines()):
        found = SUMMARY_COUNT.findall(line)
        if found:
            for number, word in found:
                key = "errors" if word.startswith("error") else word
                counts[key] = int(number)
            break
    return counts


def _safe_env(workdir: Path) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(workdir),
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    }


async def run_tests(test_command: str, workdir: Path, timeout: float) -> TestResult:
    process = await asyncio.create_subprocess_exec(
        *build_argv(test_command),
        cwd=workdir,
        env=_safe_env(workdir),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout)
    except TimeoutError:
        process.kill()
        await process.wait()
        return TestResult(None, 0, 0, 0, True, f"Tests timed out after {timeout:.0f} seconds")

    output = stdout.decode(errors="replace")
    return TestResult(process.returncode, **parse_counts(output), timed_out=False, output=output)
