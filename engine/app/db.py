"""SQLite connection management.

One connection, WAL mode, writes serialized by an asyncio lock and executed in a
worker thread so the event loop never blocks. Other processes (sqlite3 CLI,
Datasette, Claude Code) can read the same file concurrently while the engine writes.
"""
import asyncio
import logging
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from .config import settings

log = logging.getLogger("engine.db")
MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"

conn: sqlite3.Connection | None = None
_lock: asyncio.Lock | None = None
_depth = 0


def connect() -> sqlite3.Connection:
    global conn, _lock
    path = Path(settings.sqlite_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=30)
    conn.row_factory = sqlite3.Row
    for pragma in ("journal_mode = WAL", "synchronous = NORMAL", "foreign_keys = ON",
                   "busy_timeout = 30000", "temp_store = MEMORY", "cache_size = -64000"):
        conn.execute(f"PRAGMA {pragma}")
    _lock = asyncio.Lock()
    return conn


def close() -> None:
    if conn is not None:
        conn.execute("PRAGMA optimize")
        conn.close()


@contextmanager
def tx(c: sqlite3.Connection):
    """BEGIN IMMEDIATE ... COMMIT; nested calls join the outer transaction."""
    global _depth
    if _depth:
        _depth += 1
        try:
            yield c
        finally:
            _depth -= 1
        return
    c.execute("BEGIN IMMEDIATE")
    _depth = 1
    try:
        yield c
        c.execute("COMMIT")
    except BaseException:
        c.execute("ROLLBACK")
        raise
    finally:
        _depth = 0


async def run(fn, *args, **kwargs):
    """Run a store function (fn(conn, ...)) on the shared connection, one at a time."""
    async with _lock:
        return await asyncio.to_thread(fn, conn, *args, **kwargs)


def migrate() -> list[str]:
    applied: list[str] = []
    conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations "
                 "(name TEXT PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT (datetime('now')))")
    done = {r[0] for r in conn.execute("SELECT name FROM schema_migrations")}
    for f in sorted(MIGRATIONS.glob("*.sql")):
        if f.name in done:
            continue
        # executescript commits on its own, so the migration and its bookkeeping run as one script
        try:
            conn.executescript("BEGIN;\n" + f.read_text(encoding="utf-8") +
                               f"\nINSERT INTO schema_migrations (name) VALUES ('{f.name}');\nCOMMIT;")
        except sqlite3.Error:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        applied.append(f.name)
        log.info("applied migration %s", f.name)
    return applied
