import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SCHEMA = Path(__file__).with_name("schema.sql")


def database_path() -> Path:
    return Path(os.getenv("ERP_DATABASE", "./data/erp.db")).resolve()


def connect(path: str | Path | None = None, read_only: bool = False) -> sqlite3.Connection:
    """
    Opens the ERP database. read_only=True is enforced by SQLite itself
    (mode=ro + query_only), so a tool on a read-only connection cannot write
    whatever SQL it sends.
    """
    path = Path(path) if path else database_path()
    if read_only:
        connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, check_same_thread=False)
        connection.execute("PRAGMA query_only = ON")
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(path, check_same_thread=False)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


@contextmanager
def open_db(path: str | Path | None = None, read_only: bool = False) -> Iterator[sqlite3.Connection]:
    """Connection that commits on success, rolls back on error and is always closed."""
    connection = connect(path, read_only)
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def create_schema(connection: sqlite3.Connection) -> None:
    connection.executescript(SCHEMA.read_text(encoding="utf-8"))
