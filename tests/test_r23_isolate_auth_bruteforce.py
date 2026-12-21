"""isolate_auth and the /auth brute-force bookkeeping.

The conftest recipe calls isolate_auth on the bot's one TgAuth before every
test. The failed attempts, the block and the block ladder are state of that
object too: what one test earned must not answer for the next one - neither as
silence on the right code, nor as a refusal that looks like "wrong code".
"""
import contextlib
import logging
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.testing import isolate_auth
from tg_common.tg_auth import AUTH_BLOCK_SECONDS, MAX_AUTH_ATTEMPTS, TgAuth

GUEST = 555


@pytest.fixture
def auth(tmp_path):
    """Stands for the bot's module-level AUTH: one object for the whole session."""
    return TgAuth(set(), "code", tmp_path / "live.json")


@contextlib.contextmanager
def _one_test(auth, folder):
    """What the recipe's autouse fixture does around one test."""
    folder.mkdir()
    with pytest.MonkeyPatch.context() as mp:
        isolate_auth(mp, auth, folder, dynamic=())
        yield


def _auth_log(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "tg-auth" and r.levelno >= logging.WARNING]


def _earn_a_block(auth, folder) -> None:
    with _one_test(auth, folder):
        for _ in range(MAX_AUTH_ATTEMPTS):
            assert auth.try_auth(GUEST, "/auth wrong") is None
        assert auth.try_auth(GUEST, "/auth code") is None       # blocked inside the test that earned it


def test_right_code_is_accepted_in_the_test_after_one_that_earned_a_block(auth, tmp_path):
    _earn_a_block(auth, tmp_path / "one")
    with _one_test(auth, tmp_path / "two"):
        assert auth.try_auth(GUEST, "/auth code") is not None


def test_wrong_code_is_refused_for_the_code_not_for_an_earlier_block(auth, tmp_path, caplog):
    _earn_a_block(auth, tmp_path / "one")
    with _one_test(auth, tmp_path / "two"), caplog.at_level(logging.WARNING, logger="tg-auth"):
        caplog.clear()
        assert auth.try_auth(GUEST, "/auth wrong") is None
        assert _auth_log(caplog) == [f"auth fail chat_id={GUEST} attempts=1/{MAX_AUTH_ATTEMPTS}"]


def test_block_ladder_starts_from_its_first_step_in_every_test(auth, tmp_path, caplog):
    _earn_a_block(auth, tmp_path / "one")
    with _one_test(auth, tmp_path / "two"), caplog.at_level(logging.WARNING, logger="tg-auth"):
        caplog.clear()
        for _ in range(MAX_AUTH_ATTEMPTS):
            auth.try_auth(GUEST, "/auth wrong")
        assert _auth_log(caplog)[-1:] == [f"auth bruteforce chat_id={GUEST} blocked for "
                                          f"{AUTH_BLOCK_SECONDS}s (block #1)"]


def test_failed_attempts_of_one_test_are_not_counted_in_the_next(auth, tmp_path, caplog):
    with _one_test(auth, tmp_path / "one"):
        for _ in range(MAX_AUTH_ATTEMPTS - 1):
            assert auth.try_auth(GUEST, "/auth wrong") is None
    with _one_test(auth, tmp_path / "two"), caplog.at_level(logging.WARNING, logger="tg-auth"):
        caplog.clear()
        assert auth.try_auth(GUEST, "/auth wrong") is None
        assert _auth_log(caplog) == [f"auth fail chat_id={GUEST} attempts=1/{MAX_AUTH_ATTEMPTS}"]


def test_double_without_the_bookkeeping_is_isolated_as_before(tmp_path):
    double = SimpleNamespace(store_path="C:/live/authorized_chats.json", _dynamic={1, 2}, env_whitelist={9})
    with pytest.MonkeyPatch.context() as mp:
        isolate_auth(mp, double, tmp_path, dynamic=())
        assert double._dynamic == set() and double.store_path == tmp_path / "authorized_chats.json"
        assert not hasattr(double, "_blocked_until")
