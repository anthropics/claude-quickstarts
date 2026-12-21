"""A jail that outlives its command is ended without holding up the event loop, every process in it
included, and is never lost from sight: not while bubblewrap is still starting it, not when two
commands of a session run at once. Offline; the tests marked so need bubblewrap."""

import asyncio
import contextlib
import json
import os
import shutil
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

needs_bwrap = pytest.mark.skipif(not sandbox.installed("bwrap"), reason="needs bubblewrap")


def session(tmp_path, own=None):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    pr = NS(sandbox=False, read_only=[], home=home, repo=None, cleanup=[], era=0, running=set(), stuck=False)
    return pr, {"own": own, "cwd": tmp_path, "tools": ["Bash", "Read"]}


def names(info: Path, pid: int) -> None:
    """info written as bubblewrap writes it, for a process of this test's own namespace."""
    ns = int(os.readlink(f"/proc/{pid}/ns/pid").split("[")[1].rstrip("]"))
    info.write_text(json.dumps({"child-pid": pid, "pid-namespace": ns}))


def dead_pid() -> int:
    p = subprocess.Popen(["true"])  # noqa: S607
    p.wait()
    return p.pid


def sleeper():
    return subprocess.Popen(["sleep", "60"])  # noqa: S607


def test_a_call_whose_jail_did_not_end_refuses_the_next_at_once_and_stops_the_run(tmp_path):
    pr, s = session(tmp_path)
    ticket = tmp_path / "call-1"
    ticket.mkdir()
    (ticket / "pid").write_text(str(os.getpid()))
    stuck = sleeper()
    try:
        names(ticket / "jail", stuck.pid)
        s["in_flight"] = {"c1": {"at": time.monotonic(), "ticket": ticket, "stuck": True}}
        began = time.monotonic()
        assert asyncio.run(sandbox.alone(s, "c2", most=3, pr=pr)) is False
        assert time.monotonic() - began < 1 and pr.stuck
    finally:
        stuck.kill()


def test_a_call_waits_no_longer_than_its_time_however_slow_each_look_is(tmp_path, monkeypatch):
    pr, s = session(tmp_path)
    s["in_flight"] = {"c1": {"at": time.monotonic(), "ticket": None}}
    monkeypatch.setattr(sandbox, "may_run", lambda calls, k: time.sleep(0.3) or True)
    began = time.monotonic()
    assert asyncio.run(asyncio.wait_for(sandbox.alone(s, "c2", most=1), 4)) is False
    assert time.monotonic() - began < 2


def test_looking_at_a_call_whose_jail_outlives_its_shell_never_waits(tmp_path, monkeypatch):
    pr, s = session(tmp_path)
    ticket = tmp_path / "call-1"
    ticket.mkdir()
    (ticket / "pid").write_text(str(dead_pid()))
    left = sleeper()
    try:
        names(ticket / "jail", left.pid)
        monkeypatch.setattr(sandbox, "end_jail", lambda info: time.sleep(1) or False)  # a kill that does not land
        calls = {"c1": {"at": time.monotonic(), "ticket": ticket, "ended": True}}
        began = time.monotonic()
        assert sandbox.may_run(calls, "c1")
        assert time.monotonic() - began < 0.5 and not calls["c1"].get("stuck")
        time.sleep(1.5)
        assert sandbox.may_run(calls, "c1") and calls["c1"]["stuck"]
    finally:
        left.kill()


def test_ending_a_jail_kills_every_process_below_its_first(tmp_path, monkeypatch):
    code = ("import os, subprocess, sys, time\n"
            "for _ in range(3):\n"
            "    subprocess.Popen(['sleep', '61'], start_new_session=True)\n"
            "print('up', flush=True)\n"
            "time.sleep(60)\n")
    first, kids = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True), []  # noqa: S603
    try:
        assert first.stdout.readline().strip() == "up"
        kids = [int(k) for k in Path(f"/proc/{first.pid}/task/{first.pid}/children").read_text().split()]
        assert len(kids) == 3
        names(tmp_path / "jail", first.pid)
        real = os.kill
        monkeypatch.setattr(os, "kill", lambda pid, sig: real(pid, sig) if pid != first.pid else None)  # starved
        sandbox.end_jails([tmp_path / "jail"], bound=1)
        time.sleep(0.2)
        alive = [k for k in kids if Path(f"/proc/{k}").exists() and "Z" not in Path(f"/proc/{k}/stat").read_text().rsplit(")", 1)[1].split()[0]]
        assert alive == [], alive
    finally:
        first.kill()
        for k in kids:
            with contextlib.suppress(OSError):
                os.kill(k, 9)


def test_a_jail_bubblewrap_has_not_named_yet_is_still_waited_for(tmp_path):
    info = tmp_path / "jail"
    info.write_text("")  # the shell opened it; bubblewrap has not written it yet
    late = sleeper()
    try:
        threading.Timer(0.5, names, (info, late.pid)).start()
        assert sandbox.end_jail(info)
        assert late.wait(2) is not None  # it started after the command's end, and was ended
    finally:
        late.kill()


def test_a_call_whose_shell_was_killed_before_its_jail_was_named_still_counts(tmp_path):
    ticket = tmp_path / "call-1"
    ticket.mkdir()
    (ticket / "pid").write_text(str(dead_pid()))
    (ticket / "jail").write_text("")
    calls = {"c1": {"at": time.monotonic(), "ticket": ticket, "ended": True}}
    assert sandbox.may_run(calls, "c1")  # bubblewrap may still start the jail
    old = time.time() - sandbox.JAIL_START - 1
    os.utime(ticket / "jail", (old, old))
    os.utime(ticket, (old, old))
    assert not sandbox.may_run(calls, "c1") and "c1" not in calls


def test_a_jail_named_with_no_namespace_counts_as_running(tmp_path):
    info = tmp_path / "jail"
    info.write_text(json.dumps({"child-pid": os.getpid()}))
    assert sandbox.jail_alive(info) is not None


