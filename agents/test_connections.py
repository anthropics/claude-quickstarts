"""Tests for MCP server setup errors. They need pytest, but no API key."""

import asyncio
import threading
from contextlib import AsyncExitStack
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from agents.utils import connections

SECRET = "sk-secret"


class UnauthorizedHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_error(401)


@pytest.fixture(scope="module")
def host():
    """Address of a local server that answers 401 to every request."""
    with HTTPServer(("127.0.0.1", 0), UnauthorizedHandler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield f"127.0.0.1:{server.server_port}"
        server.shutdown()


async def set_up(mcp_servers):
    async with AsyncExitStack() as stack:
        return await connections.setup_mcp_connections(mcp_servers, stack)


@pytest.mark.parametrize(
    "config, reason",
    [
        pytest.param(
            {
                "command": "missing-server",
                "args": ["--api-key", SECRET],
                "env": {"API_KEY": SECRET},
            },
            "missing-server",
            id="command-not-found",
        ),
        pytest.param(
            {"command": "missing-server", "env": [f"API_KEY={SECRET}"]},
            "Input should be a valid dictionary",
            id="env-is-a-list",
        ),
        pytest.param(
            {
                "type": "sse",
                "url": f"http://HOST/sse?api_key={SECRET}",
                "headers": {"Authorization": f"Bearer {SECRET}"},
            },
            "HTTP 401 Unauthorized",
            id="credentials-refused",
        ),
        pytest.param(
            {
                "type": "sse",
                "url": "http://HOST/sse",
                "headers": {"Authorization": f"Bearer {SECRET}\n"},
            },
            "LocalProtocolError",
            id="header-ends-with-newline",
        ),
        pytest.param(
            {"type": "sse", "url": f"http://user:{SECRET}/1@HOST/sse"},
            "InvalidURL",
            id="slash-in-url-password",
        ),
    ],
)
def test_setup_error_has_no_credentials(config, reason, host, capsys):
    if "url" in config:
        config = {**config, "url": config["url"].replace("HOST", host)}

    assert asyncio.run(set_up([{}, config])) == []

    out = capsys.readouterr().out
    assert SECRET not in out
    assert "MCP server 1 of 2: Command is required" in out
    assert "MCP server 2 of 2: " in out
    assert reason in out


def test_setup_error_without_text_is_named(monkeypatch, capsys):
    def time_out(config):
        raise TimeoutError

    monkeypatch.setattr(connections, "create_mcp_connection", time_out)

    assert asyncio.run(set_up([{}])) == []

    assert "MCP server 1 of 1: TimeoutError" in capsys.readouterr().out
