"""A session whose commands write the folder its file tools read runs one tool call at a time: a call
waits for the other, is refused when it cannot be sure, and a command that never started cannot run
later. Offline: the hook's own functions, and the command scripts run without the jail."""

import asyncio
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

LEAN = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(LEAN))

import sandbox  # noqa: E402


def session(tmp_path):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    pr = NS(sandbox=False, read_only=[], home=home, repo=None, cleanup=[])
    return pr, {"own": None, "cwd": tmp_path, "tools": ["Bash", "Read"]}


def test_a_file_tool_waits_for_the_other_call_and_is_refused_when_it_cannot_be_sure(tmp_path):
    pr, s = session(tmp_path)
    ended = sandbox.call_ended(s)

    async def go():
        assert await sandbox.alone(s, "read-1")
        sandbox.call_started(s, "read-1", {})
        waiting = asyncio.create_task(sandbox.alone(s, "read-2"))
        await asyncio.sleep(0.3)
        assert not waiting.done()  # it waits while the first call runs
        await ended({"tool_use_id": "read-1"}, "read-1", None)
        assert await asyncio.wait_for(waiting, 2)
        return await sandbox.alone(s, "read-3", most=0.3)  # read-2 still runs

    assert asyncio.run(go()) is False


def run_script(line):
    return subprocess.run(line, shell=True, capture_output=True, text=True, timeout=60).stdout  # noqa: S602


def test_a_command_counts_while_its_shell_runs_and_not_after(tmp_path):
    pr, s = session(tmp_path)

    async def go():
        assert await sandbox.alone(s, "bash-1")
        ticket = sandbox.new_ticket(pr, s)
        line = sandbox.jailed(pr, "sleep 1; echo RAN", str(tmp_path), None, None, ticket)
        sandbox.call_started(s, "bash-1", {}, ticket)
        running = asyncio.create_task(asyncio.to_thread(run_script, line))
        await asyncio.sleep(0.5)
        assert not await sandbox.alone(s, "read-1", most=0.2)  # its shell holds the ticket
        assert "RAN" in await running
        return await sandbox.alone(s, "read-2", most=0.5)  # done, though no post hook came

    assert asyncio.run(go())


def test_a_running_command_is_seen_running_by_its_marker(tmp_path):
    pr, s = session(tmp_path)
    line = sandbox.jailed(pr, "sleep 1", str(tmp_path))
    command = subprocess.Popen(line, shell=True)  # noqa: S602
    subprocess.run(["sleep", "0.5"], check=True)  # noqa: S607
    seen = sandbox.running(sandbox.marks_of(pr, None))
    command.wait()
    assert seen and not sandbox.running(sandbox.marks_of(pr, None))


def test_a_command_that_never_started_cannot_run_later(tmp_path, monkeypatch):
    pr, s = session(tmp_path)
    monkeypatch.setattr(sandbox, "SHELL_SECONDS", 0.3)

    async def go():
        assert await sandbox.alone(s, "bash-1")
        ticket = sandbox.new_ticket(pr, s)
        line = sandbox.jailed(pr, "echo RAN", str(tmp_path), None, None, ticket)
        sandbox.call_started(s, "bash-1", {}, ticket)
        assert await sandbox.alone(s, "read-1", most=2)  # after SHELL_SECONDS its ticket is taken
        return line

    assert "RAN" not in (said := run_script(asyncio.run(go()))) and "did not run" in said


def test_a_new_query_ends_every_call_of_the_last(tmp_path):
    pr, s = session(tmp_path)

    async def go():
        assert await sandbox.alone(s, "read-1")
        sandbox.call_started(s, "read-1", {})
        assert await sandbox.alone(s, "bash-1", most=0.1) is False
        sandbox.new_query(s)
        return await sandbox.alone(s, "bash-1", most=0.1)

    assert asyncio.run(go())


def test_a_result_ends_a_call_that_got_no_post_hook(tmp_path):
    pr, s = session(tmp_path)

    async def go():
        assert await sandbox.alone(s, "edit-1")
        sandbox.call_started(s, "edit-1", {})  # the CLI then refuses it itself: no post hook comes
        assert await sandbox.alone(s, "read-1", most=0.1) is False
        sandbox.result_came(s, "edit-1")  # its result, in the query's stream
        return await sandbox.alone(s, "read-1", most=0.1)

    assert asyncio.run(go())


def test_the_shell_prefix_runs_nothing_that_came_past_no_hook(tmp_path):
    pr, s = session(tmp_path)
    prefix = sandbox.session_prefix(pr, s)
    said = subprocess.run([prefix, "echo RAN"], capture_output=True, text=True, timeout=60).stdout  # noqa: S603
    assert "RAN" not in said and "did not run" in said
    ticket = sandbox.new_ticket(pr, s)
    prefix = sandbox.session_prefix(pr, s, tmp_path, ticket)
    assert "RAN" in subprocess.run([prefix, "echo RAN"], capture_output=True, text=True, timeout=60).stdout  # noqa: S603
    again = subprocess.run([prefix, "echo RAN"], capture_output=True, text=True, timeout=60).stdout  # noqa: S603
    assert "RAN" not in again  # the same script, past no new hook, runs nothing more


