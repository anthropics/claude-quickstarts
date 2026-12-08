"""The jail every command runs in, what a tool call may read or edit, the project's test runs, and the
warning and the closing turn near a step's limits. No model is called here.
"""

from __future__ import annotations

import asyncio
import atexit
import contextvars
import functools
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

from claude_agent_sdk import HookMatcher

# Which files are tests, docs or settings: a fix never edits a protected path
PROTECTED = "tests/** **/tests/** **/test/** **/test_*.py **/*_test.py **/conftest.py".split()
FIXTURES = "**/fixtures/** **/testdata/** **/__snapshots__/** **/tests.py".split()  # expected data, as tests


ALWAYS = """.crew/** .github/** .claude/** **/.gitattributes .gitmodules crew.toml **/pytest.ini
    **/tox.ini **/setup.cfg **/pyproject.toml noxfile.py .gitlab-ci.yml .circleci/** Jenkinsfile
    **/CODEOWNERS tools/pr-crew/** **/setup.py **/Makefile **/Dockerfile **/requirements*.txt""".split()


SKIP = "**/*.md docs/** **/*.lock **/package-lock.json **/pnpm-lock.yaml **/generated/**".split()


DOCS = "**/*.md **/*.rst docs/** doc/** **/CHANGELOG* **/CHANGES* **/HISTORY* **/NEWS*".split()


LOGS = "**/CHANGELOG* **/CHANGES* **/HISTORY* **/NEWS*".split()  # never skipped


CI = ".github/** .gitlab-ci.yml .circleci/** **/Jenkinsfile .travis.yml azure-pipelines.yml".split()


DATA = "**/*.json **/*.csv **/*.tsv **/*.lock **/*-lock.yaml **/*.min.js **/*.svg".split()


TEST_MODULE = ["**/test_*.py", "**/*_test.py", "test_*.py", "*_test.py"]


CREW_TEST = re.compile(r"(^|/)test_crew_([a-z]\d+|review_[0-9a-f]{6}|review_[a-z]\d+_\d+)\.py$")




PROOF_SECONDS, SHELL_SECONDS, NEAR_MOST, TAIL, SHELL_MOST = 120, 120, 50, 3000, 12_000
# "auto": auto mode decides which commands and edits run, judging each command as the agent wrote it,
# and the jail is the session's shell prefix (session_prefix). "dontAsk": the hook approves each call
# and jails the command
# by rewriting it (jailed).
PERMISSION_MODE = os.environ.get("CREW_PERMISSION_MODE", "auto")


def auto_mode() -> bool:
    """Auto mode on the Agent SDK. On Claude Managed Agents our own code runs each command, so the hook's
    rewrite stays its jail whatever the mode."""
    return PERMISSION_MODE == "auto" and os.environ.get("CREW_RUNTIME", "sdk") != "managed"


