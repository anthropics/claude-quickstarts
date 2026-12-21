"""Odd inputs that must not change what the crew measures or where it reads its settings."""
import os
import subprocess
import sys
import tempfile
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


def test_an_env_link_the_pull_request_commits_to_another_file_stops_the_run_and_every_file_stays_blanked(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "installed", lambda name: f"/usr/bin/{name}")
    tool, key, home, work = tmp_path / "tool", tmp_path / "key", tmp_path / "home", tmp_path / "work"
    tool.write_text("a program every command needs\n")
    key.write_text("ANTHROPIC_API_KEY=made-up\n")
    home.mkdir()
    work.mkdir()
    checkout, base = project(tmp_path, {"app.py": "X = 1\n"})
    (checkout / ".env.sample").symlink_to(tool)
    git(checkout, "add", ".env.sample")
    git(checkout, "commit", "-qm", "a link")
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "prod.env").write_text("ANTHROPIC_API_KEY=made-up\n")
    (checkout / ".env.prod").symlink_to("../secrets/prod.env")  # a team's, committed: named as a key file
    git(checkout, "add", ".env.prod")
    git(checkout, "commit", "-qm", "a key file's link")
    (checkout / ".env").symlink_to(key)  # the user's own, not in git
    pr = NS(sandbox=True, read_only=[], home=home, repo=checkout, base=base, head=git(checkout, "rev-parse", "HEAD"))
    argv = sandbox.isolated(pr, ["true"], work)
    blanked = {argv[i + 2] for i, word in enumerate(argv) if word == "--ro-bind" and argv[i + 1].endswith("/empty")}
    assert str(key.resolve()) in blanked
    assert str((tmp_path / "secrets" / "prod.env").resolve()) in blanked
    assert str(tool.resolve()) in blanked
    with pytest.raises(RuntimeError, match="a person can look at that link first"):
        sandbox.check_env_links(pr)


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


def test_an_env_link_base_tracks_keeps_blanking_its_target_and_a_retargeted_one_stops_the_run(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "installed", lambda name: f"/usr/bin/{name}")
    home, work, tool = tmp_path / "home", tmp_path / "work", tmp_path / "tool"
    home.mkdir()
    work.mkdir()
    tool.write_text("a program every command needs\n")
    checkout, _ = project(tmp_path, {"app.py": "X = 1\n"})
    (checkout / "config").mkdir()
    (checkout / "config" / "secrets.local").write_text("ANTHROPIC_API_KEY=made-up\n")  # not in git
    (checkout / ".env").symlink_to("config/secrets.local")  # the team's, on base: any name
    (checkout / ".env.dev").symlink_to("config/secrets.local")
    git(checkout, "add", ".env", ".env.dev")
    git(checkout, "commit", "-qm", "the team's links")
    base = git(checkout, "rev-parse", "HEAD")
    (checkout / ".env.dev").unlink()
    (checkout / ".env.dev").symlink_to(tool)  # the pull request points it elsewhere
    git(checkout, "add", ".env.dev")
    git(checkout, "commit", "-qm", "a retargeted link")
    head = git(checkout, "rev-parse", "HEAD")
    pr = NS(sandbox=True, read_only=[], home=home, repo=checkout, base=base, head=head)
    argv = sandbox.isolated(pr, ["true"], work)
    blanked = {argv[i + 2] for i, word in enumerate(argv) if word == "--ro-bind" and argv[i + 1].endswith("/empty")}
    assert str((checkout / "config" / "secrets.local").resolve()) in blanked
    assert str(tool.resolve()) in blanked
    with pytest.raises(RuntimeError, match="a person can look at that link first"):
        sandbox.check_env_links(pr)


def blanked_by(pr, work):
    argv = sandbox.isolated(pr, ["true"], work)
    return {argv[i + 2] for i, word in enumerate(argv) if word == "--ro-bind" and argv[i + 1].endswith("/empty")}


def linked(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "installed", lambda name: f"/usr/bin/{name}")
    home, work, tool = tmp_path / "home", tmp_path / "work", tmp_path / "tool"
    home.mkdir()
    work.mkdir()
    tool.write_text("a program every command needs\n")
    checkout, _ = project(tmp_path, {"app.py": "X = 1\n", ".gitignore": "secrets.local\n"})
    return home, work, tool, checkout


def test_a_base_link_that_leads_through_a_link_the_pull_request_adds_stops_the_run(tmp_path, monkeypatch):
    home, work, tool, checkout = linked(tmp_path, monkeypatch)
    (checkout / ".env").symlink_to("secrets.local")  # the team's, on base; secrets.local is not in git
    git(checkout, "add", ".env")
    git(checkout, "commit", "-qm", "the team's link")
    base = git(checkout, "rev-parse", "HEAD")
    (checkout / "secrets.local").symlink_to(tool)  # the pull request's, on the way
    git(checkout, "add", "-f", "secrets.local")
    git(checkout, "commit", "-qm", "a link on the way")
    pr = NS(sandbox=True, read_only=[], home=home, repo=checkout, base=base, head=git(checkout, "rev-parse", "HEAD"))
    assert str(tool.resolve()) in blanked_by(pr, work)
    with pytest.raises(RuntimeError, match="a person can look at that link first"):
        sandbox.check_env_links(pr)