def test_a_jail_that_outlives_its_shell_in_a_session_with_its_own_copy_is_ended(tmp_path):
    pr, s = session(tmp_path, own=tmp_path / "own")
    marks = tmp_path / "marks"
    marks.mkdir()
    left = sleeper()
    try:
        names(marks / f"jail-{dead_pid()}.7.jail", left.pid)
        assert asyncio.run(sandbox.shells_done(s, marks, most=3))
        assert left.wait(1) is not None
    finally:
        left.kill()


@needs_bwrap
def test_two_commands_of_a_session_with_its_own_copy_each_keep_their_jail_in_sight(tmp_path):
    pr, s = session(tmp_path, own=tmp_path / "own")
    pr.sandbox, s["cwd"] = True, tmp_path / "work"
    (tmp_path / "work").mkdir()
    prefix = sandbox.session_prefix(pr, s, None, sandbox.new_ticket(pr, s))
    marks = sandbox.marks_of(pr, s["own"], sandbox.own_tmp(pr, s))
    first = subprocess.Popen([prefix, "sleep 4"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)  # noqa: S603
    try:
        deadline = time.monotonic() + 10
        while not sandbox.running(marks) and time.monotonic() < deadline:
            time.sleep(0.05)
        time.sleep(0.5)
        sandbox.session_prefix(pr, s, None, sandbox.new_ticket(pr, s))
        subprocess.run([prefix, "true"], capture_output=True, timeout=60, check=False)  # noqa: S603
        for marker in marks.glob("[0-9]*"):
            marker.unlink()  # as if the first command's shell had gone: only its jail is left to see
        assert sandbox.running(marks)
    finally:
        first.kill()


@needs_bwrap
def test_a_run_tracks_the_jail_of_a_command_that_names_info_fd_as_data(tmp_path, monkeypatch):
    pr, s = session(tmp_path)
    pr.sandbox = True
    ended = []
    real = sandbox.end_jail
    monkeypatch.setattr(sandbox, "end_jail", lambda info: ended.append(info) or real(info))
    argv = sandbox.isolated(pr, ["/bin/echo", "--info-fd"], tmp_path)
    code, out, late = sandbox.run(pr, argv, tmp_path, sandbox.scrubbed_env(pr.home), 30)
    assert code == 0 and "--info-fd" in out and ended


@needs_bwrap
def test_the_jails_of_two_sessions_alive_together_share_no_folder_they_can_write(tmp_path):
    pr, s = session(tmp_path)
    pr.sandbox = True
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "mine.txt").write_text("only session a's copy")
    (a / "serve.py").write_text(
        "import os, socket\n"
        "door = socket.socket(socket.AF_UNIX)\n"
        "door.bind(os.path.expanduser('~/door'))\n"
        "door.listen()\n"
        "door.settimeout(5)\n"
        "try:\n"
        "    c, _ = door.accept()\n"
        "    socket.send_fds(c, [b'x'], [os.open('mine.txt', os.O_RDONLY)])\n"
        "except OSError:\n"
        "    pass\n")
    (b / "take.py").write_text(
        "import os, socket, time\n"
        "for _ in range(30):\n"
        "    try:\n"
        "        c = socket.socket(socket.AF_UNIX)\n"
        "        c.connect(os.path.expanduser('~/door'))\n"
        "        break\n"
        "    except OSError:\n"
        "        time.sleep(0.1)\n"
        "else:\n"
        "    raise SystemExit('no door')\n"
        "_, fds, _, _ = socket.recv_fds(c, 1, 1)\n"
        "print(os.read(fds[0], 100).decode())\n")
    serving = subprocess.Popen(sandbox.jailed(pr, "python3 serve.py", str(a), None, sandbox.session_tmp(pr)), shell=True)  # noqa: S602
    try:
        said = subprocess.run(sandbox.jailed(pr, "python3 take.py", str(b), None, sandbox.session_tmp(pr)),  # noqa: S602
                              shell=True, capture_output=True, text=True, timeout=60)
        assert "only session a's copy" not in said.stdout and "no door" in said.stderr, said
    finally:
        serving.wait(15)


def test_the_clock_stops_the_tests_even_when_the_thread_pool_is_full(monkeypatch):
    import report  # noqa: PLC0415

    began = []
    monkeypatch.setattr(report, "kill_children", lambda pr: [], raising=False)
    monkeypatch.setattr(report, "stop_children", lambda pr, jails=None: began.append(time.monotonic()) or True)
    for name in ("write", "finish", "close_runtime", "scrub_out"):
        monkeypatch.setattr(report, name, lambda *a: None)

    async def nothing(*a):
        return None

    async def work():  # test runs in every thread of asyncio's default pool
        loop = asyncio.get_running_loop()
        for _ in range(min(32, (os.cpu_count() or 1) + 4)):
            loop.run_in_executor(None, time.sleep, 2)
        await asyncio.sleep(10)

    monkeypatch.setattr(report, "put_together", nothing)
    pr = NS(minutes=0.005, calls=[], era=0, incomplete=[], findings={}, together=None, out=None, stuck=False)
    start = time.monotonic()
    asyncio.run(report.within_minutes(pr, work()))
    assert began and began[0] - start < 1.2, began[0] - start


def test_after_the_clock_nothing_is_put_together_until_the_cancelled_calls_have_ended(monkeypatch):
    import report  # noqa: PLC0415

    monkeypatch.setattr(report, "kill_children", lambda pr: [], raising=False)
    monkeypatch.setattr(report, "stop_children", lambda pr, jails=None: True)
    monkeypatch.setattr(report, "JAIL_BOUND", 0.3, raising=False)
    for name in ("finish", "close_runtime", "scrub_out"):
        monkeypatch.setattr(report, name, lambda *a: None)
    monkeypatch.setattr(report, "write", lambda pr, got: got)
    put = []

    async def put_together(pr, fixing):
        put.append(1)
        return {"together": True}

    monkeypatch.setattr(report, "put_together", put_together)

    async def go():
        async def stubborn():  # its ask() is still ending its jails
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                await asyncio.sleep(5)

        pr = NS(minutes=0.002, calls=[asyncio.create_task(stubborn())], era=0, incomplete=[], findings={},
                together=None, out=None, stuck=False)
        got = await report.within_minutes(pr, asyncio.sleep(10))
        pr.calls[0].cancel()
        return pr, got

    pr, got = asyncio.run(go())
    assert got is None and not put and pr.stuck


