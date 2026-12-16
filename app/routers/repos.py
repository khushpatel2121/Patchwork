from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Form, HTTPException, UploadFile
from sqlalchemy import text

from app.archives import InvalidArchive, validate_repo_archive
from app.deps import CurrentUser, SessionDep, SettingsDep, StorageDep
from app.schemas import RepoOut

router = APIRouter(prefix="/repos", tags=["repos"])


@router.post("", response_model=RepoOut, status_code=201)
async def upload_repo(
    user_id: CurrentUser,
    session: SessionDep,
    storage: StorageDep,
    settings: SettingsDep,
    name: Annotated[str, Form(min_length=1, max_length=100)],
    file: UploadFile,
):
    data = await file.read(settings.max_upload_bytes + 1)
    if len(data) > settings.max_upload_bytes:
        raise HTTPException(413, "Archive is larger than 10 MB")

    try:
        validate_repo_archive(data)
    except InvalidArchive as e:
        raise HTTPException(422, str(e))

    s3_key = f"repos/{uuid4()}.tar.gz"
    await storage.save(s3_key, data)

    result = await session.execute(
        text("""
            INSERT INTO repos (owner_id, name, s3_key, size_bytes)
            VALUES (:owner_id, :name, :s3_key, :size_bytes)
            RETURNING id, name, size_bytes, created_at
        """),
        {"owner_id": user_id, "name": name, "s3_key": s3_key, "size_bytes": len(data)},
    )
    repo = result.mappings().one()
    await session.commit()
    return dict(repo)