@pytest.mark.skipif(not sandbox.installed("bwrap"), reason="needs bubblewrap")
def test_nothing_in_the_jail_can_trace_or_write_into_its_first_process(tmp_path):
    pr, s = session(tmp_path)
    pr.sandbox = True
    probe = ("import ctypes, errno; libc = ctypes.CDLL(None, use_errno=True)\n"
             "print('attach', libc.ptrace(16, 1, 0, 0), errno.errorcode.get(ctypes.get_errno()))\n"
             "try:\n    open('/proc/1/mem', 'rb').read(1)\nexcept OSError as e:\n    print('mem', type(e).__name__)\n")
    argv = sandbox.isolated(pr, [sys.executable, "-c", probe], tmp_path)
    said = subprocess.run(argv, capture_output=True, text=True, timeout=60, env=sandbox.scrubbed_env(pr.home)).stdout  # noqa: S603
    assert "attach -1 EPERM" in said and "mem PermissionError" in said, said
    argv = sandbox.isolated(pr, ["/bin/sh", "-c", "grep SigIgn /proc/self/status"], tmp_path)
    said = subprocess.run(argv, capture_output=True, text=True, timeout=60, env=sandbox.scrubbed_env(pr.home)).stdout  # noqa: S603
    assert said.split() == ["SigIgn:", "0" * 16], said  # a closed pipe still ends a command


@pytest.mark.skipif(not sandbox.installed("bwrap"), reason="needs bubblewrap")
def test_a_python_reached_by_a_link_in_a_hidden_folder_still_runs_the_jail(tmp_path, monkeypatch):
    pr, s = session(tmp_path)
    pr.sandbox = True
    hidden = tmp_path / "hidden"
    hidden.mkdir()
    (hidden / "python").symlink_to(os.path.realpath(sys.executable))  # as uv and pyenv reach Python
    monkeypatch.setattr(sys, "executable", str(hidden / "python"))
    monkeypatch.setattr(sandbox, "HIDDEN", {hidden})
    argv = sandbox.isolated(pr, ["/bin/echo", "RAN"], tmp_path)
    said = subprocess.run(argv, capture_output=True, text=True, timeout=60, env=sandbox.scrubbed_env(pr.home))  # noqa: S603
    assert said.stdout.strip() == "RAN", said.stderr
    missing = subprocess.run(sandbox.isolated(pr, ["no-such-program"], tmp_path), capture_output=True, text=True, timeout=60)  # noqa: S603
    assert missing.returncode == 127 and len(missing.stderr.splitlines()) == 1, missing.stderr


@pytest.mark.skipif(not sandbox.installed("bwrap"), reason="needs bubblewrap")
def test_a_run_past_its_time_returns_only_when_its_jail_has_ended(tmp_path):
    pr, s = session(tmp_path)
    pr.sandbox, pr.era, pr.running = True, 0, set()
    writer = "(setsid sh -c 'while :; do date +%s%N > tick; sleep 0.05; done' &); sleep 30"
    code, out, late = sandbox.run(pr, sandbox.isolated(pr, ["/bin/sh", "-c", writer], tmp_path), tmp_path, sandbox.scrubbed_env(pr.home), 1)
    first = (tmp_path / "tick").read_text()
    subprocess.run(["sleep", "0.5"], check=True)  # noqa: S607
    assert late and (tmp_path / "tick").read_text() == first


@pytest.mark.skipif(not sandbox.installed("bwrap"), reason="needs bubblewrap")
def test_nothing_a_command_started_outlives_its_jail(tmp_path):
    pr, s = session(tmp_path)
    pr.sandbox = True
    line = sandbox.jailed(pr, "(setsid sleep 307 &); (nohup sleep 308 >/dev/null 2>&1 &); echo STARTED", str(tmp_path))
    assert "STARTED" in run_script(line)
    left = subprocess.run(["pgrep", "-f", "sleep 30[78]"], capture_output=True, text=True)  # noqa: S607
    assert left.returncode == 1, left.stdout