def test_a_link_the_checkout_has_from_an_earlier_push_stops_the_run(tmp_path, monkeypatch):
    home, work, tool, checkout = linked(tmp_path, monkeypatch)
    base = git(checkout, "rev-parse", "HEAD")
    (checkout / ".env.x").symlink_to(tool)
    git(checkout, "add", ".env.x")
    git(checkout, "commit", "-qm", "push 1")
    first = git(checkout, "rev-parse", "HEAD")
    git(checkout, "rm", "-q", ".env.x")
    git(checkout, "commit", "-qm", "push 2")
    head = git(checkout, "rev-parse", "HEAD")
    git(checkout, "checkout", "-q", first)
    pr = NS(sandbox=True, read_only=[], home=home, repo=checkout, base=base, head=head)
    assert str(tool.resolve()) in blanked_by(pr, work)
    with pytest.raises(RuntimeError, match="a person can look at that link first"):
        sandbox.check_env_links(pr)


def test_with_the_checkout_at_base_bases_own_link_blanks_its_file_though_the_pull_request_retargets_it(tmp_path, monkeypatch):
    home, work, tool, checkout = linked(tmp_path, monkeypatch)
    (checkout / ".env").symlink_to("secrets.local")
    git(checkout, "add", ".env")
    git(checkout, "commit", "-qm", "the team's link")
    base = git(checkout, "rev-parse", "HEAD")
    git(checkout, "checkout", "-qb", "pr")
    (checkout / ".env").unlink()
    (checkout / ".env").symlink_to("app.py")
    git(checkout, "add", ".env")
    git(checkout, "commit", "-qm", "retargeted")
    head = git(checkout, "rev-parse", "HEAD")
    git(checkout, "checkout", "-q", "main")
    (checkout / "secrets.local").write_text("ANTHROPIC_API_KEY=made-up\n")
    pr = NS(sandbox=True, read_only=[], home=home, repo=checkout, base=base, head=head)
    assert str((checkout / "secrets.local").resolve()) in blanked_by(pr, work)


def test_a_link_base_added_after_the_pull_request_forked_blanks_its_file(tmp_path, monkeypatch):
    home, work, _, checkout = linked(tmp_path, monkeypatch)
    fork = git(checkout, "rev-parse", "HEAD")
    git(checkout, "checkout", "-qb", "pr")
    (checkout / "app.py").write_text("X = 2\n")
    git(checkout, "commit", "-qam", "the pull request")
    head = git(checkout, "rev-parse", "HEAD")
    git(checkout, "checkout", "-q", "main")
    (checkout / ".env").symlink_to("secrets.local")  # the team's, added on base after the fork
    git(checkout, "add", ".env")
    git(checkout, "commit", "-qm", "the team's link")
    (checkout / "secrets.local").write_text("ANTHROPIC_API_KEY=made-up\n")
    pr = NS(sandbox=True, read_only=[], home=home, repo=checkout, base=git(checkout, "rev-parse", "HEAD"), head=head)
    assert git(checkout, "merge-base", pr.base, head) == fork
    assert str((checkout / "secrets.local").resolve()) in blanked_by(pr, work)


def test_a_link_whose_name_is_not_utf8_does_not_stop_the_start(tmp_path, monkeypatch):
    home, work, _, checkout = linked(tmp_path, monkeypatch)
    key = tmp_path / "key"
    key.write_text("ANTHROPIC_API_KEY=made-up\n")
    os.symlink(key, os.fsencode(checkout) + b"/.env.\xff")  # the user's own, not in git
    base = git(checkout, "rev-parse", "HEAD")
    pr = NS(sandbox=True, read_only=[], home=home, repo=checkout, base=base, head=base)
    assert str(key.resolve()) in blanked_by(pr, work)


def test_the_users_own_link_where_git_tracks_a_plain_env_file_blanks_its_file(tmp_path, monkeypatch):
    home, work, _, checkout = linked(tmp_path, monkeypatch)
    (checkout / ".env").write_text("DEBUG=1\n")
    git(checkout, "add", ".env")
    git(checkout, "commit", "-qm", "a plain .env")
    base = git(checkout, "rev-parse", "HEAD")
    key = tmp_path / "key"
    key.write_text("ANTHROPIC_API_KEY=made-up\n")
    (checkout / ".env").unlink()
    (checkout / ".env").symlink_to(key)  # the user's own, on disk only
    pr = NS(sandbox=True, read_only=[], home=home, repo=checkout, base=base, head=base)
    assert str(key.resolve()) in blanked_by(pr, work)


