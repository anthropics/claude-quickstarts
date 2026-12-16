import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "image"))
import session_gateway as gateway  # noqa: E402

TOKEN = "a" * 43
OTHER = "b" * 43


@pytest.mark.parametrize(
    ("target", "headers", "expected"),
    [
        ("/", {"authorization": f"Bearer {TOKEN}"}, "forward"),
        ("/", {"cookie": f"{gateway.cookie_name(TOKEN)}={TOKEN}"}, "forward"),
        (f"/?x=1&session_token={TOKEN}", {}, "redirect"),
        ("/", {}, None),
        ("/", {"authorization": f"Bearer {OTHER}"}, None),
        # Another session's cookie, even when renamed to this session's cookie.
        ("/", {"cookie": f"{gateway.cookie_name(OTHER)}={OTHER}"}, None),
        ("/", {"cookie": f"{gateway.cookie_name(TOKEN)}={OTHER}"}, None),
        (f"/?session_token={TOKEN}&session_token={OTHER}", {}, None),
        ("/", {"cookie": '"unterminated'}, None),
    ],
)
def test_only_this_sessions_secret_is_accepted(target, headers, expected):
    assert gateway.authorize(TOKEN, target, headers) == expected


def test_redirect_drops_the_token_but_keeps_session_ports():
    assert (
        gateway.without_token(f"/vnc.html?session_token={TOKEN}&vnc_port=7080")
        == "/vnc.html?vnc_port=7080"
    )


async def exchange(request: bytes) -> tuple[bytes, list[bytes]]:
    """Send one request through the gateway to a recording upstream."""
    received = []

    async def upstream(reader, writer):
        received.append(await reader.readuntil(b"\r\n\r\n"))
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        await writer.drain()
        writer.close()

    service = await asyncio.start_server(upstream, "127.0.0.1", 0)
    port = service.sockets[0].getsockname()[1]
    proxy = await asyncio.start_server(
        lambda r, w: gateway.handle(TOKEN, port, r, w), "127.0.0.1", 0
    )
    reader, writer = await asyncio.open_connection(
        "127.0.0.1", proxy.sockets[0].getsockname()[1]
    )
    writer.write(request)
    await writer.drain()
    response = await reader.read()
    writer.close()
    proxy.close()
    service.close()
    return response, received


@pytest.mark.parametrize(
    ("authorization", "status", "forwarded"),
    [(TOKEN, b"HTTP/1.1 200 OK", 1), (OTHER, b"HTTP/1.1 403 Forbidden", 0)],
)
def test_refused_requests_never_reach_the_desktop(authorization, status, forwarded):
    request = f"GET / HTTP/1.1\r\nAuthorization: Bearer {authorization}\r\n\r\n"
    response, received = asyncio.run(exchange(request.encode()))
    assert (response.split(b"\r\n")[0], len(received)) == (status, forwarded)


def test_token_exchange_sets_a_host_only_cookie():
    response, received = asyncio.run(
        exchange(f"GET /?session_token={TOKEN} HTTP/1.1\r\n\r\n".encode())
    )
    headers = response.decode().split("\r\n")
    assert (headers[0], received) == ("HTTP/1.1 302 Found", [])
    assert "Location: /" in headers
    cookie = next(header for header in headers if header.startswith("Set-Cookie:"))
    assert "HttpOnly" in cookie and "Domain" not in cookie
