import os

TEST_URL = os.environ.get("TALLY_TEST_DATABASE_URL", "postgresql+psycopg://tally:tally@localhost:5549/tally_test")
os.environ["TALLY_DATABASE_URL"] = TEST_URL

import psycopg  # noqa: E402
import pytest  # noqa: E402


def _ensure_database() -> None:
    admin = TEST_URL.replace("postgresql+psycopg", "postgresql").rsplit("/", 1)[0] + "/postgres"
    with psycopg.connect(admin, autocommit=True) as conn:
        if not conn.execute("SELECT 1 FROM pg_database WHERE datname = 'tally_test'").fetchone():
            conn.execute("CREATE DATABASE tally_test")


@pytest.fixture(scope="session")
def migrated():
    from alembic import command
    from alembic.config import Config

    _ensure_database()
    command.upgrade(Config("alembic.ini"), "head")
    yield


@pytest.fixture
def db(migrated):
    from sqlalchemy import text

    from tally.db import engine

    with engine.begin() as conn:
        conn.execute(
            text(
                "TRUNCATE audit_log, break_items, breaks, match_items, matches, runs, items, source_files "
                "RESTART IDENTITY CASCADE"
            )
        )
    yield engine


@pytest.fixture
def client(db):
    from fastapi.testclient import TestClient

    from tally.api import app

    return TestClient(app)