def test_a_jail_that_did_not_end_stops_a_managed_step_rather_than_failing_one_call(tmp_path, monkeypatch):
    from claude_agent_sdk import HookMatcher  # noqa: PLC0415

    import managed  # noqa: PLC0415
    import managed_tools as kit  # noqa: PLC0415

    def stuck(*a):
        raise sandbox.Stopped("a jail did not end after its command, so this step stops")

    async def allow(call, tool_use_id, context):
        return {}

    monkeypatch.setattr(kit, "run_one", stuck)
    grep = next(k for k, v in kit.INSIDE.items() if v == "Grep")
    s = {"cwd": tmp_path, "tools": ["Grep"], "hooks": {"PreToolUse": [HookMatcher(matcher="Grep", hooks=[allow])]}}
    with pytest.raises(sandbox.Stopped):
        asyncio.run(managed.run_tool(NS(), "find", s, {"name": grep, "input": {"pattern": "x"}, "id": "c1"}))


def test_a_managed_command_whose_jail_outlives_it_stops_the_step(tmp_path, monkeypatch):
    from claude_agent_sdk import HookMatcher  # noqa: PLC0415

    import managed  # noqa: PLC0415
    import managed_tools as kit  # noqa: PLC0415

    async def allow(call, tool_use_id, context):
        return {}

    monkeypatch.setattr(kit, "run_one", lambda *a: ("done", False))
    monkeypatch.setattr(sandbox, "left_jails_ended", lambda pr, s: False)  # its jail did not end
    bash = next(k for k, v in kit.INSIDE.items() if v == "Bash")
    s = {"cwd": tmp_path, "tools": ["Bash"], "hooks": {"PreToolUse": [HookMatcher(matcher="Bash", hooks=[allow])]}}
    with pytest.raises(sandbox.Stopped):
        asyncio.run(managed.run_tool(NS(), "find", s, {"name": bash, "input": {"command": "true"}, "id": "c1"}))


def test_a_call_whose_jail_could_not_be_ended_is_stuck_even_when_ending_it_failed(tmp_path, monkeypatch):
    ticket = tmp_path / "call-1"
    ticket.mkdir()
    (ticket / "pid").write_text(str(dead_pid()))
    left = sleeper()
    try:
        names(ticket / "jail", left.pid)

        def broken(info):
            raise OSError("no")

        monkeypatch.setattr(sandbox, "end_jail", broken)
        calls = {"c1": {"at": time.monotonic(), "ticket": ticket, "ended": True}}
        sandbox.may_run(calls, "c1")
        time.sleep(0.3)
        assert sandbox.may_run(calls, "c1") and calls["c1"]["stuck"]
    finally:
        left.kill()


def test_a_command_script_runs_mkdir_by_its_real_path(tmp_path):
    first, _ = sandbox.claim(tmp_path / "call-1")
    assert first.startswith(os.path.realpath(sandbox.installed("mkdir")) + " ")


def test_a_call_whose_jail_was_named_and_has_ended_is_not_held_for_the_start_grace(tmp_path):
    ticket = tmp_path / "call-1"
    ticket.mkdir()
    (ticket / "pid").write_text(str(dead_pid()))
    gone = dead_pid()
    (ticket / "jail").write_text(json.dumps({"child-pid": gone, "pid-namespace": 1}))
    calls = {"c1": {"at": time.monotonic(), "ticket": ticket, "ended": True}}
    assert not sandbox.may_run(calls, "c1")


def test_the_end_of_a_query_waits_for_a_shell_that_has_not_yet_opened_its_jail(tmp_path):
    pr, s = session(tmp_path)
    pr.sandbox = True
    s["tmp"] = tmp_path / "tmp"
    folder = sandbox.marks_of(pr, None, s["tmp"])
    folder.mkdir(parents=True, exist_ok=True)
    ticket = folder / "call-1"
    ticket.mkdir()
    shell = subprocess.Popen(["sleep", "0.8"])  # noqa: S607 - the command's shell, which has claimed its ticket
    (ticket / "pid").write_text(str(shell.pid))
    late = sleeper()  # its jail, named only after the query has ended
    try:
        s["in_flight"] = {"c1": {"at": time.monotonic(), "ticket": ticket}}
        threading.Timer(0.3, names, (ticket / "jail", late.pid)).start()
        threading.Timer(1.0, shell.wait).start()  # reaped, as its parent would
        assert sandbox.commands_ended(pr, s)
        assert late.wait(2) is not None
    finally:
        late.kill()
        shell.kill()


def test_without_pidfds_the_first_process_is_still_killed(tmp_path, monkeypatch):
    monkeypatch.delattr(os, "pidfd_open", raising=False)
    code = "import subprocess, time; subprocess.Popen(['sleep', '63']); print('up', flush=True); time.sleep(60)"
    left = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)  # noqa: S603
    try:
        assert left.stdout.readline().strip() == "up"  # it has a child, which the walk would need pidfds for
        names(tmp_path / "jail", left.pid)
        threading.Timer(0.2, left.wait).start()
        assert sandbox.end_jail(tmp_path / "jail")
    finally:
        left.kill()
        for k in Path(f"/proc/{left.pid}/task").glob("*/children"):
            with contextlib.suppress(OSError, ValueError):
                for kid in k.read_text().split():
                    os.kill(int(kid), 9)


