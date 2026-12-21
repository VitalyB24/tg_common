"""The network guard of tg_common.testing closes two more ways out. The proactor
event loop of asyncio (the default loop on Windows) connects and sends
datagrams through IocpProactor and never calls the socket methods; a datagram
can also leave through sendmsg with an explicit address (POSIX). Each attempt
lands in the list of the guard and fails with OSError, loopback too; a call
that names no address goes on to the real method, and a stub whose target the
platform does not have is not installed. The sockets here are bound to the
loopback interface, and with the guard at work nothing is sent at all."""
import asyncio
import os
import socket
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common import testing
from tg_common.testing import block_real_network

ON_WINDOWS = sys.platform == "win32"
needs_proactor = pytest.mark.skipif(not ON_WINDOWS, reason="asyncio has a proactor event loop on Windows only")
needs_sendmsg = pytest.mark.skipif(not hasattr(socket.socket, "sendmsg"),
                                   reason="the sockets of this platform have no sendmsg")


def _proactor_ways():
    if not ON_WINDOWS:
        return []
    from asyncio.windows_events import IocpProactor
    return [IocpProactor.connect, IocpProactor.sendto]


def _more_ways():
    ways = _proactor_ways()
    if hasattr(socket.socket, "sendmsg"):
        ways.append(socket.socket.sendmsg)
    return ways


def _plant_sendmsg(monkeypatch):
    """A recording sendmsg on socket.socket in place of the real one (a Windows
    socket has none): the guard finds a sendmsg to stub on every platform, and
    nothing is ever sent."""
    passed = []

    def sendmsg(self, *args):
        passed.append(args)
        return 4

    monkeypatch.setattr(socket.socket, "sendmsg", sendmsg, raising=False)
    return passed


def _run_on_a_proactor_loop(make):
    loop = asyncio.ProactorEventLoop()
    try:
        return loop.run_until_complete(asyncio.wait_for(make(loop), timeout=10))
    finally:
        loop.close()


# ---- sendmsg ----

@pytest.mark.parametrize("args, address", [
    (([b"data"],), None),
    (([b"data"], []), None),
    (([b"data"], [], 0), None),
    (([b"data"], [], 0, None), None),
    (([b"data"], [], 0, ("192.0.2.1", 9)), ("192.0.2.1", 9)),
], ids=["buffers_only", "with_ancdata", "with_flags", "address_none", "address_given"])
def test_the_address_of_a_sendmsg_call_is_its_fourth_argument(args, address):
    read = getattr(testing, "_sendmsg_address", None)
    assert read is not None, "nothing in the guard reads the address of a sendmsg call"
    assert read(args) == address


def test_sendmsg_to_an_explicit_address_is_blocked_and_recorded(monkeypatch):
    passed = _plant_sendmsg(monkeypatch)
    attempts = block_real_network(monkeypatch)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
        with pytest.raises(OSError, match="tests must not use the network: socket.sendmsg"):
            sender.sendmsg([b"dgram"], [], 0, ("192.0.2.1", 9))
    assert passed == []                            # the socket's own sendmsg was not reached
    assert attempts == ["socket.sendmsg ('192.0.2.1', 9)"]


def test_sendmsg_without_an_address_goes_on_to_the_socket(monkeypatch):
    passed = _plant_sendmsg(monkeypatch)
    attempts = block_real_network(monkeypatch)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
        assert sender.sendmsg([b"data"]) == 4
        assert sender.sendmsg([b"data"], [], 0, None) == 4
    assert passed == [([b"data"],), ([b"data"], [], 0, None)]   # the arguments arrive as they were given
    assert attempts == []


@needs_sendmsg
def test_a_datagram_sent_with_sendmsg_to_an_address_does_not_leave_the_socket(monkeypatch):
    real = socket.socket.sendmsg
    attempts = block_real_network(monkeypatch)
    assert socket.socket.sendmsg is not real, "socket.sendmsg is left as it is"
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
        with pytest.raises(OSError, match="tests must not use the network: socket.sendmsg"):
            sender.sendmsg([b"dgram"], [], 0, ("192.0.2.1", 9))
    assert attempts == ["socket.sendmsg ('192.0.2.1', 9)"]


@needs_sendmsg
def test_sendmsg_on_a_connected_pair_still_delivers(monkeypatch):
    attempts = block_real_network(monkeypatch)
    left, right = socket.socketpair()
    with left, right:
        assert left.sendmsg([b"pa", b"ir"]) == 4
        assert right.recv(16) == b"pair"
    assert attempts == []


# ---- the proactor event loop ----

@needs_proactor
def test_a_proactor_loop_connection_to_a_loopback_listener_is_blocked_and_recorded(monkeypatch):
    attempts = block_real_network(monkeypatch)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        address = listener.getsockname()

        async def connect(loop):
            _, writer = await asyncio.open_connection(*address)
            writer.close()                         # reached only when the connection was made
            await writer.wait_closed()

        with pytest.raises(OSError, match="tests must not use the network: asyncio.IocpProactor.connect"):
            _run_on_a_proactor_loop(connect)
    assert attempts == [f"asyncio.IocpProactor.connect {address}"]


