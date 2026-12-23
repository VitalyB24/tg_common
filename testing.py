"""Test scaffolding shared by the bots' suites (importable helpers, not a
pytest plugin - tg_common is not pip-installed, so nothing auto-loads).

The suites converged on the same pieces: a fake `bot.tg` that records the
outgoing Bot-API calls, the auth store pointed at a temp file so a test can
never persist its chat ids into the real authorized_chats.json, a thread-pool
double that records submits instead of running them, and small accessors
over the recorded calls. Import after `bot` (or any shim module), which puts
the folder holding tg_common on sys.path:

    import bot
    from tg_common.testing import DummyPool, install_fake_tg, isolate_auth

    @pytest.fixture
    def harness(monkeypatch, tmp_path):
        sent = install_fake_tg(monkeypatch, bot)
        isolate_auth(monkeypatch, bot.AUTH, tmp_path)
        pool = DummyPool()
        monkeypatch.setattr(bot, "TURN_POOL", pool)
        return bot, sent, pool

One level down, at the HTTP edge, the transport characterizations share the
session double: `FakeSession` records every `post` / `get` and answers from a
queue of `FakeResponse` replies (or raises the queued exception), and
`install_fake_session` puts it in place of `bot._SESSION` with the dummy
token `FAKE_TOKEN`:

    @pytest.fixture
    def sess(monkeypatch):
        return install_fake_session(monkeypatch, bot)

    def test_tg_posts_json(sess):
        sess.queue.append(FakeResponse(200, {"ok": True, "result": {"message_id": 7}}))
        bot.tg("sendMessage", chat_id=5, text="hi")
        assert sess.posts[0]["json"] == {"chat_id": 5, "text": "hi"}

The update builders `cb_update` / `msg_update` give the callback_query and
message dicts the handler tests feed in (the bare object, or the whole update
with `wrap=True`).

What a test reads back or scripts, beyond `methods` / `texts` / `edits` /
`acks` over the recorded calls: `ack_texts` gives the toasts of the recorded
answerCallbackQuery calls, and `kb_buttons` / `kb_callbacks` / `kb_texts` the
buttons, the callback data and the labels of an inline keyboard as flat lists.
`bot_api_error` builds the HTTPError of a call the Bot API refused, for a fake
`tg` that must fail the way the transport does (the description in the reply's
body, readable as `text` and as `json()` alike):

    def refuse(method, **kw):
        raise bot_api_error("Bad Request: message can't be deleted")
    monkeypatch.setattr(bot, "tg", refuse)

`OverlapProbe` answers "do two calls ever run the guarded step at once?"
without a sleep in the test: `enter()` goes into the stub of the guarded step,
`run()` starts the second call once the first is inside, and `max_inside` is 1
when the calls went one at a time:

    probe = OverlapProbe()
    monkeypatch.setattr(bot, "handle_message", lambda msg: probe.enter())
    probe.run(lambda: bot.process_update(first), lambda: bot.process_update(second))
    assert probe.max_inside == 1

Three suite-wide guards live here as well: `no_real_network`, a fixture that
blocks every way out of the process and fails the test that tried (naming the
target, bot tokens redacted); `attribute_tripwire`, which swaps a module
attribute for an object whose first use fails with a hint - the bots use it for
the file database next to bot.py or its connection factory; and
`no_hard_exit`, a session fixture that turns os._exit into a failure instead of
the silent end of the run. Binding a fixture to a module-level name registers
it in a conftest (an assignment, not an import: a test parameter of the same
name would otherwise trip ruff F811); wrap it in an autouse fixture to cover
the whole suite:

    from tg_common import testing as tg_testing

    no_real_network = tg_testing.no_real_network   # registers the shared fixtures here
    no_hard_exit = tg_testing.no_hard_exit

    @pytest.fixture(autouse=True)
    def _no_real_network(no_real_network):
        yield no_real_network

    @pytest.fixture(autouse=True, scope="session")
    def _no_hard_exit(no_hard_exit):
        yield no_hard_exit

    @pytest.fixture(autouse=True)
    def _no_live_db(request, monkeypatch):
        import bot
        yield tg_testing.attribute_tripwire(monkeypatch, bot, "_conn",
                                            "give the test its own connection: db.connect(':memory:')",
                                            request=request)

The auth store belongs to the same recipe: a grant or a revoke reached from any
test would otherwise rewrite the authorized_chats.json next to bot.py, and the
grants loaded from that file at import would leak into every test. One autouse
fixture points the store into the test's temp folder, empties the granted set
and the /auth brute-force bookkeeping - a block one test earned does not
answer for the next (a test that needs a granted chat calls `isolate_auth`
again with its own `dynamic`):

    @pytest.fixture(autouse=True)
    def _isolated_auth(monkeypatch, tmp_path):
        import bot
        tg_testing.isolate_auth(monkeypatch, bot.AUTH, tmp_path, dynamic=())

A blocked call surfaces as the real offline error; a test that let one through
is reported as an ERROR at teardown ("test attempted real network I/O: ...").
The guards' verdicts come at teardown, so a suite proves them from outside:
`run_guard_probe` runs a probe file (tests that break the rules on purpose)
under a child pytest and `assert_guard_report` checks its report for the
network and hard-exit verdicts.
"""
from __future__ import annotations

