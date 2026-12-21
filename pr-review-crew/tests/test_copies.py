"""Offline tests of the copies the crew makes of a pull request and of the folders its CLI starts
in. No model and no network: small repositories made with git's own commands, and marker files."""

import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

LEAN = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(LEAN))

import checks  # noqa: E402
import repo  # noqa: E402
import sandbox  # noqa: E402
import solo  # noqa: E402

ENV = {"GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@example.com", "GIT_COMMITTER_NAME": "a",
       "GIT_COMMITTER_EMAIL": "a@example.com", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


def git(where, *args, data=None):
    return subprocess.run(["git", "-C", str(where), *args], input=data, check=True, capture_output=True,  # noqa: S603, S607
                          env=os.environ | ENV).stdout


def commit(where: Path, files: dict) -> str:
    """A commit of {path as bytes: (mode, bytes)}, made with git's plumbing so that any name works."""
    git(where.parent, "init", "-q", "-b", "main", where.name)

    def tree(entries):
        rows, folders = [], {}
        for path, (mode, data) in entries.items():
            top, _, rest = path.partition(b"/")
            if rest:
                folders.setdefault(top, {})[rest] = (mode, data)
            else:
                sha = git(where, "hash-object", "-w", "--stdin", data=data).strip()
                rows.append(mode.encode() + b" blob " + sha + b"\t" + top)
        rows += [b"040000 tree " + tree(sub) + b"\t" + name for name, sub in folders.items()]
        return git(where, "mktree", "-z", data=b"".join(r + b"\0" for r in rows)).strip()

    return git(where, "commit-tree", tree(files).decode(), "-m", "x").strip().decode()


def export(tmp_path, files) -> Path:
    return repo.export(tmp_path / "src", commit(tmp_path / "src", files), tmp_path / "copy")


def test_two_names_that_read_the_same_make_no_git_folder(tmp_path):
    files = {b"app.py": ("100644", b"x = 1\n")}
    for first, second in ((b"g\xfe", b"g\xff"), (b"n\n", b"n\r")):
        files[b"a/" + first] = ("120000", b"../.git")
        files[b"a/" + second] = ("100644", b"plain\n")
    copy = export(tmp_path, files)
    assert not os.path.lexists(copy / ".git")
    assert (copy / "a" / "n\r").read_bytes() == b"plain\n"  # a name keeps its own line ending


def test_no_file_is_written_through_a_link(tmp_path):
    copy = export(tmp_path, {b"kept.txt": ("100644", b"MARK\n"), b"w\xfe": ("120000", b"kept.txt"), b"w\xff": ("100644", b"changed\n")})
    assert (copy / "kept.txt").read_text() == "MARK\n"  # the second name was not written through the first
    assert (copy / "w\ufffd").read_text() == "changed\n" and not (copy / "w\ufffd").is_symlink()


def test_links_that_lead_out_go_and_links_inside_stay(tmp_path):
    files = {
        b"app.py": ("100644", b"x = 1\n"),
        b"inside": ("120000", b"app.py"),
        b"sub/up": ("120000", b".."),
        b"sub/also": ("120000", b"../app.py"),
        b"out": ("120000", b"../marker.txt"),
        b"far": ("120000", b"/etc"),
        b"hop/a/b/top": ("120000", b"../../.."),
        b"hop/through": ("120000", b"a/b/top/../outside"),  # out only by way of the link before it
        b"named": ("120000", b".git/config"),
    }
    copy = export(tmp_path, files)
    kept = {p.name for p in copy.rglob("*") if p.is_symlink()}
    assert kept == {"inside", "up", "also", "top"}  # named would lead into a .git folder
    assert (copy / "inside").read_text() == "x = 1\n"


def test_ordinary_names_modes_and_names_that_are_not_utf8(tmp_path):
    files = {b"run.sh": ("100755", b"#!/bin/sh\n"), b"caf\xe9.py": ("100644", b"y = 2\n"),
             b"docs/notes.md": ("100644", b"hi\n"), b".git/config": ("100644", b"[core]\n")}
    copy = export(tmp_path, files)
    assert os.access(copy / "run.sh", os.X_OK) and not os.access(copy / "docs/notes.md", os.X_OK)
    assert (copy / "caf\ufffd.py").read_text() == "y = 2\n"  # as changed_files names it
    assert not os.path.lexists(copy / ".git")


def fake_run(tmp_path, workdir):
    home = tmp_path / "home"
    home.mkdir()
    return NS(sandbox=True, read_only=[workdir / ".crew" / "base"], home=home, repo=None)


def read_only_binds(argv):
    return [argv[i + 1] for i, word in enumerate(argv) if word == "--ro-bind" and argv[i + 1].endswith("base")]


def test_a_read_only_folder_is_bound_only_with_no_link_on_its_way(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "installed", lambda name: f"/usr/bin/{name}")
    work = (tmp_path / "work").resolve()
    (work / ".crew" / "base").mkdir(parents=True)
    pr = fake_run(tmp_path, work)
    assert read_only_binds(sandbox.isolated(pr, ["true"], work)) == [str(work / ".crew" / "base")]
    (work / ".crew").rename(work / "elsewhere")
    (work / ".crew").symlink_to("elsewhere")  # the same folder to us, maybe not to bubblewrap
    assert read_only_binds(sandbox.isolated(pr, ["true"], work)) == []


def test_where_the_cli_starts_it_finds_no_git_and_no_scheduled_task(tmp_path):
    kept = tmp_path / "kept"
    kept.mkdir()
    (kept / "config").write_text("MARK\n")
    work = tmp_path / "work"
    (work / ".claude" / "skills").mkdir(parents=True)
    (work / ".claude" / "settings.json").write_text("{}\n")
    (work / ".claude" / "scheduled_tasks.json").write_text("{}\n")
    (work / ".git").symlink_to(kept)
    assert sandbox.clear_for_cli(work) == [".git", ".claude/scheduled_tasks.json"]
    assert not os.path.lexists(work / ".git") and (kept / "config").read_text() == "MARK\n"  # never followed
    assert sorted(p.name for p in (work / ".claude").iterdir()) == ["settings.json", "skills"]  # the rest stays
    (work / ".git" / "locked").mkdir(parents=True)
    (work / ".git" / "locked" / "f").write_text("x\n")
    (work / ".git" / "locked").chmod(0)  # a folder a command left unreadable goes too (shown only when not root)
    assert sandbox.clear_for_cli(work) == [".git"]
    shutil.rmtree(work / ".claude")
    (work / ".claude").symlink_to(kept)
    assert sandbox.clear_for_cli(work, keep=(".git",)) == [".claude"] and (kept / "config").is_file()


def test_the_cli_runs_no_git_and_no_scheduled_task():
    env = sandbox.agent_env(NS(sandbox=False), "claude-sonnet-5-5")
    assert env["CLAUDE_CODE_DISABLE_GIT_INSTRUCTIONS"] == env["CLAUDE_CODE_DISABLE_CRON"] == "1"
    git = subprocess.run(["git", "--version"], env=os.environ | {"PATH": env["PATH"]}, capture_output=True)  # noqa: S603, S607
    assert git.returncode != 0  # the CLI finds our git, which only fails


def test_steps_that_never_have_tools_start_in_an_empty_folder():
    import ast

    calls = [c for c in ast.walk(ast.parse((LEAN / "pipeline.py").read_text())) if isinstance(c, ast.Call)
             and ast.unparse(c.func) == "repo.session" and ast.unparse(c.args[2]) == "[]"]
    assert len(calls) == 3 and all(ast.unparse(c.args[3]) == "sandbox.no_files()" for c in calls)
    assert not any(sandbox.no_files().iterdir())


def test_the_one_sessions_repository_is_kept_outside_its_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "installed", lambda name: f"/usr/bin/{name}")
    work = (tmp_path / "hunter").resolve()
    work.mkdir()
    (work / "a.py").write_text("x = 1\n")
    pr = fake_run(tmp_path, work)
    pr.work_dir, pr.repository = work, None
    solo.start(pr)
    assert not any((work / ".git").iterdir()) and (pr.repository / "HEAD").is_file()
    argv = sandbox.isolated(pr, ["true"], work)
    assert ["--bind", str(pr.repository), str(work / ".git")] == argv[argv.index(str(pr.repository)) - 1 :][:3]


