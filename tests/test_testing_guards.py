"""Tests for the suite guards in tg_common.testing: the network guard (nothing
leaves the process; the report names the target with the bot token redacted;
the test that let a call through is an ERROR at teardown unless it clears the
list; the in-process socketpair asyncio needs stays open), the attribute
tripwire (first use fails with the hint; dunder lookups stay plain Python; the
test's own later monkeypatch wins) and the hard-exit guard (os._exit trips
instead of ending the run; the session fails with every recorded call)."""
import asyncio
import copy
import inspect
import os
import re
import socket
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import tg_common
from tg_common import testing as tg_testing
from tg_common.testing import Tripwire, attribute_tripwire, block_real_network, redact_bot_token

no_real_network = tg_testing.no_real_network   # registers the shared fixture in this module


class _Url:
    def __str__(self):
        return "https://api.telegram.org/bot9:T-t/getMe"


_SUMMARY_LINE = re.compile(r"^=*\s*(\d+ \w+(?:, \d+ \w+)*) in \d+(?:\.\d+)?s\b", re.M)


def _outcome_counts(stdout: str) -> dict[str, int]:
    """Outcome counts from a child pytest's final summary line, e.g.
    "2 passed, 1 warning, 1 error in 0.07s" -> {"passed": 2, "error": 1}.
    Warnings are left out: a plugin of the host interpreter may add one (a
    deprecation notice) without changing what the guard under test did."""
    lines = _SUMMARY_LINE.findall(stdout)
    assert lines, stdout
    counts: dict[str, int] = {}
    for n, word in re.findall(r"(\d+) (\w+)", lines[-1]):
        word = {"errors": "error", "warnings": "warning"}.get(word, word)
        if word != "warning":
            counts[word] = int(n)
    return counts


@pytest.mark.parametrize("stdout, expected", [
    ("..\n2 passed, 1 error in 0.07s\n", {"passed": 2, "error": 1}),
    ("..\n2 passed, 1 warning, 1 error in 0.07s\n", {"passed": 2, "error": 1}),
    ("1 failed, 2 passed, 3 warnings, 2 errors in 1.13s\n", {"failed": 1, "passed": 2, "error": 2}),
    ("===== 2 passed in 61.20s (0:01:01) =====\n", {"passed": 2}),
    ("1 passed in 9.0s\n...\n2 passed, 1 error in 0.07s\n", {"passed": 2, "error": 1}),
    ("1 warning in 0.01s\n", {}),
])
def test_outcome_counts_reads_the_last_summary_line(stdout, expected):
    assert _outcome_counts(stdout) == expected


def test_outcome_counts_needs_a_summary_line():
    with pytest.raises(AssertionError):
        _outcome_counts("Traceback (most recent call last):\n  ...\n")


def test_redact_bot_token_hides_only_the_token_segment():
    url = "https://api.telegram.org/bot123456789:ZZE-fake-token_not-real/sendMessage"
    assert redact_bot_token(url) == "https://api.telegram.org/bot***/sendMessage"
    assert redact_bot_token("https://api.football-data.org/v4/matches") == \
        "https://api.football-data.org/v4/matches"
    assert redact_bot_token(_Url()) == "https://api.telegram.org/bot***/getMe"   # str() of any target


def test_redact_bot_token_masks_what_log_redact_masks():
    """The same masking as the bots' logs: the URL form even without a method
    after it, and a bare token of any bot anywhere in the text."""
    assert redact_bot_token("https://api.telegram.org/bot123456789:ZZE-fake?offset=1") == \
        "https://api.telegram.org/bot***?offset=1"
    bare = "123456789:" + "ZZEfakeTokenNotReal" * 2   # token-shaped, not a real one
    assert redact_bot_token(f"relay token={bare} sent") == "relay token=<redacted-token> sent"