import errno
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Iterator, Mapping
from concurrent.futures import Future
from pathlib import Path

import pytest
import requests
from requests.structures import CaseInsensitiveDict

from tg_common.log_redact import make_redactor

_DEFAULT_DYNAMIC = frozenset({555})

# A token-shaped dummy (the Bot-API URL form needs one): what the transport
# characterizations put into bot.TG_TOKEN.
FAKE_TOKEN = "123456789:ZZEaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"


def fake_tg(sent: list, *, message_id: int = 999, ok: bool = True) -> Callable[..., dict]:
    """A stand-in for the bot's `tg(method, **kw)` transport: records
    `(method, kw)` into `sent` and answers like a successful sendMessage (with
    ``ok=False``, like a failed one: no result, an error code)."""
    def _tg(method, **kw):
        sent.append((method, kw))
        if not ok:
            # The Bot API shape of a failure (what a client with raise_on_status=False
            # hands back): no `result`, an error code and a description.
            return {"ok": False, "error_code": 400, "description": "Bad Request: fake_tg(ok=False)"}
        return {"ok": True, "result": {"message_id": message_id}}
    return _tg


def install_fake_tg(monkeypatch, bot_mod, *, attr: str = "tg", message_id: int = 999,
                    ok: bool = True) -> list:
    """Patch `bot_mod.<attr>` with fake_tg and return the list it records into."""
    sent: list = []
    monkeypatch.setattr(bot_mod, attr, fake_tg(sent, message_id=message_id, ok=ok))
    return sent


class FakeResponse:
    """A reply as `requests` shapes it, for a FakeSession queue: the status,
    `json()` (the `payload` - a successful sendMessage by default - raised
    when it is an exception; `json_error` raises the requests JSONDecodeError a non-JSON
    body gives), `text` / `content` for the callers that read an error body
    (empty unless given; `text_from_payload=True` fills them with the payload
    as JSON text, the body a real reply carries),
    `headers` (read in any letter case, as those of a real reply),
    `ok` and the truth value of the reply (false from 400 up, as `requests` has
    them), `raise_for_status` with the HTTPError of a 4xx / 5xx carrying the reply,
    and the streamed side of a download: the context-manager protocol and
    `iter_content`, which hands `content` out in chunks."""

    def __init__(self, status: int = 200, payload=None, text: str = "", *,
                 content: bytes | None = None, json_error: bool = False,
                 headers: Mapping[str, str] | None = None,
                 text_from_payload: bool = False):
        self.status_code = status
        self._payload = {"ok": True, "result": {"message_id": 1}} if payload is None else payload
        self._json_error = json_error
        if (text_from_payload and not text and content is None and not json_error
                and not isinstance(self._payload, Exception)):
            # The body json() is parsed from; a text or a content given by the caller wins.
            text = json.dumps(self._payload, ensure_ascii=False)
        self.text = text
        self.content = text.encode("utf-8") if content is None else content
        self.headers: CaseInsensitiveDict = CaseInsensitiveDict(headers or {})
        self.encoding = "utf-8"

    def json(self):
        if self._json_error:
            raise requests.exceptions.JSONDecodeError("Expecting value", "", 0)
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)

    @property
    def ok(self) -> bool:
        """False from 400 up - the `ok` of a `requests` reply, which is its truth
        value as well: `if not r` is the refused branch."""
        return self.status_code < 400

    def __bool__(self) -> bool:
        return self.ok

    def iter_content(self, chunk_size: int | None = None) -> Iterator[bytes]:
        """`content` in chunks of `chunk_size` bytes - the whole of it at once
        when no size is given; an empty body yields nothing."""
        size = chunk_size if chunk_size and chunk_size > 0 else len(self.content)
        for start in range(0, len(self.content), size or 1):
            yield self.content[start:start + size]

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


def bot_api_error(description: str, *, status: int = 400,
                  parameters: Mapping | None = None) -> requests.HTTPError:
    """The HTTPError of a call the Bot API refused - what the transport raises
    on a 4xx (or on a 5xx once its retries are spent) - for a fake `tg` that
    must fail the same way. The error carries the reply as a FakeResponse with
    the API's own body `{"ok": false, "error_code": status, "description":
    description}` (plus `parameters` when given: `{"retry_after": 5}` of a
    429); `response.text` and `response.json()` hold that one body, so code
    that reads the refusal either way sees the same thing. As with `requests`,
    the description stands in the body only: `str(e)` is the status line."""
    if status < 400:
        raise ValueError(f"bot_api_error: status {status!r} is not an error (4xx or 5xx)")
    body: dict = {"ok": False, "error_code": status, "description": description}
    if parameters is not None:
        body["parameters"] = dict(parameters)
    reply = FakeResponse(status, body, json.dumps(body, ensure_ascii=False))
    return requests.HTTPError(f"HTTP {status}", response=reply)