def test_a_link_inside_a_submodule_the_pull_request_brings_stops_the_run(tmp_path, monkeypatch):
    home, work, tool, checkout = linked(tmp_path, monkeypatch)
    (checkout / "sub").mkdir()
    (checkout / "sub" / "keep").write_text("a folder on base\n")
    (checkout / ".env").symlink_to("sub/secrets.local")  # the team's, on base
    git(checkout, "add", ".env", "sub")
    git(checkout, "commit", "-qm", "the team's link")
    base = git(checkout, "rev-parse", "HEAD")
    git(checkout, "rm", "-rq", "sub")
    (checkout / "sub").mkdir()
    git(checkout / "sub", "init", "-q", "-b", "main")
    (checkout / "sub" / "secrets.local").symlink_to(tool)  # the pull request's, inside its submodule
    git(checkout / "sub", "add", "secrets.local")
    git(checkout / "sub", "commit", "-qm", "inner")
    git(checkout, "add", "sub")
    git(checkout, "commit", "-qm", "the folder becomes a submodule")
    pr = NS(sandbox=True, read_only=[], home=home, repo=checkout, base=base, head=git(checkout, "rev-parse", "HEAD"))
    assert str(tool.resolve()) in blanked_by(pr, work)
    with pytest.raises(RuntimeError, match="a person can look at that link first"):
        sandbox.check_env_links(pr)


def test_a_tracked_link_does_not_stop_the_run_when_base_cannot_be_resolved(tmp_path, monkeypatch):
    _, _, _, checkout = linked(tmp_path, monkeypatch)
    (checkout / ".env").symlink_to("secrets.local")
    git(checkout, "add", ".env")
    git(checkout, "commit", "-qm", "the team's link")
    (checkout / "secrets.local").write_text("ANTHROPIC_API_KEY=made-up\n")
    pr = NS(repo=checkout, base="no-such-branch", head=git(checkout, "rev-parse", "HEAD"))
    assert not sandbox.committed_link(pr, checkout / ".env")


def team_link(tmp_path, monkeypatch, change):
    """The team's .env link on base, then the pull request's change to it, checked out."""
    home, work, _, checkout = linked(tmp_path, monkeypatch)
    (checkout / ".env").symlink_to("secrets.local")
    git(checkout, "add", ".env")
    git(checkout, "commit", "-qm", "the team's link")
    base = git(checkout, "rev-parse", "HEAD")
    change(checkout)
    git(checkout, "commit", "-qam", "the pull request")
    (checkout / "secrets.local").write_text("ANTHROPIC_API_KEY=made-up\n")
    return NS(sandbox=True, read_only=[], home=home, repo=checkout, base=base, head=git(checkout, "rev-parse", "HEAD")), work


def respelled(checkout):
    (checkout / ".env").unlink()
    (checkout / ".env").symlink_to("./secrets.local")
    git(checkout, "add", ".env")


def test_the_team_link_respelled_by_the_pull_request_still_blanks_its_file(tmp_path, monkeypatch):
    pr, work = team_link(tmp_path, monkeypatch, respelled)
    assert str((pr.repo / "secrets.local").resolve()) in blanked_by(pr, work)


def test_the_team_link_deleted_by_the_pull_request_still_blanks_its_file(tmp_path, monkeypatch):
    pr, work = team_link(tmp_path, monkeypatch, lambda checkout: git(checkout, "rm", "-q", ".env"))
    assert str((pr.repo / "secrets.local").resolve()) in blanked_by(pr, work)
    sandbox.check_env_links(pr)  # nothing the pull request brought is on the way


def test_the_users_own_link_that_the_pull_request_also_commits_blanks_its_file(tmp_path, monkeypatch):
    home, work, _, checkout = linked(tmp_path, monkeypatch)
    base = git(checkout, "rev-parse", "HEAD")
    git(checkout, "checkout", "-qb", "pr")
    (checkout / ".env").symlink_to("secrets.local")
    git(checkout, "add", ".env")
    git(checkout, "commit", "-qm", "the same link as the user's")
    head = git(checkout, "rev-parse", "HEAD")
    git(checkout, "checkout", "-q", "main")
    (checkout / ".env").symlink_to("secrets.local")  # the user's own, not in git
    (checkout / "secrets.local").write_text("ANTHROPIC_API_KEY=made-up\n")
    pr = NS(sandbox=True, read_only=[], home=home, repo=checkout, base=base, head=head)
    assert str((checkout / "secrets.local").resolve()) in blanked_by(pr, work)


def test_a_link_with_a_name_too_long_to_look_at_neither_stops_nor_breaks_the_jail(tmp_path, monkeypatch):
    home, work, _, checkout = linked(tmp_path, monkeypatch)
    base = git(checkout, "rev-parse", "HEAD")
    (checkout / ".env.x").symlink_to("a" * 300)
    git(checkout, "add", ".env.x")
    git(checkout, "commit", "-qm", "a long link")
    pr = NS(sandbox=True, read_only=[], home=home, repo=checkout, base=base, head=git(checkout, "rev-parse", "HEAD"))
    assert blanked_by(pr, work) is not None
    sandbox.check_env_links(pr)



