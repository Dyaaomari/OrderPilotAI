"""SQLite connection helper. Every module opens the database through here."""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "orderpilot.db"
SCHEMA_PATH = Path(__file__).parent / "schema.sql"


def db_path() -> Path:
    """Database file: $ORDERPILOT_DB if set, else data/orderpilot.db."""
    return Path(os.environ.get("ORDERPILOT_DB", DEFAULT_DB_PATH))


def checkpoint_path() -> Path:
    """LangGraph checkpoint file, kept next to the database."""
    path = db_path()
    return path.with_name(f"{path.stem}_checkpoints.db")


def connect(path: str | Path | None = None) -> sqlite3.Connection:
    # isolation_level=None: no hidden transactions; writes outside `transaction()`
    # commit immediately, and `transaction()` controls BEGIN/COMMIT explicitly.
    conn = sqlite3.connect(path or db_path(), timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """BEGIN IMMEDIATE ... COMMIT, or ROLLBACK on any exception.

    IMMEDIATE takes the write lock up front, so two commits cannot both read
    the same free stock and then both reserve it.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")
