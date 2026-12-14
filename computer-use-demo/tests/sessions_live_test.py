"""Opt in with COMPUTER_USE_SESSION_IMAGE to start two real Docker desktops."""

import base64
import os
import subprocess
import time
from contextlib import ExitStack
from urllib.request import urlopen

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
            with urlopen(second.chat_url + "/_stcore/health", timeout=5) as response:
                assert response.status == 200
            wait_for_text(second.id, "/tmp/session-input", "bravo")
        finally:
            sessions.stop_session(second.id)
