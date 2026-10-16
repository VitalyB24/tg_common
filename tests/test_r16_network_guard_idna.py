"""Tests for the DNS stub of the network guard in tg_common.testing: like the
real socket.getaddrinfo it runs a str host through the idna codec first, so a
host with an empty or over-long label raises UnicodeError before anything is
recorded or blocked, while an ordinary host is still refused with gaierror and
recorded as an attempt."""
import os
import socket
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common import testing as tg_testing
from tg_common.testing import block_real_network

no_real_network = tg_testing.no_real_network   # registers the shared fixture in this module


def test_dns_stub_raises_unicode_error_for_an_over_long_label(monkeypatch):
    attempts = block_real_network(monkeypatch)
    with pytest.raises(UnicodeError):
        socket.getaddrinfo("a" * 64 + ".invalid", 80)
    assert attempts == []       # the real call fails before any lookup: nothing to record


def test_dns_stub_raises_unicode_error_for_an_empty_label(monkeypatch):
    attempts = block_real_network(monkeypatch)
    with pytest.raises(UnicodeError):
        socket.getaddrinfo("a..invalid", 80)
    assert attempts == []


def test_dns_stub_still_blocks_and_records_an_ordinary_host(no_real_network):
    with pytest.raises(socket.gaierror):
        socket.getaddrinfo("host.invalid", 80)
    assert no_real_network == ["socket.getaddrinfo host.invalid"]
    no_real_network.clear()     # provoked on purpose


def test_dns_stub_leaves_a_bytes_or_absent_host_to_the_block(monkeypatch):
    """Only a str host is idna-encoded by the real call; bytes and None go
    straight to the lookup, which the stub refuses as before."""
    attempts = block_real_network(monkeypatch)
    with pytest.raises(socket.gaierror):
        socket.getaddrinfo(b"host.invalid", 80)
    with pytest.raises(socket.gaierror):
        socket.getaddrinfo(None, 80)
    assert attempts == ["socket.getaddrinfo b'host.invalid'", "socket.getaddrinfo None"]
