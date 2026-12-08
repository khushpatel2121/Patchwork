"""initial schema

Revision ID: 2db1dbca017d
Revises: 
Create Date: 2026-12-08 00:21:55.496581

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '2db1dbca017d'
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE users (
          id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
          email         TEXT NOT NULL,
          password_hash TEXT NOT NULL,
          created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
        );

        CREATE UNIQUE INDEX users_email_lower_key ON users (lower(email));

        CREATE TABLE repos (
          id         UUID PRIMARY KEY DEFAULT gen_random_uuid(),
          owner_id   UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
          name       TEXT NOT NULL CHECK (char_length(name) BETWEEN 1 AND 100),
          s3_key     TEXT NOT NULL UNIQUE,
          size_bytes BIGINT NOT NULL CHECK (size_bytes > 0),
          created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        );

        CREATE INDEX repos_owner_created_idx ON repos (owner_id, created_at DESC);

        CREATE TABLE tasks (
          id           UUID PRIMARY KEY DEFAULT gen_random_uuid(),
          repo_id      UUID NOT NULL REFERENCES repos(id) ON DELETE CASCADE,
          title        TEXT NOT NULL CHECK (char_length(title) BETWEEN 1 AND 200),
          test_command TEXT NOT NULL CHECK (test_command LIKE 'pytest%'),
          created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
        );

        CREATE INDEX tasks_repo_idx ON tasks (repo_id);

        CREATE TABLE runs (
          id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
          task_id       UUID NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
          status        TEXT NOT NULL DEFAULT 'queued'
                        CHECK (status IN ('queued', 'running', 'passed', 'failed', 'error')),
          model         TEXT NOT NULL,
          attempts      INT NOT NULL DEFAULT 0 CHECK (attempts >= 0),
          locked_by     TEXT,
          locked_at     TIMESTAMPTZ,
          tokens_in     INT NOT NULL DEFAULT 0 CHECK (tokens_in >= 0),
          tokens_out    INT NOT NULL DEFAULT 0 CHECK (tokens_out >= 0),
          patch_s3_key  TEXT,
          error_message TEXT,
          created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
          started_at    TIMESTAMPTZ,
          finished_at   TIMESTAMPTZ,

          CONSTRAINT runs_started_check
            CHECK (status = 'queued' OR started_at IS NOT NULL),
          CONSTRAINT runs_finished_check
            CHECK ((status IN ('passed', 'failed', 'error')) = (finished_at IS NOT NULL))
        );

        CREATE INDEX runs_queue_idx ON runs (created_at) WHERE status = 'queued';
        CREATE INDEX runs_task_created_idx ON runs (task_id, created_at DESC);

        CREATE TABLE run_steps (
          id         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
          run_id     UUID NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
          step_no    INT NOT NULL CHECK (step_no >= 1),
          kind       TEXT NOT NULL
                     CHECK (kind IN ('setup', 'model_call', 'apply_patch', 'run_tests', 'finish')),
          detail     JSONB NOT NULL DEFAULT '{}',
          created_at TIMESTAMPTZ NOT NULL DEFAULT now(),

          CONSTRAINT run_steps_run_step_key UNIQUE (run_id, step_no)
        );
    """)


def downgrade() -> None:
    op.execute("""
        DROP TABLE run_steps;
        DROP TABLE runs;
        DROP TABLE tasks;
        DROP TABLE repos;
        DROP TABLE users;
    """)