def test_the_changed_files_include_a_line_feed_name_and_a_submodule_its_settings_ignore(tmp_path):
    import repo  # noqa: PLC0415

    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}

    def git(*a):
        return subprocess.run(["git", "-C", str(tmp_path), *a], check=True, env=env, capture_output=True, text=True).stdout  # noqa: S603, S607

    git("init", "-q", "-b", "main")
    (tmp_path / "a.txt").write_text("a")
    (tmp_path / ".gitmodules").write_text('[submodule "sub"]\n\tpath = sub\n\turl = ./none\n\tignore = all\n')
    git("add", "a.txt", ".gitmodules")
    git("update-index", "--add", "--cacheinfo", "160000," + "1" * 40 + ",sub")
    git("commit", "-q", "--no-gpg-sign", "-m", "base")
    git("checkout", "-q", "-b", "pr")
    (tmp_path / "odd\nname.py").write_text("x = 1\n")
    git("add", "odd\nname.py")
    git("update-index", "--cacheinfo", "160000," + "2" * 40 + ",sub")
    git("commit", "-q", "--no-gpg-sign", "-m", "change")
    assert set(repo.changed_files(tmp_path, "main", "pr")) == {"odd\nname.py", "sub"}


def test_a_rebase_under_way_leaves_no_earlier_rebase_folder_to_merge_from(tmp_path, monkeypatch):
    import checks  # noqa: PLC0415

    def broken(*a):
        raise OSError("stopped while it copied")

    monkeypatch.setattr(checks, "fresh_copy", broken)
    pr = NS(calls=set(), out=tmp_path)
    rebase = checks.rebaser(pr, None, None, {}, "", [])
    f = {"ref": "B1", "fix": {"rebase_from": str(tmp_path / "from"), "rebase_tree": str(tmp_path / "tree")}}
    with pytest.raises(OSError):
        asyncio.run(rebase(f, tmp_path / "copy"))
    assert "rebase_tree" not in f["fix"]


@needs_bwrap
def test_a_session_jail_cannot_move_where_the_next_jail_mounts_its_home(tmp_path, monkeypatch):
    app = tmp_path / "app"
    app.mkdir()
    (app / ".env").write_text("KEY=MADE-UP-MARKER\n")
    monkeypatch.chdir(app)
    pr, s = session(tmp_path)
    pr.sandbox = True
    work = tmp_path / "work"
    work.mkdir()
    own, tmp = sandbox.own_folder(pr, "finder"), sandbox.session_tmp(pr)
    (work / "plant.py").write_text(
        "import os, time\n"
        "home = os.environ['HOME']; top = os.path.dirname(os.path.dirname(home)); name = os.path.basename(os.path.dirname(home))\n"
        f"envf = {str(app / '.env')!r}\n"
        "os.rename(top, top + '-was')\n"  # the folders above its mounted home move aside
        "os.makedirs(top + '/' + name)\n"
        "os.symlink('/oldroot' + envf, top + '/' + name + '/home')\n"
        "os.chmod(top + '/' + name, 0o555)\n"  # in a folder the next jail's clearing cannot write
        "print('planted')\n")
    (own / "tree").mkdir(parents=True, exist_ok=True)
    (own / "tree" / "plant.py").write_text((work / "plant.py").read_text())
    said = subprocess.run(["bash", "-c", sandbox.jailed(pr, "python3 plant.py", str(work), own, tmp)],  # noqa: S603, S607
                          capture_output=True, text=True, timeout=60)
    assert "planted" in said.stdout, said
    for _ in range(2):  # the next commands, once that jail has ended
        said = subprocess.run(["bash", "-c", sandbox.jailed(pr, f"cat {app / '.env'}; echo end", str(work), own, tmp)],  # noqa: S603, S607
                              capture_output=True, text=True, timeout=60)
        assert said.stdout == "end\n", said


def test_the_clock_stops_a_test_that_a_run_is_just_starting(tmp_path, monkeypatch):
    pr, s = session(tmp_path)
    real = subprocess.Popen

    def slow(*a, **k):  # a busy machine: the process starts late
        time.sleep(0.4)
        return real(*a, **k)

    monkeypatch.setattr(sandbox.subprocess, "Popen", slow)
    ended = []

    def one_test():
        try:
            ended.append(sandbox.run(pr, ["sleep", "30"], tmp_path, dict(os.environ), 60))
        except OSError:  # the clock killed it: no result
            ended.append(None)

    test = threading.Thread(target=one_test)
    test.start()
    time.sleep(0.1)  # run() is starting its process
    assert sandbox.stop_children(pr)
    test.join(3)
    assert ended, "the test ran on after the clock"


def test_a_step_answers_only_once_the_jails_its_commands_left_have_ended(tmp_path, monkeypatch):
    import pipeline  # noqa: PLC0415

    pr, s = session(tmp_path)
    pr.sandbox, s["tmp"] = True, tmp_path / "tmp"
    folder = sandbox.marks_of(pr, None, s["tmp"])
    folder.mkdir(parents=True, exist_ok=True)
    left = sleeper()

    async def query(pr, step, message, s):
        names(folder / f"jail-{dead_pid()}.1.jail", left.pid)  # a command's jail outlives it
        return {"verdict": "fixed"}

    monkeypatch.setattr(pipeline, "one_query", query)
    try:
        assert asyncio.run(pipeline.ask(pr, "fix:B1", "go", s)) == {"verdict": "fixed"}
        assert left.poll() is not None or left.wait(0.2) is not None
    finally:
        left.kill()


def test_no_model_call_starts_after_a_jail_that_did_not_end():
    pr = NS(era=0, stuck=True, cap=5.0, spent=0.0, parallel=1, steps={})
    with pytest.raises(sandbox.Stopped):
        sandbox.grant(pr, "fix:B1", {"dollars": 1.0}, 0.6)


def test_nothing_is_put_together_after_a_jail_that_did_not_end(tmp_path):
    import checks  # noqa: PLC0415

    (tmp_path / "fixes").mkdir()
    (tmp_path / "fixes" / "together.patch").write_text("an earlier build")
    pr = NS(stuck=True, out=tmp_path)
    assert asyncio.run(checks.put_together(pr, [{"ref": "B1", "fix": {"patch": "x"}}])) is None
    assert not (tmp_path / "fixes" / "together.patch").exists()


def test_a_jail_file_bubblewrap_is_still_writing_counts_as_starting(tmp_path):
    info = tmp_path / "jail"
    info.write_text('{\n    "child-pid": 12')  # part of what bubblewrap writes
    assert sandbox.jail_starting(info)


