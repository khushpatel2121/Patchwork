MAX_TEST_OUTPUT_CHARS = 4000

SYSTEM_PROMPT = """You fix bugs in small Python projects.

You will receive the project's source files and the output of its failing tests.
Fix the bug in the source code. Never change test files.

Reply with the complete new contents of every file you change, in exactly this format:

FILE: path/to/file.py
```python
<complete file contents>
```

Only include files you changed. Do not add any other text."""


def build_user_prompt(files: dict[str, str], test_output: str, feedback: str | None = None) -> str:
    parts = []
    if feedback:
        parts.append(f"Note: {feedback}\n")
    parts.append("Project files:\n")
    for path, content in sorted(files.items()):
        parts.append(f"FILE: {path}\n```python\n{content}```\n")

    if len(test_output) > MAX_TEST_OUTPUT_CHARS:
        test_output = "...(earlier output cut)...\n" + test_output[-MAX_TEST_OUTPUT_CHARS:]
    parts.append(f"Failing test output:\n```\n{test_output}\n```")

    return "\n".join(parts)