def test_network_report_masks_a_bare_token_in_the_target(monkeypatch):
    attempts = block_real_network(monkeypatch)
    bare = "123456789:" + "ZZEfakeTokenNotReal" * 2
    with pytest.raises(requests.ConnectionError):
        requests.get(f"https://hooks.example.invalid/relay?token={bare}", timeout=1)
    assert attempts == ["requests get https://hooks.example.invalid/relay?token=<redacted-token>"]


def test_block_real_network_stubs_dns_socket_requests_and_urllib(monkeypatch):
    attempts = block_real_network(monkeypatch)
    with pytest.raises(socket.gaierror):
        socket.getaddrinfo("api.football-data.org", 443)
    with pytest.raises(OSError):
        socket.socket().connect(("93.184.216.34", 443))
    with pytest.raises(requests.ConnectionError):
        requests.Session().get("https://api.football-data.org/v4/competitions", timeout=1)
    with pytest.raises(requests.ConnectionError):
        requests.get("https://example.invalid/", timeout=1)   # module-level API: lower-case method
    with pytest.raises(urllib.error.URLError):
        urllib.request.urlopen("https://api.telegram.org/bot1:A/getMe", timeout=1)
    assert attempts == [
        "socket.getaddrinfo api.football-data.org",
        "socket.connect ('93.184.216.34', 443)",
        "requests GET https://api.football-data.org/v4/competitions",
        "requests get https://example.invalid/",
        "urllib.request.urlopen https://api.telegram.org/bot***/getMe",
    ]


def test_block_real_network_keeps_the_in_process_socketpair(monkeypatch):
    """asyncio builds every event loop's self-pipe with socket.socketpair(); on
    Windows that is a loopback listen + connect inside this process, not a way
    out. It must keep working; any other connect, loopback included, is blocked."""
    attempts = block_real_network(monkeypatch)
    a, b = socket.socketpair()
    try:
        a.sendall(b"x")
        assert b.recv(1) == b"x"
    finally:
        a.close()
        b.close()
    loop = asyncio.new_event_loop()
    try:
        assert loop.run_until_complete(asyncio.sleep(0, result=7)) == 7
    finally:
        loop.close()
    assert attempts == []
    with socket.socket() as s, pytest.raises(OSError):
        s.connect(("127.0.0.1", 9))
    assert attempts == ["socket.connect ('127.0.0.1', 9)"]


def test_no_real_network_fixture_records_and_redacts(no_real_network):
    fake = "https://api.telegram.org/bot123456789:ZZE-r14-fake-token-not-a-real-one-00/getMe"
    with pytest.raises(requests.ConnectionError):
        requests.get(fake, timeout=1)
    report = " ".join(no_real_network)
    assert "api.telegram.org" in report
    assert "ZZE-r14-fake-token" not in report, report
    no_real_network.clear()   # acknowledged: this test provoked the block on purpose


def test_no_real_network_fails_the_test_at_teardown_unless_cleared(tmp_path):
    """The teardown verdict can only be observed from outside the test: run a
    two-test file under a child pytest and read its summary (pytest reports a
    teardown failure as an ERROR of that test)."""
    parent = os.path.dirname(os.path.dirname(os.path.abspath(tg_common.__file__)))
    inner = tmp_path / "test_inner_guard.py"
    inner.write_text(
        "import sys\n"
        f"sys.path.insert(0, {parent!r})\n"
        "import requests\n"
        "from tg_common.testing import no_real_network  # noqa: F401\n"
        "\n"
        "def test_leaves_the_attempt_in_place(no_real_network):\n"
        "    try:\n"
        "        requests.get('https://api.telegram.org/bot123:FAKE-secret/getMe', timeout=1)\n"
        "    except requests.ConnectionError:\n"
        "        pass\n"
        "\n"
        "def test_clears_the_attempt(no_real_network):\n"
        "    try:\n"
        "        requests.get('https://example.invalid/', timeout=1)\n"
        "    except requests.ConnectionError:\n"
        "        pass\n"
        "    no_real_network.clear()\n",
        encoding="utf-8")
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1")
    p = subprocess.run([sys.executable, "-m", "pytest", str(inner), "-q", "-p", "no:cacheprovider",
                        "--tb=line", "-rfE"], cwd=str(tmp_path), env=env,
                       capture_output=True, text=True, encoding="utf-8", timeout=120)
    out = p.stdout + p.stderr
    assert p.returncode == 1, out
    assert _outcome_counts(p.stdout) == {"passed": 2, "error": 1}, out
    assert "ERROR at teardown of test_leaves_the_attempt_in_place" in out, out
    assert "test attempted real network I/O: requests get https://api.telegram.org/bot***/getMe" in out, out
    assert "FAKE-secret" not in out, out
    assert "test_clears_the_attempt" not in out.split("short test summary info")[-1], out