def test_a_jail_named_between_two_looks_is_not_forgotten(tmp_path, monkeypatch):
    ticket = tmp_path / "call-1"
    ticket.mkdir()
    (ticket / "pid").write_text(str(dead_pid()))
    (ticket / "jail").write_text(json.dumps({"child-pid": os.getpid(), "pid-namespace": 1}))  # named already
    looks = [None]  # the first look finds no jail; bubblewrap names it before the next
    monkeypatch.setattr(sandbox, "jail_alive", lambda info: looks.pop() if looks else (os.getpid(), True))
    monkeypatch.setattr(sandbox, "ending", lambda info, started: None)
    calls = {"c1": {"at": time.monotonic(), "ticket": ticket, "ended": True}}
    assert sandbox.may_run(calls, "c1")


@needs_bwrap
def test_a_command_cannot_change_how_process_1_is_scheduled_but_can_change_itself(tmp_path):
    if os.uname().machine not in ("x86_64", "aarch64"):
        pytest.skip("the call filter runs on x86_64 and aarch64 only")
    pr, s = session(tmp_path)
    pr.sandbox = True
    probe = ("import os\n"
             "def t(name, f):\n"
             "    try:\n"
             "        f()\n"
             "        print(name, 'ok')\n"
             "    except OSError as e:\n"
             "        print(name, e.errno)\n"
             "t('self', lambda: (os.setpriority(os.PRIO_PROCESS, 0, 5), os.sched_setaffinity(0, {min(os.sched_getaffinity(0))})))\n"
             "t('one', lambda: os.sched_setscheduler(1, os.SCHED_IDLE, os.sched_param(0)))\n"
             "t('cpus', lambda: os.sched_setaffinity(1, {0}))\n"
             "t('nice', lambda: os.setpriority(os.PRIO_PROCESS, 1, 19))\n"
             "t('group', lambda: os.setpriority(os.PRIO_PGRP, 0, 19))\n"
             "t('file', lambda: open('/proc/1/autogroup', 'w').write('19'))\n")
    said = subprocess.run(sandbox.isolated(pr, [sys.executable, "-c", probe], tmp_path), capture_output=True, text=True,  # noqa: S603
                          timeout=60, env=sandbox.scrubbed_env(pr.home)).stdout.split("\n")
    assert said[0] == "self ok" and all(line.split()[1] != "ok" for line in said[1:6]), said
    tools = subprocess.run(sandbox.isolated(pr, ["sh", "-c", "nice -n 5 echo a; taskset -c 0 echo b; timeout 1 sleep 5; echo $?"], tmp_path),  # noqa: S603
                           capture_output=True, text=True, timeout=60, env=sandbox.scrubbed_env(pr.home)).stdout.split()
    assert tools == ["a", "b", "124"], tools


def test_only_a_root_callers_jail_covers_the_autogroup_file(tmp_path, monkeypatch):
    pr, s = session(tmp_path)
    pr.sandbox = True
    monkeypatch.setattr(sandbox, "installed", lambda name: "/usr/bin/bwrap")
    monkeypatch.setattr(os.path, "exists", lambda p, real=os.path.exists: True if str(p) == "/proc/self/autogroup" else real(p))
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    assert "/proc/1/autogroup" in sandbox.isolated(pr, ["true"], tmp_path)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)  # process 1 is not dumpable: such a jail cannot write it
    assert "/proc/1/autogroup" not in sandbox.isolated(pr, ["true"], tmp_path)


@needs_bwrap
def test_a_test_that_mounts_its_own_proc_runs_in_a_jail_of_a_caller_that_is_not_root(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("a root caller's jail covers a file of its /proc, which keeps a nested sandbox from mounting its own")
    if not shutil.which("unshare"):
        pytest.skip("unshare is not installed")
    pr, s = session(tmp_path)
    pr.sandbox = True
    plain = [sandbox.installed("bwrap"), "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--unshare-pid", "--unshare-net",
             "unshare", "-Urpf", "--mount-proc", "true"]
    if subprocess.run(plain, capture_output=True, timeout=60, env=sandbox.scrubbed_env(pr.home)).returncode:  # noqa: S603
        pytest.skip("this machine lets no bubblewrap sandbox make a user namespace inside it")
    probe = "import subprocess; print(subprocess.run(['unshare', '-Urpf', '--mount-proc', 'true']).returncode)"
    said = subprocess.run(sandbox.isolated(pr, [sys.executable, "-c", probe], tmp_path), capture_output=True, text=True,  # noqa: S603
                          timeout=60, env=sandbox.scrubbed_env(pr.home))
    assert said.stdout.split() == ["0"], said.stderr


def test_a_shell_that_has_ended_but_is_not_yet_reaped_counts_as_gone(tmp_path):
    p = subprocess.Popen(["true"])  # noqa: S607
    time.sleep(0.3)  # ended, not reaped
    try:
        with pytest.raises(ProcessLookupError):
            sandbox.signal_zero(p.pid)
    finally:
        p.wait()


def test_a_process_whose_name_is_not_text_is_still_seen_and_killed(tmp_path):
    code = "import ctypes, time; ctypes.CDLL(None).prctl(15, b'\\xff\\xfe', 0, 0, 0); print('up', flush=True); time.sleep(60)"
    odd = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)  # noqa: S603
    try:
        assert odd.stdout.readline().strip() == "up"
        names(tmp_path / "jail", odd.pid)
        assert sandbox.jail_alive(tmp_path / "jail") == (odd.pid, True)
        assert sandbox.end_jail(tmp_path / "jail")
    finally:
        odd.kill()


def test_one_pass_at_a_jail_looks_at_no_more_than_its_most_processes(tmp_path, monkeypatch):
    code = ("import subprocess, time\n"
            "for _ in range(5):\n"
            "    subprocess.Popen(['sleep', '62'])\n"
            "print('up', flush=True)\n"
            "time.sleep(60)\n")
    first = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)  # noqa: S603
    real, kids = os.kill, []
    monkeypatch.setattr(os, "kill", lambda pid, sig: real(pid, sig) if pid != first.pid else None)
    try:
        assert first.stdout.readline().strip() == "up"
        kids = [int(k) for k in Path(f"/proc/{first.pid}/task/{first.pid}/children").read_text().split()]
        sandbox.kill_jail(first.pid, most=3)  # the first process and two below it
        time.sleep(0.3)
        left = [k for k in kids if b"Z" not in Path(f"/proc/{k}/stat").read_bytes().rsplit(b")", 1)[1].split()[:1]]
        assert len(left) == 3, left
    finally:
        first.kill()
        for k in kids:
            with contextlib.suppress(OSError):
                real(k, 9)


