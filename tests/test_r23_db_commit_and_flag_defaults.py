"""Tests for two branches of `db` that no other test runs: the commit of `tx`
over an autocommit connection, and `KVStore.get_flag` for a key that is absent
from the table and present in the defaults of the store."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common import db


def _make_table(path):
    con = db.connect(path)
    try:
        con.execute("CREATE TABLE t(x INTEGER)")
        con.commit()
    finally:
        con.close()


def _rows(path):
    con = db.connect(path)
    try:
        return con.execute("SELECT count(*) FROM t").fetchone()[0]
    finally:
        con.close()


def test_tx_keeps_the_rows_of_a_clean_block_under_an_autocommit_opener(tmp_path):
    path = tmp_path / "t.db"
    _make_table(path)
    with db.tx(lambda: db.connect(path, isolation_level=None)) as con:
        con.execute("INSERT INTO t VALUES (1)")
    assert _rows(path) == 1


def test_get_flag_reads_the_defaults_of_the_store_for_an_absent_key():
    con = db.connect(":memory:")
    try:
        con.execute("CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT)")
        kv = db.KVStore("settings", defaults={"on": "1", "off": "0"})
        assert kv.get_flag(con, "on") is True
        assert kv.get_flag(con, "off", default=True) is False   # the default of the store wins over the call's
    finally:
        con.close()