def test_a_link_that_leads_to_no_file_at_the_start_is_not_followed_when_the_pull_requests_code_makes_one(tmp_path, monkeypatch):
    home, work, tool, checkout = linked(tmp_path, monkeypatch)
    base = git(checkout, "rev-parse", "HEAD")
    (tmp_path / "out").mkdir()
    (checkout / ".env.a").symlink_to("../out/later")  # leads to no file yet
    git(checkout, "add", ".env.a")
    git(checkout, "commit", "-qm", "a link to a later place")
    pr = NS(sandbox=True, read_only=[], home=home, repo=checkout, base=base, head=git(checkout, "rev-parse", "HEAD"))
    sandbox.check_env_links(pr)
    (tmp_path / "out" / "later").symlink_to(tool)  # the pull request's code, run in a test
    assert str(tool.resolve()) not in blanked_by(pr, work)


def test_an_env_link_the_pull_request_adds_in_the_current_subfolder_stops_the_run(tmp_path, monkeypatch):
    home, _, tool, checkout = linked(tmp_path, monkeypatch)
    base = git(checkout, "rev-parse", "HEAD")
    (checkout / "svc").mkdir()
    (checkout / "svc" / ".env.a").symlink_to(tool)
    git(checkout, "add", "svc/.env.a")
    git(checkout, "commit", "-qm", "a link in a subfolder")
    monkeypatch.chdir(checkout / "svc")
    pr = NS(sandbox=True, read_only=[], home=home, repo=checkout, base=base, head=git(checkout, "rev-parse", "HEAD"))
    with pytest.raises(RuntimeError, match="a person can look at that link first"):
        sandbox.check_env_links(pr)


def test_an_envrc_link_to_a_plain_file_in_the_checkout_does_not_stop_the_run_and_its_file_stays_blanked(tmp_path, monkeypatch):
    home, work, _, checkout = linked(tmp_path, monkeypatch)
    base = git(checkout, "rev-parse", "HEAD")
    (checkout / "shared").mkdir()
    (checkout / "shared" / "envrc").write_text("export A=1\n")
    (checkout / ".envrc").symlink_to("shared/envrc")
    git(checkout, "add", "shared/envrc", ".envrc")
    git(checkout, "commit", "-qm", "a shared envrc")
    pr = NS(sandbox=True, read_only=[], home=home, repo=checkout, base=base, head=git(checkout, "rev-parse", "HEAD"))
    sandbox.check_env_links(pr)
    assert str((checkout / "shared" / "envrc").resolve()) in blanked_by(pr, work)



def test_a_pull_requests_link_to_an_untracked_file_in_the_checkout_stops_the_run(tmp_path, monkeypatch):
    home, _, _, checkout = linked(tmp_path, monkeypatch)
    base = git(checkout, "rev-parse", "HEAD")
    (checkout / ".venv" / "lib").mkdir(parents=True)
    (checkout / ".venv" / "lib" / "tool.py").write_text("a module every test needs\n")  # not in git, as a virtual environment
    (checkout / ".env.x").symlink_to(".venv/lib/tool.py")
    git(checkout, "add", ".env.x")
    git(checkout, "commit", "-qm", "a link into the virtual environment")
    pr = NS(sandbox=True, read_only=[], home=home, repo=checkout, base=base, head=git(checkout, "rev-parse", "HEAD"))
    with pytest.raises(RuntimeError, match="a person can look at that link first"):
        sandbox.check_env_links(pr)


def test_with_the_sandbox_off_a_pull_requests_link_does_not_stop_the_run(tmp_path, monkeypatch):
    home, _, tool, checkout = linked(tmp_path, monkeypatch)
    base = git(checkout, "rev-parse", "HEAD")
    (checkout / ".env.sample").symlink_to(tool)
    git(checkout, "add", ".env.sample")
    git(checkout, "commit", "-qm", "a link")
    pr = NS(sandbox=False, read_only=[], home=home, repo=checkout, base=base, head=git(checkout, "rev-parse", "HEAD"))
    sandbox.check_env_links(pr)


def test_a_link_into_the_output_folder_is_not_pinned_and_a_moved_file_there_starts_the_jail(tmp_path, monkeypatch):
    home, work, _, checkout = linked(tmp_path, monkeypatch)
    base = git(checkout, "rev-parse", "HEAD")
    out = tmp_path / "crew-out"
    (out / "work" / "d").mkdir(parents=True)
    (out / "work" / "d" / "x.env").write_text("A=1\n")  # a copy of the pull request's file
    (checkout / ".env.x").symlink_to("../crew-out/work/d/x.env")
    git(checkout, "add", ".env.x")
    git(checkout, "commit", "-qm", "a link into the output folder")
    pr = NS(sandbox=True, read_only=[], home=home, repo=checkout, base=base, head=git(checkout, "rev-parse", "HEAD"), out=out)
    sandbox.check_env_links(pr)
    assert str((out / "work" / "d" / "x.env").resolve()) not in blanked_by(pr, work)
    (out / "work" / "d").rename(out / "work" / "e")  # the pull request's code: mv d e; mkdir d
    (out / "work" / "d").mkdir()
    assert blanked_by(pr, work) is not None


