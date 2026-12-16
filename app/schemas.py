from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, EmailStr, Field


class UserCreate(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)


class UserOut(BaseModel):
    id: UUID
    email: str
    created_at: datetime


class Token(BaseModel):
    access_token: str
    token_type: str = "bearer"


class RepoOut(BaseModel):
    id: UUID
    name: str
    size_bytes: int
    created_at: datetime


class TaskCreate(BaseModel):
    repo_id: UUID
    title: str = Field(min_length=1, max_length=200)
    # Literal spaces only, not \s: \s also matches newlines, which a shell
    # would treat as a second command ("pytest\nrm -rf /").
    test_command: str = Field(max_length=200, pattern=r"^pytest( +[\w./:=-]+)*$")


class TaskOut(BaseModel):
    id: UUID
    repo_id: UUID
    title: str
    test_command: str
    created_at: datetime


class RunOut(BaseModel):
    id: UUID
    task_id: UUID
    status: str
    model: str
    tokens_in: int
    tokens_out: int
    error_message: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
