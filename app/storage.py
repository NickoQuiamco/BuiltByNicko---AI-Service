import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from .config import settings


@contextmanager
def database():
    path = Path(settings.ai_database)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(mode=0o600, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=5)) as connection:
        connection.row_factory = sqlite3.Row
        with connection:
            yield connection


def initialize():
    with database() as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS documents (
                id TEXT PRIMARY KEY, digest TEXT NOT NULL, record TEXT NOT NULL, vector TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS actions (
                id TEXT PRIMARY KEY, fingerprint TEXT UNIQUE NOT NULL, category TEXT NOT NULL,
                start TEXT, end TEXT, record TEXT NOT NULL, status TEXT NOT NULL,
                created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS daily_usage (
                day TEXT PRIMARY KEY, tokens INTEGER NOT NULL
            );
        """)
