import asyncio
from pathlib import Path


class LocalStorage:
    """Saves files to a folder on disk. Swapped for S3 in Session 6."""

    def __init__(self, root: str) -> None:
        self.root = Path(root)

    async def save(self, key: str, data: bytes) -> None:
        path = self.root / key
        await asyncio.to_thread(path.parent.mkdir, parents=True, exist_ok=True)
        await asyncio.to_thread(path.write_bytes, data)

    async def load(self, key: str) -> bytes:
        return await asyncio.to_thread((self.root / key).read_bytes)