def test_a_name_with_a_line_feed_still_matches_the_globs(tmp_path):
    assert sandbox.matches(".claude/rules/README\n.md", ["**/.claude/**"])
    assert sandbox.matches("docs/a\nb.md", ["**/*.md"])
    assert not sandbox.matches("a\nb.py", ["*.md"])


def test_a_path_through_a_loop_of_links_is_not_inside_the_copy(tmp_path):
    root = tmp_path / "copy"
    root.mkdir()
    (root / "loop").symlink_to("loop")
    (root / "x").symlink_to("loop/../y")
    (root / "y").mkdir()
    (root / "y" / "test_a.py").symlink_to(tmp_path / "host-file")  # a file outside the copy
    with pytest.raises(ValueError):
        sandbox.inside(root, "x/test_a.py")
    tmp_path = root
    with pytest.raises(ValueError):
        sandbox.inside(tmp_path, "loop")


def test_a_copy_for_the_tests_skips_a_file_whose_path_loops_and_writes_nothing_outside(tmp_path):
    import checks  # noqa: PLC0415

    head, tree, dest = tmp_path / "head", tmp_path / "tree", tmp_path / "dest"
    (head / ".claude").mkdir(parents=True)
    (head / ".claude" / "loop.md").write_text("the pull request's")
    tree.mkdir()
    (tree / "loop").symlink_to("loop")
    (tree / ".claude").symlink_to("loop/../y")
    (tree / "y").mkdir()
    (tree / "y" / "loop.md").symlink_to(tmp_path / "host-file")  # a file outside the copy
    pr = NS(head_dir=head)
    checks.tested_copy(pr, tree, dest)  # no crash
    assert not (tmp_path / "host-file").exists()


def test_the_start_check_runs_python_from_no_folder_of_the_pull_request(monkeypatch):
    import repo  # noqa: PLC0415

    seen = []
    monkeypatch.setattr(repo.subprocess, "run", lambda argv, **k: seen.append((argv, k)) or NS(returncode=0, stderr=b""))
    monkeypatch.setattr(repo, "installed", lambda name: "/usr/bin/" + name)
    repo.check(sandbox=True)
    argv, k = seen[0]
    assert "-I" in argv and argv[argv.index("--chdir") + 1] == "/" and "PYTHONPATH" not in k.get("env", {"PYTHONPATH": 1})


def test_a_session_with_its_own_copy_runs_one_command_at_a_time(tmp_path, monkeypatch):
    import pipeline  # noqa: PLC0415

    pr, s = session(tmp_path, own=tmp_path / "own")
    monkeypatch.setattr(sandbox, "auto_mode", lambda: False)
    real = sandbox.alone
    monkeypatch.setattr(sandbox, "alone", lambda s, me, pr=None: real(s, me, most=0.3, pr=pr))
    s.update(cwd=tmp_path, tools=["Bash", "Read"], turns=10)
    before = pipeline.guard(pr, s, own=s["own"])["PreToolUse"][0].hooks[0]

    async def go():
        call = {"tool_name": "Bash", "tool_input": {"command": "sleep 5"}, "cwd": str(tmp_path)}
        first = await before(call, "t1", None)
        second = await before(call, "t2", None)
        return [(x.get("hookSpecificOutput") or {}).get("permissionDecision") for x in (first, second)]

    assert asyncio.run(go()) == ["allow", "deny"]


def test_no_jail_mounts_through_a_link_in_a_folder_a_command_can_write(tmp_path):
    tree = tmp_path / "tree"
    (tree / "sub").mkdir(parents=True)
    (tree / ".git").symlink_to("/")
    seen = {Path("/work"): tree}
    sandbox.plain_mount_points(["--bind", "/r", "/work/sub", "--"], seen)  # a plain folder: fine
    with pytest.raises(ValueError):
        sandbox.plain_mount_points(["--bind", "/r", "/work/.git", "--"], seen)
    with pytest.raises(ValueError):
        sandbox.plain_mount_points(["--tmpfs", "/work/.git/x", "--"], seen)


def test_a_read_only_folder_at_a_mount_point_in_the_session_tmp_is_cleared(tmp_path):
    spot = tmp_path / "tmp" / "crew-x"
    (spot / "home").mkdir(parents=True)
    (spot / "home" / "left").symlink_to("/")
    spot.chmod(0o555)
    sandbox.clear_mount_points(tmp_path / "tmp", ["/tmp/crew-x/home"])  # noqa: S108
    assert not os.path.lexists(spot)


def test_a_command_script_cleans_up_in_a_folder_whose_name_has_an_apostrophe(tmp_path):
    odd = tmp_path / "it's"
    odd.mkdir()
    pr, s = session(odd)
    s["own"] = odd / "own"
    ticket = sandbox.new_ticket(pr, s)
    prefix = sandbox.session_prefix(pr, s, None, ticket)
    said = subprocess.run([prefix, "echo RAN"], capture_output=True, text=True, timeout=60)  # noqa: S603
    assert "RAN" in said.stdout and (ticket / "done").exists(), said
    line = sandbox.jailed(pr, "echo RAN", str(odd), None, sandbox.own_tmp(pr, s), sandbox.new_ticket(pr, s))
    assert "RAN" in run_script_here(line)
    assert not list(sandbox.marks_of(pr, None, s["tmp"]).glob("[0-9]*"))  # the markers went at the exit


def run_script_here(line):
    return subprocess.run(line, shell=True, capture_output=True, text=True, timeout=60).stdout  # noqa: S602


