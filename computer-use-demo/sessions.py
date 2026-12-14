"""Run independent computer-use desktops with Docker, including on Windows."""

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import urlopen

LABEL = "com.anthropic.computer-use-demo.session"
PORTS = (8080, 8501, 6080, 5900)


@dataclass(frozen=True)
class Session:
    """A container-owned desktop and its loopback-only access points."""

    id: str
    url: str
    chat_url: str
    desktop_url: str
    vnc_address: str


def docker(*args: str) -> str:
    """Run Docker without a shell and propagate failures."""
    return subprocess.run(
        ["docker", *args], check=True, capture_output=True, encoding="utf-8"
    ).stdout.strip()


def describe_session(container_id: str) -> Session:
    """Resolve Docker-assigned ports without reading container credentials."""
    bindings = json.loads(
        docker("inspect", "--format", "{{json .NetworkSettings.Ports}}", container_id)
    )
    ports: dict[int, int] = {}
    for port in PORTS:
        published = bindings.get(f"{port}/tcp")
        if not published or len(published) != 1:
            raise RuntimeError(f"Missing or ambiguous port binding for {port}")
        binding = published[0]
        if binding["HostIp"] != "127.0.0.1":
            raise RuntimeError(f"Port {port} is not bound exclusively to loopback")
        ports[port] = int(binding["HostPort"])
    return Session(
        id=container_id,
        url=(
            f"http://127.0.0.1:{ports[8080]}/"
            f"?streamlit_port={ports[8501]}&vnc_port={ports[6080]}"
        ),
        chat_url=f"http://127.0.0.1:{ports[8501]}",
        desktop_url=f"http://127.0.0.1:{ports[6080]}/vnc.html",
        vnc_address=f"127.0.0.1:{ports[5900]}",
    )


def wait_ready(session: Session, timeout: float = 120) -> None:
    """Wait for the page, chat server, and desktop viewer before returning."""
    deadline = time.monotonic() + timeout
    for url in (
        session.url,
        session.chat_url + "/_stcore/health",
        session.desktop_url,
    ):
        while time.monotonic() < deadline:
            try:
                with urlopen(url, timeout=2) as response:
                    if response.status == 200:
                        break
            except (URLError, OSError):
                pass
            time.sleep(0.25)
        else:
            raise TimeoutError(f"Desktop session did not become ready: {url}")


def configured_pip_index() -> str:
    """Read pip's merged index setting, also when this Python has no pip module."""
    commands = [[sys.executable, "-m", "pip"]]
    commands += [[path] for name in ("pip3", "pip") if (path := shutil.which(name))]
    for command in commands:
        try:
            output = subprocess.run(
                [*command, "config", "list"],
                capture_output=True,
                encoding="utf-8",
                timeout=30,
            ).stdout
        except (OSError, subprocess.TimeoutExpired):
            continue
        settings = dict(
            line.split("=", 1) for line in output.splitlines() if "=" in line
        )
        index = settings.get("install.index-url") or settings.get("global.index-url")
        if index:
            return index.strip().strip("'\"")
    return ""


def package_index() -> str | None:
    """Reuse the host's pip index so builds work where only a mirror is reachable."""
    index = os.environ.get("PIP_INDEX_URL") or configured_pip_index()
    if not index:
        return None
    parts = urlsplit(index)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    if parts.username or parts.password:
        print(  # noqa: T201
            "Not passing the pip index to the image build because its URL contains "
            "credentials, which Docker would record in the image history.",
            file=sys.stderr,
        )
        return None
    return index


def start_session(image: str | None = None) -> Session:
    """Create one desktop without shared profiles, host files, or host input."""
    if image is None:
        build = ["docker", "build", "--quiet", "--tag", "computer-use-demo:local"]
        index = package_index()
        if index:
            build.extend(("--build-arg", f"PIP_INDEX_URL={index}"))
        image = subprocess.run(
            [*build, str(Path(__file__).resolve().parent)],
            check=True,
            stdout=subprocess.PIPE,
            stderr=sys.stderr,
            text=True,
        ).stdout.strip()
    args = ["create", "--rm", "--label", f"{LABEL}=1"]
    for port in PORTS:
        args.extend(("--publish", f"127.0.0.1::{port}"))
    if "ANTHROPIC_API_KEY" in os.environ:
        args.extend(("--env", "ANTHROPIC_API_KEY"))
    container_id = docker(*args, image)
    ready = False
    try:
        docker("start", container_id)
        session = describe_session(container_id)
        wait_ready(session)
        ready = True
        return session
    finally:
        if not ready:
            try:
                docker("rm", "--force", container_id)
            except subprocess.CalledProcessError as error:
                print(  # noqa: T201
                    f"Container cleanup could not be confirmed: {error.stderr}",
                    file=sys.stderr,
                )


def stop_session(container: str) -> None:
    """Remove only a desktop created by this launcher, using its resolved ID."""
    identity = docker(
        "inspect",
        "--format",
        '{{.Id}} {{index .Config.Labels "' + LABEL + '"}}',
        container,
    ).split()
    if len(identity) != 2 or identity[1] != "1":
        raise ValueError("Refusing to stop a container not owned by this launcher")
    docker("rm", "--force", identity[0])


def list_sessions() -> list[Session]:
    """List running desktops without inspecting unrelated containers."""
    container_ids = docker(
        "ps", "--filter", f"label={LABEL}=1", "--format", "{{.ID}}"
    ).splitlines()
    return [describe_session(container_id) for container_id in container_ids]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("start", help="Start a new isolated desktop")
    start.add_argument(
        "--image", help="Use a prebuilt image instead of building this checkout"
    )
    commands.add_parser("list", help="List running isolated desktops")
    stop = commands.add_parser("stop", help="Delete one desktop and all its data")
    stop.add_argument("container", help="Container ID from start or list")
    args = parser.parse_args()
    try:
        if args.command == "start":
            print(json.dumps(asdict(start_session(args.image)), indent=2))  # noqa: T201
        elif args.command == "list":
            print(  # noqa: T201
                json.dumps([asdict(session) for session in list_sessions()], indent=2)
            )
        else:
            stop_session(args.container)
    except subprocess.CalledProcessError as error:
        parser.exit(1, f"Docker failed: {(error.stderr or str(error)).strip()}\n")
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