class FakeSession:
    """A `requests.Session` double for the bot's `_SESSION`: records every
    `post` / `get` as `{"url": url, **kwargs}` into `posts` / `gets` and
    answers from `queue` in order - a FakeResponse is returned, an exception
    (an instance or a class; KeyboardInterrupt and SystemExit too) is raised,
    an empty queue fails the test naming the call (the
    bot token in the URL masked). Queue more replies with `queue.append` /
    `queue.extend`."""

    def __init__(self, *responses):
        self.queue: list = list(responses)
        self.posts: list[dict] = []
        self.gets: list[dict] = []

    def _answer(self, method: str, url: str):
        if not self.queue:
            raise AssertionError(f"FakeSession: no queued response for {method} "
                                 f"{redact_bot_token(url)}")
        r = self.queue.pop(0)
        if isinstance(r, BaseException) or (isinstance(r, type) and issubclass(r, BaseException)):
            raise r
        return r

    def post(self, url, **kw):
        self.posts.append({"url": url, **kw})
        return self._answer("POST", url)

    def get(self, url, **kw):
        self.gets.append({"url": url, **kw})
        return self._answer("GET", url)


def install_fake_session(monkeypatch, bot_mod, *responses, token: str = FAKE_TOKEN) -> FakeSession:
    """Put a FakeSession with `responses` queued in place of `bot_mod._SESSION`
    and the dummy `token` in place of `bot_mod.TG_TOKEN`; returns the session."""
    s = FakeSession(*responses)
    monkeypatch.setattr(bot_mod, "_SESSION", s)
    monkeypatch.setattr(bot_mod, "TG_TOKEN", token)
    return s


def isolate_auth(monkeypatch, auth, tmp_path, *, dynamic: Iterable[int] = _DEFAULT_DYNAMIC,
                 env_whitelist: Iterable[int] | None = None,
                 store_name: str = "authorized_chats.json") -> None:
    """Point a TgAuth at a temp store and reset its granted set, so /auth paths
    never write test chat ids into the live file. The /auth brute-force
    bookkeeping (failed attempts, the block, the block ladder) is emptied too:
    a block one test earned must not answer for the next test. `env_whitelist`
    is set only when given (None leaves the bot's own whitelist alone)."""
    monkeypatch.setattr(auth, "store_path", tmp_path / store_name)
    monkeypatch.setattr(auth, "_dynamic", set(dynamic))
    for name in ("_attempts", "_blocked_until", "_block_count"):
        if hasattr(auth, name):                       # a bare double carries none of them
            monkeypatch.setattr(auth, name, {})
    if env_whitelist is not None:
        monkeypatch.setattr(auth, "env_whitelist", set(env_whitelist))


class _PendingFuture(Future):
    """The Future a DummyPool hands out: a real concurrent.futures.Future that
    drain() completes, so done-callbacks fire and result() / exception() answer
    for the task once it ran. Nothing else ever completes it, so a read before
    drain() would block forever: it fails loudly instead."""

    def _ensure_done(self) -> None:
        if not self.done():
            raise RuntimeError("DummyPool: the task has not run yet - call drain() first")

    def result(self, timeout=None):
        self._ensure_done()
        return super().result(timeout)

    def exception(self, timeout=None):
        self._ensure_done()
        return super().exception(timeout)


class DummyPool:
    """A thread-pool double that records submits without running them.

    `submits` holds `(fn.__name__, args, kwargs)` for assertions by name,
    `raw` holds the callables themselves; drain() runs one generation of them.
    submit() returns a real Future that drain() completes with the task's
    result or exception (its done-callbacks fire then); reading it before
    drain() raises RuntimeError instead of blocking forever."""

    def __init__(self):
        self.submits: list[tuple[str, tuple, dict]] = []
        self.raw: list[tuple[Callable, tuple, dict]] = []
        self._futures: dict[int, Future] = {}   # id(entry in raw) -> its Future

    def submit(self, fn, *a, **kw):
        self.submits.append((getattr(fn, "__name__", str(fn)), a, kw))
        entry = (fn, a, kw)
        self.raw.append(entry)
        fut = _PendingFuture()
        self._futures[id(entry)] = fut
        return fut

    def drain(self) -> list:
        """Run the calls submitted so far, once; anything they submit while
        running stays queued for the next drain. Returns their results.

        Like the pool it stands in for, one failing task does not stop the
        others of its generation: every task runs and every Future completes
        (a task cancelled before drain() is skipped); the first failure is
        then re-raised so a test cannot miss it."""
        batch, self.raw = self.raw, []
        results: list = []
        first_error: Exception | None = None
        for entry in batch:
            fn, a, kw = entry
            fut = self._futures.pop(id(entry), None)
            if fut is not None and not fut.set_running_or_notify_cancel():
                continue
            try:
                value = fn(*a, **kw)
            except Exception as e:
                if fut is not None:
                    fut.set_exception(e)
                if first_error is None:
                    first_error = e
                continue
            if fut is not None:
                fut.set_result(value)
            results.append(value)
        if first_error is not None:
            raise first_error
        return results


