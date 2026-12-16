from contextlib import asynccontextmanager

from fastapi import FastAPI
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import get_settings
from app.routers import auth, repos, runs, tasks
from app.storage import LocalStorage


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    engine = create_async_engine(settings.database_url.get_secret_value(), pool_pre_ping=True)
    app.state.sessionmaker = async_sessionmaker(engine, expire_on_commit=False)
    app.state.storage = LocalStorage(settings.storage_dir)
    yield
    await engine.dispose()


app = FastAPI(title="Patchwork", lifespan=lifespan)
app.include_router(auth.router)
app.include_router(repos.router)
app.include_router(tasks.router)
app.include_router(runs.router)


@app.get("/health")
async def health():
    return {"status": "ok"}
