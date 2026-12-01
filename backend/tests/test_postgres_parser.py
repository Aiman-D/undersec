"""Wire-protocol tests: the proxy forwards to a (fake) upstream PostgreSQL and drops blocked queries."""

import asyncio
import struct

import pytest

import tcp_proxy


def msg(t: bytes, body: bytes) -> bytes:
    return t + struct.pack("!I", len(body) + 4) + body


def startup(user: str = "alice") -> bytes:
    params = b"user\x00" + user.encode() + b"\x00database\x00app\x00\x00"
    return struct.pack("!II", len(params) + 8, tcp_proxy.PROTOCOL_V3) + params


class FakePostgres:
    """Minimal upstream: trusts any startup, answers every Query with SELECT 1."""

    def __init__(self):
        self.seen: list[tuple[bytes, str | None]] = []
        self.users: list[str] = []

    async def handle(self, reader, writer):
        _, raw = await tcp_proxy.read_startup(reader)
        self.users.append(tcp_proxy.startup_user(raw))
        writer.write(b"R" + struct.pack("!II", 8, 0) + b"Z\x00\x00\x00\x05I")
        await writer.drain()
        while True:
            try:
                t, m = await tcp_proxy.read_message(reader)
            except asyncio.IncompleteReadError:
                break
            self.seen.append((t, tcp_proxy.extract_sql(t, m)))
            if t == b"Q":
                tag = b"SELECT 1\x00"
                writer.write(b"C" + struct.pack("!I", len(tag) + 4) + tag + b"Z\x00\x00\x00\x05I")
                await writer.drain()
            if t == b"X":
                break
        writer.close()


@pytest.fixture
async def proxy(monkeypatch):
    upstream = FakePostgres()
    up_srv = await asyncio.start_server(upstream.handle, "127.0.0.1", 0)
    monkeypatch.setattr(tcp_proxy, "UPSTREAM_HOST", "127.0.0.1")
    monkeypatch.setattr(tcp_proxy, "UPSTREAM_PORT", up_srv.sockets[0].getsockname()[1])

    async def no_report(*args, **kwargs):
        return None

    monkeypatch.setattr(tcp_proxy, "report", no_report)
    px_srv = await asyncio.start_server(tcp_proxy.handle_client, "127.0.0.1", 0)
    yield upstream, px_srv.sockets[0].getsockname()[1]
    px_srv.close()
    up_srv.close()


async def connect(port: int):
    r, w = await asyncio.open_connection("127.0.0.1", port)
    w.write(struct.pack("!II", 8, tcp_proxy.SSL_REQUEST))
    await w.drain()
    assert await r.readexactly(1) == b"N"
    w.write(startup())
    await w.drain()
    assert (await r.readexactly(15))[:1] == b"R"  # AuthenticationOk + ReadyForQuery relayed from upstream
    return r, w


def test_extract_sql_simple_and_extended():
    assert tcp_proxy.extract_sql(b"Q", msg(b"Q", b"SELECT 1\x00")) == "SELECT 1"
    assert tcp_proxy.extract_sql(b"P", msg(b"P", b"stmt1\x00SELECT $1\x00\x00\x00")) == "SELECT $1"
    assert tcp_proxy.extract_sql(b"S", msg(b"S", b"")) is None


async def test_allowed_query_is_forwarded_and_answered_by_upstream(proxy):
    upstream, port = proxy
    r, w = await connect(port)
    w.write(msg(b"Q", b"SELECT id FROM vehicles WHERE id = 7\x00"))
    await w.drain()
    reply = await r.readexactly(20)
    assert reply.startswith(b"C") and b"SELECT 1" in reply
    w.write(msg(b"X", b""))
    await w.drain()
    await asyncio.sleep(0.05)
    assert upstream.users == ["alice"]
    assert (b"Q", "SELECT id FROM vehicles WHERE id = 7") in upstream.seen


async def test_blocked_query_never_reaches_upstream(proxy):
    upstream, port = proxy
    r, w = await connect(port)
    w.write(msg(b"Q", b"SELECT * FROM users WHERE id = 1 OR 1=1\x00"))
    await w.drain()
    reply = await r.read(1000)
    assert reply[:1] == b"E" and b"UnderSec blocked" in reply
    assert await r.read(10) == b""  # socket dropped
    await asyncio.sleep(0.05)
    assert all("1=1" not in (sql or "") for _, sql in upstream.seen)


async def test_extended_protocol_parse_is_inspected(proxy):
    upstream, port = proxy
    r, w = await connect(port)
    w.write(msg(b"P", b"\x00SELECT * FROM t; DROP TABLE orders\x00\x00\x00"))
    await w.drain()
    reply = await r.read(1000)
    assert reply[:1] == b"E"
    await asyncio.sleep(0.05)
    assert upstream.seen == []