class SyncPool:
    """A thread-pool double that runs the submitted call inline (for tests of
    the heavy action itself). submit() returns the completed Future of that
    run - the task's result or its exception - so done-callbacks fire at once
    and result() / exception() answer as after a real pool finished the task."""

    def submit(self, fn, *a, **kw):
        fut: Future = Future()
        try:
            fut.set_result(fn(*a, **kw))
        except Exception as e:
            fut.set_exception(e)
        return fut


class DenyAuth:
    """An auth object that lets nobody in: for log-hygiene tests of the
    unauthorized path."""

    def is_authorized(self, *a, **kw) -> bool:
        return False

    def try_auth(self, *a, **kw):
        return None


def methods(sent: list) -> list[str]:
    """The Bot-API method names in the order they were called."""
    return [m for m, _ in sent]


def texts(sent: list, methods: Iterable[str] = ("sendMessage",)) -> list[str]:
    """The `text` of every recorded call whose method is in `methods`."""
    wanted = set(methods)
    return [kw.get("text", "") for m, kw in sent if m in wanted]


def edits(sent: list) -> list[str]:
    """The texts of the recorded editMessageText calls."""
    return texts(sent, ("editMessageText",))


def acks(sent: list) -> list[dict]:
    """The kwargs of the recorded answerCallbackQuery calls."""
    return [kw for m, kw in sent if m == "answerCallbackQuery"]


def ack_texts(sent: list) -> list[str]:
    """The toasts of the recorded answerCallbackQuery calls: the `text` of
    each, "" for an answer that showed none."""
    return [kw.get("text", "") for kw in acks(sent)]


def submitted(pool: DummyPool) -> list[str]:
    """The names of the functions submitted to a DummyPool, in order."""
    return [name for name, _, _ in pool.submits]


def kb_buttons(markup, *, strict: bool = False) -> list[dict]:
    """The buttons of an inline keyboard as one flat list, row by row. `markup`
    is a `reply_markup` as the bot sent it: the dict, the JSON string a
    multipart upload carries, or None. A markup without `inline_keyboard` (a
    reply keyboard, a keyboard removal) has no such buttons.

    A check "for every button" passes over an empty list whatever the bot
    sent. `strict=True` closes that: a markup without `inline_keyboard`, or
    with not a single button in it, raises AssertionError."""
    if isinstance(markup, str):
        markup = json.loads(markup)
    rows = markup.get("inline_keyboard") if isinstance(markup, dict) else None
    buttons = [button for row in rows or () for button in row]
    if strict and rows is None:
        raise AssertionError(f"the markup has no inline keyboard: {markup!r}")
    if strict and not buttons:
        raise AssertionError(f"the inline keyboard has no buttons: {markup!r}")
    return buttons


def kb_callbacks(markup, *, strict: bool = False) -> list[str]:
    """The `callback_data` of the inline buttons of `markup`, in order; a
    button that carries none (a URL button) is left out. With `strict=True`
    such a button raises AssertionError, and so does a markup without buttons
    (see kb_buttons)."""
    buttons = kb_buttons(markup, strict=strict)
    bare = [button for button in buttons if "callback_data" not in button]
    if strict and bare:
        raise AssertionError(f"inline buttons without callback_data: {bare!r}")
    return [button["callback_data"] for button in buttons if "callback_data" in button]


def kb_texts(markup, *, strict: bool = False) -> list[str]:
    """The labels of the inline buttons of `markup`, in order; a button without
    `text` gives "". With `strict=True` such a button raises AssertionError,
    and so does a markup without buttons (see kb_buttons)."""
    buttons = kb_buttons(markup, strict=strict)
    bare = [button for button in buttons if "text" not in button]
    if strict and bare:
        raise AssertionError(f"inline buttons without text: {bare!r}")
    return [button.get("text", "") for button in buttons]


# ---------------------------------------------------------------- update builders

def cb_update(chat_id, data, msg_id=8, *, cb_id="acb", chat_type="private", first_name="T",
              with_from=True, from_extra=None, chat_extra=None, wrap=False) -> dict:
    """A callback_query as the handler tests feed it: `{"id", "from", "message",
    "data"}` for a tap on an inline button in chat `chat_id`. `from_extra` /
    `chat_extra` add fields to the `from` / `chat` objects (a username, a
    language code, a group title); `with_from=False` leaves `from` out;
    `wrap=True` returns the whole update (`{"callback_query": ...}`)."""
    cb: dict = {"id": cb_id}
    if with_from:
        cb["from"] = {"id": chat_id, "first_name": first_name, **(from_extra or {})}
    cb["message"] = {"message_id": msg_id,
                     "chat": {"id": chat_id, "type": chat_type, **(chat_extra or {})}}
    cb["data"] = data
    return {"callback_query": cb} if wrap else cb