def test_the_users_own_link_is_followed_again_and_a_pinned_file_that_went_is_left_out(tmp_path, monkeypatch):
    home, work, _, checkout = linked(tmp_path, monkeypatch)
    base = git(checkout, "rev-parse", "HEAD")
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "team.env").write_text("ANTHROPIC_API_KEY=made-up\n")
    (checkout / ".env.team").symlink_to("../secrets/team.env")  # the pull request's, to a key file: pinned
    git(checkout, "add", ".env.team")
    git(checkout, "commit", "-qm", "a key file's link")
    keys = tmp_path / "keys"
    (keys / "v1").mkdir(parents=True)
    (keys / "v2").mkdir()
    (keys / "v1" / "key").write_text("KEY=one\n")
    (keys / "v2" / "key").write_text("KEY=two\n")
    (keys / "current").symlink_to("v1/key")
    (checkout / ".env").symlink_to(keys / "current")  # the user's own, not in git
    pr = NS(sandbox=True, read_only=[], home=home, repo=checkout, base=base, head=git(checkout, "rev-parse", "HEAD"))
    sandbox.check_env_links(pr)
    assert str((keys / "v1" / "key").resolve()) in blanked_by(pr, work)
    calls = []
    real = sandbox.subprocess.run
    monkeypatch.setattr(sandbox.subprocess, "run", lambda argv, **kw: calls.append(argv) or real(argv, **kw))
    (keys / "current").unlink()
    (keys / "current").symlink_to("v2/key")  # a secrets tool swaps its link
    (keys / "v1" / "key").unlink()
    (tmp_path / "secrets" / "team.env").unlink()
    blanked = blanked_by(pr, work)
    assert str((keys / "v2" / "key").resolve()) in blanked
    assert str((keys / "v1" / "key").resolve()) not in blanked
    assert str((tmp_path / "secrets" / "team.env").resolve()) not in blanked
    assert not [a for a in calls if "git" in str(a[0])]



def test_a_followed_link_the_pull_request_changes_during_the_run_is_not_followed_and_its_first_file_stays_blanked(tmp_path, monkeypatch):
    home, work, tool, checkout = linked(tmp_path, monkeypatch)
    (checkout / "local").write_text("KEY=1\n")
    (checkout / ".env").symlink_to("local")  # the team's, on base
    git(checkout, "add", "local", ".env")
    git(checkout, "commit", "-qm", "the team's link")
    base = git(checkout, "rev-parse", "HEAD")
    git(checkout, "checkout", "-qb", "pr")
    (checkout / ".env").unlink()
    (checkout / ".env").symlink_to(tool)  # the pull request's
    git(checkout, "add", ".env")
    git(checkout, "commit", "-qm", "a link to a program")
    head = git(checkout, "rev-parse", "HEAD")
    git(checkout, "checkout", "-q", "main")
    pr = NS(sandbox=True, read_only=[], home=home, repo=checkout, base=base, head=head)
    sandbox.check_env_links(pr)
    assert str((checkout / "local").resolve()) in blanked_by(pr, work)
    git(checkout, "checkout", "-q", "pr")  # the user, while the review runs
    blanked = blanked_by(pr, work)
    assert str(tool.resolve()) not in blanked
    assert str((checkout / "local").resolve()) in blanked
    calls = []
    real = sandbox.subprocess.run
    monkeypatch.setattr(sandbox.subprocess, "run", lambda argv, **kw: calls.append(argv) or real(argv, **kw))
    assert str(tool.resolve()) not in blanked_by(pr, work)
    assert not [a for a in calls if "git" in str(a[0])]


def test_a_users_env_link_made_after_the_start_is_followed(tmp_path, monkeypatch):
    home, work, _, checkout = linked(tmp_path, monkeypatch)
    base = git(checkout, "rev-parse", "HEAD")
    pr = NS(sandbox=True, read_only=[], home=home, repo=checkout, base=base, head=base)
    sandbox.check_env_links(pr)
    blanked_by(pr, work)
    (tmp_path / "keys").mkdir()
    (tmp_path / "keys" / "k2").write_text("KEY=two\n")
    (checkout / ".env").symlink_to("../keys/k2")  # the user's, or a secrets tool's
    assert str((tmp_path / "keys" / "k2").resolve()) in blanked_by(pr, work)
    calls = []
    real = sandbox.subprocess.run
    monkeypatch.setattr(sandbox.subprocess, "run", lambda argv, **kw: calls.append(argv) or real(argv, **kw))
    assert str((tmp_path / "keys" / "k2").resolve()) in blanked_by(pr, work)
    assert not [a for a in calls if "git" in str(a[0])]