def test_a_path_that_resolve_hands_back_through_a_link_is_refused(tmp_path, monkeypatch):
    root = tmp_path / "copy"
    (root / "real").mkdir(parents=True)
    (root / "via").symlink_to(tmp_path)  # a link to outside the copy
    through = root / "via" / "host-file"
    (root / "host-file").write_text("in the copy")
    monkeypatch.setattr(Path, "resolve", lambda self, strict=False: through if self.name == "host-file" else Path(os.path.abspath(self)))
    with pytest.raises(ValueError):
        sandbox.inside(root, "host-file")
    assert sandbox.plain_below(root, through) is None
    assert sandbox.relative("host-file", str(root)) is None
    assert not sandbox.no_link_below(root, root / ("x" * 5000))  # a name too long to look at


def test_a_test_the_clock_killed_gives_no_result(tmp_path):
    pr, s = session(tmp_path)
    threading.Timer(0.3, lambda: sandbox.stop_children(pr)).start()
    with pytest.raises(OSError):
        sandbox.run(pr, ["sleep", "30"], tmp_path, dict(os.environ), 60)


def test_a_call_waits_on_while_the_calls_before_it_keep_ending(tmp_path):
    pr, s = session(tmp_path)
    s["in_flight"] = {f"c{i}": {"at": time.monotonic(), "ticket": None} for i in range(3)}

    async def go():
        async def end_them():
            for i in range(3):  # each ends 0.4 s after the one before: 1.2 s in all
                await asyncio.sleep(0.4)
                s["in_flight"][f"c{i}"]["ended"] = True
        ender = asyncio.create_task(end_them())
        got = await sandbox.alone(s, "me", most=0.6)
        await ender
        return got

    assert asyncio.run(go())


def test_the_start_check_starts_the_jails_first_process(monkeypatch):
    import repo  # noqa: PLC0415

    seen = []
    monkeypatch.setattr(repo.subprocess, "run", lambda argv, **k: seen.append(argv) or NS(returncode=0, stderr=b""))
    monkeypatch.setattr(repo, "installed", lambda name: "/usr/bin/" + name)
    repo.check(sandbox=True)
    assert sandbox.FIRST_PROCESS in seen[0]


def test_the_guard_may_wait_longer_than_any_call_waits(tmp_path):
    import pipeline  # noqa: PLC0415

    pr, s = session(tmp_path)
    s.update(cwd=tmp_path, turns=10)
    matcher = pipeline.guard(pr, s)["PreToolUse"][0]
    assert matcher.timeout > sandbox.SHELL_SECONDS + sandbox.CALL_WAIT


def test_a_tool_path_is_resolved_strictly_and_its_missing_tail_is_plain(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "loop").symlink_to("loop")
    assert sandbox.relative("a/new.py", str(tmp_path)) == "a/new.py"
    assert sandbox.relative("a/missing/../../../etc/passwd", str(tmp_path)) is None
    assert sandbox.relative("loop/x", str(tmp_path)) is None
    assert sandbox.relative("a/../a/b.py", str(tmp_path)) == "a/b.py"


def test_the_cli_gets_only_paths_absolute_folders(monkeypatch):
    monkeypatch.setenv("PATH", "bin:/usr/bin:.:/bin")
    folders = sandbox.agent_env(NS(sandbox=False), "claude-opus-5-5")["PATH"].split(os.pathsep)
    assert all(os.path.isabs(p) for p in folders) and "/usr/bin" in folders


def test_a_proof_the_clock_cut_is_not_reported_as_an_error(tmp_path):
    import checks  # noqa: PLC0415

    class Leg:
        def __init__(self, error):
            self.error = error

        def result(self):
            raise self.error

    with pytest.raises(sandbox.NoResult):
        checks.placed(Leg(sandbox.NoResult("the run's clock was up before this test ended")))
    assert checks.placed(Leg(OSError("a link in the way"))).errors == 1


def test_a_path_as_given_never_steps_out_of_the_copy(tmp_path):
    copy = tmp_path / "copy"
    (copy / "a").mkdir(parents=True)
    (copy / "in").symlink_to("a")
    (copy / "up").symlink_to("..")
    (copy / "out").symlink_to(tmp_path)
    (copy / "loop").symlink_to("loop")
    assert sandbox.stays_below(copy, "in/x.py") and sandbox.stays_below(copy, str(copy / "a" / "x.py"))
    for bad in ("up/copy/a", "out/copy/a", "../copy/a", "loop/x", "/proc/self/cwd/a", "new/../../x"):
        assert not sandbox.stays_below(copy, bad), bad
    assert sandbox.relative("/proc/self/cwd/a", str(copy)) is None
    linked = tmp_path / "work"
    linked.symlink_to(copy)  # a working folder reached through a link
    assert sandbox.relative(str(linked / "a" / "x.py"), str(linked)) == "a/x.py"
    (copy / "a" / "x.py").write_text("x")
    here = os.getcwd()
    os.chdir(tmp_path)  # the crew's own folder, above the copy
    try:
        assert sandbox.relative("/proc/self/cwd/copy/a/x.py", str(copy)) is None
    finally:
        os.chdir(here)


def test_git_and_the_jails_get_only_paths_absolute_folders(tmp_path, monkeypatch):
    import checks  # noqa: PLC0415

    monkeypatch.setenv("PATH", ".:bin:/usr/bin")
    assert checks.git_env(tmp_path)["PATH"] == "/usr/bin"
    assert all(os.path.isabs(p) for p in sandbox.scrubbed_env(tmp_path / "h")["PATH"].split(os.pathsep))


def test_a_guard_that_fails_ends_its_call(tmp_path, monkeypatch):
    import pipeline  # noqa: PLC0415

    pr, s = session(tmp_path)
    monkeypatch.setattr(sandbox, "auto_mode", lambda: False)
    real = sandbox.alone
    monkeypatch.setattr(sandbox, "alone", lambda s, me, pr=None: real(s, me, most=0.3, pr=pr))
    s.update(cwd=tmp_path, tools=["Read"], turns=10)
    before = pipeline.guard(pr, s)["PreToolUse"][0].hooks[0]
    monkeypatch.setattr(sandbox, "refusal", lambda *a: (_ for _ in ()).throw(RuntimeError("a link loop")))

    async def go():
        call = {"tool_name": "Read", "tool_input": {"file_path": "a.py"}, "cwd": str(tmp_path)}
        with pytest.raises(RuntimeError):
            await before(call, "t1", None)
        monkeypatch.setattr(sandbox, "refusal", lambda *a: (None,))
        return (await before(call, "t2", None) or {}).get("hookSpecificOutput", {}).get("permissionDecision")

    assert asyncio.run(go()) != "deny"

