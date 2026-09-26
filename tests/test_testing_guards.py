"""Tests for the suite guards in tg_common.testing: the network guard (nothing
leaves the process; the report names the target with the bot token redacted;
the test that let a call through is an ERROR at teardown unless it clears the
list) and the attribute tripwire (first use fails with the hint; the test's
own later monkeypatch wins)."""
import os
import socket
import subprocess
import sys
import urllib.error
import urllib.request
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


def test_redact_bot_token_hides_only_the_token_segment():
    url = "https://api.telegram.org/bot123456789:ZZE-fake-token_not-real/sendMessage"
    assert redact_bot_token(url) == "https://api.telegram.org/bot***/sendMessage"
    assert redact_bot_token("https://api.football-data.org/v4/matches") == \
        "https://api.football-data.org/v4/matches"
    assert redact_bot_token(_Url()) == "https://api.telegram.org/bot***/getMe"   # str() of any target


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
    assert "2 passed, 1 error" in out, out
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
