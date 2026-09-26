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
"""
from __future__ import annotations

from collections.abc import Callable, Iterable

_DEFAULT_DYNAMIC = frozenset({555})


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


def isolate_auth(monkeypatch, auth, tmp_path, *, dynamic: Iterable[int] = _DEFAULT_DYNAMIC,
                 env_whitelist: Iterable[int] | None = None,
                 store_name: str = "authorized_chats.json") -> None:
    """Point a TgAuth at a temp store and reset its granted set, so /auth paths
    never write test chat ids into the live file. `env_whitelist` is set only
    when given (None leaves the bot's own whitelist alone)."""
    monkeypatch.setattr(auth, "store_path", tmp_path / store_name)
    monkeypatch.setattr(auth, "_dynamic", set(dynamic))
    if env_whitelist is not None:
        monkeypatch.setattr(auth, "env_whitelist", set(env_whitelist))


class _Future:
    def add_done_callback(self, cb) -> None:
        pass

    def result(self, timeout=None):
        return None


class DummyPool:
    """A thread-pool double that records submits without running them.

    `submits` holds `(fn.__name__, args, kwargs)` for assertions by name,
    `raw` holds the callables themselves; drain() runs one generation of them."""

    def __init__(self):
        self.submits: list[tuple[str, tuple, dict]] = []
        self.raw: list[tuple[Callable, tuple, dict]] = []

    def submit(self, fn, *a, **kw):
        self.submits.append((getattr(fn, "__name__", str(fn)), a, kw))
        self.raw.append((fn, a, kw))
        return _Future()

    def drain(self) -> list:
        """Run the calls submitted so far, once; anything they submit while
        running stays queued for the next drain. Returns their results."""
        batch, self.raw = self.raw, []
        return [fn(*a, **kw) for fn, a, kw in batch]


class SyncPool:
    """A thread-pool double that runs the submitted call inline (for tests of
    the heavy action itself); submit() returns None like the bots' copies."""

    def submit(self, fn, *a, **kw):
        fn(*a, **kw)
        return None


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


def submitted(pool: DummyPool) -> list[str]:
    """The names of the functions submitted to a DummyPool, in order."""
    return [name for name, _, _ in pool.submits]
