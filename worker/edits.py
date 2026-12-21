import difflib
import re
from pathlib import Path, PurePosixPath

FILE_BLOCK = re.compile(
    r"^[*#\s]*FILE:\s*`?(?P<path>[^\s`*]+)`?[*\s]*\n"
    r"```[\w+-]*\n"
    r"(?P<content>.*?)\n?```",
    re.MULTILINE | re.DOTALL,
)

NO_NEWLINE_MARKER = "\\ No newline at end of file\n"


class InvalidEdit(ValueError):
    """The model's reply can't be used as a fix."""


def read_source_files(root: Path) -> dict[str, str]:
    files = {}
    for path in sorted(root.rglob("*.py")):
        if "__pycache__" in path.parts or path.name.startswith("._"):
            continue
        try:
            files[path.relative_to(root).as_posix()] = path.read_text()
        except UnicodeDecodeError:
            continue
    return files


def parse_file_edits(reply: str) -> dict[str, str]:
    edits = {m.group("path"): m.group("content") + "\n" for m in FILE_BLOCK.finditer(reply)}
    if not edits:
        raise InvalidEdit("Model reply contained no FILE blocks")
    return edits


def drop_unchanged(edits: dict[str, str], original: dict[str, str]) -> dict[str, str]:
    """Small models often echo every file back. Keep only files that actually changed."""
    changed = {path: content for path, content in edits.items() if original.get(path) != content}
    if not changed:
        raise InvalidEdit("Model reply did not change any file")
    return changed


def is_test_file(path: str) -> bool:
    p = PurePosixPath(path)
    return (
        p.name.startswith("test_")
        or p.name.endswith("_test.py")
        or p.name == "conftest.py"
        or "tests" in p.parts
    )


def validate_edits(edits: dict[str, str], existing_files: set[str]) -> None:
    for path in edits:
        p = PurePosixPath(path)
        if p.is_absolute() or ".." in p.parts:
            raise InvalidEdit(f"Unsafe path: {path}")
        if is_test_file(path):
            raise InvalidEdit(f"Model tried to edit a test file: {path}")
        if path not in existing_files:
            raise InvalidEdit(f"Model tried to edit a file that does not exist: {path}")


def _diff_lines(text: str) -> list[str]:
    # difflib doesn't mark a missing final newline, which produces a broken diff
    # ("-x = 1+x = 2"). Add the standard marker so `patch` reads it correctly.
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n" + NO_NEWLINE_MARKER
    return lines


def make_patch(original: dict[str, str], edits: dict[str, str]) -> str:
    chunks = []
    for path in sorted(edits):
        diff = difflib.unified_diff(
            _diff_lines(original[path]),
            _diff_lines(edits[path]),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
        )
        chunks.append("".join(diff))
    return "".join(chunks)


def apply_edits(root: Path, edits: dict[str, str]) -> None:
    for path, content in edits.items():
        (root / path).write_text(content)
