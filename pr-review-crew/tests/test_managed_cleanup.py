"""Offline tests of the Managed Agents runtime's tag, clean-up and set-up check. No network: the
service is a stand-in object that records each call."""

import ast
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace as NS

LEAN = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(LEAN))

import managed  # noqa: E402
import managed_tools as kit  # noqa: E402
import repo  # noqa: E402

TAG = ("anthropic_cookbook", "claude-quickstarts/pr-review-crew")


def test_every_agent_the_app_creates_carries_the_cookbook_tag():
    calls = []
    for path in sorted(LEAN.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call) and ast.unparse(node.func).endswith("agents.create"):
                calls.append((path.name, node))
    assert calls, "no agents.create call found"
    consts = {k: v for k, v in vars(kit).items() if isinstance(v, dict)}
    for name, call in calls:
        meta = next((k.value for k in call.keywords if k.arg == "metadata"), None)
        assert isinstance(meta, ast.Dict), f"{name}: agents.create has no metadata"
        pairs = {}
        for key, value in zip(meta.keys, meta.values, strict=True):
            if key is None:  # **NAME, a module-level dict
                pairs |= consts[ast.unparse(value)]
            elif isinstance(key, ast.Constant) and isinstance(value, ast.Constant):
                pairs[key.value] = value.value
        assert pairs.get(TAG[0]) == TAG[1], f"{name}: {pairs}"


class Service:
    """Records what the clean-up asks of the service."""

    def __init__(self):
        self.calls = []
        self.beta = NS(
            sessions=NS(
                retrieve=lambda sid: self.log("retrieve", sid) or NS(usage=None),
                delete=lambda sid: self.log("delete", sid),
                events=NS(send=lambda sid, events: self.log("interrupt", sid)),
            ),
            agents=NS(archive=lambda made: self.log("archive", made)),
            environments=NS(archive=lambda made: self.log("archive", made)),
        )

    def log(self, *call):
        self.calls.append(call)


def opened(pr, tmp_path, monkeypatch):
    """A session opened the way a step opens one, against a stand-in service."""
    monkeypatch.setattr(kit, "SESSIONS", {})
    monkeypatch.setattr(kit, "MADE", [])

    async def agent_for(api, spec, name):
        return {"type": "agent", "id": "agent1", "version": 1}, "env1"

    async def create(**kw):
        return NS(id="sesn_1")

    monkeypatch.setattr(kit, "agent_for", agent_for)
    api = NS(beta=NS(sessions=NS(create=create)))
    s = {
        "model": "claude-sonnet-5-5",
        "system": "sys",
        "tools": ["Read"],
        "cwd": tmp_path,
        "schema": next(iter(repo.SHAPES.values())),
        "id": None,
        "turns": 10,
        "grant": 1.0,
    }
    sid, _ = asyncio.run(managed.open_session(api, pr, "find", s))
    return sid


def test_repo_finish_deletes_the_runs_sessions(tmp_path, monkeypatch):
    service = Service()
    monkeypatch.setattr(kit, "Anthropic", lambda **k: service)
    lines = []
    pr = NS(log=lines.append, closers=[], home=tmp_path / "home", cleanup=[])
    sid = opened(pr, tmp_path, monkeypatch)
    assert sid in kit.SESSIONS and pr.closers
    repo.finish(pr)  # the way a caller that runs the steps one by one ends
    assert ("delete", sid) in service.calls
    assert sid not in kit.SESSIONS and not pr.closers
    repo.finish(pr)  # a second finish deletes nothing again
    assert service.calls.count(("delete", sid)) == 1


def test_a_failed_clean_up_still_removes_the_folders(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    lines = []

    def broken(pr):
        raise RuntimeError("service down")

    pr = NS(log=lines.append, closers=[broken], home=home, cleanup=[home])
    repo.finish(pr)
    assert not home.exists() and any("clean-up failed" in line for line in lines)


def test_check_names_ripgrep_on_managed_agents(monkeypatch):
    real = repo.installed
    monkeypatch.setattr(repo, "installed", lambda name: None if name == "rg" else real(name))
    monkeypatch.setenv("CREW_RUNTIME", "managed")
    assert any("ripgrep" in p for p in repo.check(sandbox=False))
    monkeypatch.setenv("CREW_RUNTIME", "sdk")
    assert not any("ripgrep" in p for p in repo.check(sandbox=False))
    monkeypatch.setenv("CREW_RUNTIME", "managed")
    monkeypatch.setattr(
        repo, "installed", lambda name: "/usr/bin/rg" if name == "rg" else real(name)
    )
    assert not any("ripgrep" in p for p in repo.check(sandbox=False))
