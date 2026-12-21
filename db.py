"""SQLite helpers for the bots that keep a local database (single source of truth).

Every knob is explicit, nothing is switched on behind the caller's back: a bot
that never set journal_mode=WAL does not get it by moving here.

  * connect()               sqlite3.connect plus the PRAGMAs a bot chooses
  * tx()                    a transaction on a fresh connection, closed after
  * table_exists() / column_names() / add_column_if_missing()
                            the "ADD COLUMN when it is not there yet" step of
                            the bots' migrations, without a blind try/except
  * apply_sql_file()        executescript() of the bot's schema.sql
  * KVStore                 a key -> text-value table with the bot's own policy
                            for missing keys (defaults, "" or None) and an
                            optional updated_at column

Connection ownership (one per call, a shared singleton under a lock, one per
thread) stays with the bot; every helper takes the connection it should use.
"""
from __future__ import annotations

import contextlib
import sqlite3
from collections.abc import Callable, Mapping
from pathlib import Path


def connect(path, *, timeout: float = 5.0, isolation_level: str | None = "",
            check_same_thread: bool = True, row_factory=sqlite3.Row,
            foreign_keys: bool = True, wal: bool = False,
            busy_timeout_ms: int | None = None) -> sqlite3.Connection:
    """Open `path` with the given PRAGMAs. `wal` is ignored for ':memory:'
    (an in-memory database has no journal file). `isolation_level=None` gives
    autocommit mode, the sqlite3 default '' gives implicit transactions."""
    path = str(path)
    conn = sqlite3.connect(path, timeout=timeout, isolation_level=isolation_level,
                           check_same_thread=check_same_thread)
    if row_factory is not None:
        conn.row_factory = row_factory
    if foreign_keys:
        conn.execute("PRAGMA foreign_keys = ON")
    if busy_timeout_ms is not None:
        conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
    if wal and path != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    return conn


@contextlib.contextmanager
def tx(open_conn: Callable[[], sqlite3.Connection]):
    """`with tx(open_conn) as con:` - a fresh connection, committed on success,
    rolled back on an exception, and closed either way. A block that commits
    or rolls back by itself is not an error: only what it left open is ended
    here."""
    con = open_conn()
    try:
        if con.isolation_level is None:
            # An autocommit connection: `with con:` would neither commit nor
            # roll back, so run the block in an explicit transaction.
            con.execute("BEGIN")
            try:
                yield con
            except BaseException:
                if con.in_transaction:      # the block may have ended it by itself
                    con.execute("ROLLBACK")
                raise
            else:
                if con.in_transaction:
                    con.execute("COMMIT")
        else:
            with con:
                yield con
    finally:
        con.close()


def table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                       (name,)).fetchone()
    return row is not None


def column_names(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def add_column_if_missing(conn: sqlite3.Connection, table: str, column: str,
                          decl: str) -> bool:
    """ALTER TABLE ... ADD COLUMN unless the column exists. Returns whether it
    was added. Other errors (a missing table, a bad declaration) propagate."""
    if column in column_names(conn, table):
        return False
    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
    return True


def apply_sql_file(conn: sqlite3.Connection, path) -> None:
    """Run the bot's schema file (CREATE ... IF NOT EXISTS statements)."""
    conn.executescript(Path(path).read_text(encoding="utf-8"))


class KVStore:
    """A `key TEXT PRIMARY KEY, value TEXT` table with a per-bot policy.

    get(conn, key, default=None): the stored value; else `default` when given;
    else `defaults[key]`; else `missing` ("" for the bots whose settings have
    module defaults, None for the ones that treat absence as unset).
    set(conn, key, value): upsert. With `updated_at` set to a column name the
    row is stamped by SQL datetime('now'), or by `now()` when given.
    """

    def __init__(self, table: str, *, defaults: Mapping[str, str] | None = None,
                 missing=None, updated_at: str | None = None,
                 now: Callable[[], str] | None = None):
        self.table = table
        # A reference, not a copy: a bot that also reads its module-level
        # defaults elsewhere must see one dict, or a runtime edit diverges.
        self.defaults = defaults if defaults is not None else {}
        self.missing = missing
        self.updated_at = updated_at
        self.now = now

    def get(self, conn: sqlite3.Connection, key: str, default=None):
        row = conn.execute(f"SELECT value FROM {self.table} WHERE key=?", (key,)).fetchone()
        if row is not None:
            return row[0]
        if default is not None:
            return default
        return self.defaults.get(key, self.missing)

    def set(self, conn: sqlite3.Connection, key: str, value: str) -> None:
        t, u = self.table, self.updated_at
        if u:
            stamp = "?" if self.now is not None else "datetime('now')"
            params = (key, value, self.now()) if self.now is not None else (key, value)
            conn.execute(
                f"INSERT INTO {t}(key, value, {u}) VALUES(?, ?, {stamp}) "
                f"ON CONFLICT(key) DO UPDATE SET value=excluded.value, {u}=excluded.{u}",
                params)
        else:
            conn.execute(
                f"INSERT INTO {t}(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    def delete(self, conn: sqlite3.Connection, key: str) -> None:
        conn.execute(f"DELETE FROM {self.table} WHERE key=?", (key,))

    def get_int(self, conn: sqlite3.Connection, key: str, default: int | None = None):
        """int(value), or `default` when the key is absent or not an integer."""
        try:
            return int(self.get(conn, key))
        except (TypeError, ValueError):
            return default

    def set_int(self, conn: sqlite3.Connection, key: str, value: int) -> None:
        self.set(conn, key, str(int(value)))

    def get_flag(self, conn: sqlite3.Connection, key: str, default: bool = False) -> bool:
        """'1' is True, any other stored value is False, an absent key is `default`."""
        row = conn.execute(f"SELECT value FROM {self.table} WHERE key=?", (key,)).fetchone()
        if row is not None:
            return row[0] == "1"
        if key in self.defaults:
            return self.defaults[key] == "1"
        return default   # absent: `default` under every `missing` policy ("" included)

    def set_flag(self, conn: sqlite3.Connection, key: str, on: bool) -> None:
        self.set(conn, key, "1" if on else "0")

    def all(self, conn: sqlite3.Connection) -> dict:
        """The defaults overlaid with every stored row."""
        out = dict(self.defaults)
        out.update((r[0], r[1]) for r in conn.execute(f"SELECT key, value FROM {self.table}"))
        return out
