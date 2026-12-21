"""Process-level plumbing a bot's ``bot.py`` needs before it can serve a single
update: crash logging for a console-less service, the keep-alive HTTP session
for the Bot API, the environment variables every bot reads the same way, the
rotating log file with token redaction, and the bot's own username from
``getMe`` for the texts that name it.

Every helper here is a behaviour-preserving extraction of a block that each
consumer used to carry inline (and that had already started to drift). The
consumers keep their module-level names (``_SESSION``, ``ALLOWED_CHAT_IDS``,
``LOG_PATH`` and so on) because their test suites patch those names; this
module only supplies the bodies.
"""
from __future__ import annotations

import logging
import logging.handlers
import os
import re
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import requests

# faulthandler keeps only the file descriptor; the file object must stay
# referenced or its garbage collection closes the descriptor under it.
_CRASH_FILES: list = []


def install_crash_logging(log: logging.Logger, crash_log_path) -> None:
    """Make fatal errors visible: production runs as pythonw (no stderr), so an
    unhandled exception in the main thread, a worker/daemon thread, or a hard
    C-level crash would otherwise vanish with no trace. Hard faults go to
    ``crash_log_path`` via faulthandler; Python-level ones into ``log``.

    A task of a thread pool is the exception: the executor catches whatever
    it raises and parks it in the Future, so the thread hook never runs and
    a bot that never reads that Future loses the error. A bot that submits
    fire-and-forget should build its pools as ``LoggingPool`` below; a bare
    ``ThreadPoolExecutor`` keeps that gap."""
    try:
        import faulthandler
        fh = open(crash_log_path, "a", buffering=1)
        _CRASH_FILES.append(fh)
        faulthandler.enable(file=fh)
    except Exception:
        log.warning("faulthandler enable failed (a hard crash would leave no trace)",
                    exc_info=True)

    def _excepthook(exc_type, exc, tb):
        if issubclass(exc_type, KeyboardInterrupt):
            return
        log.critical("UNHANDLED main-thread exception", exc_info=(exc_type, exc, tb))
    sys.excepthook = _excepthook

    def _thread_excepthook(args):
        if issubclass(args.exc_type, KeyboardInterrupt):
            return
        log.critical("UNHANDLED exception in thread %s", getattr(args.thread, "name", "?"),
                     exc_info=(args.exc_type, args.exc_value, args.exc_traceback))
    threading.excepthook = _thread_excepthook


class LoggingPool(ThreadPoolExecutor):
    """A ``ThreadPoolExecutor`` whose tasks' exceptions reach the log.

    The executor catches whatever a submitted call raises and parks it in the
    Future; the thread hook of ``install_crash_logging`` never sees it, so a
    bot that submits fire-and-forget (nobody reads the Future) lost such a
    crash without a trace. ``submit`` here wraps the call: the exception is
    logged first, with its traceback and the task's name; then, when given,
    ``notify(exc, name, args, kwargs)`` runs best-effort (a bot's notice to
    the chat - its own failure is a WARNING with a traceback and never hides
    the log line); then the exception is raised again, so the Future carries
    it for a caller that does read ``.result()``. ``KeyboardInterrupt`` passes
    through silently, as the thread hook lets it; ``SystemExit`` and every
    other ``BaseException`` are logged and reported too, because inside a
    pool task they end nothing - the executor parks them like any error.
    ``executor_kwargs`` go to ``ThreadPoolExecutor`` (``max_workers``,
    ``thread_name_prefix``)."""

    def __init__(self, log: logging.Logger, *, notify: Callable | None = None,
                 **executor_kwargs):
        super().__init__(**executor_kwargs)
        self._log = log
        self._notify = notify

    def submit(self, fn, /, *args, **kwargs):
        log, notify = self._log, self._notify
        name = getattr(fn, "__name__", None) or repr(fn)

        def _run():
            try:
                return fn(*args, **kwargs)
            except KeyboardInterrupt:
                raise
            except BaseException as e:
                log.exception("UNHANDLED exception in pool task %s: %s",
                              name, type(e).__name__)
                if notify is not None:
                    try:
                        notify(e, name, args, kwargs)
                    except Exception:
                        log.warning("pool task %s: crash notice failed", name, exc_info=True)
                raise
        return super().submit(_run)