def msg_update(chat_id, text, msg_id=1, *, chat_type="private", first_name="T",
               with_from=True, from_extra=None, chat_extra=None, wrap=False) -> dict:
    """A message as the handler tests feed it: `{"message_id", "chat", "from",
    "text"}` for `text` typed in chat `chat_id`. The keyword options are those
    of `cb_update`; `wrap=True` returns the whole update (`{"message": ...}`)."""
    msg: dict = {"message_id": msg_id,
                 "chat": {"id": chat_id, "type": chat_type, **(chat_extra or {})}}
    if with_from:
        msg["from"] = {"id": chat_id, "first_name": first_name, **(from_extra or {})}
    msg["text"] = text
    return {"message": msg} if wrap else msg


# ---------------------------------------------------------------- overlap probe

class OverlapProbe:
    """Do two calls ever run the guarded step at the same time? The answer
    without a sleep in the test.

    A test of a lock used to widen the race with a short sleep inside the
    guarded step and start two threads; on a loaded runner the first thread is
    through before the second starts, and the test stays green with the lock
    removed. Here the order rests on events: put `enter()` into the stub of the
    guarded step and hand the calls to `run()`.

        probe = OverlapProbe()
        monkeypatch.setattr(source, "register", lambda *a, **k: probe.enter() or (True, "OK"))
        probe.run(lambda: submit(100), lambda: submit(200))
        assert probe.max_inside == 1

    `run(*calls)` runs each call in a thread of its own: the first one alone,
    the others once it is inside the step (or has returned without reaching
    it). The first call to enter stays inside until another one enters - an
    overlap, reported at once - or until `settle` seconds have passed since
    the last of the other calls began to run: by then a call that is not held
    by the guard would have arrived. The clock starts when the other threads
    actually run, so a runner that is slow to start a thread takes nothing
    from it; `settle` only has to cover the way from the start of a call to
    the guarded step. The first call leaves at once when every other call has
    returned, since nobody is left to overlap with. So a guarded step costs
    the test `settle` seconds and an unguarded one costs nothing. `run`
    returns the calls' results in the order given and re-raises the first
    error a call raised; calls still running after `timeout` seconds fail the
    test (AssertionError).

    `max_inside` is the most calls seen inside the step at once: 1 - they went
    one at a time, 2 or more - they overlapped, 0 - no call reached the step.
    `enter()` works without `run()` as well, for a test that starts its own
    threads: the first caller then waits `settle` seconds from its own entry.
    Make a new probe for each measurement."""

    def __init__(self, *, settle: float = 1.0, timeout: float = 30.0):
        self.settle = settle
        self.timeout = timeout
        self.max_inside = 0
        self._cond = threading.Condition()
        self._inside = 0
        self._entries = 0                          # entries into the step in this round
        self._calls = 0                            # calls of this run()
        self._begun = 0                            # ... how many of them have begun to run
        self._last_begun = 0.0                     # ... and when the latest one did
        self._returned = 0                         # ... how many of them are over
        self._driven = False                       # a run() is in charge of the starts
        self._abandoned = False                    # run() gave up: nobody is held any longer

    def enter(self) -> None:
        """Mark the calling thread as inside the guarded step; the first caller
        is held there until a second one enters or the settle time is over."""
        with self._cond:
            self._inside += 1
            self._entries += 1
            self.max_inside = max(self.max_inside, self._inside)
            self._cond.notify_all()
            try:
                if self._entries == 1:
                    self._hold(time.monotonic())
            finally:
                self._inside -= 1

    def _hold(self, entered: float) -> None:
        # Called with the condition held; the wait lets the other threads in.
        while self._entries < 2 and not self._abandoned:
            if self._driven and self._begun < self._calls:
                leave_at = entered + self.timeout       # some of the other calls are yet to begin
            elif self._driven and self._returned >= self._calls - 1:
                return                                  # every other call is over: nobody to wait for
            else:
                leave_at = (self._last_begun if self._driven else entered) + self.settle
            remaining = leave_at - time.monotonic()
            if remaining <= 0:
                return
            self._cond.wait(remaining)

    def run(self, *calls: Callable[[], object]) -> list:
        """Run `calls` (two or more), the second and later ones once the first
        is inside the step; see the class docstring."""
        if len(calls) < 2:
            raise ValueError("OverlapProbe.run needs at least two calls: one has nothing to overlap with")
        results: list = [None] * len(calls)
        errors: list[BaseException | None] = [None] * len(calls)

        def runner(index: int, call: Callable[[], object]) -> None:
            with self._cond:
                self._begun += 1
                self._last_begun = time.monotonic()
                self._cond.notify_all()
            try:
                results[index] = call()
            except BaseException as error:     # a pytest.fail() in a stub must reach the test too
                errors[index] = error
            finally:
                with self._cond:
                    self._returned += 1
                    self._cond.notify_all()

        threads = [threading.Thread(target=runner, args=(index, call), daemon=True,
                                    name=f"overlap-probe-call-{index + 1}")
                   for index, call in enumerate(calls)]
        deadline = time.monotonic() + self.timeout
        with self._cond:
            self._entries = self._begun = self._returned = 0
            self._calls = len(calls)
            self._driven, self._abandoned = True, False
        threads[0].start()
        with self._cond:
            self._cond.wait_for(lambda: self._entries or self._returned,
                                timeout=max(0.0, deadline - time.monotonic()))
        for thread in threads[1:]:
            thread.start()
        for thread in threads:
            thread.join(max(0.0, deadline - time.monotonic()))
        stuck = [str(index + 1) for index, thread in enumerate(threads) if thread.is_alive()]
        with self._cond:
            self._driven = False
            if stuck:
                self._abandoned = True
                self._cond.notify_all()
        if stuck:
            raise AssertionError(
                f"OverlapProbe: {len(stuck)} of {len(calls)} calls still running after "
                f"{self.timeout:g} s (call {', '.join(stuck)}): a deadlock, or a step that never returns")
        for error in errors:
            if error is not None:
                raise error
        return results


