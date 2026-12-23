"""The network guard of tg_common.testing closes the reverse DNS lookup. A
getnameinfo call that has to look a name up lands in the list of the guard
and fails with socket.gaierror, loopback too. With NI_NUMERICHOST the call
only formats the address it is given - nothing is looked up - and goes on to
the real function. The real function is replaced by a recording one here, so
no test of this file asks a resolver."""
import os
import socket
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.testing import block_real_network

ADDRESS = ("192.0.2.1", 80)  # an address of the documentation range
FORMATTED = ("planted-host", "planted-service")


@pytest.fixture
def planted(monkeypatch):
    """A recording getnameinfo in place of the real one: the guard wraps the
    function it finds in the socket module, and nothing reaches a resolver."""
    calls = []

    def getnameinfo(sockaddr, flags):
        calls.append((sockaddr, flags))
        return FORMATTED

    monkeypatch.setattr(socket, "getnameinfo", getnameinfo)
    return calls


@pytest.mark.parametrize("flags", [
    0, socket.NI_NAMEREQD, socket.NI_NUMERICSERV, socket.NI_DGRAM, socket.NI_NOFQDN,
], ids=["no-flags", "name-required", "numeric-service-only", "datagram", "no-fqdn"])
def test_a_reverse_lookup_is_recorded_and_refused(monkeypatch, planted, flags):
    attempts = block_real_network(monkeypatch)
    with pytest.raises(socket.gaierror, match="tests must not use the network: socket.getnameinfo"):
        socket.getnameinfo(ADDRESS, flags)
    assert attempts == ["socket.getnameinfo ('192.0.2.1', 80)"]
    assert planted == []


def test_a_reverse_lookup_of_a_loopback_address_is_refused_as_well(monkeypatch, planted):
    attempts = block_real_network(monkeypatch)
    with pytest.raises(socket.gaierror):
        socket.getnameinfo(("127.0.0.1", 8080), 0)
    assert attempts == ["socket.getnameinfo ('127.0.0.1', 8080)"]
    assert planted == []


@pytest.mark.parametrize("flags", [
    socket.NI_NUMERICHOST,
    socket.NI_NUMERICHOST | socket.NI_NUMERICSERV,
    socket.NI_NUMERICHOST | socket.NI_DGRAM,
], ids=["numeric-host", "numeric-host-and-service", "numeric-host-datagram"])
def test_a_call_that_only_formats_the_address_goes_on_to_the_real_function(monkeypatch, planted, flags):
    attempts = block_real_network(monkeypatch)
    assert socket.getnameinfo(ADDRESS, flags) == FORMATTED
    assert planted == [(ADDRESS, flags)]
    assert attempts == []


def test_the_guard_keeps_the_arity_of_getnameinfo(monkeypatch, planted):
    attempts = block_real_network(monkeypatch)
    with pytest.raises(TypeError):
        socket.getnameinfo(ADDRESS)
    assert attempts == [] and planted == []
