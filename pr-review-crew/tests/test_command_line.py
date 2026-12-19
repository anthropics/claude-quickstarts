"""The command line names what this machine lacks before a run, and does not start without ripgrep on
Managed Agents, where Grep and Glob run it. Offline: nothing runs."""

import sys
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import repo  # noqa: E402
import report  # noqa: E402


def test_no_run_without_ripgrep_on_managed_agents(monkeypatch, capsys):
    monkeypatch.setenv("CREW_RUNTIME", "managed")
    monkeypatch.setattr(report, "from_command_line", lambda *a: NS(sandbox=True))
    monkeypatch.setattr(
        repo, "installed", lambda name: None if name == "rg" else f"/usr/bin/{name}"
    )
    monkeypatch.setattr(
        report,
        "check",
        lambda sandbox=True: [p for p in repo.check(False) if p.startswith("ripgrep")],
    )
    ran = []
    assert report.command_line([], lambda pr: ran.append(pr), {}) == 2
    assert not ran
    assert "ripgrep" in capsys.readouterr().err


def test_a_note_does_not_stop_the_run(monkeypatch, capsys):
    monkeypatch.setattr(report, "from_command_line", lambda *a: NS(sandbox=True))
    monkeypatch.setattr(
        report, "check", lambda sandbox=True: ["Chromium for Playwright is missing"]
    )
    monkeypatch.setattr(report, "within_minutes", lambda pr, work: work)
    monkeypatch.setattr(report.asyncio, "run", lambda work: "clean")
    monkeypatch.setattr(report, "write", lambda pr, x: "clean")
    pr = NS(sandbox=True, out=Path("."), incomplete=[])
    monkeypatch.setattr(report, "from_command_line", lambda *a: pr)
    assert report.command_line([], lambda pr: None, {}) == 0
    assert "note: Chromium" in capsys.readouterr().err
