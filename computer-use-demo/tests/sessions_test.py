import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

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


def bindings(offset: int = 0) -> str:
    return json.dumps(
        {
            f"{port}/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(port + offset)}]
            for port in sessions.PORTS
        }
    )


def test_independent_desktops_do_not_share_ports_files_or_credentials(monkeypatch):
    create_calls = []
    active = ""

    def docker(*args):
        nonlocal active
        if args[0] == "create":
            create_calls.append(args)
            active = f"desktop-{len(create_calls)}"
            return active
        if args[0] == "inspect":
            return bindings(10000 * int(active[-1]))
        return ""

    monkeypatch.setenv("ANTHROPIC_API_KEY", "not-a-real-api-key")
    monkeypatch.setattr(sessions, "docker", docker)
    monkeypatch.setattr(sessions, "wait_ready", Mock())

    first = sessions.start_session("demo:local")
    second = sessions.start_session("demo:local")

    assert (first.id, second.id, first.url, second.url) == (
        "desktop-1",
        "desktop-2",
        "http://127.0.0.1:18080/?streamlit_port=18501&vnc_port=16080",
        "http://127.0.0.1:28080/?streamlit_port=28501&vnc_port=26080",
    )
    for args in create_calls:
        assert "--volume" not in args and "-v" not in args
        assert "--env" in args and "ANTHROPIC_API_KEY" in args
        assert "not-a-real-api-key" not in args
        assert [
            args[index + 1] for index, value in enumerate(args) if value == "--publish"
        ] == [f"127.0.0.1::{port}" for port in sessions.PORTS]


def test_default_start_builds_its_own_checkout_from_any_working_directory(
    monkeypatch, tmp_path
):
    build = Mock(return_value=Mock(stdout="sha256:built-image\n"))
    docker = Mock(side_effect=["new-desktop", "", bindings()])
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sessions.subprocess, "run", build)
    monkeypatch.setattr(sessions, "docker", docker)
    monkeypatch.setattr(sessions, "wait_ready", Mock())

    sessions.start_session()

    assert Path(build.call_args.args[0][-1]) == Path(sessions.__file__).resolve().parent
    assert docker.call_args_list[0].args[-1] == "sha256:built-image"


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