def matches(path: str, globs) -> bool:
    """A repository path against globs: * stays in one folder, ** crosses folders, **/ may match
    none. Letter case is ignored, as on a Mac."""
    table = {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*", "?": "[^/]"}
    for glob in globs:
        parts = re.split(r"(\*\*/|\*\*|\*|\?)", glob)
        if re.fullmatch("".join(table.get(p, re.escape(p)) for p in parts), path, re.I):
            return True
    return False


def one_line(text, cap: int = 200) -> str:
    """Text for a model as one printable line, cut with a mark: no line break can forge a line."""
    flat = " ".join("".join(c for c in str(text) if c.isprintable() or c.isspace()).split())
    return flat if len(flat) <= cap else flat[: cap - 3] + "..."


def shown(text, cap: int = 200) -> str:
    """one_line, and "##[" or "::" broken so that it cannot pass for a CI command."""
    flat = one_line(text, 10**9)
    while "##[" in flat or "::" in flat:
        flat = flat.replace("##[", "## [").replace("::", ": :")
    return flat if len(flat) <= cap else flat[: cap - 3] + "..."


# Pull request text is data: it cannot close our tags or pass for the harness's own
REMINDER = re.compile(
    r"<([\s_\u2010\u2011\u200b-\u200d\u2060\ufeff-]*+/?[\s_\u2010\u2011\u200b-\u200d\u2060\ufeff-]*+system[\s_\u2010\u2011\u200b-\u200d\u2060\ufeff-]*+reminder)",
    re.I,
)


_HIDDEN_CHARS = "[\\s\\u00ad\\u200b-\\u200d\\u2060\\ufeff]*"  # spaces, soft hyphens and zero-width characters
PIPELINE_MARK = re.compile(
    "[\\[\\uff3b](" + _HIDDEN_CHARS + _HIDDEN_CHARS.join("pipeline") + _HIDDEN_CHARS
    + "[-\\u2010-\\u2015\\u2212\\ufe63\\uff0d])", re.I)  # "[pipeline-", written any of those ways


def inert(value):
    """Text, or a tool's output of lists and dicts of text: a system-reminder tag loses its
    opening bracket, and a note marked like the pipeline's own ("[pipeline-") its bracket."""
    if isinstance(value, str):
        return PIPELINE_MARK.sub(r"(quoted \1", REMINDER.sub(r"&lt;\1", value))
    if isinstance(value, list):
        return [inert(v) for v in value]
    if isinstance(value, dict):
        return {k: inert(v) for k, v in value.items()}
    return value


def as_data(text: str, tag: str, cap: int | None = None) -> str:
    """Someone else's text for inside <tag>: capped, and unable to close the tag."""
    if cap is not None and len(text) > cap:
        text = text[:cap] + f"\n[cut: {len(text) - cap} more characters]"
    return text.replace(f"</{tag}", f"< /{tag}")


def cut_shell(value, most: int):
    """A command's output fields cut to most characters from the middle."""

    def one(t):
        return t if len(t) <= most else t[: most // 2] + "\n[...cut...]\n" + t[-most // 2 :]

    if isinstance(value, str):
        return one(value)
    if isinstance(value, dict):
        return {
            k: one(v) if k in ("stdout", "stderr", "output") and isinstance(v, str) else v
            for k, v in value.items()
        }
    return value


# git: no hooks, no config of the pull request's, no network
GIT_SAFETY = "--literal-pathspecs -c core.hooksPath=/dev/null -c core.fsmonitor=false -c protocol.allow=never".split()


# Paths and copies
SAFE_PATH = re.compile(r"[A-Za-z0-9_./-]+")


def inside(root: Path, rel: str) -> Path:
    """rel under root, links followed; refused outside root or in .git."""
    base = root.resolve()
    try:
        target = (base / rel).resolve()
        ok = target.is_relative_to(base) and ".git" not in target.relative_to(base).parts
    except (OSError, RuntimeError, ValueError):
        ok = False
    if not ok:
        raise ValueError(f"{rel[:80]!r} is not a path inside this checkout")
    return target


def is_plain_file(root: Path, rel: str) -> bool:
    try:
        return inside(root, rel).is_file() and not (root / rel).is_symlink()
    except (OSError, ValueError):
        return False


def has_line(root: Path, rel: str, line: int) -> bool:
    if not is_plain_file(root, rel):
        return False
    text = inside(root, rel).read_text(encoding="utf-8", errors="replace")
    return 1 <= int(line or 0) <= len(text.removesuffix("\n").split("\n"))


def relative(path: str, cwd: str) -> str | None:
    """path as a tool gave it, relative to cwd; None when it points outside."""
    try:
        return (Path(cwd) / path).resolve().relative_to(Path(cwd).resolve()).as_posix()
    except (ValueError, OSError):
        return None


def fresh_copy(source: Path, dest: Path) -> Path:
    """A copy with no compiled Python, which could stand in for the source a test runs."""
    shutil.rmtree(dest, ignore_errors=True)
    shutil.copytree(
        source, dest, symlinks=True, ignore=shutil.ignore_patterns("__pycache__", "*.pyc")
    )
    return dest


def clear_crew_folder(root: Path) -> bool:
    """A .crew the pull request committed (folder, file or link) is taken out of our copy."""
    found = root / ".crew"
    if not (found.exists() or found.is_symlink()):
        return False
    shutil.rmtree(found) if found.is_dir() and not found.is_symlink() else found.unlink()
    return True


# The jail: no key in the environment, no network, writes only where a step allows
SECRET = re.compile(r"^(ANTHROPIC_|GITHUB_|CLAUDE_)|TOKEN|KEY|SECRET|PASSWORD", re.I)


HIDDEN: set[Path] = set()  # folders no jail shows: each run's out folder, the CLI's own, and more
PLAYWRIGHT = [Path.home() / ".cache/ms-playwright", Path.home() / "Library/Caches/ms-playwright"]  # browsers


def secret_values() -> list[bytes]:
    """The values of this process's secret-named variables (the API key among them), longest first."""
    named = re.compile(r"TOKEN|KEY|SECRET|PASSWORD|_PAT$|PEM|CREDENTIAL|^ANTHROPIC_CUSTOM_HEADERS$", re.I)  # not every
    # ANTHROPIC_ or GITHUB_ variable is one
    return sorted({v.encode() for k, v in os.environ.items() if named.search(k) and len(v) >= 8}, key=len, reverse=True)


def scrub_out(out: Path) -> None:
    """Every file the run wrote (its copies of the code in work/ and home/ aside) with any secret
    value replaced, so no key reaches the comment, report.json, a patch, a test or the log."""
    values = secret_values()
    for root, dirs, files in os.walk(out):
        if Path(root) == out:
            dirs[:] = [d for d in dirs if d not in ("work", "home")]
        for name in files:
            path = Path(root, name)
            if path.is_symlink() or not path.is_file() or path.stat().st_size > 50_000_000:
                continue
            data = path.read_bytes()
            if any(v in data for v in values):
                for v in values:
                    data = data.replace(v, b"[a secret was removed]")
                path.write_bytes(data)


def scrubbed_env(home: Path) -> dict[str, str]:
    """The environment for the project's code, tests and agent shells: no key, a throwaway home."""
    env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL") if k in os.environ}
    if not (os.environ.get("VIRTUAL_ENV") or os.environ.get("CONDA_PREFIX")):
        env["PATH"] = os.pathsep.join(p for p in [os.path.dirname(sys.executable), *env.get("PATH", "").split(os.pathsep)] if p)
    browsers = os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or next((str(p) for p in PLAYWRIGHT if p.is_dir()), None)
    if browsers:  # the new home would hide the browsers Playwright installed
        env["PLAYWRIGHT_BROWSERS_PATH"] = browsers
    (home / "tmp").mkdir(parents=True, exist_ok=True)
    env |= {"LANG": env.get("LANG", "C.UTF-8"), "HOME": str(home), "TMPDIR": str(home / "tmp")}
    env |= {"PYTHONDONTWRITEBYTECODE": "1", "PYTHONHASHSEED": "0", "PYTHONNOUSERSITE": "1"}
    return {k: v for k, v in env.items() if not SECRET.search(k)}


@functools.cache
def private() -> Path:
    """A folder only this process uses, outside every jail, with a name no one can guess."""
    path = Path(tempfile.mkdtemp(prefix="crew-host-", dir="/tmp"))  # noqa: S108
    atexit.register(shutil.rmtree, path, ignore_errors=True)  # rmtree never follows a link
    return path


def own_folder(pr, name: str) -> Path:
    """Where one session's shell keeps what it writes, out of sight of every other session."""
    return private() / f"{pr.home.name}-{name}"


def session_tmp(pr) -> Path:
    """A new empty folder for one session's /tmp, removed when the run ends."""
    tmp = Path(tempfile.mkdtemp(prefix="crew-tmp-", dir="/tmp"))  # noqa: S108
    pr.cleanup.append(tmp)
    return tmp


def installed(name: str) -> str | None:
    """A program's real path, looked up only in PATH's absolute folders, so a file of that name in
    the pull request's tree is never the one that runs."""
    folders = [p for p in os.environ.get("PATH", "").split(os.pathsep) if os.path.isabs(p)]
    found = shutil.which(name, path=os.pathsep.join(folders)) if folders else None
    return os.path.realpath(found) if found else None


SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".tox", ".nox"}


@functools.lru_cache(maxsize=8)  # once a run: the repository and the app folder do not change
def env_files(root: Path, most=20_000) -> frozenset[Path]:
    """Every .env* file under root, by a bounded walk that skips .git, node_modules and virtual
    environments and follows no link: files that may hold a key, blanked in the jail."""
    found, todo = set(), [root]
    while todo and most > 0:
        most -= 1
        here = todo.pop()
        try:
            entries = list(os.scandir(here))
        except OSError:
            continue
        if any(e.name == "pyvenv.cfg" for e in entries):
            continue
        for e in entries:
            if e.is_dir(follow_symlinks=False) and e.name not in SKIP_DIRS:
                todo.append(Path(e.path))
            elif e.name.startswith(".env") and e.is_file(follow_symlinks=False):
                found.add(Path(e.path).resolve())
    return frozenset(found)


def isolated(pr, argv, workdir: Path, writable=(), readable=(), own=None, tmp=None, home=None) -> list[str]:
    """argv under bubblewrap: its own processes (so /proc cannot show our key), no network, all
    read-only but workdir and home, an empty /run, and the hidden folders empty. Off only when
    the run was started with sandbox=False, which warns in the log."""
    bwrap = installed("bwrap")
    if not pr.sandbox:
        return list(argv)
    if not bwrap:
        raise RuntimeError("bubblewrap is not installed: apt-get install bubblewrap")
    empty = private() / "empty"
    empty.touch()
    roots = (Path(__file__).resolve().parent, Path.cwd(), *([Path(pr.repo).resolve()] if getattr(pr, "repo", None) else []))
    dirs = {d for r in roots for d in (r, *r.parents)}
    keys = {k.resolve() for d in dirs for k in d.glob(".env*") if k.is_file()}  # may hold the key
    keys |= {k for r in roots[:1] + roots[2:] for k in env_files(r)}  # and any further down
    git = Path(getattr(pr, "repo", None) or "/nonexistent") / ".git"  # a CI token can sit in its config
    keys |= {git.resolve()} if git.is_file() else set()
    hide = [a for k in sorted(keys) for a in ("--ro-bind", str(empty), str(k))]
    cli = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    mine = Path.home().resolve()  # ~/.netrc, ~/.ssh, a CLI's tokens: hidden, unless home is /
    hidden = sorted({p.resolve() for p in (cli, git, *HIDDEN, *([mine] if mine != Path("/") else [])) if p.is_dir()})
    pythons = {
        p
        for p in (sys.prefix, sys.base_prefix)
        if any(Path(p).resolve().is_relative_to(h) for h in (Path("/tmp"), *hidden))  # noqa: S108
    }
    browsers = [b for b in [os.environ.get("PLAYWRIGHT_BROWSERS_PATH"), *map(str, PLAYWRIGHT)] if b and Path(b).is_dir()]
    tools = [t for t in os.environ.get("PATH", "").split(os.pathsep) if t and Path(t).is_dir()]  # ~/.local/bin
    pythons |= {b for b in [*browsers[:1], *tools] if any(Path(b).resolve().is_relative_to(h) for h in hidden)
                and not any(h.is_relative_to(Path(b).resolve()) for h in hidden)}  # never a hidden folder's parent
    binds = [a for p in sorted(pythons) for a in ("--ro-bind", p, p)]
    if own and not (own / "tree").is_dir():  # a session that shares workdir writes to its copy
        fresh_copy(workdir, own / "tree")
    binds += ["--bind", str(own / "tree" if own else workdir), str(workdir)]
    home = home or pr.home
    binds += ["--bind", str(home), str(home), *hide]
    binds += [a for p in writable for a in ("--bind", str(p), str(p))]
    inner = [
        p for p in pr.read_only if p.is_dir() and p.resolve().is_relative_to(workdir.resolve())
    ]
    binds += [a for p in (*readable, *inner) for a in ("--ro-bind", str(p), str(p))]
    kept = [Path(p).resolve() for p in (workdir, home, *pythons, *writable, *readable)]
    holds = [h for h in hidden if any(k.is_relative_to(h) for k in kept)]
    first = [a for h in holds for a in ("--tmpfs", str(h))]
    last = [a for h in hidden if h not in holds for a in ("--tmpfs", str(h))]
    runs = ["--tmpfs", "/run"] + (
        []
        if os.path.islink("/var/run") or not os.path.isdir("/var/run")
        else ["--tmpfs", "/var/run"]
    )
    # no capability (so a root caller's jail cannot unmount or remount what covers the key) and
    # a new session (so no keystroke reaches our terminal)
    jail = "--die-with-parent --unshare-pid --unshare-ipc --new-session --cap-drop ALL --ro-bind / / --dev /dev --proc /proc --tmpfs /tmp".split()
    if tmp:  # the session's own /tmp, kept from one command to the next
        clear_mount_points(Path(tmp), [home, *binds])
        jail[-2:] = ["--bind", str(tmp), "/tmp"]  # noqa: S108
    jail = [bwrap, *jail, "--unshare-net", *runs, *first, *binds, *last]
    return [*jail, "--chdir", str(workdir), "--", *argv]


def clear_mount_points(tmp: Path, paths) -> None:
    """A jail makes the folders its binds need inside the session's /tmp, and a session could swap
    one for a link before the next jail. The first folder of each path under /tmp goes first,
    without following links."""
    for p in paths:
        parts = Path(str(p)).parts
        if len(parts) > 2 and parts[:2] == ("/", "tmp"):
            spot = tmp / parts[2]
            if spot.is_symlink() or (spot.exists() and not spot.is_dir()):
                spot.unlink()
            elif spot.is_dir():
                shutil.rmtree(spot, ignore_errors=True)


def read_report(report: Path):
    """The test cases of a JUnit report, or None when there is none. A link is never followed."""
    try:
        fd = os.open(report, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise OSError("the report is not a regular file")
        return list(ET.parse(f).getroot().iter("testcase"))  # noqa: S314


def src_path(workdir: Path) -> str | None:
    """The copy's src/ folder when it holds Python and no pytest settings name a pythonpath."""
    src = workdir / "src"
    try:
        if (
            src.is_symlink()
            or not src.is_dir()
            or not (any(src.glob("*.py")) or any(src.glob("*/*.py")))
        ):
            return None
        for name in ("pyproject.toml", "pytest.ini", "setup.cfg", "tox.ini"):
            f = workdir / name
            if (
                f.is_file()
                and not f.is_symlink()
                and re.search(r"^\s*pythonpath\s*=", f.read_text(errors="replace"), re.M)
            ):
                return None
    except OSError:
        return None
    return str(src)


# A command always exits 0 and, when it failed, ends with its exit code as a line, so its output
# always reaches the hook that makes it inert (the SDK runs no output hook for a failed command).
# The jail stops it, with its children, by 117 s (TERM at 115, KILL 2 s later), before the CLI's
# own limit of 120 s (guard and agent_env keep it there), so its call
# always ends as a success and its output always reaches the hook that makes it inert.
EXIT_LINE = (f'timeout -k 2 {SHELL_SECONDS - 5} bash -c "$1"; code=$?; '
             '[ "$code" = 0 ] || printf "\\nExit code %s\\n" "$code"; exit 0')


def jailed(pr, command: str, cwd: str, own=None, tmp=None) -> str:
    """An agent's shell command: env -i with only scrubbed_env's variables (no key), under
    bubblewrap with writes only to cwd (or its own copy) and its home."""
    return command_file(marks_of(pr, own, tmp), in_jail(pr, command, cwd, own, tmp))


def session_prefix(pr, s, cwd=None) -> str:
    """In auto mode on the Agent SDK, the session's CLAUDE_CODE_SHELL_PREFIX: a script that runs the whole
    shell line the CLI gives it ($1) in the same jail as jailed(). The hook leaves the command as the agent
    wrote it, so auto mode judges the agent's own command, and the jail still binds. The path stays the
    same for the session, but the script is written afresh for the folder of each command (the hook
    calls this before each one), so each command gets a jail built then, as jailed() builds one per
    command: links planted in the session's /tmp are cleared, and .env files and read-only folders that
    appeared since are covered. It sits outside every bind of the jail and keeps a marker while the jail
    runs, as command_file's scripts do."""
    own = s.get("own")
    folder = marks_of(pr, own, own_tmp(pr, s))
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError:
        folder = private()
    path = Path(s.setdefault("prefix", str(folder / f"prefix-{os.urandom(8).hex()}.sh")))
    stand_in = "CREW_SHELL_LINE"  # stands for "$1" until the line is built
    line = in_jail(pr, stand_in, str(cwd or s["cwd"]), own, own_tmp(pr, s)).replace(f" {stand_in}", ' "$1"')
    q, rm = shlex.quote(str(folder)), shlex.quote(installed("rm") or "/bin/rm")
    bash = installed("bash") or "/bin/bash"
    new = path.with_name(path.name + f".{os.urandom(4).hex()}")
    new.write_text(f"#!{bash}\nm={q}/$$.$RANDOM; : > \"$m\"; trap '{rm} -f \"$m\"' EXIT\n{line}\n")
    new.chmod(0o700)
    os.replace(new, path)  # whole or not at all, for a command that starts meanwhile
    return str(path)


def in_jail(pr, command: str, cwd: str, own=None, tmp=None) -> str:
    """The shell line that runs command in the jail (see jailed)."""
    home = own / "home" if own else pr.home  # each session's own home: no finder reads another's
    home.mkdir(parents=True, exist_ok=True)
    argv, env = ["bash", "-c", EXIT_LINE, "bash", command], scrubbed_env(home)
    argv = isolated(pr, argv, Path(cwd), own=own, tmp=tmp, home=home)
    if pr.sandbox:  # as the tests run; relative entries, so a run in .crew/base imports base
        src = src_path(Path(cwd))
        env["PYTHONPATH"] = f"src:../src:../../src:{src}" if src else "."
    env_bin = installed("env") or "/usr/bin/env"  # by its real path: never an env the pull request put in cwd
    return shlex.join([env_bin, "-i", *(f"{k}={v}" for k, v in env.items()), *argv])


PLAIN_LINE = re.compile(r"/[A-Za-z0-9/_.-]*/bash [A-Za-z0-9/_.-]+")  # bash by its real path, a script


def command_text(line: str) -> str:
    """What a line from jailed() runs: its script's text, read before it runs."""
    words = shlex.split(line) if line.split(" ", 1)[0].endswith("bash") else []
    path = Path(words[-1]) if len(words) == 2 else None
    return path.read_text() if path and path.name.startswith("cmd-") and path.is_file() else line


def command_file(folder: Path, in_jail: str) -> str:
    """The one plain line the CLI is given: bash and a script outside every bind of the jail, so
    no text of the agent's reaches the CLI's own parser and nothing in the jail can change it.
    The script's shell keeps a marker while the jail runs (see shells_done), then removes the
    marker and the script."""
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError:
        folder = private()
    script = folder / f"cmd-{os.urandom(8).hex()}.sh"
    q, me = shlex.quote(str(folder)), shlex.quote(str(script))  # the script by its name, not $0
    rm = shlex.quote(installed("rm") or "/bin/rm")  # by its real path, as bash below: never PATH's
    trap = f"trap '{rm} -f \"$m\" {me}' EXIT" if "'" not in me + rm else "trap 'exit' EXIT"
    script.write_text(f"m={q}/$$.$RANDOM; : > \"$m\"; {trap}\n{in_jail}\n")
    bash = installed("bash") or "/bin/bash"
    line = f"{bash} {script}"
    return line if PLAIN_LINE.fullmatch(line) else shlex.join([bash, str(script)])


def marks_of(pr, own, tmp=None):
    """Where a session's markers go: outside every bind of the jail, removed with the run (repo.finish).
    With tmp (the session's own /tmp) each session has a folder of its own, so that one session's command
    never holds up another session's file tools."""
    home = getattr(pr, "home", None)
    base = own / "running" if own else private() / f"{home.name}-running" if home else Path("/nonexistent")
    return base / Path(tmp).name if tmp else base


ERA = contextvars.ContextVar("era", default=None)  # (a run's id, its era) for code started after its clock


def stop_children(pr) -> None:
    """The run's clock is up: kill every process group run() started for it that is still running,
    and refuse new ones to threads started before now (the caller sets ERA to (id(pr), pr.era) for its own)."""
    pr.era += 1
    for proc in list(pr.running):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass


def run(pr, argv, workdir: Path, env: dict, seconds: int) -> tuple[int, str, bool]:
    """Run in its own process group, keep the end of the output, kill it all on timeout."""
    key, era = ERA.get() or (None, 0)
    if (era if key == id(pr) else 0) != pr.era:
        raise OSError("the run's clock is up: no new process")
    with tempfile.TemporaryFile() as out:
        proc = subprocess.Popen(  # noqa: S603 - argv is ours, run in the jail
            argv,
            cwd=workdir,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )  # noqa: S603
        pr.running.add(proc)
        try:
            code, timed_out = proc.wait(timeout=seconds), False
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            code, timed_out = proc.wait(), True
        finally:
            pr.running.discard(proc)
        out.seek(max(0, out.tell() - 200_000))
        return code, out.read(200_000).decode(errors="replace"), timed_out


def agent_env(pr, model: str) -> dict:
    """What the CLI itself runs with: no background tasks, two-minute commands, a 5-minute cache."""
    return {
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
        "BASH_MAX_TIMEOUT_MS": str(SHELL_SECONDS * 1000),
        "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "0",
        "FORCE_PROMPT_CACHING_5M": "1",
    }


# What a tool call may do: reads in the folder, no protected edit, Bash only in the jail
def path_refusal(tool: str, given: dict, cwd: str, protected=()) -> str:
    """Why a file tool may not run, or "". Reads and edits stay inside cwd; edits never touch
    protected paths."""
    if tool in ("Read", "Grep", "Glob"):
        where = given.get("file_path") or given.get("path") or "."
        pattern = given.get("pattern", "") if tool == "Glob" else ""
        odd = tool != "Read" and where != "." and not SAFE_PATH.fullmatch(where)
        outside = (
            odd
            or where.startswith("~")
            or ".." in Path(where).parts
            or relative(where, cwd) is None
        )
        at, here = (Path(cwd) / where).resolve(), Path(cwd).resolve()
        hidden = any(at.is_relative_to(h) and not here.is_relative_to(h) for h in HIDDEN)
        bad = outside or hidden or pattern.startswith(("/", "~")) or ".." in pattern
        if not bad and (at.name.startswith(".env") or Path(where).name.startswith(".env")):
            return "a .env file may hold a key, so it stays out of reach"
        return "only files inside this checkout can be read" if bad else ""
    given_path = given.get("file_path") or given.get("notebook_path") or ""
    path = None if given_path.startswith("~") else relative(given_path, cwd)
    if path is None:
        return "only files inside this checkout can be edited"
    if protected and matches(path, protected):
        return "that path is protected: tests, CI files and project settings stay as they are"
    return ""


def refusal(pr, tool, given, cwd, protected=(), may_run=True, own=None, tmp=None):
    """(why the call may not run, or ""; its new input, or None when it runs as it is)."""
    if tool == "Bash":
        if not may_run:
            return "commands are off for this session", None
        return "", given | {"command": jailed(pr, given["command"], cwd, own, tmp)}
    try:
        return path_refusal(tool, given, cwd, protected), None
    except OSError:  # a path that cannot even be resolved (such as /proc/1/root) is outside
        verb = "read" if tool in ("Read", "Grep", "Glob") else "edited"
        return f"only files inside this checkout can be {verb}", None


# Test runs: the project's command with JUnit XML, inside the jail
@dataclass
class TestRun:
    exit_code: int
    passed: int = 0
    failed: int = 0
    errors: int = 0
    skipped: int = 0
    failures: list = field(default_factory=list)  # nodeid, message, text_tail
    tail: str = ""
    timed_out: bool = False
    flaky: str = ""  # when a second run differed: both runs' counts, first then second
    passed_ids: list = field(default_factory=list)  # whole ids of the tests that passed
    failed_ids: list = field(default_factory=list)  # and of those that failed (not errors)


def run_tests(pr, workdir: Path, paths=(), command: str = "", seconds: int = 300) -> TestRun:
    """The test command plus paths, counted from pytest's JUnit XML. xfail and xpass count as
    skipped. The crew's own test files that paths do not name are left out."""
    report = Path(tempfile.mkdtemp(dir=private())) / "junit.xml"  # a planted link cannot steer it
    command, named, apart = command or pr.config.test, {str(a).split("::")[0] for a in paths}, []
    for p in sorted(Path(workdir).rglob("test_crew_*.py")):  # each proof runs on its own
        rel = p.relative_to(workdir)
        mine = CREW_TEST.search(rel.as_posix()) and not (pr.head_dir / rel).exists()  # not the project's
        hidden = any(x.startswith(".") for x in rel.parts)
        if mine and not hidden and rel.as_posix() not in named and p.is_file() and not p.is_symlink():
            apart.append(rel.as_posix())
    words = [*shlex.split(command), *map(str, paths), f"--junitxml={report}", "-o", "junit_family=xunit1",
             "-rxX", "-p", "no:cacheprovider", "--continue-on-collection-errors", *[f"--ignore={p}" for p in apart]]
    src, home = src_path(workdir), Path(tempfile.mkdtemp(prefix="home-", dir=private()))  # a home of its own:
    env = scrubbed_env(home) | ({"PYTHONPATH": src} if src and "pythonpath" not in command else {})  # head's
    try:  # code cannot leave a file that base's run then reads
        code, output, timed_out = run(pr, isolated(pr, words, workdir, writable=[report.parent], home=home), workdir, env, seconds)
    finally:
        shutil.rmtree(home, ignore_errors=True)
    result = TestRun(124 if timed_out else code, tail=output[-TAIL:], timed_out=timed_out)
    result.by_file, result.files, result.unreadable = {}, set(), False
    try:  # the pull request's code can write over the report: unreadable is an error
        cases = read_report(report)
    except (ET.ParseError, LookupError, OSError):  # OSError: a link, which is never followed
        cases, result.unreadable = None, True  # the run is then not a finished review
    finally:
        shutil.rmtree(report.parent, ignore_errors=True)
    if cases is None:
        result.errors = 1
        return result
    for case in cases:
        bad = case.find("failure") if case.find("failure") is not None else case.find("error")
        nodeid = test_id(case, workdir)
        kind = ("skipped" if case.find("skipped") is not None else "passed") if bad is None \
            else ("failed" if bad.tag == "failure" else "errors")
        counts = result.by_file.setdefault(nodeid.split("::")[0], {"passed": 0, "failed": 0, "errors": 0, "skipped": 0})
        counts[kind] += 1
        setattr(result, kind, getattr(result, kind) + 1)
        result.passed_ids += [nodeid] if kind == "passed" else []
        result.failed_ids += [nodeid] if kind == "failed" else []
        if bad is not None:
            result.failures.append({"nodeid": nodeid, "message": bad.get("message", ""),
                                    "text_tail": (bad.text or "")[-1500:]})
    xpassed = len(re.findall(r"^XPASS ", output, re.M))
    result.passed, result.skipped = result.passed - xpassed, result.skipped + xpassed
    result.files = set(result.by_file)
    return result


def test_id(case, root=None) -> str:
    """pytest's own id for a JUnit testcase, with its class."""
    file, cls, name = case.get("file") or "", case.get("classname") or "", case.get("name") or ""
    if not file:
        return f"{cls}::{name}"
    parts = [p for p in cls.split(".") if p] if root else []
    for n in range(len(parts), 0, -1):
        rel = "/".join(parts[:n]) + ".py"
        if Path(root, rel).is_file():
            return "::".join([rel, *parts[n:], name])
    module = file.removesuffix(".py").replace("/", ".")
    inner = cls[len(module) + 1 :] if cls.startswith(module + ".") else ""
    return "::".join([file, *[p for p in inner.split(".") if p], name])


def only_file(r: TestRun, path: str) -> TestRun:
    """r narrowed to one test file's cases, when the command ran more than that file."""
    counts = getattr(r, "by_file", None)
    if counts is None or r.timed_out or set(counts) <= {path}:
        return r
    ends = sorted((k for k in counts if path.endswith("/" + k)), key=len, reverse=True)
    key = path if path in counts else (ends[0] if ends else path)
    mine = counts.get(key) or {}
    out = TestRun(
        0,
        tail=r.tail,
        timed_out=r.timed_out,
        **{k: mine.get(k, 0) for k in ("passed", "failed", "errors", "skipped")},
    )
    out.errors += 0 if mine else 1  # the file ran no test: it collected nothing
    out.failures = [f for f in r.failures if str(f["nodeid"]).split("::")[0] == key]
    out.passed_ids = [i for i in r.passed_ids if i.split("::")[0] == key]
    out.failed_ids = [i for i in r.failed_ids if i.split("::")[0] == key]
    out.exit_code = 1 if out.failed or out.errors else 0
    out.files, out.by_file = {key}, ({key: mine} if mine else {})
    return out


def run_test_file(
    pr, tree: Path, path: str, source: str, seconds: int = PROOF_SECONDS, name: str = ""
) -> TestRun:
    """source written at path (never through a link) in a fresh copy of tree, and only that file run."""
    copy = fresh_copy(
        tree, pr.out / "work" / "runs" / (name or f"{abs(hash((str(tree), path, source)))}")
    )
    if any(p.is_symlink() for p in [copy / path, *(copy / path).parents] if p.is_relative_to(copy) and p != copy):
        return TestRun(2, errors=1, tail="not run: its path in the copy passes through a link the pull request made")
    inside(copy, path).parent.mkdir(parents=True, exist_ok=True)
    inside(copy, path).write_text(source)
    return only_file(run_tests(pr, copy, [path], pr.config.test, seconds), path)


def not_a_clean_failure(r: TestRun) -> str:
    if r.timed_out:
        return "the test ran out of time on the pull request"
    if r.skipped:
        return f"the test was skipped on the pull request: {shown(r.tail[-300:], 300)}"
    if r.errors:
        return "the test errored before it could fail (an import, fixture or collection error)"
    return "the test passed on the pull request"


def passed_cleanly(r: TestRun) -> bool:
    return r.passed > 0 and not (r.failed or r.errors or r.skipped or r.timed_out)


def suite_passed(r: TestRun) -> bool:
    return r.exit_code == 0 and r.passed > 0


def failed_at(failure: dict) -> tuple:
    """Where and how a test failed, from the end of its traceback: (file, line in the test, kind)."""
    found = [
        ln for ln in failure.get("text_tail", "").splitlines() if re.match(r"^\S+\.py:\d+: \w+", ln)
    ]
    if not found:
        return ()
    place, kind = found[-1].rsplit(": ", 1)
    path, line = place.rsplit(":", 1)
    return (path, line if Path(path).name.startswith("test_crew_") else "", kind)


def is_new_code(head: TestRun, base: TestRun) -> bool:
    """Base lacks what the test calls: base fails in another place or way than the pull request,
    or a test that passes on the pull request (the control) fails on base."""
    failed_on_pr = {f["nodeid"] for f in head.failures}
    control_fails = head.passed > 0 and any(f["nodeid"] not in failed_on_pr for f in base.failures)
    head_ways = {failed_at(f) for f in head.failures} - {()}
    same = not head_ways or bool(head_ways & {failed_at(f) for f in base.failures})
    return not passed_cleanly(base) and (control_fails or not same)


# Where a proof goes: beside the nearest tests of the code it names, then the fallbacks
TEST_NAME = re.compile(r"^(test_.*|.*_test)\.py$")


NOT_TESTS = {"node_modules", "site-packages", "venv", "__pycache__", "build", "dist"}


def test_paths(root: Path) -> list[str]:
    """pytest's testpaths from the project's settings, if it names any."""
    for name in ("pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg"):
        if not is_plain_file(root, name):
            continue
        text = (root / name).read_text(errors="replace")
        if name == "pyproject.toml":
            try:
                got = (
                    tomllib.loads(text)
                    .get("tool", {})
                    .get("pytest", {})
                    .get("ini_options", {})
                    .get("testpaths")
                )
            except tomllib.TOMLDecodeError:
                continue
            if got:
                return [got] if isinstance(got, str) else [str(t) for t in got]
            continue
        found = re.search(r"^\s*testpaths\s*=\s*(.+(?:\n[ \t]+.+)*)", text, re.M)
        if found and re.search(r"^\[(pytest|tool:pytest)\]", text, re.M):
            return [t.strip("/") for t in found.group(1).split() if t]
    return []


def test_place(root: Path, folder: str) -> bool:
    """A folder the test command collects from: no hidden or build folder, under testpaths when
    the settings name them. A folder inside a package may hold a proof too."""
    parts = [p for p in Path(folder).parts if p not in ("", ".")]
    if any(p.startswith(".") or p in NOT_TESTS for p in parts):
        return False
    paths = test_paths(root)
    return not paths or any(parts[: len(Path(t).parts)] == list(Path(t).parts) for t in paths)


def near_test_folder(root: Path, file: str, most: int = 5000) -> str:
    """The folder of the existing tests nearest to a source file: one with a test named after its
    module, else the one sharing the most folder names; "tests" when there is none."""
    src = [p for p in Path(file).parent.parts if p not in ("src", "")]
    stem, folders = Path(file).stem, {}
    for n, path in enumerate(sorted(root.rglob("*.py"))):
        rel = path.relative_to(root)
        if n > most * 4 or len(folders) > most:
            break
        if any(p.startswith(".") or p in NOT_TESTS for p in rel.parts) or path.is_symlink():
            continue
        if not SAFE_PATH.fullmatch(rel.as_posix()):  # it would reach a message outside the data tags
            continue
        if TEST_NAME.match(path.name) and test_place(root, rel.parent.as_posix()):
            named = path.name in (f"test_{stem}.py", f"{stem}_test.py")
            folders[rel.parent] = folders.get(rel.parent, False) or named
    if not folders:
        return "tests"
    best = max(
        folders,
        key=lambda f: (folders[f], len(set(f.parts) & set(src)), -len(f.parts), f.as_posix()),
    )
    if any(p.is_symlink() for p in [root / best, *(root / best).parents] if root in p.parents):
        return "tests"
    return best.as_posix() or "."


# Fixes: what a patcher may not touch, its copy, what it changed, and the checks by code
def protected(pr) -> list[str]:
    """What a fix never edits: tests (the pull request's own among them), fixtures, CI, settings,
    .crew, the project's rules, and crew.toml's own [paths] protected."""
    return pr.config.protected


def pr_test_files(pr) -> list[str]:
    """Test files that the pull request itself added or changed."""
    return [p for p in pr.pr_all if matches(p, PROTECTED)]


def near_tests(pr, tree: Path, touched) -> list[str]:
    """Test files near a change, on which each fix is judged: those touched, those the pull
    request changed, and those named after a changed module; never a proof. At most NEAR_MOST."""

    def is_test(p):
        name = Path(p).name
        return name.endswith(".py") and (name.startswith("test_") or name[:-3].endswith("_test"))

    found = [p for p in [*touched, *pr.pr_all] if is_test(p)]
    modules = {Path(p).stem for p in [*touched, *pr.files] if p.endswith(".py")}
    named = {f"test_{m}.py" for m in modules} | {f"{m}_test.py" for m in modules}
    for path in sorted(tree.rglob("*.py")):
        if path.name in named and not any(
            part.startswith(".") for part in path.relative_to(tree).parts
        ):
            found.append(path.relative_to(tree).as_posix())
    found = [p for p in dict.fromkeys(found) if SAFE_PATH.fullmatch(p) and is_plain_file(tree, p)]
    known = pr.suite_files  # what the whole suite runs on head, once known
    found = [p for p in found if p in known] if known else found
    return [p for p in found if not CREW_TEST.search(p)][:NEAR_MOST]


# Near a limit: one warning, then a closing turn in which every tool is refused
PRICE = {"claude-opus-5-5": (4, 5, 0.20, 20), "claude-sonnet-5-5": (2, 2.5, 0.10, 10),  # a million: in, cache write, read, out
         "claude-haiku-5-5": (0.10, 0.125, 0.01, 0.50), "claude-fable-5-2": (8, 10, 0.20, 40)}


def price_weight(model: str) -> float:
    """A model's output price over Opus's, never under a quarter (see pipeline.room)."""
    return max(0.25, PRICE.get(model, PRICE["claude-opus-5-5"])[3] / PRICE["claude-opus-5-5"][3])


LAST_WORD = ("The limit for this step is reached. Make no more tool calls: give your answer now,"
             " with what you have found and checked so far.")
TIME_UP = ("The time for finding is up. Make no more tool calls: give your answer now, with what you have"
           " found and checked so far.")


def deny(reason):
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


def start_step(s, step, dollars):
    """A step's counts start afresh: tool calls, the warning, and what it has spent."""
    s.update(calls=0, warned=False, step_usd=0.0, dollar_limit=dollars, shells={},  # no command of an earlier call runs on
             turn_limit=None if step.endswith(":last") else s["turns"])


def list_price(model, u):
    """One API request's list price in dollars, from its token counts (both runtimes use this)."""
    size = sum(u.get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
    i, w, r, o = PRICE.get(model, PRICE["claude-opus-5-5"])
    paid = (u.get("input_tokens") or 0) * i + (u.get("cache_creation_input_tokens") or 0) * w
    paid += (u.get("cache_read_input_tokens") or 0) * r + (u.get("output_tokens") or 0) * o
    return paid * (5 if "haiku" in model and size > 100_000 else 1) / 1e6  # Haiku's step up


def count_request(s, u):
    """One API request's list price, added once to what the step has spent."""
    size = sum(u.get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
    if size != s.get("request"):  # a new request, not another block of the same one
        s["request"], s["step_usd"] = size, s["step_usd"] + list_price(s["model"], u)


def warning(s):
    """Once a step: at 80% of its dollars, or of its turns counted by tool calls."""
    if s.get("warned"):
        return ""
    s["calls"] += 1
    if s["dollar_limit"] and s["step_usd"] >= 0.8 * s["dollar_limit"]:
        s["warned"] = True
        return ("You have used most of the budget for this task. Finish what you are checking and give"
                " your answer soon, with what you have found.")
    if not s["turn_limit"] or s["calls"] < 0.8 * s["turn_limit"]:
        return ""
    s["warned"] = True
    return (f"You have made {s['calls']} tool calls of about {s['turn_limit']} for this task. Finish what"
            " you are checking and give your answer soon, with what you have found.")


def closing_settings(s, row):
    """The closing turn's settings: three requests, about two more like the step's (at least a fifth
    of its dollars), and every tool call refused."""
    most = s["dollars"]
    grant = min(most, max(most / 5, 4 * row["usd"] / max(row["turns"] or 1, 1)))

    async def refuse(call, tool_use_id, context):
        return deny("Not run: the limit for this step is reached. Make no more tool calls: give your"
                    " answer now with what you have found and checked so far.")

    names = "Bash|Read|Grep|Glob|Edit|Write|MultiEdit|NotebookEdit"
    hooks = {"PreToolUse": [HookMatcher(matcher=names, hooks=[refuse], on_failure="block")]}
    return {"hooks": hooks, "turns": 3, "dollars": round(grant, 4)}


# What each call may spend and costs, and how it ends
class Stopped(Exception):
    """A step ended with no answer: the cap, the clock or the SDK stopped it."""


TOOL_NAMES = "Bash|Read|Grep|Glob|Edit|Write|MultiEdit|NotebookEdit"


def find_time_up(pr) -> bool:
    """Finding may take 0.6 of the run's minutes: proving and fixing need theirs."""
    return time.monotonic() - pr.started > 0.6 * pr.minutes * 60


def grant(pr, step, s, find_share):
    """What this call may spend (its max_budget_usd), kept on s for the warning: at most its own
    limit, within what is left of the cap, which calls at once (pr.parallel) share. A finder's look
    keeps to finding's share of the cap and the clock; its proofs count, unstopped."""
    most, left = s["dollars"], pr.cap - pr.spent
    if getattr(pr, "era", 0):  # the clock is up: no paid call starts after it
        raise Stopped(f"the run's clock was up, before {step}")
    if left <= 0.01:
        raise Stopped(f"the cap of {pr.cap:.2f} dollars was reached, before {step}")
    if step.startswith("find") and ":prove" not in step and not step.endswith(":last"):
        if find_time_up(pr):
            raise Stopped(f"the time for finding was up, before {step}")
        left = min(left, find_share * pr.cap - sum(v for k, v in pr.steps.items() if k.startswith("find")))
        if left <= 0.01:
            raise Stopped(f"the {find_share:.0%} of the cap kept for finding was spent, before {step}")
        s["grant"] = min(most, left)  # the finder keeps its own most, not a share
    else:
        s["grant"] = most if most * pr.parallel <= left + 0.02 else min(most, left / pr.parallel)
    return s["grant"]


def cancelled() -> bool:
    """Whether the clock has cancelled the running task (and nothing has taken the cancel back)."""
    task = asyncio.current_task()
    return bool(task and task.cancelling())


async def meter(pr, step, s, stream):
    """Reads a query's stream to its result: each request's list price for the warning near the
    step's limit, then the call's cost in report.json and against the cap. A call that ends with no
    result still counts what its requests cost, and the step stops."""
    start_step(s, step, s["grant"])
    result, began = None, time.monotonic()
    try:
        async for m in stream:
            if type(m).__name__ == "AssistantMessage" and m.usage:
                count_request(s, m.usage)
            if type(m).__name__ == "ResultMessage":
                result = m
                break  # answered: never wait on a command left running behind
    except Exception as error:  # noqa: BLE001 - the SDK raises whatever reached it: the step ends, counted
        if cancelled():  # an error raised while the clock's cancel was on its way: still a cancel
            pr.spent += cut(pr, step, s, time.monotonic() - began, "cut by the clock before it answered")
            raise asyncio.CancelledError from error
        pr.log(f"{step}: {type(error).__name__}: {error}")
    except asyncio.CancelledError:  # cut by the clock: what its requests cost still counts
        pr.spent += cut(pr, step, s, time.monotonic() - began, "cut by the clock before it answered")
        raise
    finally:
        try:
            await stream.aclose()
        except Exception as error:
            if cancelled():  # a cancel stays a cancel, whatever closing the stream raised
                raise asyncio.CancelledError from error
            raise
    if result is None:
        pr.spent += cut(pr, step, s, time.monotonic() - began, "ended with an error before it answered")
        raise Stopped(f"{step} ended without a result")
    row = record(pr, step, s["model"], result, time.monotonic() - began, s.get("id"), s.get("step_usd") or 0.0)
    pr.spent += row["usd"]  # every dollar counts against the cap
    pr.steps[step] = pr.steps.get(step, 0.0) + row["usd"]
    s["id"] = result.session_id
    return result


def stopped_by_limits(result, step) -> bool:
    """Its turn or dollar limit stopped a step before it answered (a closing turn gets no other)."""
    return result.subtype in ("error_max_turns", "error_max_budget_usd") and not step.endswith(":last")


async def closing_turn(ask, pr, step, s, result):
    """The same session once more, every tool refused, to answer with what it has. A finder or the
    one session cut short stays marked incomplete: its review did not finish."""
    last = s | closing_settings(s, pr.rows[-1])
    answer = await ask(pr, f"{step}:last", LAST_WORD, last)
    s["id"] = last["id"]
    if step.startswith(("find", "one_session")):
        pr.incomplete.append(f"{step} ({result.subtype})")
    return answer


def stopped_note(result) -> str:
    """Why a call stopped, with the CLI's own words when it gave some (such as "Not logged in")."""
    if not (result.is_error or result.subtype != "success"):
        return ""
    said = shown(result.result, 160) if result.is_error and isinstance(result.result, str) and result.result else ""
    return f"{result.subtype}: {said}" if said else result.subtype


def record(pr, step, model, result, seconds, resume=None, listed=0.0) -> dict:
    """One call as a row of report.json's steps. A resumed session reports its running total, so
    this call's dollars are the difference (or, when that total went down, listed: its requests at
    list price); an error result costs money too."""
    usage = result.usage or {}
    keys = {"input": "input_tokens", "output": "output_tokens", "cache_read": "cache_read_input_tokens",
            "cache_write": "cache_creation_input_tokens"}
    usd = (result.total_cost_usd or 0.0) - (pr.session_usd.get(resume, 0.0) if resume else 0.0)
    usd = listed if usd < 0 else usd  # a closing turn that used up its turns can leave the total lower
    pr.session_usd[result.session_id] = result.total_cost_usd or 0.0
    row = {"name": step, "model": model, "seconds": round(seconds, 1), "turns": result.num_turns or 0, "usd": usd,
           "tokens": {k: usage.get(v) or 0 for k, v in keys.items()}, "is_error": bool(result.is_error),
           "note": stopped_note(result)}
    pr.rows.append(row)
    pr.log(f"{step}: {row['turns']} turns, {row['seconds']:.0f} s, {usd:.3f} dollars"
           + (f", stopped: {row['note']}" if result.is_error else ""))
    return row


def cut(pr, step, s, seconds, why):
    """A call that ended before it answered (why): its requests at list price, as a row; the dollars."""
    usd = round(s.get("step_usd") or 0.0, 6)
    pr.rows.append({"name": step, "model": s["model"], "seconds": round(seconds, 1), "turns": None, "usd": usd,
                    "tokens": {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}, "is_error": True,
                    "note": f"{why}; dollars at list price from its requests"})
    pr.steps[step] = pr.steps.get(step, 0.0) + usd
    pr.log(f"{step}: {why}, {usd:.3f} dollars counted")
    return usd


# The hook's plumbing: its answers, finding's time, the warning, and tool output as data
def allow(new_input):
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow",
                                   "updatedInput": new_input}}


def own_tmp(pr, s):
    """A session's own /tmp, made at its first command and kept from one command to the next."""
    if "tmp" not in s:
        s["tmp"] = session_tmp(pr)
    return s["tmp"]


SHORT_TIMEOUT = (f"Leave timeout out: every command here has a limit of {SHELL_SECONDS} seconds, and a"
                 " shorter one would end it before its output is checked. Run it again without timeout.")


SHELL_BUSY = ("A command in this session is still running, so this file tool did not run. Call it again"
              " when the command has finished.")


def shell_started(s, tool, tool_use_id, said):
    """A command the hook lets through is counted as running until its PostToolUse hook, or its
    PostToolUseFailure hook, says it ended. Returns said."""
    decision = (said.get("hookSpecificOutput") or {}).get("permissionDecision")
    if tool == "Bash" and decision != "deny":
        s.setdefault("shells", {})[tool_use_id] = time.monotonic()
    return said


def shell_ended(s):
    async def ended(call, tool_use_id, context):
        s.setdefault("shells", {}).pop(tool_use_id or call.get("tool_use_id"), None)
        return {}

    return ended


START_GRACE = 30.0  # seconds a command may take from its hook to its start, however busy the machine


async def shells_done(s, marks, most=20.0) -> bool:
    """Waits until none of the session's commands is running, so that a command already started
    cannot swap a checked file for a link before the file tool opens it. A live marker in marks
    (jailed()'s shell writes it outside the jail, and removes it when the jail has ended) always
    counts; so does a command from its hook until its post hook, for START_GRACE seconds, in case
    it has not started yet. One that never started blocks no longer than that. False if one still
    runs after most seconds."""
    shells, waited = s.setdefault("shells", {}), 0.0
    while True:
        now = time.monotonic()
        for gone in [k for k, at in shells.items() if now - at > SHELL_SECONDS + 10]:
            shells.pop(gone)  # older than any command can run
        if not running(marks) and not [k for k, at in shells.items() if now - at < START_GRACE]:
            return True
        if waited >= most:
            return False
        await asyncio.sleep(0.05)
        waited += 0.05


def running(marks) -> bool:
    """Whether a command of this session is running: a marker younger than any command can run."""
    now = time.time()
    for marker in Path(marks or "/nonexistent").glob("[0-9]*"):  # markers, not cmd-*.sh scripts
        try:
            if marker.is_file() and now - marker.stat().st_mtime < SHELL_SECONDS + 10:
                return True
        except OSError:  # it went between the listing and the look: that command ended
            continue
    return False


def within_limits(pr, s, said, warn):
    """Past finding's share of the clock a finder's tool calls are refused; once a step, near its
    turn or dollar limit, a note beside the tool's result asks it to answer soon."""
    if s.get("finding") and find_time_up(pr):
        return deny(TIME_UP)
    if note := warning(s) if warn else "":
        said = {"hookSpecificOutput": (said.get("hookSpecificOutput") or {"hookEventName": "PreToolUse"})
                | {"additionalContext": note}}
    return said


def as_data_hook(shell_most):
    """After each tool call: its output reaches the model with any system-reminder tag made inert,
    and a finder's shell output cut to shell_most characters."""

    async def after(call, tool_use_id, context):
        said = call.get("tool_response")
        made = inert(said)
        made = cut_shell(made, shell_most) if shell_most and call.get("tool_name") == "Bash" else made
        return {} if made == said else {"hookSpecificOutput": {"hookEventName": "PostToolUse", "updatedToolOutput": made}}

    return after
