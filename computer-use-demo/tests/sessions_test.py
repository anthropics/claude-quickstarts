import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest

import sessions


def test_docker_output_uses_utf8_on_windows_too(monkeypatch):
    run = subprocess.run

    def output_utf8(_command, **kwargs):
        return run(
            [
                sys.executable,
                "-c",
                r"import sys; sys.stdout.buffer.write('desktop \u2014 \u2713'.encode('utf-8'))",
            ],
            **kwargs,
        )

    monkeypatch.setattr(sessions.subprocess, "run", output_utf8)

    assert sessions.docker("version") == "desktop \u2014 \u2713"


def bindings(offset: int = 0, host: str = "s1.localhost") -> str:
    return json.dumps(
        [
            {
                f"{port}/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(port + offset)}]
                for port in sessions.PORTS
            },
            host,
        ]
    )


def test_independent_desktops_do_not_share_ports_files_or_credentials(monkeypatch):
    create_calls = []
    tokens = []
    active = ""

    def docker(*args, env=None):
        nonlocal active
        if args[0] == "create":
            create_calls.append(args)
            tokens.append(env["SESSION_TOKEN"])
            active = f"desktop-{len(create_calls)}"
            return active
        if args[0] == "inspect":
            host = create_calls[-1][create_calls[-1].index("--label", 3) + 1]
            return bindings(10000 * int(active[-1]), host.split("=", 1)[1])
        return ""

    monkeypatch.setenv("ANTHROPIC_API_KEY", "not-a-real-api-key")
    monkeypatch.setattr(sessions, "docker", docker)
    monkeypatch.setattr(sessions, "wait_ready", Mock())

    first = sessions.start_session("demo:local")
    second = sessions.start_session("demo:local")

    pages = [urlsplit(session.url) for session in (first, second)]
    assert (first.id, second.id) == ("desktop-1", "desktop-2")
    assert [(page.port, page.query) for page in pages] == [
        (19080, f"streamlit_port=19501&vnc_port=17080&session_token={tokens[0]}"),
        (29080, f"streamlit_port=29501&vnc_port=27080&session_token={tokens[1]}"),
    ]
    hosts = [page.hostname for page in pages]
    assert hosts[0] != hosts[1] and all(host.endswith(".localhost") for host in hosts)
    assert tokens[0] != tokens[1] and min(map(len, tokens)) >= 32
    for args in create_calls:
        assert "--volume" not in args and "-v" not in args
        assert "--env" in args and "ANTHROPIC_API_KEY" in args
        assert "not-a-real-api-key" not in args
        # The secret is passed through the environment, not the command line.
        assert "SESSION_TOKEN" in args
        assert not any(token in " ".join(args) for token in tokens)
        assert [
            args[index + 1] for index, value in enumerate(args) if value == "--publish"
        ] == [f"127.0.0.1::{port}" for port in sessions.PORTS]


def test_default_start_builds_its_own_checkout_from_any_working_directory(
    monkeypatch, tmp_path
):
    build = Mock(return_value=Mock(stdout="sha256:built-image\n"))
    docker = Mock(side_effect=["new-desktop", "", bindings()])
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        sessions, "package_index", Mock(return_value="https://mirror.test/simple/")
    )
    monkeypatch.setattr(sessions.subprocess, "run", build)
    monkeypatch.setattr(sessions, "docker", docker)
    monkeypatch.setattr(sessions, "wait_ready", Mock())

    sessions.start_session()

    command = build.call_args.args[0]
    assert Path(command[-1]) == Path(sessions.__file__).resolve().parent
    assert command[-3:-1] == [
        "--build-arg",
        "PIP_INDEX_URL=https://mirror.test/simple/",
    ]
    assert docker.call_args_list[0].args[-1] == "sha256:built-image"


@pytest.mark.parametrize(
    ("configured", "expected"),
    [
        (
            "global.index-url='https://mirror.test/simple/'\n",
            "https://mirror.test/simple/",
        ),
        ("global.index-url='https://user:secret@mirror.test/simple/'\n", None),
        ("", None),
    ],
)
def test_build_reuses_host_pip_index_without_credentials(
    monkeypatch, configured, expected
):
    monkeypatch.delenv("PIP_INDEX_URL", raising=False)
    monkeypatch.setattr(
        sessions.subprocess, "run", Mock(return_value=Mock(stdout=configured))
    )

    assert sessions.package_index() == expected


def test_pip_index_falls_back_to_host_pip_when_python_has_no_pip(monkeypatch):
    monkeypatch.delenv("PIP_INDEX_URL", raising=False)
    monkeypatch.setattr(sessions.shutil, "which", lambda name: f"/usr/bin/{name}")
    run = Mock(
        side_effect=[
            Mock(stdout=""),
            Mock(stdout="global.index-url='https://mirror.test/simple/'\n"),
        ]
    )
    monkeypatch.setattr(sessions.subprocess, "run", run)

    assert sessions.package_index() == "https://mirror.test/simple/"
    assert run.call_args.args[0][0] == "/usr/bin/pip3"


@pytest.mark.parametrize("failure", [TimeoutError("not ready"), KeyboardInterrupt()])
def test_failed_or_interrupted_start_cleans_up_only_its_container(monkeypatch, failure):
    docker = Mock(side_effect=["new-desktop", "", bindings(), ""])
    monkeypatch.setattr(sessions, "docker", docker)
    monkeypatch.setattr(sessions, "wait_ready", Mock(side_effect=failure))

    with pytest.raises(type(failure)):
        sessions.start_session("demo:local")

    assert docker.call_args.args == ("rm", "--force", "new-desktop")


def test_unexpected_binding_is_refused_and_cleaned_up(monkeypatch):
    public = bindings().replace("127.0.0.1", "0.0.0.0")
    docker = Mock(side_effect=["new-desktop", "", public, ""])
    monkeypatch.setattr(sessions, "docker", docker)

    with pytest.raises(RuntimeError, match="not bound exclusively to loopback"):
        sessions.start_session("demo:local")

    assert docker.call_args.args == ("rm", "--force", "new-desktop")


def test_cleanup_failure_does_not_hide_the_startup_error(monkeypatch, capsys):
    docker = Mock(
        side_effect=[
            "new-desktop",
            "",
            bindings(),
            subprocess.CalledProcessError(
                1, ["docker", "rm"], stderr="already removed"
            ),
        ]
    )
    monkeypatch.setattr(sessions, "docker", docker)
    monkeypatch.setattr(
        sessions, "wait_ready", Mock(side_effect=TimeoutError("not ready"))
    )

    with pytest.raises(TimeoutError, match="not ready"):
        sessions.start_session("demo:local")

    assert "cleanup could not be confirmed" in capsys.readouterr().err


def test_stop_refuses_unrelated_containers(monkeypatch):
    docker = Mock(return_value="unrelated <no value>")
    monkeypatch.setattr(sessions, "docker", docker)

    with pytest.raises(ValueError, match="not owned by this launcher"):
        sessions.stop_session("someone-elses-container")

    assert docker.call_count == 1


def test_stop_uses_resolved_id_not_a_reusable_name(monkeypatch):
    docker = Mock(side_effect=["owned-desktop 1", ""])
    monkeypatch.setattr(sessions, "docker", docker)

    sessions.stop_session("friendly-name")

    assert docker.call_args.args == ("rm", "--force", "owned-desktop")