# ----------------------------------------------------------------- suite guards

_redact = make_redactor(mask="***")


def redact_bot_token(target) -> str:
    """A report must never echo a bot token. The same masking as the bots' logs
    (tg_common.log_redact): the Bot-API URL form becomes /bot***, and a bare
    token of any bot becomes <redacted-token>."""
    return _redact(target)


def _sendmsg_address(args):
    """Where socket.sendmsg(buffers[, ancdata[, flags[, address]]]) is told to
    send: `args` are the arguments after the socket, positional only, and the
    address is the fourth. None when the call names none."""
    return args[3] if len(args) > 3 else None


def block_real_network(monkeypatch) -> list[str]:
    """Replace every way out of the process - a DNS lookup (getaddrinfo, the first
    step of any requests/urllib call, gethostbyname, gethostbyname_ex,
    gethostbyaddr, and getnameinfo when it has to look a name up), a raw
    socket connect or connect_ex, a datagram sent with
    sendto or with sendmsg to an explicit address, the connect and the addressed
    sendto of asyncio's proactor loop, requests.Session.request and
    urllib.request.urlopen - by a stub that records the target and raises what
    the real call raises offline (connect_ex returns an error code: it never
    raises for a failed connect). Returns the list the stubs record into
    (`"<where> <target>"`, bot tokens redacted).

    The DNS stub keeps the real call's first step: a str host goes through the
    idna codec, so an empty or over-long label raises UnicodeError before any
    attempt is recorded - the same failure getaddrinfo gives offline.

    socket.socketpair() keeps working: on Windows it is a loopback listen plus
    a connect inside this process (asyncio makes one for every event loop), so
    that one connect goes through; any other connect, loopback too, is blocked.

    asyncio's proactor loop (the default loop on Windows) does its socket I/O
    through IocpProactor, past the socket methods, so the proactor's connect
    and sendto are stubbed as well. A call that names no address is not a way
    out and goes on to the real method: sendmsg can then only use a connection
    made earlier, and making one is blocked; the proactor's sendto refuses a
    missing address itself. A stub whose target the platform does not have
    (sendmsg on Windows, the proactor elsewhere) is not installed.

    getnameinfo with NI_NUMERICHOST only formats the address it is given: no
    lookup, not a way out, so it goes on to the real function. Any other
    getnameinfo is a reverse DNS lookup and is blocked like the lookups above.

    Not closed: a named pipe a proactor loop connects to
    (create_pipe_connection)."""
    attempts: list[str] = []
    real_connect = socket.socket.connect
    real_socketpair = socket.socketpair
    real_getnameinfo = socket.getnameinfo
    pairing = threading.local()

    def _stub(where, target_of, exc):
        def blocked(*args, **kwargs):
            attempts.append(redact_bot_token(f"{where} {target_of(*args, **kwargs)}"))
            raise exc(f"tests must not use the network: {where}")
        return blocked

    blocked_connect = _stub("socket.connect", lambda self, address, *a, **k: address, OSError)

    def connect(self, address, *args, **kwargs):
        if getattr(pairing, "active", False):
            return real_connect(self, address, *args, **kwargs)
        return blocked_connect(self, address, *args, **kwargs)

    def connect_ex(self, address, *args, **kwargs):
        # connect_ex answers a failed connect with its error code, it does not raise.
        attempts.append(redact_bot_token(f"socket.connect_ex {address}"))
        return errno.ENETUNREACH

    def socketpair(*args, **kwargs):
        pairing.active = True
        try:
            return real_socketpair(*args, **kwargs)
        finally:
            pairing.active = False

    def _addressed_only(real, where, address_of):
        # Blocks the call that names an address. One that names none is not a
        # way out: it goes on to the real method.
        blocked = _stub(where, address_of, OSError)

        def guarded(*args, **kwargs):
            if address_of(*args, **kwargs) is None:
                return real(*args, **kwargs)
            return blocked(*args, **kwargs)
        return guarded

    def dns_target(host, *a, **k):
        # The real getaddrinfo encodes a str host with the idna codec before any
        # lookup, so an empty or over-long label is a UnicodeError raised here,
        # before the attempt is recorded - never a gaierror.
        if isinstance(host, str):
            host.encode("idna")
        return host

    blocked_getnameinfo = _stub("socket.getnameinfo", lambda sockaddr, flags: sockaddr,
                                socket.gaierror)

    def getnameinfo(sockaddr, flags):
        # With NI_NUMERICHOST the call only formats the address it is given:
        # nothing is looked up, so it goes on to the real function.
        if flags & socket.NI_NUMERICHOST:
            return real_getnameinfo(sockaddr, flags)
        return blocked_getnameinfo(sockaddr, flags)

    monkeypatch.setattr(socket, "getaddrinfo",
                        _stub("socket.getaddrinfo", dns_target, socket.gaierror))
    for lookup, error in (("gethostbyname", socket.gaierror), ("gethostbyname_ex", socket.gaierror),
                          ("gethostbyaddr", socket.herror)):
        monkeypatch.setattr(socket, lookup, _stub(f"socket.{lookup}", dns_target, error))
    monkeypatch.setattr(socket, "getnameinfo", getnameinfo)
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket.socket, "sendto",
                        _stub("socket.sendto", lambda self, data, *rest, **k: rest[-1] if rest else None,
                              OSError))
    monkeypatch.setattr(socket, "socketpair", socketpair)
    if hasattr(socket.socket, "sendmsg"):  # a Windows socket has none
        monkeypatch.setattr(socket.socket, "sendmsg",
                            _addressed_only(socket.socket.sendmsg, "socket.sendmsg",
                                            lambda self, *args, **kwargs: _sendmsg_address(args)))
    if sys.platform == "win32":
        # asyncio's proactor loop connects and sends datagrams through IocpProactor
        # (ConnectEx, WSAConnect, WSASendTo), past the socket methods stubbed above.
        # The module exists on Windows only, hence the import here.
        from asyncio.windows_events import IocpProactor
        monkeypatch.setattr(IocpProactor, "connect",
                            _stub("asyncio.IocpProactor.connect",
                                  lambda self, conn, address, *a, **k: address, OSError))
        monkeypatch.setattr(IocpProactor, "sendto",
                            _addressed_only(IocpProactor.sendto, "asyncio.IocpProactor.sendto",
                                            lambda self, conn, buf, flags=0, addr=None: addr))
    monkeypatch.setattr(urllib.request, "urlopen",
                        _stub("urllib.request.urlopen",
                              lambda url, *a, **k: getattr(url, "full_url", url),
                              urllib.error.URLError))
    monkeypatch.setattr(requests.Session, "request",
                        _stub("requests", lambda self, method, url, *a, **k: f"{method} {url}",
                              requests.ConnectionError))
    return attempts