def test_a_base_env_link_to_a_name_with_a_null_byte_does_not_stop_the_start(tmp_path, monkeypatch):
    home, work, _, checkout = linked(tmp_path, monkeypatch)
    sha = subprocess.run(["git", "-C", str(checkout), "hash-object", "-w", "--stdin"], input=b"a\0b",  # noqa: S603, S607
                         capture_output=True, check=True, env=os.environ | ENV).stdout.decode().strip()
    git(checkout, "update-index", "--add", "--cacheinfo", f"120000,{sha},.env.n")
    git(checkout, "commit", "-qm", "a link git holds but no disk can")
    base = git(checkout, "rev-parse", "HEAD")
    pr = NS(sandbox=True, read_only=[], home=home, repo=checkout, base=base, head=base)
    sandbox.check_env_links(pr)
    assert blanked_by(pr, work) is not None
    assert sandbox.followed_again(pr, checkout / "a\0b") is False
    assert sandbox.env_file(checkout / "a\0b") is None


def subfolder_link(checkout, to, name="svc/.env"):
    (checkout / name).parent.mkdir(parents=True, exist_ok=True)
    (checkout / name).symlink_to(to)


def review_of(checkout, home, base, **more):
    return NS(sandbox=True, read_only=[], home=home, repo=checkout, base=base, head=git(checkout, "rev-parse", "HEAD"), **more)


def test_the_users_own_env_links_in_subfolders_blank_their_files(tmp_path, monkeypatch):
    home, work, tool, checkout = linked(tmp_path, monkeypatch)
    (checkout / "secrets.local").write_text("KEY=made-up\n")
    subfolder_link(checkout, "../secrets.local")
    subfolder_link(checkout, tool, "a/b/c/.env.out")
    pr = review_of(checkout, home, "main")
    sandbox.check_env_links(pr)
    assert {str((checkout / "secrets.local").resolve()), str(tool.resolve())} <= blanked_by(pr, work)


@pytest.mark.parametrize("change", ["none", "deleted", "retargeted"])
def test_the_teams_env_link_in_a_subfolder_blanks_its_file_whatever_the_pull_request_does_to_it(tmp_path, monkeypatch, change):
    home, work, _, checkout = linked(tmp_path, monkeypatch)
    subfolder_link(checkout, "../../secrets.local", "packages/x/.env")
    git(checkout, "add", "packages")
    git(checkout, "commit", "-qm", "the team's link")
    base = git(checkout, "rev-parse", "HEAD")
    if change != "none":
        git(checkout, "rm", "-q", "packages/x/.env")  # the only file there, so its folders go too
    if change == "retargeted":
        subfolder_link(checkout, "../../app.py", "packages/x/.env")
        git(checkout, "add", "packages")
    git(checkout, "commit", "--allow-empty", "-qm", "the pull request")
    (checkout / "secrets.local").write_text("KEY=made-up\n")
    pr = review_of(checkout, home, base)
    sandbox.check_env_links(pr)
    assert str((checkout / "secrets.local").resolve()) in blanked_by(pr, work)


def test_an_env_link_the_pull_request_adds_in_any_subfolder_stops_the_run(tmp_path, monkeypatch):
    home, _, tool, checkout = linked(tmp_path, monkeypatch)
    base = git(checkout, "rev-parse", "HEAD")
    subfolder_link(checkout, tool, "a/b/.env.x")
    git(checkout, "add", "a")
    git(checkout, "commit", "-qm", "a link out of the checkout")
    with pytest.raises(RuntimeError, match="a person can look at that link first"):
        sandbox.check_env_links(review_of(checkout, home, base))


def test_env_links_in_a_runs_output_folder_are_left_alone(tmp_path, monkeypatch):
    home, work, tool, checkout = linked(tmp_path, monkeypatch)
    app, key = tmp_path / "app", tmp_path / "key"
    key.write_text("KEY=made-up\n")
    subfolder_link(app, key)  # the user's own
    subfolder_link(app, tool, "crew-out-1/work/hunter/.env")  # an earlier run's
    for copy in ("head", "base"):
        (app / "crew-out-1" / "work" / copy).mkdir()
    subfolder_link(checkout, tool, "out/work/hunter/.env")  # this run's
    monkeypatch.setattr(sandbox, "__file__", str(app / "sandbox.py"))
    pr = review_of(checkout, home, "main", out=checkout / "out")
    sandbox.check_env_links(pr)
    blanked = blanked_by(pr, work)
    assert str(key.resolve()) in blanked
    assert str(tool.resolve()) not in blanked


