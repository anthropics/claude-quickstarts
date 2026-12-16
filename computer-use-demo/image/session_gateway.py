"""Require a per-session secret before forwarding to this desktop's services.

The launcher starts each desktop with its own random SESSION_TOKEN. The chat,
page, and desktop servers then listen only on the container's loopback, and this
gateway is the only listener reachable from the host or other containers.

A browser presents the token once in the query string. The gateway answers with
a redirect that removes it from the URL and sets a host-only cookie. Because each
session uses its own ``s<id>.localhost`` hostname, browsers do not send that
cookie to another session, whose agent could otherwise read incoming requests.
"""

import asyncio
import hashlib
import hmac
import os
import sys
from http.cookies import CookieError, SimpleCookie
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

# Gateway port -> loopback port of the service it protects.
ROUTES = {9080: 8080, 9501: 8501, 7080: 6080}
TOKEN_PARAMETER = "session_token"
MAX_HEAD = 64 * 1024


def cookie_name(token: str) -> str:
    """Derive a stable, non-secret cookie name for this session."""
    return "cu_session_" + hashlib.sha256(token.encode()).hexdigest()[:16]


def authorize(token: str, target: str, headers: dict[str, str]) -> str | None:
    """Return "forward", "redirect", or None for a request head."""
    authorization = headers.get("authorization", "")
    if authorization.startswith("Bearer ") and hmac.compare_digest(
        authorization[7:].encode(), token.encode()
    ):
        return "forward"
    try:
        cookies = SimpleCookie(headers.get("cookie", ""))
    except CookieError:
        cookies = SimpleCookie()
    cookie = cookies.get(cookie_name(token))
    if cookie is not None and hmac.compare_digest(
        cookie.value.encode(), token.encode()
    ):
        return "forward"
    query = parse_qsl(urlsplit(target).query, keep_blank_values=True)
    presented = [value for key, value in query if key == TOKEN_PARAMETER]
    if len(presented) == 1 and hmac.compare_digest(
        presented[0].encode(), token.encode()
    ):
        return "redirect"
    return None


def without_token(target: str) -> str:
    """Remove the token from a request target so it is not kept in history."""
    parts = urlsplit(target)
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key != TOKEN_PARAMETER
    ]
    return urlunsplit(("", "", parts.path or "/", urlencode(query), ""))


def parse_head(head: bytes) -> tuple[str, dict[str, str]]:
    """Parse the request target and headers that matter for authorization."""
    lines = head.decode("latin-1").split("\r\n")
    request = lines[0].split(" ")
    if len(request) != 3:
        raise ValueError("Malformed request line")
    headers = {}
    for line in lines[1:]:
        if ":" in line:
            name, value = line.split(":", 1)
            headers[name.strip().lower()] = value.strip()
    return request[1], headers


async def respond(writer: asyncio.StreamWriter, status: str, extra: str = "") -> None:
    writer.write(
        f"HTTP/1.1 {status}\r\nContent-Length: 0\r\nConnection: close\r\n"
        f"Cache-Control: no-store\r\nReferrer-Policy: no-referrer\r\n{extra}\r\n".encode()
    )
    await writer.drain()


async def pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, asyncio.CancelledError):
        pass
    finally:
        writer.close()


async def handle(
    token: str,
    upstream_port: int,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
) -> None:
    try:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
            if len(head) > MAX_HEAD:
                raise ValueError("Request head too large")
            target, headers = parse_head(head)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError):
            await respond(writer, "400 Bad Request")
            return
        except TimeoutError:
            return
        decision = authorize(token, target, headers)
        if decision is None:
            await respond(writer, "403 Forbidden")
            return
        if decision == "redirect":
            await respond(
                writer,
                "302 Found",
                f"Location: {without_token(target)}\r\n"
                f"Set-Cookie: {cookie_name(token)}={token}; Path=/; HttpOnly; "
                "SameSite=Lax\r\n",
            )
            return
        upstream_reader, upstream_writer = await asyncio.open_connection(
            "127.0.0.1", upstream_port
        )
        upstream_writer.write(head)
        await asyncio.gather(
            pipe(reader, upstream_writer), pipe(upstream_reader, writer)
        )
    except ConnectionError:
        pass
    finally:
        writer.close()


async def serve(token: str) -> None:
    servers = [
        await asyncio.start_server(
            lambda r, w, upstream=upstream: handle(token, upstream, r, w),
            "0.0.0.0",
            port,
            limit=MAX_HEAD,
        )
        for port, upstream in ROUTES.items()
    ]
    await asyncio.gather(*(server.serve_forever() for server in servers))


def main() -> None:
    token = os.environ.get("SESSION_TOKEN", "")
    if len(token) < 32:
        sys.exit(
            "SESSION_TOKEN must be set to a random value of at least 32 characters"
        )
    asyncio.run(serve(token))


if __name__ == "__main__":
    main()
