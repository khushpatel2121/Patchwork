#!/usr/bin/env bash
# Sends one eval task through the running Patchwork API and streams the run live.
#
#   bash scripts/demo_run.sh                                      # task 001
#   bash scripts/demo_run.sh evals/tasks/003-roman-subtraction    # any other task
#
# Needs the stack running: docker compose up -d
set -euo pipefail

TASK_DIR="${1:-evals/tasks/001-slugify-trailing-dash}"
API="${API:-http://localhost:8000}"
EMAIL="demo@example.com"
PASSWORD="password123"

json() { python3 -c "import sys, json; print(json.load(sys.stdin)['$1'])"; }

# Turns the raw stream (Server-Sent Events) into one readable line per step.
read -r -d '' SHOW_EVENTS <<'EOF' || true
import sys, json

for line in sys.stdin:
    if not line.startswith("data: "):
        continue
    d = json.loads(line[6:])
    if "kind" not in d:
        print("\n==> Result: " + str(d["status"]).upper())
        break
    x, kind = d["detail"], d["kind"]
    if kind == "setup":
        info = "%s files (attempt %s)" % (x["files"], x["attempt"])
    elif kind == "run_tests":
        info = "%s: exit %s, passed %s, failed %s" % (
            x.get("stage"), x.get("exit_code"), x.get("passed"), x.get("failed"))
    elif kind == "model_call":
        info = "round %s: %s+%s tokens, %s ms" % (
            x["round"], x["tokens_in"], x["tokens_out"], x["latency_ms"])
    elif kind == "apply_patch":
        if x["applied"]:
            info = "round %s: changed %s" % (x["round"], ", ".join(x["files_changed"]))
        else:
            info = "round %s: rejected (%s)" % (x["round"], x["reason"])
    elif kind == "finish":
        info = x["message"]
    else:
        info = ""
    print("  step %s: %-12s %s" % (d["step_no"], kind, info))
EOF

echo "1. Logging in as $EMAIL"
curl -s -o /dev/null -X POST "$API/auth/register" -H "Content-Type: application/json" \
  -d "{\"email\":\"$EMAIL\",\"password\":\"$PASSWORD\"}" || true   # fine if it already exists
TOKEN=$(curl -sf -X POST "$API/auth/token" -d "username=$EMAIL&password=$PASSWORD" | json access_token)
AUTH="Authorization: Bearer $TOKEN"

echo "2. Packing and uploading $TASK_DIR/repo"
ARCHIVE=$(mktemp -t patchwork-demo).tar.gz
COPYFILE_DISABLE=1 tar -czf "$ARCHIVE" -C "$TASK_DIR/repo" .
REPO=$(curl -sf -X POST "$API/repos" -H "$AUTH" \
  -F "name=$(basename "$TASK_DIR")" -F "file=@$ARCHIVE" | json id)
rm -f "$ARCHIVE"

echo "3. Creating the task"
TITLE=$(sed -n 's/^title: //p' "$TASK_DIR/task.yaml")
COMMAND=$(sed -n 's/^test_command: //p' "$TASK_DIR/task.yaml")
TASK=$(curl -sf -X POST "$API/tasks" -H "$AUTH" -H "Content-Type: application/json" \
  -d "{\"repo_id\":\"$REPO\",\"title\":\"$TITLE\",\"test_command\":\"$COMMAND\"}" | json id)

echo "4. Starting the run"
RUN=$(curl -sf -X POST "$API/tasks/$TASK/runs" -H "$AUTH" | json id)
echo "   run id: $RUN"

echo "5. Streaming it live (Ctrl+C stops watching; the run keeps going)"
echo
curl -sN -H "$AUTH" "$API/runs/$RUN/stream" | python3 -u -c "$SHOW_EVENTS"
