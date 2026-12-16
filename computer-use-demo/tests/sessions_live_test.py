"""Opt in with COMPUTER_USE_SESSION_IMAGE to start two real Docker desktops."""

import base64
import json
import os
import socket
import subprocess
import time
from contextlib import ExitStack
from http.client import HTTPConnection
from urllib.parse import parse_qs, urlsplit

import pytest

import sessions

IMAGE = os.environ.get("COMPUTER_USE_SESSION_IMAGE")
pytestmark = pytest.mark.skipif(not IMAGE, reason="starts real desktop containers")


def shell(container_id: str, command: str) -> str:
    return sessions.docker(
        "exec",
        container_id,
        "bash",
        "-lc",
        "export DISPLAY=:${DISPLAY_NUM:-1}; " + command,
    )


def wait_for_text(container_id: str, path: str, expected: str) -> None:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if sessions.docker("exec", container_id, "cat", path).strip() == expected:
            return
        time.sleep(0.1)
    raise AssertionError(f"Expected {expected!r} in container file {path}")


def wait_for_browser(container_id: str, token: str, previous: str = "") -> str:
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        try:
            titles = shell(
                container_id,
                "xdotool search --onlyvisible --class firefox getwindowname %@",
            )
            for title in titles.splitlines():
                if (
                    title.startswith(f"browser:{token}:owner={token}:loaded:")
                    and title != previous
                ):
                    return title
        except subprocess.CalledProcessError as error:
            if error.returncode != 1:
                raise
        time.sleep(0.25)
    diagnostics = shell(
        container_id,
        "cat /tmp/session-browser.log; "
        "xdotool search --onlyvisible --name . getwindowname %@",
    )
    raise AssertionError(f"Browser state was not observed:\n{diagnostics}")