@pytest.fixture
def no_real_network(monkeypatch):
    """No test may leave the process. Production code swallows the offline errors
    by design (a retry, then a warning), so blocking alone would leave such a
    test GREEN and slow: the teardown fails the test that tried (pytest reports
    it as an ERROR at teardown), naming every target. A test that must provoke a
    blocked call on purpose clears the list this fixture yields."""
    attempts = block_real_network(monkeypatch)
    yield attempts
    if attempts:
        pytest.fail("test attempted real network I/O: " + "; ".join(attempts))


class Tripwire:
    """Stand-in for a module attribute whose first use IS the failure: reading an
    attribute of it, calling it, using it as a path, turning it into a string,
    entering it with `with`, iterating or indexing it raises AssertionError
    naming what was reached and the hint, and records that error. Dunder
    lookups raise AttributeError instead, so hasattr, getattr with a default,
    inspect and copy see a plain object; repr() stays safe for pytest's reports."""

    def __init__(self, label: str, hint: str):
        self._label = label
        self._hint = hint
        self._trips: list[AssertionError] = []

    def _wire_fields(self) -> dict:
        # Past __getattr__: copy.copy builds the new instance before it sets its
        # state, and looking the missing fields up through __getattr__ would recurse.
        return object.__getattribute__(self, "__dict__")

    def _wire_trip(self, what: str):
        fields = self._wire_fields()
        error = AssertionError(f"test reached {fields.get('_label', 'a tripwire')}{what}"
                               f" - {fields.get('_hint', '')}")
        fields.setdefault("_trips", []).append(error)
        raise error

    def __getattr__(self, name):
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        self._wire_trip(f".{name}")

    def __call__(self, *args, **kwargs):
        self._wire_trip("()")

    def __fspath__(self):
        self._wire_trip(" (used as a path)")

    def __str__(self):
        self._wire_trip(" (turned into a string)")

    def __enter__(self):
        self._wire_trip(" (entered as a context)")

    def __exit__(self, *exc_info):
        return False

    def __iter__(self):
        self._wire_trip(" (iterated)")

    def __getitem__(self, key):
        self._wire_trip(f"[{key!r}]")

    def __repr__(self):
        return f"<Tripwire {self._wire_fields().get('_label', '?')}>"


