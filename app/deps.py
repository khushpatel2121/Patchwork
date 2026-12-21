from typing import Annotated, AsyncIterator
from uuid import UUID

import jwt
from fastapi import Depends, HTTPException, Request
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.security import decode_access_token
from app.storage import LocalStorage

SettingsDep = Annotated[Settings, Depends(get_settings)]


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    async with request.app.state.sessionmaker() as session:
        yield session


SessionDep = Annotated[AsyncSession, Depends(get_session)]


def get_storage(request: Request) -> LocalStorage:
    return request.app.state.storage


StorageDep = Annotated[LocalStorage, Depends(get_storage)]

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/token")


async def get_current_user_id(
    token: Annotated[str, Depends(oauth2_scheme)],
    settings: SettingsDep,
    session: SessionDep,
) -> UUID:
    return await authenticate(token, settings, session)


async def authenticate(token: str, settings: Settings, session: AsyncSession) -> UUID:
    """Turn a token into a user id, or raise 401. Usable outside of dependencies."""
    unauthorized = HTTPException(
        status_code=401,
        detail="Invalid or expired token",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        user_id = decode_access_token(token, settings.jwt_secret.get_secret_value())
    except (jwt.InvalidTokenError, KeyError, ValueError):
        raise unauthorized

    exists = await session.scalar(
        text("SELECT 1 FROM users WHERE id = :id"), {"id": user_id}
    )
    if exists is None:
        raise unauthorized
    return user_id


CurrentUser = Annotated[UUID, Depends(get_current_user_id)]
