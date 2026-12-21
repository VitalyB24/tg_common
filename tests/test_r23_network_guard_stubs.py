"""The network guard of tg_common.testing also closes the ways out that pass by
getaddrinfo and socket.connect: connect_ex, a datagram sent with sendto and
the gethostbyname family. Each records its target into the list of the guard
and fails the way it does offline. The sockets here are bound to the loopback
interface, and with the guard at work nothing is sent at all."""
import errno
import os
import socket
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.testing import block_real_network


def _added_ways():
    return (socket.socket.connect_ex, socket.socket.sendto,
            socket.gethostbyname, socket.gethostbyname_ex, socket.gethostbyaddr)


def test_connect_ex_answers_with_an_error_code_and_is_recorded(monkeypatch):
    attempts = block_real_network(monkeypatch)
    with socket.socket() as listener, socket.socket() as client:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        address = listener.getsockname()
        client.settimeout(3)
        code = client.connect_ex(address)
    assert code == errno.ENETUNREACH               # a code, not an exception: that is how connect_ex fails
    assert attempts == [f"socket.connect_ex {address}"]


def test_a_datagram_sent_with_sendto_does_not_leave_the_socket_and_is_recorded(monkeypatch):
    attempts = block_real_network(monkeypatch)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver, \
            socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
        receiver.bind(("127.0.0.1", 0))
        address = receiver.getsockname()
        with pytest.raises(OSError, match="tests must not use the network: socket.sendto"):
            sender.sendto(b"dgram", address)
        with pytest.raises(OSError, match="tests must not use the network: socket.sendto"):
            sender.sendto(b"dgram", 0, address)    # the three-argument form: flags, then the address
        receiver.setblocking(False)
        with pytest.raises(BlockingIOError):
            receiver.recvfrom(16)                  # nothing arrived
    assert attempts == [f"socket.sendto {address}"] * 2


@pytest.mark.parametrize("name, error", [
    ("gethostbyname", socket.gaierror),
    ("gethostbyname_ex", socket.gaierror),
    ("gethostbyaddr", socket.herror),
])
def test_the_gethostby_family_is_stopped_before_any_lookup(monkeypatch, name, error):
    real = getattr(socket, name)
    attempts = block_real_network(monkeypatch)
    assert getattr(socket, name) is not real, f"socket.{name} is left as it is"
    with pytest.raises(error, match="tests must not use the network: socket." + name):
        getattr(socket, name)("127.0.0.1")
    assert attempts == [f"socket.{name} 127.0.0.1"]


def test_the_added_stubs_go_away_with_the_monkeypatch(monkeypatch):
    real = _added_ways()
    block_real_network(monkeypatch)
    assert all(now is not was for now, was in zip(_added_ways(), real))
    monkeypatch.undo()
    assert _added_ways() == real
