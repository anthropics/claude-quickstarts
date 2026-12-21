"""The command line names what this machine lacks before a run, and does not start without ripgrep on
Managed Agents, where Grep and Glob run it. Offline: nothing runs."""

import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import repo  # noqa: E402
import report  # noqa: E402
import sandbox  # noqa: E402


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


def test_where_tmp_runs_no_programs_the_agent_sdk_is_stopped_and_managed_agents_is_not(monkeypatch):
    def refused(argv, **kw):
        raise PermissionError(13, "Permission denied", argv[0])  # what a noexec /tmp gives

    monkeypatch.setattr(sandbox.subprocess, "run", refused)
    monkeypatch.setenv("CREW_RUNTIME", "sdk")
    assert any("Remount /tmp without noexec" in p for p in repo.check(False))
    monkeypatch.setenv("CREW_RUNTIME", "managed")  # bash reads each command's script there
    assert not any("noexec" in p for p in repo.check(False))



def test_where_os_has_no_noexec_flag_a_script_that_cannot_run_still_gives_the_message(monkeypatch):
    def refused(argv, **kw):
        raise PermissionError(13, "Permission denied", argv[0])

    monkeypatch.setattr(sandbox.subprocess, "run", refused)
    monkeypatch.setenv("CREW_RUNTIME", "sdk")
    monkeypatch.delattr(sandbox.os, "ST_NOEXEC", raising=False)  # as on a Mac
    assert "Remount /tmp without noexec" in sandbox.scripts_cannot_run()


def test_a_script_that_is_busy_once_is_tried_again(monkeypatch):
    monkeypatch.setenv("CREW_RUNTIME", "sdk")
    if sandbox.scripts_cannot_run():  # control: this machine runs the crew's scripts
        pytest.skip("this machine cannot run the crew's scripts")
    real, tries = sandbox.subprocess.run, []

    def busy_once(argv, **kw):
        tries.append(argv)
        if len(tries) == 1:
            raise OSError(26, "Text file busy", argv[0])  # another thread started a program while it was written
        return real(argv, **kw)

    monkeypatch.setattr(sandbox.subprocess, "run", busy_once)
    assert sandbox.scripts_cannot_run() == ""
    assert len(tries) == 2