def test_attribute_tripwire_fails_on_first_use_with_the_hint(monkeypatch):
    mod = SimpleNamespace(__name__="bot", _conn="the live connection")
    wire = attribute_tripwire(monkeypatch, mod, "_conn", "give the test its own connection")
    assert isinstance(wire, Tripwire) and mod._conn is wire
    with pytest.raises(AssertionError, match=r"test reached bot\._conn\.execute - give the test"):
        mod._conn.execute("SELECT 1")
    with pytest.raises(AssertionError, match=r"bot\._conn\.cursor"):
        mod._conn.cursor()


def test_attribute_tripwire_yields_to_a_later_swap_and_is_undone_with_it():
    """An autouse fixture and the test body share ONE function-scoped monkeypatch:
    the test's later setattr wins for the test, and undo() restores the original."""
    mod = SimpleNamespace(__name__="bot", _conn="the live connection")
    mp = pytest.MonkeyPatch()
    attribute_tripwire(mp, mod, "_conn", "hint")
    assert isinstance(mod._conn, Tripwire)
    mp.setattr(mod, "_conn", "my own connection")   # the test's own swap wins
    assert mod._conn == "my own connection"
    mp.undo()
    assert mod._conn == "the live connection"


def test_tripwire_leaves_dunder_lookups_to_python():
    """hasattr / getattr with a default / inspect probe dunder names; those must
    answer like any plain object instead of tripping."""
    wire = Tripwire("bot._conn", "hint")
    assert not hasattr(wire, "__wrapped__")
    assert getattr(wire, "__deepcopy__", None) is None
    assert inspect.unwrap(wire) is wire
    with pytest.raises(AttributeError):
        wire.__length_hint__   # noqa: B018 - the lookup is the test


def test_tripwire_survives_copy_and_the_copy_still_trips():
    wire = Tripwire("bot._conn", "use db.connect(':memory:')")
    for dup in (copy.copy(wire), copy.deepcopy(wire)):
        assert isinstance(dup, Tripwire) and dup is not wire
        with pytest.raises(AssertionError, match=r"test reached bot\._conn\.execute - use db"):
            dup.execute("SELECT 1")


def test_tripwire_still_trips_on_a_probe_of_an_ordinary_name():
    """A test that asks the live connection whether it has `execute` is using it."""
    wire = Tripwire("bot._conn", "hint")
    with pytest.raises(AssertionError, match=r"bot\._conn\.execute"):
        hasattr(wire, "execute")
    with pytest.raises(AssertionError, match=r"bot\._conn\.cursor"):
        getattr(wire, "cursor", None)


def test_tripwire_trips_when_called():
    """A callable attribute (a connection factory, os._exit) can be a tripwire too."""
    wire = Tripwire("db._connect", "request the fresh_db fixture")
    with pytest.raises(AssertionError, match=r"test reached db\._connect\(\) - request the fresh_db"):
        wire()
    with pytest.raises(AssertionError, match=r"db\._connect\(\)"):
        wire(0, timeout=5)


def _enter(wire):
    with wire:
        pass


