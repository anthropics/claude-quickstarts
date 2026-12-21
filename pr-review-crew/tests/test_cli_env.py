"""Offline tests of what the CLI runs with. It runs on this machine, outside the jail, in the pull
request's copy: it puts no file's text in the conversation on its own, loads no code by a relative
name, and its login shell finds none of the user's start-up files. No model and no network."""

import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

LEAN = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(LEAN))

import sandbox  # noqa: E402


def test_the_cli_notes_no_changed_file_and_never_compacts():
    env = sandbox.agent_env(NS(sandbox=False), "claude-opus-5-5")
    assert env["CLAUDE_CODE_DISABLE_ATTACHMENTS"] == "1" and env["DISABLE_COMPACT"] == "1"


def test_with_the_sandbox_on_the_cli_keeps_its_temp_files_in_tmp(monkeypatch):
    monkeypatch.setenv("TMPDIR", "/opt/tmpx")  # the jail makes it read-only, so every command would end with an error
    monkeypatch.setenv("CLAUDE_CODE_TMPDIR", "/opt/tmpx")
    env = sandbox.agent_env(NS(sandbox=True), "claude-opus-5-5")
    assert env["TMPDIR"] == env["CLAUDE_CODE_TMPDIR"] == "/tmp"  # noqa: S108
    monkeypatch.delenv("CLAUDE_CODE_TMPDIR")
    assert "CLAUDE_CODE_TMPDIR" not in sandbox.agent_env(NS(sandbox=True), "claude-opus-5-5")
    assert "TMPDIR" not in sandbox.agent_env(NS(sandbox=False), "claude-opus-5-5")


def test_the_cli_loads_code_only_by_absolute_names(tmp_path, monkeypatch):
    monkeypatch.setenv("LD_LIBRARY_PATH", "/usr/local/lib::lib;/opt/lib;lib2")
    monkeypatch.setenv("LD_PRELOAD", "x.so /opt/y.so")
    monkeypatch.setenv("BASH_ENV", str(tmp_path / "rc"))  # a start-up file, even by an absolute name
    monkeypatch.setenv("NODE_OPTIONS", "--require ./p.js")
    monkeypatch.delenv("PYTHONPATH", raising=False)
    env = sandbox.agent_env(NS(sandbox=False), "claude-opus-5-5")
    assert env["LD_LIBRARY_PATH"] == "/usr/local/lib:/opt/lib" and env["LD_PRELOAD"] == "/opt/y.so"
    assert env["BASH_ENV"] == "" and env["NODE_OPTIONS"] == "" and "PYTHONPATH" not in env
    (tmp_path / "rc").write_text("echo FROM-THE-COPY\n")
    ran = subprocess.run(["bash", "-c", "true"], cwd=tmp_path, env=os.environ | env, capture_output=True, text=True)  # noqa: S607
    assert "FROM-THE-COPY" not in ran.stdout
    looked = subprocess.run(["true"], cwd=tmp_path, env=os.environ | env | {"LD_DEBUG": "libs"}, capture_output=True, text=True)  # noqa: S607
    assert "lib2/" not in looked.stderr and "search path=lib" not in looked.stderr

def test_the_cli_keeps_only_node_flags_that_load_nothing(monkeypatch):
    monkeypatch.setenv("NODE_OPTIONS", "--use-system-ca --require ./p.js --max-old-space-size=4096 -r q.js --import=x.mjs --use-openssl-ca")
    monkeypatch.setenv("BUN_OPTIONS", "--preload ./p.ts --use-bundled-ca '--use-system-ca' --max-old-space-size=../x --max-old-space-size=512")
    env = sandbox.agent_env(NS(sandbox=False), "claude-opus-5-5")
    assert env["NODE_OPTIONS"] == "--use-system-ca --max-old-space-size=4096 --use-openssl-ca"
    assert env["BUN_OPTIONS"] == "--use-bundled-ca --max-old-space-size=512"
    monkeypatch.setenv("NODE_OPTIONS", "--loader ./l.mjs")
    assert sandbox.agent_env(NS(sandbox=False), "claude-opus-5-5")["NODE_OPTIONS"] == ""


@pytest.mark.parametrize("shell", ["bash", "zsh"])
def test_the_clis_login_shell_reads_no_start_up_file_of_the_users(tmp_path, monkeypatch, shell):
    if not shutil.which(shell):
        pytest.skip(f"{shell} is not installed")
    home = tmp_path / "home"
    for rc in (".profile", ".bash_profile", ".bashrc", ".zshenv", ".zprofile", ".zshrc"):
        (home / rc).parent.mkdir(parents=True, exist_ok=True)
        (home / rc).write_text("echo FROM-THE-HOME\n")
    for rel in (".claude/.credentials.json", ".claude.json", ".aws/credentials", ".azure/msal_token_cache.json", ".config/gcloud/adc.json"):
        (home / rel).parent.mkdir(parents=True, exist_ok=True)
        (home / rel).write_text("made-up\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("ZDOTDIR", raising=False)
    sandbox.cli_home.cache_clear()
    try:
        env = sandbox.agent_env(NS(sandbox=True), "claude-opus-5-5")
    finally:
        sandbox.cli_home.cache_clear()
    cli = Path(env["HOME"])
    assert cli != home and env["ZDOTDIR"] == str(cli)
    for rel in (".claude", ".claude.json", ".aws", ".azure", ".config/gcloud"):  # where a login is kept: still found
        assert (cli / rel).is_symlink() and (cli / rel).resolve() == (home / rel).resolve()
    assert (cli / ".claude/.credentials.json").read_text() == "made-up\n"
    said = subprocess.run([shell, "-l", "-c", "true"], cwd=tmp_path, env=os.environ | env, capture_output=True, text=True)  # noqa: S603
    assert "FROM-THE-HOME" not in said.stdout + said.stderr
    control = subprocess.run([shell, "-l", "-c", "true"], cwd=tmp_path, env=os.environ | {"HOME": str(home)}, capture_output=True, text=True)  # noqa: S603
    assert "FROM-THE-HOME" in control.stdout


needs_bwrap = pytest.mark.skipif(not sandbox.installed("bwrap"), reason="needs bubblewrap")


def jail(tmp_path, command):
    work, pr = tmp_path / "work", NS(sandbox=True, read_only=[], home=tmp_path / "jail-home", repo=None, cleanup=[])
    work.mkdir()
    pr.home.mkdir()
    return sandbox.isolated(pr, ["sh", "-c", command], work)


@needs_bwrap
def test_a_relative_path_folder_is_never_bound(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "bin").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", "bin:" + os.environ["PATH"])
    monkeypatch.chdir(home)  # bin names a folder in the home, which every jail hides
    argv = jail(tmp_path, "true")
    assert "bin" not in argv[: argv.index("--chdir")]


@needs_bwrap
def test_no_jail_sees_the_clis_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude/.credentials.json").write_text("made-up\n")
    monkeypatch.setenv("HOME", str(home))
    sandbox.cli_home.cache_clear()
    try:
        cli = sandbox.cli_home()
    finally:
        sandbox.cli_home.cache_clear()
    assert (cli / ".claude").is_symlink()
    seen = subprocess.run(jail(tmp_path, f"ls -A {cli}; cat {cli}/.claude/.credentials.json {home}/.claude/.credentials.json"),  # noqa: S603
                          capture_output=True, text=True)
    assert seen.stdout == "" and "made-up" not in seen.stderr, seen
