import asyncio
import subprocess

import pytest

from worker.edits import (
    InvalidEdit,
    drop_unchanged,
    make_patch,
    parse_file_edits,
    validate_edits,
)
from worker.model_client import FakeModelClient
from worker.prompt import build_user_prompt

BUGGY = 'import re\n\n\ndef slugify(text):\n    return text\n'
FIXED = 'import re\n\n\ndef slugify(text):\n    return text.strip("-")\n'
TEST_FILE = 'from slugify import slugify\n\n\ndef test_x():\n    assert slugify("a") == "a"\n'
EXISTING = {"slugify.py", "test_slugify.py"}


def block(path: str, content: str) -> str:
    return f"FILE: {path}\n```python\n{content}```\n"


def test_parses_one_file():
    assert parse_file_edits(block("slugify.py", FIXED)) == {"slugify.py": FIXED}


def test_ignores_text_around_the_block():
    reply = "Here is the fix:\n\n" + block("slugify.py", FIXED) + "\nThis strips the dashes."
    assert parse_file_edits(reply) == {"slugify.py": FIXED}


def test_parses_two_files():
    reply = block("pricing.py", "x = 1\n") + block("discounts.py", "y = 2\n")
    assert set(parse_file_edits(reply)) == {"pricing.py", "discounts.py"}


def test_tolerates_bold_and_backticks():
    reply = "**FILE: `slugify.py`**\n```python\n" + FIXED + "```"
    assert parse_file_edits(reply) == {"slugify.py": FIXED}


def test_reply_without_blocks_is_invalid():
    with pytest.raises(InvalidEdit):
        parse_file_edits("I think the bug is on line 5.")


def test_rejects_editing_a_test_file():
    with pytest.raises(InvalidEdit, match="test file"):
        validate_edits({"test_slugify.py": "def test_x(): pass\n"}, EXISTING)


def test_rejects_unknown_file():
    with pytest.raises(InvalidEdit, match="does not exist"):
        validate_edits({"other.py": "x = 1\n"}, EXISTING)


def test_rejects_path_traversal():
    with pytest.raises(InvalidEdit, match="Unsafe path"):
        validate_edits({"../evil.py": "x = 1\n"}, EXISTING)


def test_accepts_valid_edit():
    validate_edits({"slugify.py": FIXED}, EXISTING)


def test_make_patch_shows_the_change():
    patch = make_patch({"slugify.py": BUGGY}, {"slugify.py": FIXED})
    assert "--- a/slugify.py" in patch
    assert "-    return text\n" in patch
    assert '+    return text.strip("-")' in patch


def test_fake_model_round_trip():
    fake = FakeModelClient(block("slugify.py", FIXED))
    prompt = build_user_prompt({"slugify.py": BUGGY}, "AssertionError: 'hello-world-'")
    reply = asyncio.run(fake.complete("system", prompt))

    assert parse_file_edits(reply.text) == {"slugify.py": FIXED}
    assert "AssertionError" in fake.calls[0][1]


# --- Added fixes ---


def test_echoed_unchanged_test_file_is_dropped():
    original = {"slugify.py": BUGGY, "test_slugify.py": TEST_FILE}
    reply = block("slugify.py", FIXED) + block("test_slugify.py", TEST_FILE)
    edits = drop_unchanged(parse_file_edits(reply), original)

    assert edits == {"slugify.py": FIXED}
    validate_edits(edits, set(original))


def test_changed_test_file_is_still_rejected():
    original = {"slugify.py": BUGGY, "test_slugify.py": TEST_FILE}
    reply = block("slugify.py", FIXED) + block("test_slugify.py", "def test_x(): pass\n")
    edits = drop_unchanged(parse_file_edits(reply), original)

    with pytest.raises(InvalidEdit, match="test file"):
        validate_edits(edits, set(original))


def test_reply_that_changes_nothing_is_invalid():
    with pytest.raises(InvalidEdit, match="did not change"):
        drop_unchanged({"slugify.py": BUGGY}, {"slugify.py": BUGGY})


def test_patch_applies_when_original_has_no_final_newline(tmp_path):
    (tmp_path / "m.py").write_text("x = 1")
    patch = make_patch({"m.py": "x = 1"}, {"m.py": "x = 2\n"})

    subprocess.run(["patch", "-s", "-p1"], input=patch, text=True, cwd=tmp_path, check=True)
    assert (tmp_path / "m.py").read_text() == "x = 2\n"
