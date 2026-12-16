import io
import tarfile
from pathlib import PurePosixPath

MAX_ENTRIES = 500
MAX_TOTAL_BYTES = 50 * 1024 * 1024


class InvalidArchive(ValueError):
    pass


def validate_repo_archive(data: bytes) -> None:
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            members = tar.getmembers()
    except (tarfile.TarError, OSError, EOFError):
        raise InvalidArchive("File must be a valid .tar.gz archive")

    if len(members) > MAX_ENTRIES:
        raise InvalidArchive(f"Archive has more than {MAX_ENTRIES} entries")

    if sum(m.size for m in members) > MAX_TOTAL_BYTES:
        raise InvalidArchive("Archive is larger than 50 MB when unpacked")

    for m in members:
        path = PurePosixPath(m.name)
        if path.is_absolute() or ".." in path.parts:
            raise InvalidArchive(f"Unsafe path in archive: {m.name}")
        if not (m.isfile() or m.isdir()):
            raise InvalidArchive(f"Only files and folders are allowed: {m.name}")