def attribute_tripwire(monkeypatch, module, name: str, hint: str, *,
                       request=None) -> Tripwire:
    """Swap `module.<name>` for a Tripwire for the duration of the test: the first
    use of it fails with `<module>.<name>...` and the hint (what the test should
    have put there instead). A test that monkeypatches the attribute itself
    afterwards wins - its monkeypatch runs later. Returns the tripwire so a
    fixture can yield it.

    Production code that wraps the use in `except Exception` swallows the
    AssertionError and the test can pass without a word. Given the fixture's
    `request`, the teardown fails such a test (an ERROR at teardown): every
    recorded error must have passed through the test module's own code - the
    test failed on it or expected it with pytest.raises."""
    tripwire = Tripwire(f"{module.__name__}.{name}", hint)
    monkeypatch.setattr(module, name, tripwire)
    if request is not None:
        test_file = str(request.path)

        def _no_swallowed_trips():
            swallowed = _swallowed_trips(tripwire, test_file)
            if swallowed:
                pytest.fail("the code under test caught the tripwire and went on: "
                            + "; ".join(swallowed), pytrace=False)
        request.addfinalizer(_no_swallowed_trips)
    return tripwire


def _swallowed_trips(tripwire: Tripwire, test_file: str) -> list[str]:
    """The recorded errors of `tripwire` that never passed through a frame of
    `test_file`: caught by the code under test, or raised in another thread."""
    test_file = os.path.normcase(os.path.abspath(test_file))
    swallowed = []
    for error in tripwire._wire_fields().get("_trips", []):
        tb = error.__traceback__
        while tb is not None and \
                os.path.normcase(os.path.abspath(tb.tb_frame.f_code.co_filename)) != test_file:
            tb = tb.tb_next
        if tb is None:
            swallowed.append(str(error))
    return swallowed


# The callers whose os._exit is meant: pytest-timeout ends a hung run with
# os._exit(1), and the plugins of pytest itself own their process.
_EXIT_OWNERS = frozenset({"_pytest", "pytest_timeout", "xdist"})


def _guard_hard_exit(real_exit: Callable[[int], None], calls: list[str]) -> Callable[[int], None]:
    """An os._exit for the test process: a call records itself into `calls` and
    trips (AssertionError in the calling thread) instead of ending the process.
    A forked child and pytest's own machinery keep the real one - a child that
    tripped would carry on as a second pytest run."""
    tripwire = Tripwire("os._exit", "stub the code path that ends the process "
                                    "(a self-restart, a fatal handler) in the test")
    owner_pid = os.getpid()

    def hard_exit(code):
        caller = sys._getframe(1).f_globals.get("__name__", "")
        if os.getpid() != owner_pid or caller.partition(".")[0] in _EXIT_OWNERS:
            return real_exit(code)
        calls.append(f"os._exit({code!r}) during "
                     f"{os.environ.get('PYTEST_CURRENT_TEST', 'the session')} "
                     f"(thread {threading.current_thread().name})")
        tripwire()
    return hard_exit


@pytest.fixture(scope="session")
def no_hard_exit():
    """os._exit ends pytest on the spot: no summary, no report, and with code 0 a
    CI step calls the unfinished run a success (a self-restart timer did exactly
    that). For the whole session a call trips instead and is recorded; the
    session teardown fails with the list, since a call from a background thread
    reaches pytest only as a warning. A test that calls os._exit on purpose
    clears the list this fixture yields."""
    calls: list[str] = []
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(os, "_exit", _guard_hard_exit(os._exit, calls))
        yield calls
    if calls:
        pytest.fail("the suite reached os._exit: " + "; ".join(calls), pytrace=False)


# ---------------------------------------------------------------- guard probes

def run_guard_probe(probe: Path, *, cwd: Path, basetemp: Path,
                    timeout: int = 300) -> tuple[int, str]:
    """Run `probe` - a test file whose tests break the suite's rules on purpose
    (a network attempt, an os._exit from a thread) - under a child pytest from
    `cwd` (the bot folder, so its conftest applies) with `basetemp` as the
    child's temp root, and return `(exit code, stdout + stderr)`. The report
    carries the teardown verdicts a test cannot observe from inside."""
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1")
    p = subprocess.run(
        [sys.executable, "-m", "pytest", str(probe), "-q", "-p", "no:cacheprovider",
         "--tb=line", "-rfE", f"--basetemp={basetemp}"],
        cwd=str(cwd), env=env, capture_output=True, text=True,
        encoding="utf-8", timeout=timeout)
    return p.returncode, p.stdout + p.stderr


def assert_guard_report(out: str, *, network: bool = True, hard_exit: bool = True,
                        probe: str = "tests/suite_guard_probe.py") -> None:
    """Check a probe report for the two standard verdicts: with `network`, the
    probe's `test_leaves_a_network_attempt` is an ERROR at teardown naming
    the target `https://example.invalid/suite-guard-probe`; with `hard_exit`,
    the run reports the os._exit(0) of `test_ends_the_process_from_a_thread`
    (`probe` is the test file's node id in the report). Fails with the whole
    report as the message."""
    if network:
        assert "ERROR at teardown of test_leaves_a_network_attempt" in out, out
        assert ("test attempted real network I/O: requests get "
                "https://example.invalid/suite-guard-probe") in out, out
    if hard_exit:
        assert (f"the suite reached os._exit: os._exit(0) during "
                f"{probe}::test_ends_the_process_from_a_thread") in out, out
