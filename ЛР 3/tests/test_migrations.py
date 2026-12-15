from __future__ import annotations

import sqlite3
from pathlib import Path

from alembic import command
from alembic.config import Config

ROOT = Path(__file__).resolve().parents[1]


def test_alembic_upgrade_creates_schema(tmp_path, monkeypatch):
    db = tmp_path / "migrated.sqlite3"
    monkeypatch.setenv("SCHOOL_DATABASE_URL", f"sqlite+aiosqlite:///{db}")
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    command.upgrade(cfg, "head")
    tables = {r[0] for r in sqlite3.connect(db).execute("select name from sqlite_master where type='table'")}
    assert {"assignments", "submissions", "analysis_jobs", "analysis_reports"} <= tables
    command.downgrade(cfg, "base")
    tables = {r[0] for r in sqlite3.connect(db).execute("select name from sqlite_master where type='table'")}
    assert "analysis_jobs" not in tables