@pytest.mark.parametrize("use, reached", [
    (open, r"db\.DB_PATH \(used as a path\)"),
    (os.fspath, r"db\.DB_PATH \(used as a path\)"),
    (Path, r"db\.DB_PATH \(used as a path\)"),
    (sqlite3.connect, r"db\.DB_PATH \(used as a path\)"),
    (str, r"db\.DB_PATH \(turned into a string\)"),
    (lambda w: f"{w}.tmp", r"db\.DB_PATH \(turned into a string\)"),
    (_enter, r"db\.DB_PATH \(entered as a context\)"),
    (list, r"db\.DB_PATH \(iterated\)"),
    (lambda w: "k" in w, r"db\.DB_PATH \(iterated\)"),
    (lambda w: w["k"], r"db\.DB_PATH\['k'\]"),
])
def test_tripwire_trips_on_implicit_use(use, reached):
    """Python looks these up on the type, past __getattr__: a store path handed
    to open() or sqlite3, a connection entered with `with`, a collection
    iterated or indexed must fail with the hint too, not with a TypeError - and
    a path must never turn into the repr string (a junk file in the cwd)."""
    wire = Tripwire("db.DB_PATH", "hint")
    with pytest.raises(AssertionError, match=reached + " - hint"):
        use(wire)


def test_tripwire_repr_is_safe_and_names_the_attribute():
    """pytest renders values with repr(); that must never trip."""
    wire = Tripwire("bot._conn", "hint")
    assert repr(wire) == "<Tripwire bot._conn>"
    assert repr(copy.copy(wire)) == "<Tripwire bot._conn>"


_SWALLOWING_READER = (
    "def read_setting(wire):\n"
    "    try:\n"
    "        return wire()\n"
    "    except Exception:\n"
    "        return 'default'\n")


def test_swallowed_trips_are_the_ones_the_test_never_saw():
    """A use caught by the code under test (another file) is swallowed; a use
    the test expected with pytest.raises passed through this file."""
    wire = Tripwire("db._connect", "request the fresh_db fixture")
    prod: dict = {}
    exec(compile(_SWALLOWING_READER, "settings_module.py", "exec"), prod)
    assert prod["read_setting"](wire) == "default"
    with pytest.raises(AssertionError):
        wire()
    assert tg_testing._swallowed_trips(wire, __file__) == [
        "test reached db._connect() - request the fresh_db fixture"]


def test_attribute_tripwire_with_request_fails_a_test_whose_use_was_swallowed(tmp_path):
    """Only visible from outside (the verdict comes at teardown): under a child
    pytest, a swallowed use is an ERROR at teardown; a use the test failed on
    or expected is reported once, as usual."""
    parent = os.path.dirname(os.path.dirname(os.path.abspath(tg_common.__file__)))
    (tmp_path / "settings_module.py").write_text(
        "import store\n"
        "\n"
        "def read_setting():\n"
        "    try:\n"
        "        return store.connect()\n"
        "    except Exception:\n"
        "        return 'default'\n", encoding="utf-8")
    (tmp_path / "store.py").write_text("def connect():\n    return 'the live store'\n",
                                       encoding="utf-8")
    inner = tmp_path / "test_inner_tripwire.py"
    inner.write_text(
        "import sys\n"
        f"sys.path.insert(0, {parent!r})\n"
        "import pytest\n"
        "import settings_module\n"
        "import store\n"
        "from tg_common import testing as tg_testing\n"
        "\n"
        "@pytest.fixture(autouse=True)\n"
        "def _no_live_store(request, monkeypatch):\n"
        "    yield tg_testing.attribute_tripwire(monkeypatch, store, 'connect',\n"
        "                                        'use a temp store', request=request)\n"
        "\n"
        "def test_swallowed_by_the_code_under_test():\n"
        "    assert settings_module.read_setting() == 'default'\n"
        "\n"
        "def test_fails_on_the_tripwire():\n"
        "    store.connect()\n"
        "\n"
        "def test_expects_the_tripwire():\n"
        "    with pytest.raises(AssertionError):\n"
        "        store.connect()\n",
        encoding="utf-8")
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1")
    p = subprocess.run([sys.executable, "-m", "pytest", str(inner), "-q", "-p", "no:cacheprovider",
                        "--tb=line", "-rfE"], cwd=str(tmp_path), env=env,
                       capture_output=True, text=True, encoding="utf-8", timeout=120)
    out = p.stdout + p.stderr
    assert p.returncode == 1, out
    assert _outcome_counts(p.stdout) == {"failed": 1, "passed": 2, "error": 1}, out
    assert "ERROR at teardown of test_swallowed_by_the_code_under_test" in out, out
    assert "the code under test caught the tripwire and went on: " \
           "test reached store.connect() - use a temp store" in out, out
    summary = out.split("short test summary info")[-1]
    assert "FAILED test_inner_tripwire.py::test_fails_on_the_tripwire" in summary, out
    assert "ERROR test_inner_tripwire.py::test_fails_on_the_tripwire" not in summary, out
    assert "test_expects_the_tripwire" not in summary, out