@pytest.mark.skipif(not sandbox.installed("bwrap"), reason="needs bubblewrap")
def test_the_clock_returns_only_when_the_jails_it_stopped_have_ended(tmp_path, monkeypatch):
    pr, s = session(tmp_path)
    pr.sandbox, pr.era, pr.running = True, 0, set()
    real = sandbox.end_jail

    def late(info):  # the thread that ran the test reaches its jail late, as on a busy machine
        if threading.current_thread() is not threading.main_thread():
            time.sleep(3)
        return real(info)

    monkeypatch.setattr(sandbox, "end_jail", late)
    starve = (  # the jail's first process gets almost no CPU, so it outlives bubblewrap for a while
        "import os, time\n"
        "cpu = min(os.sched_getaffinity(0))\n"
        "try:  # refused where the call filter runs\n"
        "    os.sched_setscheduler(1, os.SCHED_IDLE, os.sched_param(0))\n"
        "    os.sched_setaffinity(1, {cpu})\n"
        "except OSError:\n"
        "    pass\n"
        "for _ in range(60):\n"
        "    if os.fork() == 0:\n"
        "        os.sched_setaffinity(0, {cpu})\n"
        "        while True:\n"
        "            pass\n"
        "if os.fork() == 0:\n"
        "    os.setsid()\n"
        "    while True:\n"
        "        open('tick', 'w').write(str(time.time()))\n"
        "        time.sleep(0.02)\n"
        "time.sleep(60)\n"
    )
    argv = sandbox.isolated(pr, [sys.executable, "-c", starve], tmp_path)
    env = sandbox.scrubbed_env(pr.home)
    def one_test():
        try:
            sandbox.run(pr, argv, tmp_path, env, 60)
        except OSError:  # the clock killed it: no result
            pass

    test = threading.Thread(target=one_test)
    test.start()
    while not (tmp_path / "tick").exists():
        time.sleep(0.05)
    sandbox.stop_children(pr)
    first = (tmp_path / "tick").read_text()
    time.sleep(0.5)
    assert (tmp_path / "tick").read_text() == first  # nothing in the jail writes the copy any more
    test.join(15)


@pytest.mark.skipif(not sandbox.installed("bwrap"), reason="needs bubblewrap")
def test_a_command_that_has_ended_is_not_seen_running(tmp_path):
    pr, s = session(tmp_path)
    pr.sandbox = True
    for _ in range(8):  # the jail's name file stays; it is never taken for a marker
        run_script(sandbox.jailed(pr, "true", str(tmp_path)))
    assert not sandbox.running(sandbox.marks_of(pr, None))


def test_a_step_whose_commands_auto_mode_could_not_check_is_not_finished(tmp_path, monkeypatch):
    """Commands that need auto mode's check are refused when it cannot run, and each result adds one note with how
    many calls did not run. Only the run's first note says what to do. Its answer still counts. A step stopped by its
    limits is noted too, and its closing turn, which lists only its own calls, adds no second note. A call that needed
    a person's approval, and a result with no list at all, as on Managed Agents, leave the step finished."""
    pytest.importorskip("anthropic")
    import managed  # noqa: PLC0415
    import managed_tools as kit  # noqa: PLC0415
    import pipeline  # noqa: PLC0415

    monkeypatch.setenv("CREW_RUNTIME", "managed")
    monkeypatch.setattr(sandbox, "grant", lambda *a: 1.0)
    monkeypatch.setattr(sandbox, "clear_for_cli", lambda *a, **k: None)
    monkeypatch.setattr(managed, "query_managed", lambda *a: None)
    answer = {"items": []}

    def refused(*why):
        return [{"tool_name": "Bash", "tool_use_id": f"t{i}", "tool_input": {}, "auto_mode_unchecked": w} for i, w in enumerate(why)]

    results = {
        "unchecked": [NS(subtype="success", is_error=True, structured_output=answer,
                         permission_denials=refused("no_check_in_session", "no_verdict"))],
        "limit": [NS(subtype="error_max_turns", is_error=True, structured_output=None, result=None,
                     permission_denials=refused("no_verdict")),
                  NS(subtype="success", is_error=False, structured_output=answer, permission_denials=[])],
        "asked": [NS(subtype="success", is_error=True, structured_output=answer, permission_denials=refused("nobody_to_ask"))],
        "none": [NS(subtype="success", is_error=False, structured_output=answer, permission_denials=[])],
        "managed": [kit.ResultMessage("sid", structured_output=answer)],
    }
    monkeypatch.setattr(sandbox, "stopped_by_limits", lambda result, step: result.structured_output is None)

    async def closing_turn(ask, pr, step, s, result):
        return await pipeline.one_query(pr, f"{step}:last", "last", s)

    monkeypatch.setattr(sandbox, "closing_turn", closing_turn)

    def run(pr, step, got):
        async def meter(pr, step, s, stream):
            return next(got)

        monkeypatch.setattr(sandbox, "meter", meter)
        assert asyncio.run(pipeline.one_query(pr, step, "go", {"cwd": tmp_path})) == answer
        return pr.incomplete

    notes = {name: run(NS(incomplete=[]), "find", iter(rs)) for name, rs in results.items()}
    assert notes["asked"] == notes["none"] == notes["managed"] == []
    first = (
        "find (auto mode could not check 2 calls, so they did not run. Run the review again, have any gateway or proxy"
        " pass auto mode's check through, or set CREW_PERMISSION_MODE=dontAsk)"
    )
    assert notes["unchecked"] == [first]
    assert notes["limit"] == [first.replace("2 calls, so they", "1 call, so it")]
    pr = NS(incomplete=[first])  # a later step of the same run gives only its count
    assert run(pr, "fix", iter(results["limit"])) == [first, "fix (auto mode could not check 1 call)"]
