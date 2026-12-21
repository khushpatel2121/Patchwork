# Patchwork

**Upload a Python repo and an AI agent fixes the code until the failing tests pass.**

![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-async-009688?logo=fastapi&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-17-4169E1?logo=postgresql&logoColor=white)
![SQLAlchemy](https://img.shields.io/badge/SQLAlchemy-2.x%20async-D71F00?logo=sqlalchemy&logoColor=white)
![Alembic](https://img.shields.io/badge/Alembic-migrations-6BA539)
![Ollama](https://img.shields.io/badge/LLM-OpenAI--compatible%20%7C%20Ollama-000000?logo=ollama&logoColor=white)
![pytest](https://img.shields.io/badge/tests-56%20pytest-0A9EDC?logo=pytest&logoColor=white)
![uv](https://img.shields.io/badge/uv-managed-DE5FE9?logo=uv&logoColor=white)

Patchwork is a backend service for autonomous bug fixing. You upload a small Python project as a `.tar.gz`, describe a task with a `pytest` command, and start a run. A worker claims the run from a Postgres-backed queue, unpacks the repo into a throwaway workspace, and loops through **run tests, ask the LLM, validate the edit, apply it, re-run tests** until the suite is green or the round budget runs out. Every step is persisted and streamed live to the client over Server-Sent Events, and the final diff is saved as a unified patch.

The interesting part is less the prompt and more the distributed-systems plumbing around it: leased job claims, heartbeats, fenced writes, a reaper for crashed workers, and graceful shutdown. All of it is covered by tests that kill, stall, and race workers on purpose.

---

## Highlights

- **Agentic fix loop**: test, prompt, parse, validate, apply, re-test, for up to `WORKER_MAX_ROUNDS` rounds. Failing output and "your last reply was unusable" feedback are fed back into the next round.
- **Guardrails on model output**: the agent may only edit *existing, non-test* source files. Path traversal, new files, and edits to `test_*.py` / `conftest.py` / `tests/` are rejected, so the model cannot "pass" by rewriting the tests.
- **Postgres as the job queue**: `FOR UPDATE SKIP LOCKED` claims, with no Redis or broker to operate.
- **Exactly-once results under failure**: leases with heartbeats, a `(locked_by, attempts)` fencing token on every write, a reaper that requeues abandoned runs, and a max-attempts cap.
- **Live progress over SSE**: `/runs/{id}/stream` pushes each step as it lands, supports `Last-Event-ID` resume, and sends keep-alives.
- **Model-agnostic**: talks to any OpenAI-compatible `/chat/completions` endpoint. It defaults to a local `qwen2.5-coder:7b` on Ollama, with deterministic `temperature=0`.
- **Defensive by default**: JWT auth with Argon2 password hashing, per-user ownership checks on every query, tarball validation (size, entry count, symlinks, `..` paths), `pytest`-only test commands enforced in the API, the DB, and the runner.
- **56 tests**, including a 16-test reliability suite that simulates dead workers, lost leases, DB drops, and concurrent takeovers.

---

## How it works

```mermaid
flowchart LR
    C[Client] -- "JWT · upload .tar.gz" --> API[FastAPI API]
    C -- "POST /tasks/{id}/runs" --> API
    C -. "SSE /runs/{id}/stream" .-> API
    API -- "repos / tasks / runs" --> PG[(PostgreSQL)]
    API -- "archive" --> ST[(Storage)]

    subgraph Worker["Worker process (N replicas)"]
        direction TB
        CL[Claim run<br/>SKIP LOCKED] --> WS[Unpack to temp workspace]
        WS --> T0[Run pytest: must fail]
        T0 --> LLM[Prompt LLM with<br/>source + failing output]
        LLM --> V{Valid edit?}
        V -- no --> LLM
        V -- yes --> AP[Apply edit · save .patch]
        AP --> T1[Re-run pytest]
        T1 -- "still failing" --> LLM
        T1 -- "green / out of rounds" --> FIN[Fenced finish]
        HB[[Heartbeat every 10s]]
    end

    PG <--> CL
    HB --> PG
    FIN --> PG
    LLM <--> M[OpenAI-compatible<br/>endpoint · Ollama]
    AP --> ST
    R[Reaper] -- "requeue stale leases" --> PG
```

**Run lifecycle:** `queued → running → passed | failed | error`. Each step (`setup`, `run_tests`, `model_call`, `apply_patch`, `finish`) is written to `run_steps` as JSONB with token counts, latency, files changed, lines changed, and a test output tail.

| Outcome | Meaning |
|---|---|
| `passed` | The suite went green within the round budget |
| `failed` | The model had a fair chance and the tests still fail after all rounds |
| `error` | The model never got a fair chance: tests already passed, timed out, could not run, the model was unreachable, or the worker gave up after max attempts |

---

## Key engineering decisions

**Postgres as the queue, not Redis/Celery.** Runs already live in Postgres, so claiming one is a single `UPDATE ... WHERE id = (SELECT ... FOR UPDATE SKIP LOCKED)`. Multiple workers never block each other or double-claim, and job state and job data can never disagree. A partial index (`WHERE status = 'queued'`) keeps the claim query cheap.

**Fencing tokens on every write.** A lease alone is not enough: a paused worker can wake up after the reaper has handed its run to someone else. Every write (heartbeat, step, finish) is conditioned on `status = 'running' AND locked_by = :me AND attempts = :n`. Because `attempts` only ever increases, that pair uniquely identifies one claim. A stale worker's writes match zero rows, and it raises `LostLease` and stops.

**The worker gives up before the reaper acts.** The heartbeat loop abandons work one heartbeat *before* the lease would expire, and config validation refuses a lease shorter than 3× the heartbeat interval. Staleness is measured with the database clock, never a worker's clock, so clock skew cannot cause a takeover.

**Atomic finish.** The final status and the `finish` step are written in one transaction. The SSE endpoint reads status *before* steps, so seeing a terminal status guarantees the stream has every step.

**Infrastructure failures are not model failures.** A DB blip mid-run is not recorded as `error`. The worker writes nothing, lets the lease lapse, and the reaper requeues the run (still bounded by `WORKER_MAX_ATTEMPTS`). Saving the final result retries with backoff, and an ambiguous retry ("the first try may have committed") is reported as `unconfirmed` rather than guessed.

**Graceful shutdown sized for containers.** On the first SIGTERM the worker stops claiming and gives the current run up to 20s, which is validated to stay under ECS's 30s stop timeout. If time runs out, it hands the run back to the queue. A second signal exits immediately, and the reaper covers it.

**No shell, ever.** Test commands must match `^pytest( +[\w./:=-]+)*$` (literal spaces, so `\n` cannot smuggle in a second command). The runner execs `python -m pytest` directly with a scrubbed environment in its own process group, so a timeout or cancellation kills pytest *and* anything it spawned.

**Built for small models.** Local 7B models tend to echo every file back unchanged, wrap paths in bold or backticks, and sometimes "fix" the tests. The edit parser tolerates the formatting, drops unchanged files, and rejects test edits with a reason that goes back to the model as feedback.

**Raw SQL over an ORM.** Correctness lives in the SQL here (`SKIP LOCKED`, `FOR SHARE OF r`, fenced `UPDATE ... RETURNING`), so the queries are written explicitly. The schema enforces invariants with `CHECK` constraints, for example "finished_at is set iff status is terminal".

---

## Testing

```text
tests/test_api.py           11  auth, ownership isolation, upload validation, command injection
tests/test_edits.py         15  reply parsing, test-file protection, patch generation edge cases
tests/test_worker.py        11  end-to-end fix loop with a fake model: pass, multi-round, fail, error paths
tests/test_reliability.py   16  heartbeats, lost leases, reaper, crash recovery, graceful hand-back,
                                DB drops, finish retries, two workers × five runs processed exactly once
tests/test_stream.py         3  SSE ordering, Last-Event-ID resume, cross-user 404
```

Tests run against a real Postgres (migrated from scratch per session) and a `FakeModelClient`, so they are deterministic and never call an LLM.

**Eval tasks.** `evals/tasks/` holds five planted-bug repos (slugify, interval merging, Roman numerals, word wrap, double-applied discount), each with a reference `fix.patch`. `evals/verify_tasks.sh` checks that every task fails before its fix and passes after, so the benchmark itself is trustworthy. `scripts/try_model.py` runs a single prompt/patch cycle against your configured model for quick inspection.

---

## Quickstart

Prerequisites: Python 3.12, [uv](https://docs.astral.sh/uv/), Docker, and [Ollama](https://ollama.com/) (or any OpenAI-compatible endpoint).

```bash
# 1. Install and configure
uv sync
cp .env.example .env
# Set JWT_SECRET to a random string of 32+ characters (the app refuses shorter secrets)

# 2. Start Postgres and run migrations
docker compose up -d db
export DATABASE_URL=postgresql+psycopg://patchwork:patchwork@localhost:5432/patchwork
uv run alembic upgrade head

# 3. Pull the default model
ollama pull qwen2.5-coder:7b

# 4. Run the API and a worker (separate terminals)
uv run fastapi dev app/main.py
uv run python -m worker.main
```

Try it end to end:

```bash
API=http://localhost:8000
curl -s -X POST $API/auth/register -H 'content-type: application/json' \
  -d '{"email":"me@example.com","password":"supersecret"}'
TOKEN=$(curl -s -X POST $API/auth/token -d 'username=me@example.com&password=supersecret' | jq -r .access_token)

tar -czf /tmp/slugify.tgz -C evals/tasks/001-slugify-trailing-dash/repo .
REPO=$(curl -s -X POST $API/repos -H "Authorization: Bearer $TOKEN" \
  -F name=slugify -F file=@/tmp/slugify.tgz | jq -r .id)
TASK=$(curl -s -X POST $API/tasks -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d "{\"repo_id\":\"$REPO\",\"title\":\"fix slugify\",\"test_command\":\"pytest -q\"}" | jq -r .id)
RUN=$(curl -s -X POST $API/tasks/$TASK/runs -H "Authorization: Bearer $TOKEN" | jq -r .id)

curl -N $API/runs/$RUN/stream -H "Authorization: Bearer $TOKEN"   # watch it work
```

Run the test suite (needs a `patchwork_test` database):

```bash
docker compose exec db createdb -U patchwork patchwork_test
uv run pytest
bash evals/verify_tasks.sh
```

### API

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/auth/register` | Create an account |
| `POST` | `/auth/token` | OAuth2 password flow, returns a JWT |
| `POST` | `/repos` | Upload a `.tar.gz` repo (≤10 MB, ≤500 entries, ≤50 MB unpacked) |
| `POST` | `/tasks` | Attach a `pytest` command to a repo |
| `POST` | `/tasks/{id}/runs` | Queue a fix run (`202 Accepted`) |
| `GET` | `/runs/{id}` | Run status, model, token usage |
| `GET` | `/runs/{id}/stream` | Live SSE feed of run steps |
| `GET` | `/health` | Liveness |

---

## Project structure

```text
app/
  main.py            FastAPI app and lifespan (async engine, storage)
  config.py          Pydantic settings with cross-field safety validation
  security.py        Argon2 hashing, JWT issue/verify
  archives.py        Upload tarball validation
  routers/           auth · repos · tasks · runs (incl. SSE stream)
worker/
  main.py            Poll loop, backoff, reaper schedule, signal handling
  pipeline.py        The fix loop and result-saving retry logic
  db.py              Claim, heartbeat, fenced step/finish writes, hand-back, reaper
  lease.py           Heartbeat task that cancels work on lost lease
  edits.py           Parse, validate, and diff model edits
  prompt.py          System and user prompts
  test_runner.py     Sandboxed pytest subprocess with process-group kill
  model_client.py    OpenAI-compatible client and a fake for tests
migrations/          Alembic, hand-written SQL schema with CHECK constraints
evals/               Planted-bug benchmark tasks and a verifier
tests/               56 tests against real Postgres
```

---

## Roadmap

- **Container-level sandboxing** for test execution. Today pytest runs as a subprocess with a scrubbed env, its own process group, and a timeout, but not in an isolated container.
- **S3 storage backend** to replace `LocalStorage` (the storage interface and `s3_key` columns are already in place).
- **Automated eval runner** that pushes every task in `evals/` through the real agent loop and reports pass rate, rounds, and tokens per model.
- **Patch download and listing endpoints** (`GET /runs/{id}/patch`, list repos/tasks/runs). Patches are saved per attempt but not yet exposed over the API.
- **Web UI** that consumes the SSE stream.
- **Containerized API/worker images** and deployment (the shutdown timing is already tuned for ECS).
- Smarter context for larger repos: today the agent sends every `.py` file in full, which suits small projects.