def test_two_desktops_keep_input_browser_state_and_lifecycle_separate(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert IMAGE is not None
    with ExitStack() as cleanup:
        first = sessions.start_session(IMAGE)
        cleanup.callback(sessions.stop_session, first.id)
        second = sessions.start_session(IMAGE)
        cleanup.callback(sessions.stop_session, second.id)
        assert first.url != second.url

        for session, token in ((first, "alpha"), (second, "bravo")):
            assert (
                sessions.docker("inspect", "--format", "{{json .Mounts}}", session.id)
                == "[]"
            )
            sessions.docker(
                "exec",
                "--detach",
                session.id,
                "bash",
                "-lc",
                "export DISPLAY=:${DISPLAY_NUM:-1}; "
                "exec xterm -title session-input -e sh -c 'cat > /tmp/session-input'",
            )
            shell(
                session.id,
                "window=$(timeout 15 xdotool search --sync --onlyvisible --name '^session-input$' | head -1); "
                'test -n "$window" && xdotool windowfocus --sync "$window" && '
                f'xdotool type --window "$window" --clearmodifiers {token} && '
                'xdotool key --window "$window" Return',
            )
            wait_for_text(session.id, "/tmp/session-input", token)

            page = (
                "<!doctype html><title>starting</title><script>"
                "if(location.hash==='#write'){"
                f"localStorage.setItem('owner','{token}');"
                f"document.cookie='owner={token}; SameSite=Strict';"
                "location.hash='#read';}"
                "document.title='browser:'+localStorage.getItem('owner')+':'+document.cookie+':loaded:'+Date.now();"
                "</script>"
            )
            sessions.docker(
                "exec",
                session.id,
                "python",
                "-c",
                "from pathlib import Path; "
                f"Path('/home/computeruse/static_content/session-fixture.html').write_text({page!r})",
            )
            sessions.docker(
                "exec",
                "--detach",
                session.id,
                "bash",
                "-lc",
                "export DISPLAY=:${DISPLAY_NUM:-1}; mkdir -p /tmp/session-browser; "
                "exec firefox-esr --no-remote --profile /tmp/session-browser "
                "http://127.0.0.1:8080/session-fixture.html#write "
                "> /tmp/session-browser.log 2>&1",
            )
            wait_for_browser(session.id, token)

        screenshots = []
        for session, token, position in (
            (first, "alpha", (100, 200)),
            (second, "bravo", (300, 400)),
        ):
            wait_for_text(session.id, "/tmp/session-input", token)
            previous = wait_for_browser(session.id, token)
            shell(
                session.id,
                "window=$(xdotool search --onlyvisible --class firefox | head -1); "
                'xdotool windowfocus --sync "$window" && xdotool key --window "$window" ctrl+r',
            )
            wait_for_browser(session.id, token, previous)
            shell(session.id, f"xdotool mousemove --sync {position[0]} {position[1]}")
            screenshots.append(
                base64.b64decode(
                    shell(
                        session.id,
                        "scrot /tmp/session.png && base64 -w0 /tmp/session.png",
                    )
                )
            )
        for session, position in ((first, (100, 200)), (second, (300, 400))):
            coordinates = dict(
                line.split("=", 1)
                for line in shell(
                    session.id, "xdotool getmouselocation --shell"
                ).splitlines()
            )
            assert (coordinates["X"], coordinates["Y"]) == tuple(map(str, position))
        assert all(image.startswith(b"\x89PNG\r\n\x1a\n") for image in screenshots)
        assert screenshots[0] != screenshots[1]

        sessions.stop_session(first.id)
        cleanup.pop_all()
        try:
            assert status(second.chat_url, "_stcore/health", second) == 200
            wait_for_text(second.id, "/tmp/session-input", "bravo")
        finally:
            sessions.stop_session(second.id)


def token_of(session: sessions.Session) -> str:
    return parse_qs(urlsplit(session.url).query)["session_token"][0]


def status(
    url: str, path: str = "", owner: sessions.Session | None = None
) -> int | str:
    """Request a session endpoint by IP, presenting owner's token if given."""
    headers = {"Authorization": f"Bearer {token_of(owner)}"} if owner else {}
    connection = HTTPConnection("127.0.0.1", urlsplit(url).port, timeout=5)
    try:
        connection.request("GET", urlsplit(url).path + path, headers=headers)
        return connection.getresponse().status
    finally:
        connection.close()


PROBE = r"""
import json, socket, sys
results = {}
for host, port, request in json.loads(sys.argv[1]):
    s = socket.socket(); s.settimeout(3)
    try:
        s.connect((host, port))
        if request:
            s.sendall(request.encode())
            results[f"{host}:{port}"] = s.recv(64).decode("latin-1").split("\r\n")[0]
        else:
            results[f"{host}:{port}"] = "open"
    except OSError as error:
        results[f"{host}:{port}"] = type(error).__name__
    finally:
        s.close()
print(json.dumps(results))
"""


def test_one_session_cannot_view_or_control_another(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert IMAGE is not None
    with ExitStack() as cleanup:
        first = sessions.start_session(IMAGE)
        cleanup.callback(sessions.stop_session, first.id)
        second = sessions.start_session(IMAGE)
        cleanup.callback(sessions.stop_session, second.id)

        # From the host, only the session's own token opens its endpoints.
        endpoints = (
            (second.url, ""),
            (second.chat_url, "_stcore/health"),
            (second.desktop_url, ""),
        )
        assert [status(url, path, second) for url, path in endpoints] == [200] * 3
        assert [status(url, path, first) for url, path in endpoints] == [403] * 3
        assert [status(url, path) for url, path in endpoints] == [403] * 3
        assert urlsplit(first.url).hostname != urlsplit(second.url).hostname

        # A browser trades the URL token for a host-only cookie and a clean URL.
        page = urlsplit(second.url)
        connection = HTTPConnection("127.0.0.1", page.port, timeout=5)
        connection.request("GET", f"{page.path}?{page.query}")
        response = connection.getresponse()
        cookie = response.getheader("Set-Cookie")
        assert (response.status, response.getheader("Location")) == (
            302,
            f"/?streamlit_port={parse_qs(page.query)['streamlit_port'][0]}"
            f"&vnc_port={parse_qs(page.query)['vnc_port'][0]}",
        )
        assert "HttpOnly" in cookie and "Domain" not in cookie
        connection.close()
        connection = HTTPConnection("127.0.0.1", page.port, timeout=5)
        connection.request("GET", "/", headers={"Cookie": cookie.split(";")[0]})
        assert connection.getresponse().status == 200
        connection.close()

        # The desktop stream works end to end through the gateway.
        desktop = socket.create_connection(
            ("127.0.0.1", urlsplit(second.desktop_url).port), timeout=5
        )
        desktop.sendall(
            (
                "GET /websockify HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\n"
                "Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
                "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
                f"Authorization: Bearer {token_of(second)}\r\n\r\n"
            ).encode()
        )
        assert desktop.recv(64).startswith(b"HTTP/1.1 101")
        desktop.close()

        # The agent in each desktop is root in its own container. Try every
        # route to the other desktop that this host's Docker permits.
        for attacker, target in ((first, second), (second, first)):
            address = sessions.docker(
                "inspect",
                "--format",
                "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
                target.id,
            )
            get = "GET / HTTP/1.1\r\nHost: x\r\n\r\n"
            targets = [(address, port, "") for port in (8080, 8501, 6080, 5900)]
            targets += [(address, port, get) for port in sessions.PORTS]
            targets += [
                ("host.docker.internal", urlsplit(url).port, get)
                for url in (target.url, target.chat_url, target.desktop_url)
            ]
            results = json.loads(
                sessions.docker(
                    "exec", attacker.id, "python", "-c", PROBE, json.dumps(targets)
                )
            )
            for (host, port, request), result in zip(
                targets, results.values(), strict=True
            ):
                if request:
                    # Unreachable is fine too; a reachable gateway must refuse.
                    assert result in (
                        "HTTP/1.1 403 Forbidden",
                        "ConnectionRefusedError",
                        "TimeoutError",
                        "gaierror",
                    ), (host, port, result)
                else:
                    assert result != "open", (host, port, result)

        # Nothing but the gateway listens beyond the container's loopback.
        for session in (first, second):
            listeners = sessions.docker(
                "exec", session.id, "sh", "-c", "netstat -tln | awk 'NR>2 {print $4}'"
            ).split()
            exposed = {
                int(address.rsplit(":", 1)[1])
                for address in listeners
                if not address.startswith(("127.", "::1:"))
            }
            assert exposed == set(sessions.PORTS), listeners