def make_session(*, pool_connections: int = 10, pool_maxsize: int = 20) -> requests.Session:
    """A keep-alive ``requests.Session`` for api.telegram.org: one TCP+TLS
    connection reused across calls instead of a handshake per request. The
    pool sizes bound how many connections the worker threads may hold open."""
    session = requests.Session()
    adapter = requests.adapters.HTTPAdapter(pool_connections=pool_connections,
                                            pool_maxsize=pool_maxsize)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


@dataclass
class BotEnv:
    """The three environment values every bot starts from, plus the variable
    names they came from (for error messages)."""
    token: str
    allowed_chat_ids: set[int]
    auth_code: str
    token_var: str
    chat_id_var: str
    auth_code_var: str

    def nobody_can_use(self) -> bool:
        """True when neither a whitelist nor an auth code is configured: the bot
        would start but refuse everyone. Callers log ``nobody_can_use_message``
        and exit."""
        return not self.allowed_chat_ids and not self.auth_code

    def nobody_can_use_message(self) -> str:
        return (f"Neither {self.chat_id_var} nor {self.auth_code_var} set — "
                "nobody can use the bot")


def parse_chat_ids(raw: str) -> set[int]:
    """``"123, -456,,x"`` → ``{123, -456}``: comma-separated ints, junk skipped."""
    ids: set[int] = set()
    for part in (raw or "").split(","):
        part = part.strip()
        if part:
            try:
                ids.add(int(part))
            except ValueError:
                pass
    return ids


def load_bot_env(prefix: str | None = None, *, token_var: str | None = None,
                 chat_id_var: str | None = None, auth_code_var: str | None = None,
                 environ: Mapping[str, str] | None = None) -> BotEnv:
    """Read the bot's token, comma-separated whitelist and auth code.

    With ``prefix`` the variables are ``<PREFIX>_TG_TOKEN`` /
    ``<PREFIX>_TG_CHAT_ID`` / ``<PREFIX>_TG_AUTH_CODE``; any of them can be
    overridden by name for a bot with historical variable names. Values are
    stripped; a missing variable reads as empty."""
    if prefix is None and not (token_var and chat_id_var and auth_code_var):
        raise ValueError("load_bot_env needs a prefix or all three variable names")
    env = os.environ if environ is None else environ
    token_var = token_var or f"{prefix}_TG_TOKEN"
    chat_id_var = chat_id_var or f"{prefix}_TG_CHAT_ID"
    auth_code_var = auth_code_var or f"{prefix}_TG_AUTH_CODE"
    return BotEnv(
        token=(env.get(token_var) or "").strip(),
        allowed_chat_ids=parse_chat_ids(env.get(chat_id_var) or ""),
        auth_code=(env.get(auth_code_var) or "").strip(),
        token_var=token_var, chat_id_var=chat_id_var, auth_code_var=auth_code_var,
    )


def temp_log_path(stem: str) -> Path:
    """The per-process temp log a bot writes to under pytest: the tests import
    the module while the live service owns the real log, and a due rollover of
    that file fails on Windows (rename → sharing violation) on every emit.
    The name carries the pid, so every pytest process leaves a file of its own;
    ``setup_logging`` removes the ones that are older than a week."""
    return Path(tempfile.gettempdir()) / f"{stem}-tests-{os.getpid()}.log"


# A test log is kept for a week - time enough to read it after a red run - and
# then removed by a later run: the temp folder would grow by a file per process.
_TEST_LOG_KEEP_SECS = 7 * 24 * 3600
_TEST_LOG_NAME = re.compile(r"(?P<stem>.+)-tests-\d+\.log")   # as temp_log_path names it


