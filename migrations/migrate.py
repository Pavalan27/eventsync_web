"""Idempotent SQL schema migration runner for EventSync."""

from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

from dotenv import load_dotenv

MIGRATIONS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = MIGRATIONS_DIR.parent


def resolve_sqlite_path() -> Path:
    load_dotenv(PROJECT_ROOT / ".env")
    db_url = os.environ.get("DATABASE_URL", "sqlite:///eventsync.db")
    if not db_url.startswith("sqlite:///"):
        raise RuntimeError(f"migrate.py expects sqlite:/// URL, got: {db_url}")
    rel_or_abs = db_url[len("sqlite:///") :]
    p = Path(rel_or_abs)
    if not p.is_absolute():
        # Flask-SQLAlchemy puts relative sqlite paths inside instance/ by default
        instance_dir = PROJECT_ROOT / "instance"
        instance_dir.mkdir(parents=True, exist_ok=True)
        return instance_dir / p
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def run_migrations(db_path: Path | None = None) -> list[str]:
    target = db_path or resolve_sqlite_path()
    sql_files = sorted(MIGRATIONS_DIR.glob("*.sql"))
    applied_now: list[str] = []

    conn = sqlite3.connect(str(target))
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                filename TEXT PRIMARY KEY,
                applied_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        already = {
            row[0]
            for row in conn.execute("SELECT filename FROM schema_migrations").fetchall()
        }
        for sql_file in sql_files:
            if sql_file.name in already:
                continue
            ddl = sql_file.read_text(encoding="utf-8")
            conn.executescript(ddl)
            conn.execute(
                "INSERT INTO schema_migrations (filename) VALUES (?)",
                (sql_file.name,),
            )
            conn.commit()
            applied_now.append(sql_file.name)
    finally:
        conn.close()

    return applied_now


if __name__ == "__main__":
    applied = run_migrations()
    if applied:
        print(f"Applied migrations: {', '.join(applied)}")
    else:
        print("Database schema is already up to date.")
    sys.exit(0)
