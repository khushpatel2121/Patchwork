import io
import os
import tarfile
import tempfile

os.environ["DATABASE_URL"] = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+psycopg://patchwork:patchwork@localhost:5432/patchwork_test",
)
os.environ["JWT_SECRET"] = "test-secret-at-least-32-bytes-long!!"
os.environ["STORAGE_DIR"] = tempfile.mkdtemp()

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from app.main import app


@pytest.fixture(scope="session", autouse=True)
def migrated_db():
    cfg = Config("alembic.ini")
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")


@pytest.fixture(autouse=True)
def clean_db(migrated_db):
    engine = create_engine(os.environ["DATABASE_URL"])
    with engine.begin() as conn:
        conn.execute(text("TRUNCATE users CASCADE"))
    engine.dispose()


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture
def make_user(client):
    def _make(email: str = "a@x.com", password: str = "password123") -> dict:
        client.post("/auth/register", json={"email": email, "password": password})
        r = client.post("/auth/token", data={"username": email, "password": password})
        return {"Authorization": f"Bearer {r.json()['access_token']}"}

    return _make


@pytest.fixture
def make_archive():
    def _make(files: dict[str, str]) -> bytes:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for name, content in files.items():
                data = content.encode()
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        return buf.getvalue()

    return _make


@pytest.fixture
def archive(make_archive):
    return make_archive({
        "slugify.py": "def slugify(text):\n    return text\n",
        "test_slugify.py": "def test_ok():\n    assert True\n",
    })
