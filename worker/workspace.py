import asyncio
import io
import shutil
import tarfile
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from app.storage import LocalStorage


class WorkspaceError(Exception):
    """The repo archive could not be loaded or unpacked."""


def _extract(data: bytes, folder: Path) -> None:
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        tar.extractall(folder, filter="data")


@asynccontextmanager
async def prepared_workspace(storage: LocalStorage, archive_key: str) -> AsyncIterator[Path]:
    folder = Path(tempfile.mkdtemp(prefix="patchwork-run-"))
    try:
        try:
            data = await storage.load(archive_key)
            await asyncio.to_thread(_extract, data, folder)
        except (OSError, tarfile.TarError) as e:
            raise WorkspaceError(f"Could not prepare the repo: {e}") from e
        yield folder
    finally:
        await asyncio.to_thread(shutil.rmtree, folder, True)
