"""UnderSec PostgreSQL v3 wire-protocol proxy.

Sits between an application and a real PostgreSQL server:

    app ──► UnderSec proxy (:6432) ──► PostgreSQL (UPSTREAM_HOST:UPSTREAM_PORT)

Every client→server message is framed and passed through unchanged, except
simple-protocol ``Query`` ('Q') and extended-protocol ``Parse`` ('P') messages,
whose SQL is inspected by ``app.core.sql_guard`` (Isolation Forest + AST DPI)
before it is forwarded. A BLOCKED query never reaches the database: the proxy
sends the client a FATAL ErrorResponse and drops both sockets. Server→client
traffic is relayed byte-for-byte, so authentication (md5 / SCRAM), result sets
and errors all behave exactly as with a direct connection.

    UPSTREAM_HOST=localhost UPSTREAM_PORT=5432 PROXY_PORT=6432 python tcp_proxy.py
    psql "host=localhost port=6432 user=app dbname=app sslmode=disable"

TLS between client and proxy is not supported (the proxy answers SSLRequest with 'N').
"""

from __future__ import annotations

import asyncio
import logging
import os
import struct

import httpx

from app.core.sql_guard import DEFAULT_THRESHOLD, inspect_query

log = logging.getLogger("undersec.proxy")

UPSTREAM_HOST = os.getenv("UPSTREAM_HOST", "localhost")
UPSTREAM_PORT = int(os.getenv("UPSTREAM_PORT", "5432"))
PROXY_HOST = os.getenv("PROXY_HOST", "0.0.0.0")
PROXY_PORT = int(os.getenv("PROXY_PORT", "6432"))
BLOCK_THRESHOLD = float(os.getenv("ML_BLOCK_THRESHOLD", str(DEFAULT_THRESHOLD)))
API_URL = os.getenv("UNDERSEC_API", "http://localhost:8000") + "/api/log_proxy_query"

SSL_REQUEST = 80877103
GSSENC_REQUEST = 80877104
CANCEL_REQUEST = 80877102
PROTOCOL_V3 = 196608


# ----------------------------------------------------------------- framing


async def read_startup(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    """Read an untyped startup-phase packet. Returns (code, raw bytes incl. length)."""
    head = await reader.readexactly(8)
    length, code = struct.unpack("!II", head)
    rest = await reader.readexactly(length - 8)
    return code, head + rest


async def read_message(reader: asyncio.StreamReader) -> tuple[bytes, bytes]:
    """Read one typed protocol message. Returns (type byte, raw bytes incl. header)."""
    head = await reader.readexactly(5)
    msg_type = head[:1]
    (length,) = struct.unpack("!I", head[1:])
    body = await reader.readexactly(length - 4)
    return msg_type, head + body


def extract_sql(msg_type: bytes, raw: bytes) -> str | None:
    body = raw[5:]
    if msg_type == b"Q":  # Query: String sql
        return body.rstrip(b"\x00").decode("utf-8", errors="replace")
    if msg_type == b"P":  # Parse: String name, String sql, Int16 nparams, ...
        _, _, rest = body.partition(b"\x00")
        sql, _, _ = rest.partition(b"\x00")
        return sql.decode("utf-8", errors="replace")
    return None


def startup_user(raw: bytes) -> str:
    """Pull the 'user' parameter out of a StartupMessage."""
    parts = raw[8:].split(b"\x00")
    for key, value in zip(parts[::2], parts[1::2], strict=False):
        if key == b"user":
            return value.decode(errors="replace")
    return "unknown"


def error_response(message: str, code: str = "42501") -> bytes:
    fields = b"SFATAL\x00VFATAL\x00C" + code.encode() + b"\x00M" + message.encode() + b"\x00\x00"
    return b"E" + struct.pack("!I", len(fields) + 4) + fields


# ------------------------------------------------------------------ relay


async def report(query: str, user: str, verdict: dict) -> None:
    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            await client.post(API_URL, json={"query": query, "user": user, "verdict": verdict})
    except Exception as e:  # logging must never break the data path
        log.debug("could not report to API: %s", e)


async def pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, asyncio.IncompleteReadError):
        pass
    finally:
        writer.close()


async def handle_client(c_reader: asyncio.StreamReader, c_writer: asyncio.StreamWriter) -> None:
    peer = c_writer.get_extra_info("peername")
    client_ip = peer[0] if peer else "?"
    u_writer = None
    try:
        code, raw = await read_startup(c_reader)
        while code in (SSL_REQUEST, GSSENC_REQUEST):
            c_writer.write(b"N")  # no TLS/GSS on the client leg
            await c_writer.drain()
            code, raw = await read_startup(c_reader)

        u_reader, u_writer = await asyncio.open_connection(UPSTREAM_HOST, UPSTREAM_PORT)
        u_writer.write(raw)
        await u_writer.drain()

        if code == CANCEL_REQUEST or code != PROTOCOL_V3:
            await pipe(u_reader, c_writer)
            return

        db_user = startup_user(raw)
        identity = f"{db_user}@{client_ip}"
        downstream = asyncio.create_task(pipe(u_reader, c_writer))

        while True:
            msg_type, msg = await read_message(c_reader)
            sql = extract_sql(msg_type, msg)

            if sql and sql.strip():
                verdict = inspect_query(sql, identity, BLOCK_THRESHOLD).to_dict()
                asyncio.create_task(report(sql, identity, verdict))
                if verdict["status"] == "BLOCKED":
                    rules = ", ".join(f["rule"] for f in verdict["findings"]) or "anomaly score"
                    log.warning("BLOCKED %s: %s (%s, score=%s)", identity, sql[:200], rules, verdict["score"])
                    downstream.cancel()
                    c_writer.write(error_response(f"UnderSec blocked this query ({rules})."))
                    await c_writer.drain()
                    return
                log.info("%s %s: %s", verdict["status"], identity, sql[:120])

            u_writer.write(msg)
            await u_writer.drain()
            if msg_type == b"X":  # Terminate
                break
        await downstream
    except (asyncio.IncompleteReadError, ConnectionError):
        pass
    except OSError as e:
        log.error("upstream %s:%s unreachable: %s", UPSTREAM_HOST, UPSTREAM_PORT, e)
        c_writer.write(error_response("UnderSec proxy cannot reach the database.", code="08006"))
    finally:
        for w in (c_writer, u_writer):
            if w is not None:
                w.close()


async def main() -> None:
    server = await asyncio.start_server(handle_client, PROXY_HOST, PROXY_PORT)
    log.info("UnderSec proxy listening on %s:%s -> %s:%s", PROXY_HOST, PROXY_PORT, UPSTREAM_HOST, UPSTREAM_PORT)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [proxy] %(message)s")
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
