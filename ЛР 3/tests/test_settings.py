import pytest

from school_backend.settings import Settings


def test_defaults_and_overrides_from_env():
    s = Settings.from_env({})
    assert s.database_url.startswith("sqlite+aiosqlite")
    assert s.executor.concurrency_limit == 3 and s.pool == "thread"
    s = Settings.from_env({"SCHOOL_DATABASE_URL": "postgresql+psycopg://u:p@db/x", "SCHOOL_QUEUE_LIMIT": "5",
                           "SCHOOL_POOL": "process", "SCHOOL_CREATE_SCHEMA": "0"})
    assert s.database_url.endswith("/x") and s.executor.queue_limit == 5
    assert s.pool == "process" and s.create_schema is False


def test_bad_pool_rejected():
    with pytest.raises(ValueError):
        Settings.from_env({"SCHOOL_POOL": "gpu"})
