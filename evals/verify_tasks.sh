#!/usr/bin/env bash
set -u
ROOT="$(cd "$(dirname "$0")/.." && pwd)"

for dir in "$ROOT"/evals/tasks/*/; do
  name="$(basename "$dir")"
  tmp="$(mktemp -d)"
  cp -r "$dir/repo/." "$tmp"

  if (cd "$tmp" && uv run --project "$ROOT" pytest -q >/dev/null 2>&1); then
    echo "FAIL  $name: tests pass without the fix, so the bug isn't planted"
  else
    patch -s -p1 -d "$tmp" < "$dir/fix.patch"
    if (cd "$tmp" && uv run --project "$ROOT" pytest -q >/dev/null 2>&1); then
      echo "OK    $name"
    else
      echo "FAIL  $name: tests still fail after applying fix.patch"
    fi
  fi
  rm -rf "$tmp"
done