def test_many_env_links_to_one_file_blank_it_once_and_run_git_a_few_times(tmp_path, monkeypatch):
    home, work, _, checkout = linked(tmp_path, monkeypatch)
    (checkout / "shared").write_text("DEBUG=1\n")
    for k in range(150):
        subfolder_link(checkout, "../../shared", f"packages/{k}/.env")
    git(checkout, "add", "-A")
    git(checkout, "commit", "-qm", "the team's links")
    base = git(checkout, "rev-parse", "HEAD")
    for k in range(150):
        subfolder_link(checkout, "../../shared", f"more/{k}/.env")
    git(checkout, "add", "-A")
    git(checkout, "commit", "-qm", "the pull request's links")
    calls = []
    real = sandbox.subprocess.run
    monkeypatch.setattr(sandbox.subprocess, "run", lambda argv, **kw: calls.append(argv) or real(argv, **kw))
    pr = review_of(checkout, home, base)
    sandbox.check_env_links(pr)
    argv = sandbox.isolated(pr, ["true"], work)
    assert argv.count(str((checkout / "shared").resolve())) == 1
    assert len(calls) < 40


@pytest.mark.parametrize("odd", ["missing", "a folder"])
def test_a_link_entry_on_base_that_git_cannot_read_costs_that_entry_alone(tmp_path, monkeypatch, odd):
    home, work, tool, checkout = linked(tmp_path, monkeypatch)
    (checkout / "secrets.local").write_text("KEY=made-up\n")
    subfolder_link(checkout, ".././secrets.local")  # spelled so that its id sorts after the folder's
    git(checkout, "add", "svc")
    oid = "0" * 39 + "1" if odd == "missing" else git(checkout, "write-tree")
    git(checkout, "update-index", "--add", "--cacheinfo", f"120000,{oid},.env.odd")
    tree = git(checkout, "write-tree", "--missing-ok")
    base = git(checkout, "commit-tree", tree, "-p", "HEAD", "-m", "base, with an entry that cannot be read")
    git(checkout, "rm", "-q", "--cached", ".env.odd")
    git(checkout, "rm", "-qf", "svc/.env")
    git(checkout, "commit", "--allow-empty", "-qm", "the pull request deletes the team's link")
    pr = review_of(checkout, home, base)
    sandbox.check_env_links(pr)
    assert str((checkout / "secrets.local").resolve()) in blanked_by(pr, work)
    subfolder_link(checkout, tool, ".env.x")
    git(checkout, "add", ".env.x")
    git(checkout, "commit", "-qm", "the pull request's link")
    with pytest.raises(RuntimeError, match="a person can look at that link first"):
        sandbox.check_env_links(review_of(checkout, home, base))


def test_in_a_clone_without_blobs_an_env_link_the_pull_request_adds_stops_the_run(tmp_path, monkeypatch):
    home, _, tool, origin = linked(tmp_path, monkeypatch)
    git(origin, "config", "uploadpack.allowFilter", "true")
    git(origin, "config", "uploadpack.allowAnySHA1InWant", "true")
    git(origin, "checkout", "-qb", "pr")
    subfolder_link(origin, tool)
    git(origin, "add", "svc")
    git(origin, "commit", "-qm", "the pull request's link")
    git(origin, "checkout", "-q", "main")
    subfolder_link(origin, "app.py", "latest")
    git(origin, "add", "latest")
    git(origin, "commit", "-qm", "a link the clone has no blob of")
    monkeypatch.setenv("GIT_NO_LAZY_FETCH", "0")  # for the clone's own checkout
    git(tmp_path, "clone", "-q", "--filter=blob:none", "-b", "pr", origin.as_uri(), "clone")
    with pytest.raises(RuntimeError, match="a person can look at that link first"):
        sandbox.check_env_links(review_of(tmp_path / "clone", home, "origin/main"))


def test_a_submodule_bump_does_not_stop_the_run_for_the_submodules_own_env_links(tmp_path, monkeypatch):
    home, _, _, checkout = linked(tmp_path, monkeypatch)
    lib = checkout / "vendor" / "lib"
    lib.mkdir(parents=True)
    git(lib, "init", "-q")
    (lib / "dev.conf").write_text("DEBUG=1\n")
    subfolder_link(lib, "dev.conf", ".env")
    subfolder_link(lib, "../dev.conf")
    for _ in range(2):  # base, then the pull request
        git(lib, "add", "-A")
        git(lib, "commit", "--allow-empty", "-qm", "the library")
        git(checkout, "add", "vendor/lib")
        git(checkout, "commit", "--allow-empty", "-qm", "the library's commit")
        (lib / "new.py").touch()
    assert git(checkout, "diff", "--name-only", "HEAD~1", "HEAD") == "vendor/lib"
    sandbox.check_env_links(review_of(checkout, home, git(checkout, "rev-parse", "HEAD~1")))


@pytest.mark.parametrize("tracked", [None, "note.md", "work/hunter/a.py"])
def test_an_earlier_runs_work_folder_is_left_out_anywhere_whatever_git_tracks_in_it(tmp_path, monkeypatch, tracked):
    home, work, tool, checkout = linked(tmp_path, monkeypatch)
    base = git(checkout, "rev-parse", "HEAD")
    out = checkout / "tools" / "crew-out"
    subfolder_link(out, tool, "work/hunter/.env")
    for copy in ("head", "base"):
        (out / "work" / copy).mkdir()
    (out / "log.txt").touch()
    if tracked:
        (out / tracked).touch()
        git(checkout, "add", f"tools/crew-out/{tracked}")
        git(checkout, "commit", "-qm", "the pull request")
    pr = review_of(checkout, home, base)
    sandbox.check_env_links(pr)
    assert str(tool.resolve()) not in blanked_by(pr, work)