# ---------------------------------------------------------------- hard exit


def test_hard_exit_guard_trips_and_records_the_call():
    real, calls = [], []
    guard = tg_testing._guard_hard_exit(real.append, calls)
    with pytest.raises(AssertionError, match=r"test reached os\._exit\(\) - stub the code path"):
        guard(0)
    assert real == []
    assert len(calls) == 1 and calls[0].startswith("os._exit(0) during "), calls
    assert "MainThread" in calls[0]


def test_hard_exit_guard_keeps_the_real_exit_for_forks_and_pytest_timeout(monkeypatch):
    """A forked child must still exit (tripping would leave a second pytest
    running), and pytest-timeout ends a hung run with os._exit on purpose."""
    real, calls = [], []
    guard = tg_testing._guard_hard_exit(real.append, calls)
    exec(compile("guard(1)", "pytest_timeout.py", "exec"),
         {"__name__": "pytest_timeout", "guard": guard})
    monkeypatch.setattr(os, "getpid", lambda: -1)   # now "another process"
    guard(3)
    assert real == [1, 3]
    assert calls == []


def test_no_hard_exit_keeps_the_run_alive_and_fails_the_session(tmp_path):
    """The session verdict can only be observed from outside: a thread calls
    os._exit(0) (what a self-restart timer does) under a child pytest. Without
    the guard that child dies with exit code 0 and no summary; with it the run
    reaches its summary and fails, naming the call."""
    parent = os.path.dirname(os.path.dirname(os.path.abspath(tg_common.__file__)))
    inner = tmp_path / "test_inner_exit.py"
    inner.write_text(
        "import os\n"
        "import sys\n"
        "import threading\n"
        f"sys.path.insert(0, {parent!r})\n"
        "import pytest\n"
        "from tg_common import testing as tg_testing\n"
        "\n"
        "no_hard_exit = tg_testing.no_hard_exit\n"
        "\n"
        "@pytest.fixture(autouse=True, scope='session')\n"
        "def _guard(no_hard_exit):\n"
        "    yield no_hard_exit\n"
        "\n"
        "def test_a_timer_ends_the_process():\n"
        "    t = threading.Thread(target=os._exit, args=(0,), name='restart-timer')\n"
        "    t.start()\n"
        "    t.join()\n"
        "\n"
        "def test_the_run_goes_on():\n"
        "    assert True\n",
        encoding="utf-8")
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1")
    p = subprocess.run([sys.executable, "-m", "pytest", str(inner), "-q", "-p", "no:cacheprovider",
                        "--tb=line", "-rfE"], cwd=str(tmp_path), env=env,
                       capture_output=True, text=True, encoding="utf-8", timeout=120)
    out = p.stdout + p.stderr
    assert p.returncode == 1, out
    assert _outcome_counts(p.stdout) == {"passed": 2, "error": 1}, out
    assert "the suite reached os._exit: os._exit(0) during" in out, out
    assert "restart-timer" in out, out