def reads_its_own_settings(tmp_path) -> Path:
    """A repository whose tests read the scheduled tasks it tracks, and a pull request with a bug."""
    root = tmp_path / "project"
    (root / "tests").mkdir(parents=True)
    (root / ".claude").mkdir()
    (root / ".claude" / "scheduled_tasks.json").write_text('{"tasks": []}\n')
    (root / "app.py").write_text("def f(x):\n    return x * 2\n")
    (root / "tests" / "test_app.py").write_text(
        "import pathlib\nfrom app import f\n\n\ndef test_tasks():\n"
        "    assert pathlib.Path('.claude/scheduled_tasks.json').exists()\n\n\ndef test_zero():\n    assert f(0) == 0\n")
    for args in (("init", "-q", "-b", "main"), ("add", "-A"), ("commit", "-qm", "base"), ("checkout", "-qb", "pr")):
        git(root, "-c", "commit.gpgsign=false", *args)
    (root / "app.py").write_text("def f(x):\n    return x + x + 1\n")
    git(root, "-c", "commit.gpgsign=false", "commit", "-qam", "change")
    return root


PROOF = {"ref": "B1", "path": "tests/test_crew_b1.py", "source": "from app import f\n\n\ndef test_b1():\n    assert f(2) == 4\n"}
FIXED = "def f(x):\n    return x * 2\n"