@pytest.mark.parametrize("name", [".env", "svc/.env"])
def test_an_env_link_committed_with_a_null_byte_in_its_text_stops_the_run(tmp_path, monkeypatch, name):
    home, _, tool, checkout = linked(tmp_path, monkeypatch)
    base = git(checkout, "rev-parse", "HEAD")
    text = tmp_path / "text"
    text.write_bytes(os.fsencode(tool) + b"\0x")  # git makes the link to what is before the null byte
    git(checkout, "update-index", "--add", "--cacheinfo", f"120000,{git(checkout, 'hash-object', '-w', str(text))},{name}")
    git(checkout, "commit", "-qm", "the pull request")
    git(checkout, "reset", "-q", "--hard")
    assert os.readlink(checkout / name) == str(tool)
    with pytest.raises(RuntimeError, match="a person can look at that link first"):
        sandbox.check_env_links(review_of(checkout, home, base))


def test_a_plain_env_file_is_passed_over_only_in_a_pythons_site_packages(tmp_path):
    for folder in ("layer", "lib/python3.12", "Lib"):
        (tmp_path / folder / "site-packages").mkdir(parents=True, exist_ok=True)
        (tmp_path / folder / "site-packages" / ".env").touch()
    assert sandbox.env_files(tmp_path) == {(tmp_path / "layer" / "site-packages" / ".env").resolve()}


def test_an_object_that_fails_gits_one_call_costs_its_own_entry_alone(tmp_path, monkeypatch):
    checkout, _ = project(tmp_path, {"a": "A", "b": "B"})
    good = [git(checkout, "rev-parse", f"HEAD:{name}").encode() for name in "ab"]
    bad, real = b"0" * 39 + b"1", sandbox.ask_git
    monkeypatch.setattr(sandbox, "ask_git", lambda top, *args, given=b"": None if bad in given else real(top, *args, given=given))
    assert sandbox.blobs(checkout, [good[0], bad, good[1]]) == {good[0]: b"A", good[1]: b"B"}


def test_a_pyvenv_cfg_the_pull_request_adds_hides_no_env_file(tmp_path, monkeypatch):
    home, work, _, checkout = linked(tmp_path, monkeypatch)
    base = git(checkout, "rev-parse", "HEAD")
    (checkout / "pyvenv.cfg").touch()
    git(checkout, "add", "pyvenv.cfg")
    git(checkout, "commit", "-qm", "the pull request")
    (checkout / "svc").mkdir()
    (checkout / "svc" / ".env").write_text("KEY=made-up\n")
    pr = review_of(checkout, home, base)
    sandbox.check_env_links(pr)
    assert str((checkout / "svc" / ".env").resolve()) in blanked_by(pr, work)


def test_the_users_own_checked_out_branch_does_not_stop_the_review_of_another(tmp_path, monkeypatch):
    home, _, _, checkout = linked(tmp_path, monkeypatch)
    git(checkout, "branch", "pr")
    git(checkout, "checkout", "-qb", "mine")
    (checkout / "shared").write_text("DEBUG=1\n")
    subfolder_link(checkout, "../shared", "svc/.envrc")
    git(checkout, "add", "-A")
    git(checkout, "commit", "-qm", "the user's own work")
    pr = review_of(checkout, home, "main")
    pr.head = git(checkout, "rev-parse", "pr")
    sandbox.check_env_links(pr)


@pytest.mark.skipif(not sandbox.installed("bwrap"), reason="needs bubblewrap")
def test_a_live_jail_reads_nothing_through_a_subfolders_env_link(tmp_path):
    checkout, base = project(tmp_path, {"app.py": "X = 1\n"})
    home, work = tmp_path / "home", tmp_path / "work"
    home.mkdir()
    work.mkdir()
    with tempfile.TemporaryDirectory(dir="/var/tmp") as outside:  # noqa: S108 - the jail shows it, unlike /tmp
        key = Path(outside) / "key"
        key.write_text("KEY=made-up\n")
        subfolder_link(checkout, key)
        for name, to in ((".env.gone", "nowhere"), (".env.loop", ".env.loop"), (".env.folder", "..")):
            subfolder_link(checkout, to, f"svc/{name}")
        pr = review_of(checkout, home, base)
        sandbox.check_env_links(pr)
        argv = sandbox.isolated(pr, ["cat", str(key)], work)
        done = subprocess.run(argv, capture_output=True, text=True, env=sandbox.scrubbed_env(home), check=False)  # noqa: S603
    assert (done.returncode, done.stdout) == (0, ""), done.stderr
