import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.deps import SessionDep, SettingsDep
from app.schemas import Token, UserCreate, UserOut
from app.security import create_access_token, hash_password, verify_password

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/register", response_model=UserOut, status_code=201)
async def register(body: UserCreate, session: SessionDep):
    password_hash = await asyncio.to_thread(hash_password, body.password)
    try:
        result = await session.execute(
            text("""
                INSERT INTO users (email, password_hash)
                VALUES (:email, :password_hash)
                RETURNING id, email, created_at
            """),
            {"email": body.email, "password_hash": password_hash},
        )
        user = result.mappings().one()
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(409, "Email already registered")
    return dict(user)


@router.post("/token", response_model=Token)
async def login(
    form: Annotated[OAuth2PasswordRequestForm, Depends()],
    session: SessionDep,
    settings: SettingsDep,
):
    result = await session.execute(
        text("SELECT id, password_hash FROM users WHERE lower(email) = lower(:email)"),
        {"email": form.username},
    )
    user = result.mappings().first()

    valid = user is not None and await asyncio.to_thread(
        verify_password, form.password, user["password_hash"]
    )
    if not valid:
        raise HTTPException(
            401, "Incorrect email or password", headers={"WWW-Authenticate": "Bearer"}
        )

    token = create_access_token(user["id"], settings.jwt_secret.get_secret_value(), settings.jwt_expire_minutes)
    return {"access_token": token, "token_type": "bearer"}