def _sweep_stale_test_logs(path) -> None:
    """Remove the logs earlier pytest processes left next to ``path``: the
    names ``temp_log_path`` gives for the same stem and another pid, with the
    handler's rollover suffix or without, last written more than a week ago.
    A ``path`` that is not named that way is no test log: nothing is done.
    Best-effort and silent: a file that is held, gone or unreadable stays, and
    in doubt a file stays - a leftover costs disk space, an error here would
    stop the tests of a bot from starting."""
    try:
        own = Path(path)
        named = _TEST_LOG_NAME.fullmatch(own.name)
        if named is None:
            return
        stale = re.compile(re.escape(named["stem"]) + r"-tests-\d+\.log(\.\d+)?")
        cutoff = time.time() - _TEST_LOG_KEEP_SECS
        with os.scandir(own.parent) as entries:
            for entry in entries:
                try:
                    if (stale.fullmatch(entry.name) and not entry.name.startswith(own.name)
                            and entry.is_file(follow_symlinks=False)
                            and entry.stat(follow_symlinks=False).st_mtime < cutoff):
                        os.unlink(entry.path)
                except OSError:
                    pass
    except Exception:
        pass


def setup_logging(path, *, make_formatter: Callable[[], logging.Formatter],
                  max_bytes: int = 5_000_000, backup_count: int = 3,
                  level: int = logging.INFO, replace_root_handlers: bool = False,
                  pytest_stem: str | None = None) -> logging.handlers.RotatingFileHandler:
    """Configure the root logger with a size-rotating file handler and put the
    bot's (redacting) formatter on every root handler.

    ``make_formatter`` builds a fresh formatter per handler (a bot's formatter
    may resolve its redactor at call time, so it is the bot that constructs
    it). With ``pytest_stem`` the file moves to ``temp_log_path(stem)`` while
    pytest is loaded; a log named that way - however the bot got the path -
    then has the stale files of earlier test runs removed: same stem, another
    pid, older than a week (best-effort: a failure there is silent).
    ``replace_root_handlers`` drops whatever the root logger
    already had (a re-run never regresses to a plain formatter); the default
    keeps the ``logging.basicConfig`` semantics of the consumers — a no-op if
    the root already has handlers — and then re-formats those handlers too."""
    if "pytest" in sys.modules:
        if pytest_stem:
            path = temp_log_path(pytest_stem)
        _sweep_stale_test_logs(path)
    # delay=True: the file opens on the first emit, so on the default path
    # (basicConfig a no-op) an unattached handler never holds the log open.
    handler = logging.handlers.RotatingFileHandler(
        str(path), maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8", delay=True)
    handler.setFormatter(make_formatter())
    root = logging.getLogger()
    if replace_root_handlers:
        for h in list(root.handlers):
            root.removeHandler(h)
            h.close()   # a dropped file handler must release the log file
        root.addHandler(handler)
        root.setLevel(level)
    else:
        logging.basicConfig(level=level, handlers=[handler])
        for h in root.handlers:
            if h is not handler:
                h.setFormatter(make_formatter())
    return handler


def resolve_bot_username(tg, log, *, fallback: str = "", redact=str) -> str:
    """The bot's own username for the texts that name it: from ``getMe``
    through the bot's ``tg``, else ``fallback`` (an environment value, or
    empty when neither is available). Logs which source won, so a start
    without network is visible in the log; a failed call is logged through
    ``redact`` (the bot's token scrubber) and answers the fallback - also when
    the redactor itself raises: the line then names the error's type alone."""
    try:
        me = tg("getMe") or {}
        result = (me.get("result") or {}) if me.get("ok") else {}
        username = (result.get("username") or "").strip()
    except Exception as e:
        # A redactor that raises here would turn a start without network into
        # a start that fails: name the error's type alone, never its text.
        try:
            why = redact(e)
        except Exception:
            why = f"<{type(e).__name__}>"
        log.warning("getMe failed (%s), using fallback BOT_USERNAME=%r", why, fallback)
        return fallback
    if username:
        log.info("bot username: @%s", username)
        return username
    log.warning("getMe returned no username, using fallback BOT_USERNAME=%r", fallback)
    return fallback