@needs_proactor
def test_a_proactor_loop_datagram_endpoint_with_a_remote_address_is_blocked_and_recorded(monkeypatch):
    attempts = block_real_network(monkeypatch)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
        receiver.bind(("127.0.0.1", 0))
        address = receiver.getsockname()

        async def open_endpoint(loop):
            transport, _ = await loop.create_datagram_endpoint(asyncio.DatagramProtocol, remote_addr=address)
            transport.close()                      # reached only when the socket was connected
            await asyncio.sleep(0)

        with pytest.raises(OSError, match="tests must not use the network: asyncio.IocpProactor.connect"):
            _run_on_a_proactor_loop(open_endpoint)
    assert attempts == [f"asyncio.IocpProactor.connect {address}"]


@needs_proactor
def test_a_proactor_loop_datagram_sent_to_an_address_does_not_leave_the_socket(monkeypatch):
    attempts = block_real_network(monkeypatch)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver, \
            socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
        receiver.bind(("127.0.0.1", 0))
        address = receiver.getsockname()
        sender.setblocking(False)

        async def send(loop):
            await loop.sock_sendto(sender, b"dgram", address)

        with pytest.raises(OSError, match="tests must not use the network: asyncio.IocpProactor.sendto"):
            _run_on_a_proactor_loop(send)
        receiver.setblocking(False)
        with pytest.raises(BlockingIOError):
            receiver.recvfrom(16)                  # nothing arrived
    assert attempts == [f"asyncio.IocpProactor.sendto {address}"]


@needs_proactor
def test_a_datagram_a_proactor_transport_fails_to_send_is_recorded_though_asyncio_swallows_the_error(monkeypatch):
    attempts = block_real_network(monkeypatch)
    errors = []

    class Protocol(asyncio.DatagramProtocol):
        def error_received(self, exc):
            errors.append(exc)

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
        receiver.bind(("127.0.0.1", 0))
        address = receiver.getsockname()

        async def send(loop):
            transport, _ = await loop.create_datagram_endpoint(Protocol, local_addr=("127.0.0.1", 0))
            try:
                transport.sendto(b"dgram", address)    # the transport hands the address over by keyword
                await asyncio.sleep(0)
            finally:
                transport.close()
                await asyncio.sleep(0)

        _run_on_a_proactor_loop(send)              # no exception: the transport gives it to error_received
        receiver.setblocking(False)
        with pytest.raises(BlockingIOError):
            receiver.recvfrom(16)                  # nothing arrived
    assert attempts == [f"asyncio.IocpProactor.sendto {address}"]
    assert [type(error) for error in errors] == [OSError]


@needs_proactor
def test_a_proactor_sendto_without_an_address_goes_on_to_the_proactor(monkeypatch):
    from asyncio.windows_events import IocpProactor
    passed = []
    monkeypatch.setattr(IocpProactor, "sendto",
                        lambda self, conn, buf, flags=0, addr=None: passed.append((buf, flags, addr)))
    attempts = block_real_network(monkeypatch)
    IocpProactor.sendto(object(), None, b"data")
    IocpProactor.sendto(object(), None, b"data", 0, None)
    IocpProactor.sendto(object(), None, b"data", addr=None)
    assert passed == [(b"data", 0, None)] * 3
    assert attempts == []


# ---- installing and removing the stubs ----

def test_the_stubs_of_the_proactor_and_of_sendmsg_go_away_with_the_monkeypatch(monkeypatch):
    real = _more_ways()
    assert real, "neither a proactor nor sendmsg on this platform"
    block_real_network(monkeypatch)
    assert all(now is not was for now, was in zip(_more_ways(), real))
    monkeypatch.undo()
    assert _more_ways() == real


def test_a_socket_class_without_sendmsg_gets_no_stub_for_it_and_keeps_the_other_stubs(monkeypatch):
    class Bare:                                    # what socket.socket offers on Windows: no sendmsg
        def connect(self, address):
            raise AssertionError("the connect of the class itself was reached")

        connect_ex = sendto = connect

    monkeypatch.setattr(socket, "socket", Bare)
    attempts = block_real_network(monkeypatch)
    assert not hasattr(Bare, "sendmsg")
    with pytest.raises(OSError, match="tests must not use the network: socket.connect"):
        Bare().connect(("192.0.2.1", 9))
    assert attempts == ["socket.connect ('192.0.2.1', 9)"]


def test_off_windows_the_guard_is_installed_without_touching_the_proactor(monkeypatch):
    before = _proactor_ways()                      # empty where there is no proactor at all
    monkeypatch.setattr(sys, "platform", "linux")
    attempts = block_real_network(monkeypatch)
    assert _proactor_ways() == before
    with pytest.raises(socket.gaierror, match="tests must not use the network: socket.getaddrinfo"):
        socket.getaddrinfo("host.invalid", 80)
    assert attempts == ["socket.getaddrinfo host.invalid"]
