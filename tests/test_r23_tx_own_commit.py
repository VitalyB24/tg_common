"""Tests for `db.tx` when the block ends the transaction by itself.

Over an autocommit connection (isolation_level=None) `tx` runs the block in an
explicit transaction. A block that commits by itself is not an error, and
after its own rollback the error of the block is the one that comes out - the
same as over a connection in the default mode, where `with con:` takes both."""
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.db import tx


@pytest.fixture(params=[None, ""], ids=["autocommit", "default-mode"])
def store(request, tmp_path):
    """(path of a database with an empty table t, an opener of connections in the given mode)."""
    path = tmp_path / "t.db"
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE t (x INTEGER)")
    con.commit()
    con.close()
    return path, (lambda: sqlite3.connect(str(path), isolation_level=request.param))


def _rows(path):
    con = sqlite3.connect(str(path))
    try:
        return [r[0] for r in con.execute("SELECT x FROM t ORDER BY x")]
    finally:
        con.close()


def test_a_block_that_commits_by_itself_is_not_an_error(store):
    path, open_conn = store
    with tx(open_conn) as con:
        con.execute("INSERT INTO t VALUES (1)")
        con.commit()
    assert _rows(path) == [1]


def test_what_the_block_writes_after_its_own_commit_is_kept_too(store):
    path, open_conn = store
    with tx(open_conn) as con:
        con.execute("INSERT INTO t VALUES (1)")
        con.commit()
        con.execute("INSERT INTO t VALUES (2)")
    assert _rows(path) == [1, 2]


def test_the_error_of_a_block_that_rolled_back_by_itself_is_the_one_raised(store):
    path, open_conn = store
    with pytest.raises(ValueError, match="from the block"):
        with tx(open_conn) as con:
            con.execute("INSERT INTO t VALUES (1)")
            con.rollback()
            raise ValueError("from the block")
    assert _rows(path) == []


def test_a_block_that_fails_without_touching_the_transaction_is_rolled_back(store):
    path, open_conn = store
    with pytest.raises(ValueError, match="from the block"):
        with tx(open_conn) as con:
            con.execute("INSERT INTO t VALUES (1)")
            raise ValueError("from the block")
    assert _rows(path) == []
