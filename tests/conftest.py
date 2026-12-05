from __future__ import annotations

import os
from collections.abc import Iterator

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from navigator.config import Settings  # noqa: E402

# Tests never read the developer's .env: it holds API keys and tokens, and tests must not depend on it.
Settings.model_config["env_file"] = None

TEST_DB_URL = os.environ.get(
    "NAV_TEST_DATABASE_URL", "postgresql+psycopg://navigator:navigator@localhost:5432/navigator_test"
)


def _db_available() -> bool:
    try:
        with create_engine(TEST_DB_URL).connect() as c:
            c.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


@pytest.fixture(scope="session")
def engine() -> Iterator[Engine]:
    if not _db_available():
        pytest.skip("test Postgres not reachable (run: docker compose up -d postgres)")
    eng = create_engine(TEST_DB_URL, pool_size=10)
    yield eng
    eng.dispose()


@pytest.fixture()
def db(engine: Engine) -> Iterator[sessionmaker[Session]]:
    """A freshly migrated schema per test. (The audit log can't be truncated by design, so we rebuild.)"""
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", TEST_DB_URL)
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")
    yield sessionmaker(bind=engine, expire_on_commit=False)