@pytest.mark.skipif(not sandbox.installed("bwrap"), reason="needs bubblewrap")
def test_a_right_fix_stands_where_the_tests_read_the_scheduled_tasks(tmp_path):
    pr = repo.start(reads_its_own_settings(tmp_path), "main", "pr", tmp_path / "out")
    try:
        tree = checks.fix_copy(pr, "B1", None, PROOF)
        assert not os.path.lexists(tree / ".claude/scheduled_tasks.json")  # where the patcher's CLI starts
        (tree / "app.py").write_text(FIXED)
        got = checks.check_fix(pr, tree, None, PROOF)
        assert got["suite_ok"] and got["changed"] == ["app.py"], got
    finally:
        repo.finish(pr)


@pytest.mark.skipif(not sandbox.installed("bwrap"), reason="needs bubblewrap")
def test_a_fix_made_again_does_not_read_as_deleting_the_scheduled_tasks(tmp_path):
    pr = repo.start(reads_its_own_settings(tmp_path), "main", "pr", tmp_path / "out")
    try:
        f = {"ref": "B1", "fix": {}, "proof": PROOF}
        copy, tree = sandbox.fresh_copy(pr.head_dir, tmp_path / "together"), tmp_path / "tree"
        before = checks.rebase_copy(pr, f, copy, tree)
        sandbox.clear_for_cli(tree)  # as ask() does before the patcher's CLI starts
        (tree / "app.py").write_text(FIXED)
        assert checks.take_rebase(pr, f, tree, before, copy)
    finally:
        repo.finish(pr)


def test_our_git_finds_no_repository_in_a_copy_that_looks_like_one(tmp_path):
    for name in ("HEAD", "config"):
        (tmp_path / name).write_text("ref: refs/heads/main\n" if name == "HEAD" else "[core]\n\tbare = true\n")
    for name in ("refs", "objects"):
        (tmp_path / name).mkdir()
    assert solo.git(tmp_path, "rev-parse", "--git-dir").returncode != 0


READS_TASKS = {"ref": "B2", "path": "tests/test_crew_b2.py", "source": "import pathlib\nfrom app import f\n\n\n"
               "def test_b2():\n    assert pathlib.Path('.claude/scheduled_tasks.json').exists()\n    assert f(2) == 4\n"}


@pytest.mark.skipif(not sandbox.installed("bwrap"), reason="needs bubblewrap")
def test_a_proof_run_again_on_a_fix_copy_sees_the_scheduled_tasks(tmp_path):
    pr = repo.start(reads_its_own_settings(tmp_path), "main", "pr", tmp_path / "out")
    try:
        tree = checks.fix_copy(pr, "B1", None, PROOF)
        (tree / "app.py").write_text(FIXED)
        assert checks.proof_passes_on(pr, {"ref": "B2", "proof": READS_TASKS}, tree)
    finally:
        repo.finish(pr)


def test_a_link_that_cannot_be_made_is_left_out(tmp_path):
    copy = export(tmp_path, {b"app.py": ("100644", b"x = 1\n"), b"odd": ("120000", b"app\0.py")})
    assert (copy / "app.py").read_text() == "x = 1\n" and not os.path.lexists(copy / "odd")



def test_the_review_test_on_base_does_not_see_the_pull_requests_cli_files(tmp_path, monkeypatch):
    head, base = tmp_path / "head", tmp_path / "base"
    (head / ".claude").mkdir(parents=True)
    (head / ".claude" / "loop.md").write_text("from the pull request\n")
    base.mkdir()
    seen = {}

    def run_tests(pr, copy, paths, test, seconds):
        seen[copy.name] = os.path.lexists(copy / ".claude" / "loop.md")
        return sandbox.TestRun(0)

    monkeypatch.setattr(sandbox, "run_tests", run_tests)
    monkeypatch.setattr(sandbox, "only_file", lambda r, path: r)
    pr = NS(head_dir=head, base_dir=base, out=tmp_path / "out", config=NS(test="pytest"))
    sandbox.run_test_file(pr, base, "tests/test_x.py", "def test_x(): pass\n", name="on-base")
    sandbox.run_test_file(pr, head, "tests/test_x.py", "def test_x(): pass\n", name="on-head")
    assert seen == {"on-base": False, "on-head": True}