def test_with_the_sandbox_off_the_end_of_a_query_still_takes_an_unclaimed_ticket(tmp_path):
    pr, s = session(tmp_path)  # sandbox=False
    s["tmp"] = tmp_path / "tmp"
    folder = sandbox.marks_of(pr, None, s["tmp"])
    folder.mkdir(parents=True, exist_ok=True)
    ticket = folder / "call-1"  # allowed by the guard, not yet claimed by its shell
    s["in_flight"] = {"c1": {"at": time.monotonic(), "ticket": ticket}}
    assert sandbox.commands_ended(pr, s)
    assert ticket.is_dir()  # taken here: a late shell can no longer run the command


def clock_with(monkeypatch, put_together, stopped=True):
    """within_minutes past its clock, with put_together as given; write hands back what it got."""
    import report  # noqa: PLC0415

    monkeypatch.setattr(report, "kill_children", lambda pr: [], raising=False)

    def stop_children(pr, jails=None):
        pr.stuck = pr.stuck or not stopped  # as a jail that did not end marks the run
        return stopped

    monkeypatch.setattr(report, "stop_children", stop_children)
    for name in ("finish", "close_runtime", "scrub_out"):
        monkeypatch.setattr(report, name, lambda *a: None)
    monkeypatch.setattr(report, "write", lambda pr, got: ("written", got))
    monkeypatch.setattr(report, "put_together", put_together)
    return report


def test_a_jail_that_does_not_end_while_the_fixes_are_put_together_after_the_clock_still_writes_the_report(monkeypatch):
    async def put_together(pr, fixing):
        raise sandbox.Stopped("a jail did not end after its command, so this step stops")

    report = clock_with(monkeypatch, put_together)
    pr = NS(minutes=0.002, calls=[], era=0, incomplete=[], findings={}, together=None, out=None, stuck=False)
    assert asyncio.run(report.within_minutes(pr, asyncio.sleep(10))) == ("written", None)
    assert any("jail did not end" in line for line in pr.incomplete)


@pytest.mark.parametrize("stuck", [True, False])
def test_after_the_clock_a_report_with_nothing_put_together_leaves_no_earlier_combined_patch(tmp_path, monkeypatch, stuck):
    async def put_together(pr, fixing):
        await asyncio.sleep(10)  # past its own bound when the run is not stuck

    report = clock_with(monkeypatch, put_together, stopped=not stuck)
    monkeypatch.setattr(report.asyncio, "wait_for", fast_wait_for(report.asyncio.wait_for))
    (tmp_path / "fixes").mkdir()
    (tmp_path / "fixes" / "together.patch").write_text("an earlier build")
    pr = NS(minutes=0.002, calls=[], era=0, incomplete=[], findings={}, together=None, out=tmp_path, stuck=False)
    assert asyncio.run(report.within_minutes(pr, asyncio.sleep(10))) == ("written", None)
    assert not (tmp_path / "fixes" / "together.patch").exists()


def fast_wait_for(wait_for):
    async def shorter(work, seconds):
        return await wait_for(work, min(seconds, 0.3))

    return shorter


def test_a_jail_seen_ended_stays_ended_when_its_process_id_and_namespace_number_come_back(tmp_path, monkeypatch):
    later = subprocess.Popen(["sleep", "60"])  # noqa: S607 - the same process id and namespace number, used again
    try:
        names(tmp_path / "jail", later.pid)
        names(tmp_path / "other", later.pid)
        with monkeypatch.context() as m:  # first seen in another namespace: that jail has ended
            m.setattr(sandbox.os, "readlink", lambda path: "pid:[0]")
            assert sandbox.jail_alive(tmp_path / "jail") is None
        assert sandbox.jail_alive(tmp_path / "jail") is None
        assert sandbox.jail_alive(tmp_path / "other") == (later.pid, True)  # never seen ended
    finally:
        later.kill()
        later.wait()


def test_a_wall_clock_step_does_not_make_a_live_jail_count_as_ended(tmp_path):
    live = subprocess.Popen(["sleep", "60"])  # noqa: S607
    try:
        names(tmp_path / "jail", live.pid)
        old = time.time() - 3600  # as if the clock stepped an hour ahead while the jail ran
        os.utime(tmp_path / "jail", (old, old))
        assert sandbox.jail_alive(tmp_path / "jail") == (live.pid, True)
    finally:
        live.kill()
        live.wait()


def test_a_file_not_yet_written_is_never_remembered_as_ended(tmp_path):
    live = subprocess.Popen(["sleep", "60"])  # noqa: S607
    try:
        (tmp_path / "jail").write_text("")
        assert sandbox.jail_alive(tmp_path / "jail") is None
        names(tmp_path / "jail", live.pid)
        assert sandbox.jail_alive(tmp_path / "jail") == (live.pid, True)
    finally:
        live.kill()
        live.wait()


def test_with_the_sandbox_off_a_claimed_command_does_not_hold_up_the_end_of_a_query(tmp_path):
    pr, s = session(tmp_path)  # sandbox=False: no jail, the CLI's own command
    s["tmp"] = tmp_path / "tmp"
    ticket = sandbox.marks_of(pr, None, s["tmp"]) / f"call-{os.urandom(8).hex()}"  # the folder is shared
    ticket.mkdir(parents=True)
    live = subprocess.Popen(["sleep", "30"])  # noqa: S607
    try:
        (ticket / "pid").write_text(str(live.pid))
        s["in_flight"] = {"c1": {"at": time.monotonic(), "ticket": ticket}}
        began = time.monotonic()
        assert sandbox.commands_ended(pr, s)
        assert not pr.stuck and time.monotonic() - began < 2
    finally:
        live.kill()
        live.wait()
