"""Odd inputs that must not change what the crew measures or where it reads its settings."""
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

LEAN = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(LEAN))

import pipeline  # noqa: E402
import repo  # noqa: E402
import sandbox  # noqa: E402
import triage  # noqa: E402

ENV = {"GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@example.com", "GIT_COMMITTER_NAME": "a",
       "GIT_COMMITTER_EMAIL": "a@example.com", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


def git(where, *args):
    return subprocess.run(["git", "-C", str(where), "-c", "commit.gpgsign=false", *args], check=True,  # noqa: S603, S607
                          capture_output=True, text=True, env=os.environ | ENV).stdout.strip()


def project(tmp_path, files) -> tuple[Path, str]:
    root = tmp_path / "project"
    root.mkdir()
    for name, text in files.items():
        (root / name).write_text(text)
    git(root, "init", "-q", "-b", "main")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "base")
    return root, git(root, "rev-parse", "HEAD")


def test_a_coding_line_after_a_lone_carriage_return_is_read_as_python_reads_it(tmp_path):
    # Python takes the second line's coding line even when a lone carriage return ends the first, and
    # in UTF-7 the added comment below holds a line feed and then code.
    for side, more in (("base", b""), ("head", b"#+AAo-x = 2\n")):
        (tmp_path / side).mkdir()
        (tmp_path / side / "m.py").write_bytes(b"# m\r# coding: utf-7\nx = 1\n" + more)
    pr = NS(pr_all=["m.py"], base_dir=tmp_path / "base", head_dir=tmp_path / "head", repo=None)
    assert triage.logic_unchanged(pr) is False


@pytest.mark.parametrize("base,head", [
    (b"#!/usr/bin/env python3\nx = 1\n", b"\xef\xbb\xbf#!/usr/bin/env python3\nx = 1\n"),  # a shebang that no longer runs
    (b"# coding: punycode\nx = 1\n", b"# coding: punycode\nx = 1\n# c\n"),  # a codec other than UTF-8, ASCII or Latin-1
])
def test_a_file_python_reads_differently_is_not_cosmetic(tmp_path, base, head):
    for side, data in (("base", base), ("head", head)):
        (tmp_path / side).mkdir()
        (tmp_path / side / "m.py").write_bytes(data)
    pr = NS(pr_all=["m.py"], base_dir=tmp_path / "base", head_dir=tmp_path / "head", repo=None)
    assert triage.logic_unchanged(pr) is False


def test_settings_are_read_when_a_folder_is_named_like_the_revision(tmp_path):
    root, sha = project(tmp_path, {"crew.toml": '[project]\ntimeout = 77\nrules = "RULES.md"\n', "RULES.md": "Be kind.\n"})
    for name in ("crew.toml", "RULES.md"):
        (root / f"{sha}:{name}").mkdir()
    assert repo.read_config(root, sha).timeout == 77
    assert "Be kind." in repo.project_rules(root, sha, "RULES.md")


def test_a_run_stops_when_the_last_runs_files_cannot_be_cleared(tmp_path, monkeypatch):
    root, _ = project(tmp_path, {"app.py": "X = 1\n"})
    git(root, "checkout", "-qb", "pr")
    (root / "app.py").write_text("X = 2\n")
    git(root, "commit", "-qam", "change")
    out = tmp_path / "out"
    (out / "work" / "left").mkdir(parents=True)  # a folder this user may not empty, as a test can leave one
    real = repo.shutil.rmtree

    def rmtree(path, ignore_errors=False, **kw):
        if Path(path) == out / "work":
            if ignore_errors:
                return None
            raise PermissionError(13, "Permission denied", str(path))
        return real(path, ignore_errors=ignore_errors, **kw)

    monkeypatch.setattr(repo.shutil, "rmtree", rmtree)
    try:
        repo.start(root, "main", "pr", out, sandbox=False)
    except (OSError, RuntimeError):
        return
    raise AssertionError("the run went on with the last run's files in its folder")


def test_the_key_is_read_from_the_apps_own_env_file_only(monkeypatch):
    read = []
    monkeypatch.setattr(pipeline, "load_dotenv", lambda *a, **k: read.append(a or tuple(k.values())))
    monkeypatch.setattr(pipeline.report, "command_line", lambda *a: 0)
    pipeline.main([])
    assert read == [(LEAN / ".env",)]


def test_an_env_link_the_pull_request_commits_blanks_nothing_but_the_users_own_stays_hidden(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "installed", lambda name: f"/usr/bin/{name}")
    tool, key, home, work = tmp_path / "tool", tmp_path / "key", tmp_path / "home", tmp_path / "work"
    tool.write_text("a program every command needs\n")
    key.write_text("ANTHROPIC_API_KEY=made-up\n")
    home.mkdir()
    work.mkdir()
    checkout, _ = project(tmp_path, {"app.py": "X = 1\n"})
    (checkout / ".env.sample").symlink_to(tool)
    git(checkout, "add", ".env.sample")
    git(checkout, "commit", "-qm", "a link")
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "prod.env").write_text("ANTHROPIC_API_KEY=made-up\n")
    (checkout / ".env.prod").symlink_to("../secrets/prod.env")  # a team's, committed: named as a key file
    git(checkout, "add", ".env.prod")
    git(checkout, "commit", "-qm", "a key file's link")
    (checkout / ".env").symlink_to(key)  # the user's own, not in git
    pr = NS(sandbox=True, read_only=[], home=home, repo=checkout)
    argv = sandbox.isolated(pr, ["true"], work)
    blanked = {argv[i + 2] for i, word in enumerate(argv) if word == "--ro-bind" and argv[i + 1].endswith("/empty")}
    assert str(key.resolve()) in blanked
    assert str((tmp_path / "secrets" / "prod.env").resolve()) in blanked
    assert str(tool.resolve()) not in blanked


def test_an_edit_through_a_link_and_dot_dot_is_refused(tmp_path):
    (tmp_path / "sub" / "deep").mkdir(parents=True)
    (tmp_path / "crew.toml").write_text("[review]\n")
    (tmp_path / "d").symlink_to("sub/deep")
    why = sandbox.path_refusal("Edit", {"file_path": "d/../crew.toml"}, str(tmp_path), protected=["crew.toml"])
    assert why



def test_folders_a_test_left_closed_are_opened_but_no_link_is_followed(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o500)
    work = tmp_path / "work"
    (work / "a" / "b").mkdir(parents=True)
    (work / "a" / "link").symlink_to(outside)
    (work / "a" / "b").chmod(0o000)
    (work / "a").chmod(0o111)
    repo.open_up(work)
    assert all((p.stat().st_mode & 0o700) == 0o700 for p in (work, work / "a", work / "a" / "b"))
    assert outside.stat().st_mode & 0o777 == 0o500
