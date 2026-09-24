"""Tests for tg_common.db: connect() knobs, tx(), the schema helpers and the
KVStore policies of the four bots that keep a settings table."""
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.db import (KVStore, add_column_if_missing, apply_sql_file, column_names,
                          connect, table_exists, tx)


# ---- connect ----

def test_connect_defaults_row_factory_and_foreign_keys():
    conn = connect(":memory:")
    assert conn.row_factory is sqlite3.Row
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.isolation_level == ""                    # implicit transactions


def test_connect_knobs(tmp_path):
    conn = connect(tmp_path / "t.db", timeout=30, isolation_level=None, check_same_thread=False,
                   foreign_keys=False, wal=True, busy_timeout_ms=5000, row_factory=None)
    assert conn.isolation_level is None
    assert conn.row_factory is None
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 0
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    conn.close()


def test_connect_skips_wal_for_memory():
    conn = connect(":memory:", wal=True)
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "memory"


# ---- tx ----

def test_tx_commits_and_closes(tmp_path):
    p = tmp_path / "t.db"
    opener = lambda: connect(p)  # noqa: E731
    with tx(opener) as con:
        con.execute("CREATE TABLE t(x)")
        con.execute("INSERT INTO t VALUES (1)")
    with pytest.raises(sqlite3.ProgrammingError):        # closed after the block
        con.execute("SELECT 1")
    with tx(opener) as con:
        assert con.execute("SELECT count(*) FROM t").fetchone()[0] == 1


def test_tx_rolls_back_on_error_and_still_closes(tmp_path):
    p = tmp_path / "t.db"
    opener = lambda: connect(p)  # noqa: E731
    with tx(opener) as con:
        con.execute("CREATE TABLE t(x)")
    with pytest.raises(RuntimeError):
        with tx(opener) as con:
            con.execute("INSERT INTO t VALUES (1)")
            raise RuntimeError("boom")
    with pytest.raises(sqlite3.ProgrammingError):
        con.execute("SELECT 1")
    with tx(opener) as con:
        assert con.execute("SELECT count(*) FROM t").fetchone()[0] == 0


# ---- schema helpers ----

def test_table_exists_and_column_names():
    conn = connect(":memory:")
    conn.execute("CREATE TABLE users(id INTEGER PRIMARY KEY, name TEXT)")
    assert table_exists(conn, "users") and not table_exists(conn, "nope")
    assert column_names(conn, "users") == {"id", "name"}
    assert column_names(conn, "nope") == set()


def test_add_column_if_missing_is_idempotent_and_reports():
    conn = connect(":memory:")
    conn.execute("CREATE TABLE users(id INTEGER PRIMARY KEY)")
    assert add_column_if_missing(conn, "users", "tz_set", "INTEGER NOT NULL DEFAULT 0") is True
    assert add_column_if_missing(conn, "users", "tz_set", "INTEGER NOT NULL DEFAULT 0") is False
    assert column_names(conn, "users") == {"id", "tz_set"}
    assert conn.execute("SELECT tz_set FROM users").fetchall() == []
    with pytest.raises(sqlite3.OperationalError):           # a missing table is not swallowed
        add_column_if_missing(conn, "ghosts", "x", "TEXT")


def test_apply_sql_file(tmp_path):
    schema = tmp_path / "schema.sql"
    schema.write_text("CREATE TABLE IF NOT EXISTS a(x);\nCREATE TABLE IF NOT EXISTS b(y);\n",
                      encoding="utf-8")
    conn = connect(":memory:")
    apply_sql_file(conn, schema)
    apply_sql_file(conn, schema)                          # IF NOT EXISTS keeps it idempotent
    assert table_exists(conn, "a") and table_exists(conn, "b")


# ---- KVStore ----

def _settings_conn():
    conn = connect(":memory:")
    conn.execute("CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("CREATE TABLE app_profile(key TEXT PRIMARY KEY, value TEXT NOT NULL, "
                 "updated_at TEXT NOT NULL DEFAULT (datetime('now')))")
    return conn


def test_kv_defaults_policy_like_a_settings_table():
    conn = _settings_conn()
    kv = KVStore("settings", defaults={"tz": "Europe/Minsk", "limit": "5"}, missing="")
    assert kv.get(conn, "tz") == "Europe/Minsk"          # module default
    assert kv.get(conn, "tz", "X") == "X"                 # explicit default wins over the table default
    assert kv.get(conn, "unknown") == ""                  # neither -> missing
    kv.set(conn, "tz", "UTC")
    kv.set(conn, "tz", "Europe/Riga")                     # upsert
    assert kv.get(conn, "tz") == "Europe/Riga"
    assert kv.all(conn) == {"tz": "Europe/Riga", "limit": "5"}
    assert kv.get_int(conn, "limit") == 5
    kv.set(conn, "limit", "junk")
    assert kv.get_int(conn, "limit", 0) == 0
    kv.set_int(conn, "limit", 7)
    assert kv.get_int(conn, "limit") == 7


def test_kv_unset_policy_with_updated_at_sql_stamp():
    conn = _settings_conn()
    kv = KVStore("app_profile", missing=None, updated_at="updated_at")
    assert kv.get(conn, "home") is None
    kv.set(conn, "home", "BY")
    row = conn.execute("SELECT value, updated_at FROM app_profile WHERE key='home'").fetchone()
    assert row[0] == "BY" and len(row[1]) == 19           # 'YYYY-MM-DD HH:MM:SS'
    kv.delete(conn, "home")
    assert kv.get(conn, "home") is None
    assert kv.get(conn, "home", "dflt") == "dflt"


def test_kv_updated_at_python_stamp_and_flags():
    conn = _settings_conn()
    kv = KVStore("app_profile", missing=None, updated_at="updated_at", now=lambda: "2026-09-23T00:00:00Z")
    kv.set(conn, "k", "v")
    assert conn.execute("SELECT updated_at FROM app_profile").fetchone()[0] == "2026-09-23T00:00:00Z"
    assert kv.get_flag(conn, "f") is False and kv.get_flag(conn, "f", True) is True
    kv.set_flag(conn, "f", True)
    assert kv.get_flag(conn, "f") is True
    kv.set_flag(conn, "f", False)
    assert kv.get_flag(conn, "f", True) is False          # stored '0' beats the default
    kv.set(conn, "f", "yes")
    assert kv.get_flag(conn, "f") is False                # only '1' is true
