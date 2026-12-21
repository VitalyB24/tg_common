"""Tests for the removal of stale test logs by tg_common.bot_runtime.setup_logging.

Under pytest a bot logs to a temp file named by `temp_log_path`: the stem, the
word "tests", the pid. Every pytest process leaves such a file, so the setup of
a later run removes the ones that are older than a week: same stem, another
pid, with the handler's rollover suffix or without. Only names of that shape
are touched, the log of the running process never is, nothing happens outside
pytest, and a file or a folder that cannot be handled never stops the setup."""
import logging
import logging.handlers
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common import bot_runtime
from tg_common.bot_runtime import setup_logging, temp_log_path

DAY = 24 * 3600
OTHER = os.getpid() + 1          # a pid that is not this process's


@pytest.fixture
def temp_dir(tmp_path, monkeypatch):
    """A temp folder of the test's own in place of the machine's."""
    monkeypatch.setattr(bot_runtime.tempfile, "gettempdir", lambda: str(tmp_path))
    return tmp_path


@pytest.fixture
def _root_handlers():
    root = logging.getLogger()
    saved, level = list(root.handlers), root.level
    yield root
    for h in list(root.handlers):
        if h not in saved:
            root.removeHandler(h)
            h.close()
    for h in saved:
        if h not in root.handlers:
            root.addHandler(h)
    root.setLevel(level)


def _aged(path, days):
    """A file last written ``days`` ago."""
    path.write_text("x", encoding="utf-8")
    then = time.time() - days * DAY
    os.utime(path, (then, then))
    return path


def _formatter():
    return logging.Formatter("%(message)s")


def _setup(folder, **kw):
    kw.setdefault("pytest_stem", "demo-bot")
    return setup_logging(folder / "bot.log", make_formatter=_formatter, replace_root_handlers=True, **kw)


def _left(folder):
    return sorted(p.name for p in folder.iterdir())


def test_stale_logs_of_earlier_test_runs_are_removed(temp_dir, _root_handlers):
    _aged(temp_dir / f"demo-bot-tests-{OTHER}.log", 30)
    _aged(temp_dir / f"demo-bot-tests-{OTHER}.log.2", 30)        # a rollover of the same run
    _setup(temp_dir)
    assert _left(temp_dir) == []


def test_a_week_is_the_age_that_makes_a_test_log_stale(temp_dir, _root_handlers):
    younger = _aged(temp_dir / f"demo-bot-tests-{OTHER}.log", 6)
    _aged(temp_dir / f"demo-bot-tests-{OTHER + 1}.log", 8)
    _setup(temp_dir)
    assert _left(temp_dir) == [younger.name]


def test_only_the_names_of_this_stem_are_removed(temp_dir, _root_handlers):
    _aged(temp_dir / f"demo-bot-tests-{OTHER}.log", 30)
    kept = [_aged(temp_dir / name, 30) for name in (
        f"other-bot-tests-{OTHER}.log",          # another bot
        f"my-demo-bot-tests-{OTHER}.log",        # a longer stem with the same ending
        f"demo-bot-tests-{OTHER}.log.bak",       # not a rollover suffix
        "demo-bot-tests-notes.log",              # no pid
        f"demo-bot-tests-{OTHER}.txt",
        "demo-bot.log",
    )]
    folder = temp_dir / f"demo-bot-tests-{OTHER + 2}.log"          # a folder that carries the name
    folder.mkdir()
    then = time.time() - 30 * DAY
    os.utime(folder, (then, then))
    _setup(temp_dir)
    assert _left(temp_dir) == sorted([p.name for p in kept] + [folder.name])


def test_the_log_of_this_process_is_kept_whatever_its_age(temp_dir, _root_handlers):
    own = _aged(temp_log_path("demo-bot"), 30)
    rolled = _aged(Path(str(own) + ".1"), 30)
    _aged(temp_dir / f"demo-bot-tests-{OTHER}.log", 30)
    h = _setup(temp_dir)
    assert h.baseFilename == str(own)
    assert _left(temp_dir) == sorted([own.name, rolled.name])


@pytest.mark.parametrize("as_given", [Path, str], ids=["path", "string"])
def test_a_log_the_bot_named_by_temp_log_path_itself_is_swept_too(temp_dir, _root_handlers, as_given):
    _aged(temp_dir / f"demo-bot-tests-{OTHER}.log", 30)
    h = setup_logging(as_given(temp_log_path("demo-bot")), make_formatter=_formatter,
                      replace_root_handlers=True)
    assert h.baseFilename == str(temp_log_path("demo-bot"))
    assert _left(temp_dir) == []


def test_a_stale_log_that_is_held_does_not_stop_the_setup_nor_the_sweep(temp_dir, _root_handlers,
                                                                       monkeypatch):
    for pid in (OTHER, OTHER + 1, OTHER + 2):
        _aged(temp_dir / f"demo-bot-tests-{pid}.log", 30)
    real, asked = os.unlink, []

    def unlink(path, *a, **kw):
        asked.append(os.fspath(path))
        if len(asked) == 1:                                      # the first one is held
            raise PermissionError(13, "the file is used by another process", os.fspath(path))
        return real(path, *a, **kw)
    monkeypatch.setattr(os, "unlink", unlink)
    monkeypatch.setattr(os, "remove", unlink)
    h = _setup(temp_dir)
    assert isinstance(h, logging.handlers.RotatingFileHandler)
    assert len(asked) == 3                                       # every stale log was tried
    assert _left(temp_dir) == [os.path.basename(asked[0])]       # and only the held one is left


def test_a_temp_folder_that_cannot_be_listed_does_not_stop_the_setup(temp_dir, _root_handlers,
                                                                    monkeypatch):
    stale = _aged(temp_dir / f"demo-bot-tests-{OTHER}.log", 30)

    def refuse(*a, **kw):
        raise PermissionError(13, "access is denied")
    monkeypatch.setattr(os, "scandir", refuse)
    monkeypatch.setattr(os, "listdir", refuse)
    h = _setup(temp_dir)
    assert isinstance(h, logging.handlers.RotatingFileHandler)
    assert stale.exists()


def test_a_log_of_another_name_leaves_the_folder_alone(temp_dir, _root_handlers):
    stale = _aged(temp_dir / f"demo-bot-tests-{OTHER}.log", 30)
    h = _setup(temp_dir, pytest_stem=None)
    assert h.baseFilename == str(temp_dir / "bot.log")
    assert stale.exists()


def test_outside_pytest_nothing_is_removed(temp_dir, _root_handlers):
    stale = _aged(temp_dir / f"demo-bot-tests-{OTHER}.log", 30)
    loaded = sys.modules.pop("pytest")
    try:
        setup_logging(temp_log_path("demo-bot"), make_formatter=_formatter,
                      replace_root_handlers=True, pytest_stem="demo-bot")
    finally:
        sys.modules["pytest"] = loaded
    assert stale.exists()
