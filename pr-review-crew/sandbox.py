"""The jail every command runs in, what a tool call may read or edit, the project's test runs, and the
warning and the closing turn near a step's limits. No model is called here.
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import contextvars
import errno
import functools
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from decimal import Decimal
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
    none. Letter case is ignored, as on a Mac, and a line feed in a name is a character like any other."""
    table = {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*", "?": "[^/]"}
    for glob in globs:
        parts = re.split(r"(\*\*/|\*\*|\*|\?)", glob)
        if re.fullmatch("".join(table.get(p, re.escape(p)) for p in parts), path, re.I | re.S):  # S: a name with a line feed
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


def stays_below(root: Path, given: str, most: int = 40) -> bool:
    """Whether a path as a tool or a link gives it stays inside root all the way, walked part by part with
    lstat as the kernel would. An absolute path must begin, as written, with root or root's real path. No
    step may climb out, no link's text may lead out, at most most links, and no error but a missing part
    (the rest, then, must be plain names)."""
    real = Path(os.path.realpath(root))
    forms = (real, Path(root))  # root by its real path, and as given

    def below(path):  # path's parts under root, when it is written as starting there
        base = next((b for b in forms if path.is_relative_to(b)), None)
        return None if base is None else list(path.relative_to(base).parts)

    path = Path(given)
    todo = below(path) if path.is_absolute() else list(path.parts)
    if todo is None:
        return False
    here, links = [], 0
    while todo:
        part = todo.pop(0)
        if part in ("", "."):
            continue
        if part == "..":
            if not here:
                return False
            here.pop()
            continue
        try:
            mode = os.lstat(real.joinpath(*here, part)).st_mode
        except FileNotFoundError:
            return ".." not in todo
        except OSError:
            return False
        if not stat.S_ISLNK(mode):
            here.append(part)
            continue
        links += 1
        text = Path(os.readlink(real.joinpath(*here, part)))
        if links > most:
            return False
        if text.is_absolute():
            here, rest = [], below(text)
            if rest is None:
                return False
            todo[:0] = rest
        else:
            todo[:0] = list(text.parts)
    return True


def no_link_below(root: Path, path: Path) -> bool:
    """Whether no part of path below root is a link, each part looked at with lstat (resolve() can hand
    back a path that still goes through links). An error, such as a name too long, is a no."""
    try:
        here = root
        for part in path.relative_to(root).parts:
            here = here / part
            try:
                if stat.S_ISLNK(os.lstat(here).st_mode):
                    return False
            except FileNotFoundError:
                return True  # nothing from here on exists, so nothing is a link
        return True
    except (OSError, ValueError):
        return False


def inside(root: Path, rel: str) -> Path:
    """rel under root, links followed; refused outside root or in .git, and refused when the result is
    still a link or resolves again to another path (a loop of links, which some Pythons leave
    unresolved)."""
    base = root.resolve()
    try:
        target = (base / rel).resolve()
        ok = target.is_relative_to(base) and ".git" not in target.relative_to(base).parts
        ok = ok and not target.is_symlink() and target.resolve() == target and no_link_below(base, target)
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
    try:  # the longest part that exists, resolved strictly; the rest only plain names
        here, parts = Path(cwd).resolve(strict=True), (Path(cwd) / path).parts
        n = len(parts)
        while n > 1 and not os.path.lexists(Path(*parts[:n])):
            n -= 1
        if any(p in ("..", ".", "") for p in parts[n:]):
            return None
        target = Path(*parts[:n]).resolve(strict=True).joinpath(*parts[n:])
        fine = no_link_below(here, target) and stays_below(Path(cwd), path)  # the path as given, too
        return target.relative_to(here).as_posix() if fine else None
    except (ValueError, OSError, RuntimeError):  # RuntimeError: a loop of links, on some Pythons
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


# What Claude Code runs from a folder's .claude with the crew's options (setting_sources=[]): its scheduled
# tasks. It reads the settings files there too, but acts on none of them.
CLI_RUNS = (".claude/scheduled_tasks.json", ".claude/loop.md")


def clear_for_cli(root: Path, keep=()) -> list[str]:
    """What the CLI would act on in a folder where it starts or resumes, taken out: .git, a .claude
    that is a link or a file, and the scheduled tasks in .claude. The pull request's files or a
    command run there could have put them in, and the CLI runs on this machine, outside the jail.
    A link is removed, never followed. keep: names the session's own work needs (see solo)."""
    gone = []
    for rel in (".git", ".claude", *CLI_RUNS):
        found = root / rel
        if rel in keep or not os.path.lexists(found) or (rel == ".claude" and found.is_dir() and not found.is_symlink()):
            continue
        remove(found)
        gone.append(rel)
    return gone


def remove(path: Path) -> None:
    """A file, link or folder taken out, even one that a command made read-only or unreadable; a
    link is removed, never followed."""
    todo = [path.parent, *([path] if path.is_dir() and not path.is_symlink() else [])]
    while todo:
        folder = todo.pop()
        if not os.access(folder, os.R_OK | os.W_OK | os.X_OK):
            os.chmod(folder, stat.S_IMODE(folder.stat().st_mode) | stat.S_IRWXU)
        if folder != path.parent:
            todo += [Path(e.path) for e in os.scandir(folder) if e.is_dir(follow_symlinks=False)]
    shutil.rmtree(path) if path.is_dir() and not path.is_symlink() else path.unlink()


@functools.cache
def no_files() -> Path:
    """An empty folder outside every jail, where a session with no tools starts."""
    path = private() / "no-files"
    path.mkdir()
    return path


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


def absolute_path(path: str) -> str:
    """A PATH with only its absolute folders: a relative one names a folder where the program runs."""
    return os.pathsep.join(p for p in path.split(os.pathsep) if os.path.isabs(p)) or "/usr/bin:/bin"  # never empty: that means here


def scrubbed_env(home: Path) -> dict[str, str]:
    """The environment for the project's code, tests and agent shells: no key, a throwaway home."""
    env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL") if k in os.environ}
    env["PATH"] = absolute_path(env.get("PATH", ""))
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
    """A folder only this process uses, outside every jail, with a name no one can guess. A session's jails
    mount its home from here, under the session's /tmp; they run one at a time, and each mount point there
    is cleared and checked first (clear_mount_points, plain_mount_points)."""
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


def env_entries(root: Path, leave=lambda here, names: False, most=20_000) -> list[os.DirEntry]:
    """Every .env* entry under root that is not a folder, by a bounded walk that skips the folders named in
    SKIP_DIRS, a Python's site-packages and each folder leave(its path, its names) is true for, and follows no
    link."""
    found, todo = [], [root]
    while todo and most > 0:
        most -= 1
        here = todo.pop()
        try:
            entries = list(os.scandir(here))
        except OSError:
            continue
        if leave(here, {e.name for e in entries}):
            continue
        skip = SKIP_DIRS | ({"site-packages"} if here.name == "Lib" or here.name.startswith("python") else set())
        for e in entries:
            if e.is_dir(follow_symlinks=False):
                todo += [Path(e.path)] if e.name not in skip else []
            elif e.name.startswith(".env"):
                found.append(e)
    return found


@functools.lru_cache(maxsize=8)  # once a run: the repository and the app folder do not change
def env_files(root: Path) -> frozenset[Path]:
    """Every plain .env* file under root (env_entries): files that may hold a key, blanked in the jail."""
    return frozenset(Path(e.path).resolve() for e in env_entries(root) if e.is_file(follow_symlinks=False))


def links_below(pr) -> tuple[Path, ...]:
    """The .env* links anywhere below the repository and the app's folder, found once a run and kept on pr.
    None is taken from a repository further down, such as a submodule, nor from this run's output folder or an
    earlier run's work folder, because a pull request's code could have made it. A work folder is known by the
    three copies repo.start makes in it before any of that code runs."""
    if getattr(pr, "env_below", None) is not None:
        return pr.env_below
    app, top = Path(__file__).resolve().parent, Path(pr.repo).resolve() if getattr(pr, "repo", None) else None
    out = Path(pr.out).resolve() if getattr(pr, "out", None) else None

    def leave(here, names) -> bool:
        if here in (out, app, top):
            return here == out
        return ".git" in names or here.name == "work" and {"head", "base", "hunter"} <= names

    found = [e for root in (top, app) if root for e in env_entries(root, leave)]
    kept = tuple(sorted({Path(e.path) for e in found if e.is_symlink()}))
    with contextlib.suppress(AttributeError):
        pr.env_below = kept
    return kept


def links_on_the_way(path: Path, most: int = 40) -> list[Path]:
    """Every link met on the way from path to its final file, the file's own and any folder's, in the
    order they are met, each at its place on disk (its folder resolved). OSError on a loop."""
    todo, here, met = list(Path(os.path.abspath(path)).parts[1:]), Path("/"), []
    while todo:
        part = todo.pop(0)
        if part == "..":
            here = here.parent
            continue
        step = here / part
        if not step.is_symlink():
            here = step
            continue
        if len(met) >= most:
            raise OSError(40, "too many links", str(path))
        met.append(step)
        target = Path(os.readlink(step))
        here, todo = (Path("/"), [*target.parts[1:], *todo]) if target.is_absolute() else (here, [*target.parts, *todo])
    return met


def committed_link(pr, path: Path, sides=None) -> bool:
    """Whether the pull request brought a link on the way from path to its final file (the file's own or a
    folder's), as brought says. A link that leads to no file or to one named as a key file does not count, and
    neither does any case git cannot settle. repo.start stops the run when this holds for a .env link
    (check_env_links)."""
    top = Path(pr.repo).resolve() if getattr(pr, "repo", None) else None
    try:
        end = path.resolve().name  # a file named as a key file is blanked wherever the link leads
        if not top or not path.is_file() or end.startswith(".env") or end.endswith(".env"):  # nothing to blank
            return False
        met = [link.relative_to(top) for link in links_on_the_way(path) if link.is_relative_to(top)]
    except (OSError, RuntimeError, ValueError):
        return False  # the way cannot be walked: git cannot say
    return bool(met) and brought(met, *(sides() if sides else git_sides(pr))) is True


def ask_git(top: Path, *args: str, given: bytes = b"") -> bytes | None:
    """What git prints in the repository at top, or None when it fails. It fetches no missing object."""
    from repo import git_env  # noqa: PLC0415 - repo imports this module

    got = subprocess.run(["git", *GIT_SAFETY, "-C", str(top), *args], input=given,  # noqa: S603, S607
                         capture_output=True, env=git_env() | {"GIT_NO_LAZY_FETCH": "1"}, check=False)
    return got.stdout if got.returncode == 0 else None


def git_links(top: Path, commit: str = "") -> dict[bytes, tuple[bytes, bytes]] | None:
    """{path: (mode, object id)} for every link and submodule in commit, or in the index when commit is empty.
    None when git fails."""
    rows = ask_git(top, *(["ls-tree", "-r", "-z", commit] if commit else ["ls-files", "-z", "--stage"]))
    if rows is None:
        return None
    found = {}
    for row in rows.split(b"\0"):
        if row.startswith((b"120000 ", b"160000 ")):
            facts, _, name = row.partition(b"\t")
            found.setdefault(name, (facts.split()[0], facts.split()[2 if commit else 1]))
    return found


def blobs(top: Path, ids) -> dict[bytes, bytes]:
    """{id: content} for each of the ids that is a blob on disk."""
    said, found, at = ask_git(top, "cat-file", "--batch", given=b"".join(i + b"\n" for i in ids)), {}, 0
    if said is None:  # one object can fail the whole call, so each is asked for alone
        return {k: v for i in ids for k, v in blobs(top, [i]).items()} if len(ids) > 1 else {}
    while at < len(said):
        end = said.index(b"\n", at)
        facts, at = said[at:end].split(), end + 1
        if len(facts) == 3:  # id, type and size, then the content; a missing object has none
            if facts[1] == b"blob":
                found[facts[0]] = said[at : at + int(facts[2])]
            at += int(facts[2]) + 1
    return found


commit_links = functools.lru_cache(maxsize=8)(git_links)  # for a full commit id, whose links never change


def git_sides(pr) -> tuple[list, list]:
    """The git_links of the index and head, where the pull request's links are, and those of base's tip and the
    merge base, where the team's are."""
    from repo import checked_ref  # noqa: PLC0415 - repo imports this module

    top = Path(pr.repo).resolve()

    def commit(ref) -> str:
        try:
            return (ask_git(top, "rev-parse", "--verify", "-q", checked_ref(ref or "") + "^{commit}") or b"").decode().strip()
        except ValueError:
            return ""

    head, tip = commit(getattr(pr, "head", "")), commit(getattr(pr, "base", ""))
    fork = (ask_git(top, "merge-base", tip, head) or b"").decode().strip() if tip and head else ""
    return ([git_links(top), *(commit_links(top, c) for c in [head] if c)],
            [commit_links(top, c) for c in dict.fromkeys([tip, fork]) if c])


def brought(met, theirs, team) -> bool | None:
    """Whether the pull request brought one of the links met, given by their paths in the repository: the index
    or head holds a link at that path, or a submodule above it, and neither base's tip nor the merge base has
    that entry (theirs and team: git_sides). What the link on disk says does not count: git cuts a link's text
    at a null byte. None when the index or head holds such an entry and base cannot be read."""
    unsure = False
    for path in met:
        for spot in (path, *list(path.parents)[:-1]):  # a submodule's own links are not in this index
            name, mode = os.fsencode(spot), b"120000" if spot == path else b"160000"
            for e in {t[name] for t in theirs if t and name in t}:
                if e[0] != mode:
                    continue
                if team and None not in team and all(t.get(name) != e for t in team):
                    return True
                unsure |= not team or None in team
    return None if unsure else False


def team_env_places(pr) -> tuple[Path, ...]:
    """Where the .env links at base's tip and at the merge base lead, in any folder, as places in the
    repository's folder on disk, so that a pull request that deletes or respells the team's link still leaves
    the file there blanked. Worked out once a run and kept on pr."""
    if getattr(pr, "team_env", None) is not None:
        return pr.team_env
    found, top = set(), Path(pr.repo).resolve() if getattr(pr, "repo", None) else None
    links = {(name, e) for side in (git_sides(pr)[1] if top else []) for name, (mode, e) in (side or {}).items()
             if mode == b"120000" and os.path.basename(name).startswith(b".env")}
    targets = blobs(top, sorted({e for _, e in links})) if links else {}
    for name, e in links:
        if target := targets.get(e):
            folder, to = Path(os.fsdecode(name)).parent, Path(os.fsdecode(target))
            while folder.name and to.parts[:1] == ("..",):  # the pull request may have deleted the link's folder
                folder, to = folder.parent, Path(*to.parts[1:])
            found.add(top / folder / to)
    kept = tuple(sorted(found))
    try:
        pr.team_env = kept
    except AttributeError:
        pass
    return kept


def env_file(path: Path) -> Path | None:
    """The file a .env entry is or leads to, or None when it leads to no file or cannot be looked at."""
    try:
        return path.resolve() if path.is_file() else None
    except (OSError, RuntimeError, ValueError):  # a name too long, no permission, a loop, a null byte
        return None


def env_dirs(pr) -> list[Path]:
    """The folders whose .env entries are looked at again for each command: the app's folder, the current
    folder and the repository's, and all their parents."""
    roots = (Path(__file__).resolve().parent, Path.cwd(), *([Path(pr.repo).resolve()] if getattr(pr, "repo", None) else []))
    return sorted({d for r in roots for d in (r, *r.parents)})


def env_links(pr) -> list[Path]:
    """The .env links in env_dirs, those links_below gives and the places team_env_places gives."""
    now = (k for d in env_dirs(pr) for k in d.glob(".env*") if k.is_symlink())
    return list(dict.fromkeys([*now, *links_below(pr), *team_env_places(pr)]))


def in_out(pr, path: Path) -> bool:
    """Whether path is in the run's output folder, whose files are the crew's copies of the pull request."""
    out = getattr(pr, "out", None)
    return bool(out) and path.is_relative_to(Path(out).resolve())


def followed_again(pr, place: Path, sides=None) -> bool:
    """Whether the jail may follow the .env link at place again for each command, as before the run started:
    nothing on its way is in the output folder, and every link on its way in the repository that the index or
    head holds, base holds the same (the user's own links or the team's). The pull request cannot steer those.
    What git says is kept on pr for the place and the links on its way in the repository with their targets,
    so that git runs again only when one of those changes. sides: git_sides, asked once for many places."""
    top = Path(pr.repo).resolve() if getattr(pr, "repo", None) else None
    try:
        met, final = links_on_the_way(place), place.resolve()
        inside = [link.relative_to(top) for link in met if top and link.is_relative_to(top)]
        key = (place, tuple((rel, os.readlink(top / rel)) for rel in inside))
    except (OSError, RuntimeError, ValueError):  # a loop, a null byte: the way cannot be walked
        return False
    if any(in_out(pr, p) for p in (*met, final)):
        return False
    if not inside:
        return True
    verdicts = getattr(pr, "env_verdicts", None)
    if verdicts is None:
        verdicts = {}
        with contextlib.suppress(AttributeError):
            pr.env_verdicts = verdicts
    if key not in verdicts:
        verdicts[key] = brought(inside, *(sides() if sides else git_sides(pr))) is False
    return verdicts[key]


def env_split(pr) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
    """(pinned, followed): the env_links split once, before any of the pull request's code runs (repo.start;
    another caller at its first isolated call), and kept on pr, so that later calls run no git. The links
    followed_again gives are followed again for each command. For the rest, the files they lead to are pinned,
    and the jail blanks those without following a link again, so that a link that leads to no file at the start
    cannot be made to lead to a shell later. Nothing in the output folder is pinned."""
    if getattr(pr, "env_pinned", None) is not None:
        return pr.env_pinned, getattr(pr, "env_followed", None) or ()
    followed, kept, first, sides = [], set(), {}, functools.cache(lambda: git_sides(pr))
    for p in env_links(pr):
        first[p] = env_file(p)
        if followed_again(pr, p, sides):
            followed.append(p)
        elif (f := first[p]) and not in_out(pr, f):
            kept.add(f)
    split = tuple(sorted(kept)), tuple(followed)
    try:
        pr.env_pinned, pr.env_followed, pr.env_first = *split, first
    except AttributeError:
        pass
    return split


def env_keys(pr) -> set[Path]:
    """The files the .env links lead to now, for one jail. The links are looked at again: where followed_again
    says yes, the file the link leads to now, outside the output folder; where it says no, the file it led to at
    the start, pinned. A pinned file is blanked only while it is still a plain file at its place (one that went
    or became a link is left out, so the jail still starts)."""
    pinned, followed = env_split(pr)
    first = getattr(pr, "env_first", None) or {}
    now, held, sides = set(), set(pinned), functools.cache(lambda: git_sides(pr))
    for p in dict.fromkeys([*followed, *env_links(pr)]):
        if followed_again(pr, p, sides):
            if (f := env_file(p)) and not in_out(pr, f):
                now.add(f)
        elif (f := first.get(p)) and not in_out(pr, f):
            held.add(f)
    for f in held:
        with contextlib.suppress(OSError, ValueError):
            if os.path.realpath(f) == str(f) and f.is_file():
                now.add(f)
    return now


def harmless_in_checkout(top: Path, place: Path, paths) -> bool:
    """Whether place leads to a file in the repository's own checkout that git tracks as a regular file (paths:
    git_paths), and that neither the app's folder nor the running Python holds from inside that checkout. The
    jail's commands run on copies elsewhere, so blanking that file breaks none of them. An untracked file, such
    as one in a virtual environment or node_modules, is not harmless: the jail's tests may load it."""
    final = env_file(place)
    if not final or not final.is_relative_to(top):
        return False
    users = {Path(__file__).resolve().parent, Path(sys.prefix).resolve(), Path(sys.executable).absolute().parent,
             Path(sys.executable).resolve().parent}
    if any(u.is_relative_to(top) and final.is_relative_to(u) for u in users):
        return False
    return os.fsencode(final.relative_to(top)) in paths()


def git_paths(pr, top: Path) -> set[bytes]:
    """The regular files git tracks at head or in the index."""
    from repo import checked_ref  # noqa: PLC0415 - repo imports this module

    rows = ask_git(top, "ls-files", "-z", "--stage") or b""
    with contextlib.suppress(ValueError):
        rows += ask_git(top, "ls-tree", "-r", "-z", checked_ref(getattr(pr, "head", "") or "")) or b""
    return {row.partition(b"\t")[2] for row in rows.split(b"\0") if row.startswith((b"100644 ", b"100755 "))}


def check_env_links(pr) -> None:
    """Stop before any model call when one of the env_links goes through a link the pull request brought to a
    file not named as a key file, unless harmless_in_checkout. The jail blanks that file, and if it is a shell
    or a test's module, every command fails and the run could read as clean. Splits the links first (env_split).
    With the sandbox off it does nothing."""
    if not pr.sandbox:  # no jail, so nothing is blanked
        return
    top = Path(pr.repo).resolve() if getattr(pr, "repo", None) else None
    env_split(pr)
    if not top:
        return
    sides, paths = functools.cache(lambda: git_sides(pr)), functools.cache(lambda: git_paths(pr, top))
    for place in env_links(pr):
        if committed_link(pr, place, sides) and not harmless_in_checkout(top, place, paths):
            name = os.fsdecode(place.relative_to(top)) if place.is_relative_to(top) else place.name
            raise RuntimeError(f"This pull request brings a link that makes {shown(name, 80)} lead to a file not named as a key"
                               " file. The review stops before any model call, so that a person can look at that link first.")


def isolated(pr, argv, workdir: Path, writable=(), readable=(), own=None, tmp=None, home=None, info_fd=None) -> list[str]:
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
    roots = (Path(__file__).resolve().parent, *([Path(pr.repo).resolve()] if getattr(pr, "repo", None) else []))
    keys = {f for d in env_dirs(pr) for k in d.glob(".env*") if not k.is_symlink() and (f := env_file(k))}  # may hold the key
    keys |= env_keys(pr)  # where the .env links and the team's lead (env_split)
    keys |= {k for r in roots for k in env_files(r)}  # and any further down
    git = Path(getattr(pr, "repo", None) or "/nonexistent") / ".git"  # a CI token can sit in its config
    keys |= {git.resolve()} if git.is_file() else set()
    hide = [a for k in sorted(keys) for a in ("--ro-bind", str(empty), str(k))]
    cli = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    mine = Path.home().resolve()  # ~/.netrc, ~/.ssh, a CLI's tokens: hidden, unless home is /
    hidden = sorted({p.resolve() for p in (cli, git, *HIDDEN, *([mine] if mine != Path("/") else [])) if p.is_dir()})
    pythons = {
        p
        for p in (sys.prefix, sys.base_prefix, os.path.realpath(sys.prefix), os.path.realpath(sys.base_prefix))
        if any(Path(p).resolve().is_relative_to(h) for h in (Path("/tmp"), *hidden))  # noqa: S108
    }
    browsers = [b for b in [os.environ.get("PLAYWRIGHT_BROWSERS_PATH"), *map(str, PLAYWRIGHT)] if b and Path(b).is_dir()]
    tools = [t for t in os.environ.get("PATH", "").split(os.pathsep) if os.path.isabs(t) and Path(t).is_dir()]  # ~/.local/bin
    pythons |= {b for b in [*browsers[:1], *tools] if any(Path(b).resolve().is_relative_to(h) for h in hidden)
                and not any(h.is_relative_to(Path(b).resolve()) for h in hidden)}  # never a hidden folder's parent
    binds = [a for p in sorted(pythons) for a in ("--ro-bind", p, p)]
    if own and not (own / "tree").is_dir():  # a session that shares workdir writes to its copy
        fresh_copy(workdir, own / "tree")
    binds += ["--bind", str(own / "tree" if own else workdir), str(workdir)]
    repository = getattr(pr, "repository", None)  # the one session's .git, kept outside its folder
    if repository and plain_below(Path(pr.work_dir), workdir) is not None:
        binds += ["--bind", str(repository), str(Path(pr.work_dir) / ".git")]  # shown where it commits
    home = home or pr.home
    binds += ["--bind", str(home), str(home), *hide]
    binds += [a for p in writable for a in ("--bind", str(p), str(p))]
    inner = []  # read-only folders inside the writable copy: .crew/base
    for p in pr.read_only:
        rel = plain_below(workdir, p)
        seen = own / "tree" / rel if own and rel is not None else p  # where the jail finds it
        if rel is not None and p.is_dir() and plain_below(own / "tree" if own else workdir, seen) is not None:
            inner.append(p)
    base = getattr(pr, "base_dir", None)  # what .crew/base copies, in a folder no jail writes
    binds += [a for p in readable for a in ("--ro-bind", str(p), str(p))]
    binds += [a for p in inner for a in ("--ro-bind", str(base if base and Path(base).is_dir() else p), str(p))]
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
    info = ["--info-fd", str(info_fd)] if info_fd is not None else []  # where bubblewrap names the jail's first process
    # a caller that is not root needs no cover: process 1 is not dumpable, so its jail cannot write that
    # file, and a file mounted over in /proc keeps a test in the jail from mounting a /proc of its own
    root = os.geteuid() == 0
    group = ["--ro-bind", "/proc/self/autogroup", "/proc/1/autogroup"] if root and os.path.exists("/proc/self/autogroup") else []
    jail = [bwrap, *info, *jail, "--as-pid-1", "--unshare-net", *runs, *first, *binds, *last, *group]
    writes = {Path(workdir): own / "tree" if own else Path(workdir), Path(home): Path(home)}
    writes |= {Path("/tmp"): Path(tmp)} if tmp else {}  # noqa: S108
    plain_mount_points(jail, writes | {Path(p): Path(p) for p in writable})
    return [*jail, "--chdir", str(workdir), "--", os.path.realpath(sys.executable), "-I", "-S", "-c", FIRST_PROCESS, *argv]


# The jail's first process, ours rather than bubblewrap's: it makes itself one that nothing in the jail
# may trace or write into (not dumpable), runs argv, and exits with its code. The kernel then ends every
# other process of the jail, so none outlives the command, however the command ends. Python runs it with
# -I -S, so no module, setting or variable of the pull request's is loaded first. The command gets back
# the signals Python ignores, so a closed pipe still ends it. The command runs in a session of its own, and
# on x86_64 and aarch64 a call filter refuses any call that would change process 1's scheduling, CPUs or
# limits, any priority call on a group or a user (renice -g), and the keyring's calls, so that nothing in
# the jail can keep process 1 from ending when it is killed (for a root caller isolated also makes its
# /proc/1/autogroup read-only). It refuses every call of another ABI too, so 32-bit programs do not
# run in the jail on x86_64. Elsewhere JAIL_BOUND still holds.
FIRST_PROCESS = """import ctypes, os, signal, struct, sys
if ctypes.CDLL(None).prctl(4, 0, 0, 0, 0) != 0:
    sys.exit("the jail's first process could not make itself not dumpable")
signal.signal(signal.SIGINT, signal.SIG_DFL)
child = os.fork()
if child == 0:
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    signal.signal(signal.SIGXFSZ, signal.SIG_DFL)
    os.setsid()  # a scheduling group of its own, apart from this process
    calls = {"x86_64": (0xC000003E, 141, 251, (142, 144, 203, 302, 314), (248, 249, 250)),
             "aarch64": (0xC00000B7, 140, 30, (118, 119, 122, 261, 274), (217, 218, 219))}.get(os.uname().machine)
    if calls:  # no call may change the scheduling, CPUs or limits of process 1, nor touch the shared keyring
        arch, setpriority, ioprio_set, on_a_pid, keyring = calls
        op = lambda code, k, yes=0, no=0: struct.pack("HBBI", code, yes, no, k)
        load, equal, has, stop, go = 0x20, 0x15, 0x45, 0x00050001, 0x7FFF0000
        prog = [op(load, 4), op(equal, arch, 1, 0), op(0x06, stop), op(load, 0)]
        prog += [op(has, 0x40000000, 0, 1), op(0x06, stop)] if arch == 0xC000003E else []  # x32
        for nr in on_a_pid:  # refused when its first argument is process 1
            prog += [op(equal, nr, 0, 4), op(load, 16), op(equal, 1, 0, 1), op(0x06, stop), op(0x06, go)]
        for nr, one in ((setpriority, 0), (ioprio_set, 1)):  # one process, never process 1 or a group or user
            prog += [op(equal, nr, 0, 6), op(load, 16), op(equal, one, 0, 2), op(load, 24), op(equal, 1, 0, 1),
                     op(0x06, stop), op(0x06, go)]
        prog += [a for nr in keyring for a in (op(equal, nr, 0, 1), op(0x06, stop))] + [op(0x06, go)]
        code = ctypes.create_string_buffer(b"".join(prog))
        libc = ctypes.CDLL(None)
        if libc.prctl(38, 1, 0, 0, 0) != 0 or libc.prctl(22, 2, struct.pack("HxxxxxxQ", len(prog), ctypes.addressof(code)), 0, 0) != 0:
            print("the jail could not set its call filter (seccomp), so no command runs", file=sys.stderr)
            os._exit(126)
    try:
        os.execvp(sys.argv[1], sys.argv[1:])
    except OSError as error:
        print(f"{sys.argv[1]}: {error.strerror}", file=sys.stderr)
        os._exit(127)
while True:
    pid, status = os.wait()
    if pid == child:
        code = os.waitstatus_to_exitcode(status)
        os._exit(code if code >= 0 else 128 - code)
"""


JAIL_BOUND = 10.0  # seconds a jail may take to end once its command's shell is gone; then the step stops
JAIL_START = 5.0  # seconds from the making of a jail's file within which bubblewrap may still name the jail


ENDED: set[tuple] = set()  # the jail files, as read, whose jail this process has seen ended


def ended(seen: tuple) -> None:
    """None, once seen is remembered in ENDED."""
    ENDED.add(seen)


def jail_alive(info: Path) -> tuple[int, bool] | None:
    """(process id, sure it is that process) of a jail's first process while it has not ended, from
    the file bubblewrap's --info-fd wrote; None once it has surely ended, or when bubblewrap named none
    (no jail ran, and the command's shell still counts). The jail ends with that process and only then.
    What cannot be checked counts as running. A jail once seen ended stays ended (ENDED), so that its
    process id and namespace number, given out again later, are never taken for it."""
    try:
        text, got = info.read_text(), info.stat()
        facts = json.loads(text)
        pid = int(facts["child-pid"])
    except (OSError, ValueError, KeyError, TypeError):
        return None  # not written whole yet, or not readable: never remembered
    seen = (str(info), got.st_dev, got.st_ino, got.st_mtime_ns, text)
    if seen in ENDED:
        return None
    try:
        after = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[1].split()  # bytes: any name
    except FileNotFoundError:
        return ended(seen)
    except OSError:
        return pid, False
    if after[0] in (b"Z", b"X"):
        return ended(seen)
    try:  # the same process id in another namespace is another process
        if os.readlink(f"/proc/{pid}/ns/pid") == f"pid:[{int(facts['pid-namespace'])}]":
            return pid, True
        return ended(seen)
    except FileNotFoundError:
        return ended(seen)
    except (OSError, ValueError, KeyError, TypeError):  # not ours to read (it is not dumpable), or no namespace
        try:  # named: its start time, against when bubblewrap named it
            boot = next(int(x.split()[1]) for x in Path("/proc/stat").read_text().splitlines() if x.startswith("btime"))
            late = boot + int(after[19]) / os.sysconf("SC_CLK_TCK") - info.stat().st_mtime
        except (OSError, ValueError, StopIteration):
            return pid, False
        if late > 5:  # it started after bubblewrap named the jail's first process: another process
            return None
        return pid, late > -5


async def own_thread(fn, *args):
    """fn(*args) in a thread of its own, never in asyncio's default pool: test runs can fill that, and
    what ends them must not wait behind them."""
    loop, done = asyncio.get_running_loop(), None
    done = loop.create_future()

    def settle(how, value):
        if not done.done():
            getattr(done, how)(value)

    def go():
        try:
            how, value = "set_result", fn(*args)
        except BaseException as error:  # noqa: BLE001 - given to the caller
            how, value = "set_exception", error
        with contextlib.suppress(RuntimeError):  # the loop has closed
            loop.call_soon_threadsafe(settle, how, value)

    threading.Thread(target=go, daemon=True).start()
    return await done


def jail_starting(info: Path) -> bool:
    """Whether bubblewrap may still name a jail in this file: it names none yet, and the file is new."""
    try:
        text, age = info.read_text(), time.time() - info.stat().st_mtime
    except OSError:
        return False
    try:
        if "child-pid" in json.loads(text):
            return False
    except (ValueError, TypeError):  # not written whole yet
        pass
    return age < JAIL_START


def kill_jail(first: int, most: int = 4096) -> None:
    """One pass at a jail that outlives its command: its first process gets its scheduling and CPUs back
    and is killed, and so is every process below it. Code in the jail can keep the CPUs from the first
    process with many busy processes, so that its kill waits; they are killed too. Every process of the
    jail is below the first one, which takes in the orphans. Each is killed through a pidfd, and only
    while its parent is one of the jail's, so a process id that was reused is never killed."""

    def children(pid):
        found = []
        with contextlib.suppress(OSError, ValueError):  # the process can go meanwhile
            for kids in Path("/proc").glob(f"{pid}/task/*/children"):
                with contextlib.suppress(OSError, ValueError):
                    found += [int(k) for k in kids.read_text().split()]
        return found

    with contextlib.suppress(OSError):
        os.sched_setscheduler(first, os.SCHED_OTHER, os.sched_param(0))
    with contextlib.suppress(OSError):
        os.sched_setaffinity(first, os.sched_getaffinity(0))
    def kill(pid, parents):  # (killed, its children): killed only while its parent is one of parents
        try:
            fd = os.pidfd_open(pid)
        except OSError:
            return False, []
        try:
            if int(Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[1].split()[1]) not in parents:
                return False, []
            kids = children(pid)
            signal.pidfd_send_signal(fd, signal.SIGKILL)
            return True, kids
        except (OSError, ValueError, IndexError):
            return False, []
        finally:
            os.close(fd)

    todo, jail = children(first), {first}
    with contextlib.suppress(OSError):
        os.kill(first, signal.SIGKILL)  # at once: in its pid namespace, its end ends every other process
    if not (hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal")):
        return  # no pidfds on this Python: the first process alone, never a process id that was reused
    while todo and len(jail) < most:  # processes that fork as they are found cannot keep a pass going
        pid = todo.pop()
        if pid not in jail:
            killed, kids = kill(pid, jail)
            if killed:
                jail.add(pid)
                todo += kids


def end_jails(infos, bound: float | None = None) -> bool:
    """Ends the jails that outlive their commands (kill_jail, again every 0.05 s, when the first process
    is surely the jail's) and waits for them; a file in which a jail may still start (jail_starting)
    counts too. True once none runs, within bound seconds. It sleeps: call it off the event loop."""
    deadline = time.monotonic() + (JAIL_BOUND if bound is None else bound)
    while infos := [i for i in infos if jail_starting(i) or jail_alive(i) is not None]:  # in this order: a file
        # is only ever named after it was empty
        if time.monotonic() >= deadline:
            return False
        for info in infos:
            if (alive := jail_alive(info)) and alive[1]:
                kill_jail(alive[0])
        time.sleep(0.05)
    return True


def end_jail(info: Path) -> bool:
    """end_jails for one jail."""
    return end_jails([info])


def ending(info: Path, started: dict) -> bool | None:
    """end_jail(info) in a thread of its own, started once (started keeps it by path), so that the event
    loop never waits on a jail: None while it runs, then what it returned."""
    if str(info) not in started:
        result = started[str(info)] = {}

        def end():
            try:
                result["ended"] = end_jail(info)
            except Exception:  # noqa: BLE001 - the jail then counts as not ended
                result["ended"] = False

        threading.Thread(target=end, daemon=True).start()
    return started[str(info)].get("ended")


def plain_below(root: Path, path: Path) -> Path | None:
    """path's part below root, when no link lies between them; else None. A copy that a jail can
    write may hold links, and bubblewrap follows a path later than our check and from its own root,
    so only such a path means the same folder to both."""
    real = root.resolve()
    for top in (root, real):
        if path.is_relative_to(top):
            rel = path.relative_to(top)
            plain = ".." not in rel.parts and (real / rel).resolve() == real / rel and no_link_below(real, real / rel)
            return rel if plain else None
    return None


def clear_mount_points(tmp: Path, paths) -> None:
    """A jail makes the folders its binds need inside the session's /tmp, and a session could swap
    one for a link before the next jail. The first folder of each path under /tmp goes first,
    without following links, even one a command made read-only."""
    for p in paths:
        parts = Path(str(p)).parts
        if len(parts) > 2 and parts[:2] == ("/", "tmp"):
            spot = tmp / parts[2]
            if os.path.lexists(spot):
                remove(spot)


def plain_mount_points(argv, writable: dict) -> None:
    """Refuses a jail whose bind or tmpfs would be mounted through a link inside a folder that a jail
    can write (writable: each such folder as the jail sees it, and where it really is). An older
    bubblewrap follows such a link to a host folder. The session's jails run one at a time, so none
    can change the folder between this look and the mount."""
    i = 0
    while i < len(argv) and argv[i] != "--":
        step = {"--bind": 3, "--ro-bind": 3, "--tmpfs": 2}.get(argv[i], 1)
        target = Path(argv[i + step - 1]) if step > 1 else None
        for seen, real in writable.items():
            if target and target != seen and target.is_relative_to(seen):
                if plain_below(real, real / target.relative_to(seen)) is None:
                    raise ValueError(f"{target} is reached through a link a command made, so no jail starts")
        i += step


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


CALL_BUSY = ("Another tool call of this session is still running, so this one did not run. Call it again"
             " when that one has finished.")
NOT_RUN = "This command did not run: another tool call of this session ran in its place. Run it again if you need it."


def claim(ticket) -> tuple[str, str]:
    """(first line, words for the exit trap) of a command's script; every session runs one command at a
    time (alone()). The script takes the ticket its hook made for it, a folder that only one
    process can make; if the hook of a later call made it first, because this command had not
    started, the script runs nothing. While the command runs, the ticket holds the shell's process id;
    when it ends, the ticket says so and stays, so that no later run of the same script can take it."""
    if ticket is None:
        return "", ""
    t, mkdir = shlex.quote(str(ticket)), shlex.quote(installed("mkdir") or "/bin/mkdir")  # by its real path, never PATH's
    return f"{mkdir} {t} 2>/dev/null || {{ echo {shlex.quote(NOT_RUN)}; exit 0; }}; echo $$ > {t}/pid\n", f"; : > {t}/done"


def jailed(pr, command: str, cwd: str, own=None, tmp=None, ticket=None) -> str:
    """An agent's shell command: env -i with only scrubbed_env's variables (no key), under
    bubblewrap with writes only to cwd (or its own copy) and its home. ticket: see claim()."""
    line = in_jail(pr, command, cwd, own, tmp, pr.sandbox)
    return command_file(marks_of(pr, own, tmp), line, ticket, pr.sandbox)


def open_info(folder: Path, ticket) -> str:
    """The script's line that opens the file where bubblewrap names the jail's first process: the
    ticket's, or one of the shell's own in folder, named by its process id with a letter first, so
    that it is never taken for a marker."""
    name = shlex.quote(str(ticket / "jail")) if ticket else f'{shlex.quote(str(folder))}/jail-$$.$RANDOM.jail'
    return f"exec 3>{name}\n"


def session_prefix(pr, s, cwd=None, ticket=None) -> str:
    """In auto mode on the Agent SDK, the session's CLAUDE_CODE_SHELL_PREFIX: a script that runs the whole
    shell line the CLI gives it ($1) in the same jail as jailed(). The hook leaves the command as the agent
    wrote it, so auto mode judges the agent's own command, and the jail still binds. The path stays the
    same for the session, but the script is written afresh for the folder of each command (the hook
    calls this before each one), so each command gets a jail built then, as jailed() builds one per
    command: links planted in the session's /tmp are cleared, and .env files and read-only folders that
    appeared since are covered. It sits outside every bind of the jail and keeps a marker while the jail
    runs, as command_file's scripts do. It claims the command's ticket (claim()), and with none, as
    written when the session starts, it runs nothing."""
    own = s.get("own")
    folder = marks_of(pr, own, own_tmp(pr, s))
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError:
        folder = private()
    path = Path(s.setdefault("prefix", str(folder / f"prefix-{os.urandom(8).hex()}.sh")))
    stand_in = "CREW_SHELL_LINE"  # stands for "$1" until the line is built
    line = in_jail(pr, stand_in, str(cwd or s["cwd"]), own, own_tmp(pr, s), pr.sandbox).replace(f" {stand_in}", ' "$1"')
    line = open_info(folder, ticket) + line if pr.sandbox else line
    q, rm = shlex.quote(str(folder)), shlex.quote(installed("rm") or "/bin/rm")
    bash = installed("bash") or "/bin/bash"
    new = path.with_name(path.name + f".{os.urandom(4).hex()}")
    first, also = claim(ticket)
    if ticket is None:  # a command that came past no hook of ours
        first = f"echo {shlex.quote(NOT_RUN)}; exit 0\n"
    trap = shlex.quote(f'{rm} -f "$m"{also}')  # run at the exit, when $m is read; any path quoted
    new.write_text(f"#!{bash}\n{first}m={q}/$$.$RANDOM; : > \"$m\"; trap {trap} EXIT\n{line}\n")
    new.chmod(0o700)
    os.replace(new, path)  # whole or not at all, for a command that starts meanwhile
    return str(path)


def in_jail(pr, command: str, cwd: str, own=None, tmp=None, info=None) -> str:
    """The shell line that runs command in the jail (see jailed)."""
    # each session's own home, so that no two jails alive together share a folder they can write: a
    # socket there could hand one session's files to the other's command
    home = own / "home" if own else private() / f"{pr.home.name}-home-{Path(tmp).name}" if tmp else pr.home
    home.mkdir(parents=True, exist_ok=True)
    argv, env = ["bash", "-c", EXIT_LINE, "bash", command], scrubbed_env(home)
    argv = isolated(pr, argv, Path(cwd), own=own, tmp=tmp, home=home, info_fd=3 if info else None)
    if pr.sandbox:  # as the tests run; relative entries, so a run in .crew/base imports base
        src = src_path(Path(cwd))
        env["PYTHONPATH"] = f"src:../src:../../src:{src}" if src else "."
    env_bin = installed("env") or "/usr/bin/env"  # by its real path: never an env the pull request put in cwd
    return shlex.join([env_bin, "-i", *(f"{k}={v}" for k, v in env.items()), *argv])  # with info, fd 3 goes there


PLAIN_LINE = re.compile(r"/[A-Za-z0-9/_.-]*/bash [A-Za-z0-9/_.-]+")  # bash by its real path, a script


def command_text(line: str) -> str:
    """What a line from jailed() runs: its script's text, read before it runs."""
    words = shlex.split(line) if line.split(" ", 1)[0].endswith("bash") else []
    path = Path(words[-1]) if len(words) == 2 else None
    return path.read_text() if path and path.name.startswith("cmd-") and path.is_file() else line


def command_file(folder: Path, in_jail: str, ticket=None, jail=False) -> str:
    """The one plain line the CLI is given: bash and a script outside every bind of the jail, so
    no text of the agent's reaches the CLI's own parser and nothing in the jail can change it.
    The script's shell keeps a marker while the jail runs (see shells_done), then removes the
    marker and the script. With a ticket, it first claims it (see claim())."""
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError:
        folder = private()
    script = folder / f"cmd-{os.urandom(8).hex()}.sh"
    q, me = shlex.quote(str(folder)), shlex.quote(str(script))  # the script by its name, not $0
    rm = shlex.quote(installed("rm") or "/bin/rm")  # by its real path, as bash below: never PATH's
    first, also = claim(ticket)
    trap = "trap " + shlex.quote(f'{rm} -f "$m" {me}{also}') + " EXIT"  # run at the exit, when $m is read
    into = open_info(folder, ticket) if jail else ""  # where bubblewrap names the jail's first process
    script.write_text(f"{first}m={q}/$$.$RANDOM; : > \"$m\"; {trap}\n{into}{in_jail}\n")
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


STARTING = threading.Lock()  # run() checks the era and starts its process under it, kill_children moves it on


def kill_children(pr) -> list[Path]:
    """The run's clock is up: kill every process group run() started for it that is still running, and
    refuse new ones to threads started before now (the caller sets ERA to (id(pr), pr.era) for its own).
    Returns the jails to wait for (stop_children). It waits for a process that run() is starting, which can
    be slow on a busy machine: call it in a thread of its own (own_thread)."""
    with STARTING:
        pr.era += 1
        procs = list(pr.running)
    for proc in procs:
        if proc.returncode is None:  # one already reaped may have handed its process id on
            with contextlib.suppress(OSError):
                os.killpg(proc.pid, signal.SIGKILL)
    return [proc.jail for proc in procs if getattr(proc, "jail", None)]


def stop_children(pr, jails=None) -> bool:
    """kill_children, unless the caller has (jails: what it returned), then wait for those jails
    (end_jails). False when one has not ended: the run is then marked stuck. It sleeps: call it in a
    thread of its own (own_thread)."""
    if end_jails(kill_children(pr) if jails is None else jails):
        return True
    pr.stuck = True
    return False


def run(pr, argv, workdir: Path, env: dict, seconds: int) -> tuple[int, str, bool]:
    """Run in its own process group, keep the end of the output, kill it all on timeout."""
    key, era = ERA.get() or (None, 0)
    info = private() / f"run-{os.urandom(8).hex()}.jail"  # kept until its jail has ended (stop_children)
    with tempfile.TemporaryFile() as out, info.open("w") as named:
        jail = bool(argv) and argv[0] == installed("bwrap")  # see jail_alive
        argv = [argv[0], "--info-fd", str(named.fileno()), *argv[1:]] if jail else argv
        with STARTING:  # the clock cannot move on between the check and pr.running
            started = pr.era
            if (era if key == id(pr) else 0) != pr.era:
                info.unlink()
                raise NoResult("the run's clock is up: no new process")
            try:
                proc = subprocess.Popen(  # noqa: S603 - argv is ours, run in the jail
                    argv,
                    cwd=workdir,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=out,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                    pass_fds=(named.fileno(),) if jail else (),
                )
            except OSError:
                info.unlink()
                raise
            proc.jail = info if jail else None
            pr.running.add(proc)  # until its jail has ended, so that the clock waits for it too
        try:
            try:
                code, timed_out = proc.wait(timeout=seconds), False
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                code, timed_out = proc.wait(), True
            if jail and not end_jail(info):  # the jail ends with its first process, not with bubblewrap
                pr.stuck = True
                raise Stopped("a jail did not end after its command, so this step stops")
            if pr.era != started:  # the clock killed it: what it printed is no result
                raise NoResult("the run's clock was up before this test ended")
        finally:
            pr.running.discard(proc)
        info.unlink()
        out.seek(max(0, out.tell() - 200_000))
        return code, out.read(200_000).decode(errors="replace"), timed_out


def scripts_cannot_run() -> str:
    """Why this machine cannot run the crew's own small scripts from private(), or "". On the Agent SDK
    the CLI runs two of them: the shell prefix in auto mode, and the git that only fails (no_git). Where
    /tmp is mounted noexec the prefix fails every command, and the CLI passes over that git to the real
    one. Managed Agents runs each command as bash reading a script, which noexec does not stop."""
    if os.environ.get("CREW_RUNTIME", "sdk") == "managed":
        return ""
    script = private() / f"can-run-{os.urandom(8).hex()}.sh"
    script.write_text("#!/bin/sh\nexit 0\n")
    script.chmod(0o700)
    try:
        for tries_left in (1, 0):  # one more try when another thread's new program still held the file open
            try:
                why = f"exit code {subprocess.run([str(script)], capture_output=True, timeout=60).returncode}"  # noqa: S603
                why = "" if why == "exit code 0" else why
            except (OSError, subprocess.TimeoutExpired) as error:
                if tries_left and getattr(error, "errno", None) == errno.ETXTBSY:
                    time.sleep(0.2)  # until that program has started and let go of the file
                    continue
                why = str(error)[:200]
            break
    finally:
        script.unlink(missing_ok=True)
    if not why:
        return ""
    noexec = os.statvfs(private()).f_flag & getattr(os, "ST_NOEXEC", 0)  # Linux only
    what = "it is mounted noexec" if noexec else why
    return (f"/tmp does not allow running programs here ({what}), and the crew runs small scripts"  # noqa: S108
            " of its own from there. Remount /tmp without noexec, or use another machine.")


@functools.cache
def no_git() -> Path:
    """A folder outside every jail whose one program, git, only fails. It comes first on the CLI's
    PATH, so the CLI runs no git of its own in a copy that the pull request's code could have
    changed. The agents' commands still have git: the jail starts with our PATH (scrubbed_env)."""
    path = private() / "no-git"
    path.mkdir()
    git = path / "git"
    git.write_text("#!/bin/sh\necho 'git does not run for the CLI here' >&2\nexit 1\n")
    git.chmod(0o755)
    return path


# Variables that tell a program where to load code or a start-up file from. The CLI runs in the pull
# request's copy, so an empty or relative entry would load a file of the pull request's on this machine.
LOAD_PATHS = ("LD_LIBRARY_PATH", "LD_PRELOAD", "LD_AUDIT", "BUN_INSPECT_PRELOAD", "NODE_PATH", "PYTHONPATH")
# Flags such as --preload can name a file too, and a start-up file can set a relative PATH: these go,
# but for the few flags of NODE_OPTIONS and BUN_OPTIONS in KEPT_FLAGS, which load nothing.
LOAD_FLAGS = ("NODE_OPTIONS", "BUN_OPTIONS", "BASH_ENV", "ENV")
KEPT_FLAGS = re.compile(r"--use-system-ca|--use-openssl-ca|--use-bundled-ca|--max-old-space-size=\d+")


def load_paths() -> dict:
    """The variables of LOAD_PATHS that are set, with only their absolute entries, and those of LOAD_FLAGS
    emptied but for the flags in KEPT_FLAGS. The Agent SDK hands our whole environment to the CLI, so a
    variable can only be given a new value. An empty one names no file; with an empty BUN_INSPECT_PRELOAD the CLI does not start."""
    split = {"LD_LIBRARY_PATH": "[:;]", "LD_PRELOAD": r"[:\s]"}  # where the loader also splits them
    env = {k: ":".join(p for p in re.split(split.get(k, ":"), os.environ[k]) if os.path.isabs(p)) for k in LOAD_PATHS if k in os.environ}
    kept = {k: " ".join(f for f in os.environ[k].split() if KEPT_FLAGS.fullmatch(f)) for k in ("NODE_OPTIONS", "BUN_OPTIONS") if k in os.environ}
    return env | {k: kept.get(k, "") for k in LOAD_FLAGS if k in os.environ}


@functools.cache
def cli_home() -> Path:
    """A home folder for the CLI, kept for the run so that a session can be resumed. The CLI's login shell
    starts in the pull request's copy, where start-up files such as ~/.bashrc or ~/.zshrc would run with
    it: this home has none, only links to where the CLI and the cloud tools keep a login, so each way of
    signing in still works. No jail sees this folder, and each jail hides what the links lead to."""
    home = Path(tempfile.mkdtemp(prefix="cli-home-", dir=private()))
    for rel in (".claude", ".claude.json", ".aws", ".azure", ".config/gcloud", ".config/anthropic"):
        if os.path.lexists(Path.home() / rel):
            (home / rel).parent.mkdir(parents=True, exist_ok=True)
            (home / rel).symlink_to(Path.home() / rel)
    return home


def agent_env(pr, model: str) -> dict:
    """What the CLI itself runs with: no background or scheduled tasks, no git, two-minute commands
    and a 5-minute cache. The CLI runs on this machine, outside the jail, in a copy that the pull
    request's code could have changed: a scheduled task or git's settings there would run here. It puts
    no file's text in the conversation on its own, past the hook: no note of a file that changed, and no
    compaction, after which it reads files again (a session that outgrows its context window ends
    unfinished). Edit still reads the file before the hook, but only to say whether the edit applies.
    With these notes off, models also lose the CLI's tips for auto mode and an unused placeholder tool.
    With the sandbox off, every command runs on this machine anyway, and the CLI keeps the user's home.
    With it on, TMPDIR is /tmp: each command also writes a small file there, and in the jail most other temp folders are missing or read-only."""
    tmp = {"TMPDIR": "/tmp"} | ({"CLAUDE_CODE_TMPDIR": "/tmp"} if "CLAUDE_CODE_TMPDIR" in os.environ else {})  # noqa: S108
    home = {"HOME": str(cli_home()), "ZDOTDIR": str(cli_home())} | tmp if pr.sandbox else {}
    return load_paths() | home | {
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
        "CLAUDE_CODE_DISABLE_CRON": "1",
        "CLAUDE_CODE_DISABLE_GIT_INSTRUCTIONS": "1",
        "PATH": os.pathsep.join([str(no_git()), *(p for p in os.environ.get("PATH", "").split(os.pathsep) if os.path.isabs(p))]),
        "BASH_MAX_TIMEOUT_MS": str(SHELL_SECONDS * 1000),
        "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "0",
        "FORCE_PROMPT_CACHING_5M": "1",
        "CLAUDE_CODE_DISABLE_ATTACHMENTS": "1",
        "DISABLE_COMPACT": "1",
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
    path = None if given_path.startswith("~") or ".." in Path(given_path).parts else relative(given_path, cwd)
    if path is None:  # ..: a link before it can lead elsewhere than the tool that edits goes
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


def tested_copy(pr, tree: Path, dest: Path) -> Path:
    """A copy of tree for our code's tests, with head's own .claude link or scheduled-task files back
    in it: clear_for_cli takes them out of the folders where a CLI runs, and the pull request's tests
    may read them."""
    fresh_copy(tree, dest)
    link = pr.head_dir / ".claude"
    if link.is_symlink() and not os.path.lexists(dest / ".claude"):
        (dest / ".claude").symlink_to(os.readlink(link))  # export kept it: it leads inside the copy
    for rel in CLI_RUNS:
        if is_plain_file(pr.head_dir, rel) and not os.path.lexists(dest / rel):
            try:
                inside(dest, rel).parent.mkdir(parents=True, exist_ok=True)
                inside(dest, rel).write_bytes(inside(pr.head_dir, rel).read_bytes())
            except ValueError:  # a path that leads outside the copy: that file stays out
                continue
    return dest


def run_test_file(
    pr, tree: Path, path: str, source: str, seconds: int = PROOF_SECONDS, name: str = ""
) -> TestRun:
    """source written at path (never through a link) in a fresh copy of tree, with head's CLI files
    back in it when tree was made from head (not on base), and only that file run."""
    on_base = getattr(pr, "base_dir", None) is not None and Path(tree).resolve() == Path(pr.base_dir).resolve()
    dest = pr.out / "work" / "runs" / (name or f"{abs(hash((str(tree), path, source)))}")
    copy = fresh_copy(tree, dest) if on_base else tested_copy(pr, tree, dest)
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
    s.update(calls=0, warned=False, step_usd=0.0, dollar_limit=dollars, shells={}, told=None,  # no command of an earlier call runs on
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


def budget_line(spent, most) -> str:
    """The CLI's own line on a query's dollars, which it stopped sending with its other notes
    (agent_env): spent, the query's max_budget_usd and what is left, printed as the CLI prints them."""
    return f"USD budget: ${as_js(spent)}/${as_js(most)}; ${as_js(most - spent)} remaining"


def as_js(x) -> str:
    """A number as JavaScript prints it: 1, not 1.0, and 0.00005, not 5e-05."""
    text = format(Decimal(repr(float(x))), "f")
    return text.removesuffix(".0")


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
class NoResult(OSError):
    """The run's clock was up before a test ended, so the test has no result: not a failure, not a pass."""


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
    if getattr(pr, "stuck", False):  # a jail that did not end may still write a copy
        raise Stopped(f"a jail did not end, so no step starts after it, before {step}")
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
            if type(m).__name__ == "StreamEvent" and m.event.get("type") == "message_delta":  # a reply's end:
                more = ((m.event.get("usage") or {}).get("output_tokens") or 1) - 1  # its output past the first token
                s["step_usd"] += list_price(s["model"], {"output_tokens": more})
            if type(m).__name__ == "UserMessage" and isinstance(m.content, list):  # results: those calls ended,
                for block in m.content:  # one the CLI refused after our hook too, which gets no post hook
                    if k := getattr(block, "tool_use_id", None):
                        result_came(s, k)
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
    shells, deadline = s.setdefault("shells", {}), time.monotonic() + most
    while True:
        now = time.monotonic()
        for gone in [k for k, at in shells.items() if now - at > SHELL_SECONDS + 10]:
            shells.pop(gone)  # older than any command can run
        if not running(marks) and not [k for k, at in shells.items() if now - at < START_GRACE]:
            return True
        if time.monotonic() >= deadline:
            return False
        for info in jail_files(marks):  # a jail that outlives its shell is ended (in a thread: this never waits)
            if jail_alive(info) and shell_gone(info):
                ending(info, s.setdefault("ending", {}))
        await asyncio.sleep(0.05)


CALL_WAIT = 20.0  # seconds a call waits for the session's other call before it is refused
HOOK_SECONDS = SHELL_SECONDS + CALL_WAIT + 30  # the guard's own time limit: past its longest wait (alone, then shells_done)


async def alone(s, me, most=CALL_WAIT, pr=None) -> bool:
    """One command at a time in every session, each once the session's earlier jails have ended; one
    call of any kind where commands write the folder the file tools read. Otherwise a command could
    swap a folder for a link while a file tool or the next command's jail is using it. Waits until no
    other call of the session may be running, then counts this one as running (call_started,
    call_ended). False when no other call has ended for most seconds, or after SHELL_SECONDS in all:
    the call is then refused, never let through. A call whose jail did not end (stuck) refuses it at once,
    and marks the run stuck (pr.stuck)."""
    calls, began = s.setdefault("in_flight", {}), time.monotonic()
    deadline, seen = began + most, None
    while others := [k for k in list(calls) if k != me and may_run(calls, k)]:
        if any(calls[k].get("stuck") for k in others):
            if pr is not None:
                pr.stuck = True
            return False
        if seen is not None and not seen <= set(others):  # another call ended: the wait starts again
            deadline = min(time.monotonic() + most, began + SHELL_SECONDS)
        seen = set(others)
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(0.05)
    calls[me] = {"at": time.monotonic(), "ticket": None}
    return True


def may_run(calls, k) -> bool:
    """Whether call k may still be running; it is forgotten once it cannot. A file tool runs in the
    CLI and counts until its post hook. A command counts while the shell that claimed its ticket
    lives and has not marked it done. One that has not claimed it counts until its post hook and for
    SHELL_SECONDS; then the ticket is taken here, and the command can never run. A jail whose shell is gone
    is ended in a thread (ending: this never waits); if it does not end, the call is stuck, for good."""
    call = calls[k]
    ticket = call.get("ticket")
    if call.get("stuck"):
        return True
    if ticket is None:
        if call.get("ended"):
            calls.pop(k)
        return k in calls
    if not ticket.is_dir() and (call.get("ended") or time.monotonic() - call["at"] > SHELL_SECONDS):
        try:
            ticket.mkdir()  # only one process can: this command never runs now
        except FileExistsError:
            pass  # its shell claimed it a moment ago
        else:
            calls.pop(k)
            return False
    if not ticket.is_dir():
        return True  # not started yet
    if jail_alive(ticket / "jail") is not None:  # the jail decides, whatever its shell did
        gone = (ticket / "done").exists() or not shell_alive(ticket)
        if gone and ending(ticket / "jail", call.setdefault("ending", {})) is False:
            call["stuck"] = True  # every later call is refused, and ask() stops the step
        return True
    if (ticket / "done").exists():
        calls.pop(k)
        return False
    try:
        signal_zero(int((ticket / "pid").read_text()))  # its shell, and so its jail, still runs
        return True
    except PermissionError:
        return True
    except ProcessLookupError:
        new = False
    except (OSError, ValueError):  # its process id not written yet: a moment ago, or never
        new = time.time() - ticket.stat().st_mtime < JAIL_START
    if new or jail_starting(ticket / "jail") or jail_alive(ticket / "jail") is not None:
        return True  # bubblewrap may still start the jail, or has named it since the look above
    calls.pop(k)
    return False


def signal_zero(pid: int) -> None:
    """os.kill(pid, 0), except that a process that has ended but is not yet reaped raises
    ProcessLookupError too: nothing of it runs."""
    os.kill(pid, 0)
    try:
        state = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[1].split()[0]
    except (OSError, IndexError):
        return
    if state in (b"Z", b"X"):
        raise ProcessLookupError(pid)


def shell_alive(ticket: Path) -> bool:
    """Whether the shell that claimed the ticket still runs (the process id it wrote)."""
    try:
        signal_zero(int((ticket / "pid").read_text()))
    except ProcessLookupError:
        return False
    except (OSError, ValueError):
        return True
    return True


def call_started(s, me, said, ticket=None):
    """After alone(): a call the hook refused is not running; a command keeps its ticket."""
    calls = s.setdefault("in_flight", {})
    if me in calls:
        if (said.get("hookSpecificOutput") or {}).get("permissionDecision") == "deny":
            calls.pop(me)
        else:
            calls[me]["ticket"] = ticket
    return said


def call_ended(s):
    """A post hook, or auto mode's refusal: the call has ended, though a command's shell may still
    be finishing (may_run)."""
    async def ended(call, tool_use_id, context):
        calls = s.setdefault("in_flight", {})
        k = tool_use_id or call.get("tool_use_id")
        s.setdefault("shells", {}).pop(k, None)  # as shell_ended
        if k in calls:
            calls[k]["ended"] = True
            may_run(calls, k)
        return {}

    return ended


def result_came(s, k) -> None:
    """Call k's result reached the model: it has ended (may_run)."""
    s.setdefault("shells", {}).pop(k, None)  # as shell_ended
    calls = s.setdefault("in_flight", {})
    if k in calls:
        calls[k]["ended"] = True
        may_run(calls, k)


def new_query(s) -> None:
    """A new query of the session: no call of an earlier query starts any more, so each counts as
    ended (may_run)."""
    calls = s.setdefault("in_flight", {})
    for k in list(calls):
        calls[k]["ended"] = True
        may_run(calls, k)
    if any(c.get("stuck") for c in calls.values()):
        raise Stopped("a command's jail did not end after its command, so this step stops")


def live_shells(marks) -> list[Path]:
    """The markers of command shells that still run: a marker's name starts with its shell's process id."""
    found = []
    for marker in Path(marks or "/nonexistent").glob("[0-9]*"):
        try:
            signal_zero(int(marker.name.split(".")[0]))
        except ProcessLookupError:
            continue
        except (OSError, ValueError):
            pass
        found.append(marker)
    return found


def commands_ended(pr, s) -> bool:
    """After a query of session s, however it ended, and before our code reads the session's folder:
    no command of the query starts any more (may_run), and every jail its commands started has ended,
    or is ended now (end_jails); a shell that has not yet opened its jail's file is waited for. False when
    one has not ended within JAIL_BOUND seconds: the run is then marked stuck. It sleeps: call it in a
    thread of its own (own_thread)."""
    calls = s.setdefault("in_flight", {})
    for call in calls.values():
        call["ended"] = True
    folder = marks_of(pr, s.get("own"), s["tmp"]) if "tmp" in s else None  # tmp: a command ran
    deadline = time.monotonic() + JAIL_BOUND
    while True:  # a shell that has not yet opened its jail's file is waited for
        if not getattr(pr, "sandbox", True):  # no jail to end: a claimed command is the CLI's own
            for k in [k for k, c in calls.items() if c.get("ticket") is not None and c["ticket"].is_dir()]:
                calls.pop(k)
        running = [k for k in list(calls) if may_run(calls, k)] + (live_shells(folder) if getattr(pr, "sandbox", True) else [])
        ended = end_jails(jail_files(folder), bound=max(0.0, deadline - time.monotonic()))
        stuck = any(c.get("stuck") for c in calls.values())
        if ended and not running and not stuck:
            return True
        if not ended or stuck or time.monotonic() >= deadline:
            pr.stuck = True
            return False
        time.sleep(0.05)


def left_jails_ended(pr, s) -> bool:
    """Every jail of session s whose command's shell is gone has ended, or is ended now (end_jails).
    False when one has not: the run is then marked stuck. It sleeps: call it off the event loop."""
    folder = marks_of(pr, s.get("own"), s["tmp"]) if "tmp" in s else None
    if end_jails([info for info in jail_files(folder) if shell_gone(info)]):
        return True
    pr.stuck = True
    return False


def new_ticket(pr, s) -> Path:
    """A ticket's path for one command (claim()): in the session's marker folder, outside every jail."""
    folder = marks_of(pr, s.get("own"), own_tmp(pr, s))
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f"call-{os.urandom(8).hex()}"


def jail_files(marks) -> list[Path]:
    """The files in which bubblewrap named the jails of a session's commands (open_info)."""
    folder = Path(marks or "/nonexistent")
    return [*folder.glob("jail-*.jail"), *folder.glob("call-*/jail")]


def shell_gone(info: Path) -> bool:
    """Whether the shell that opened a jail's file (open_info) has ended; its process id is in the
    file's name, or in its ticket."""
    try:
        signal_zero(int((info.parent / "pid").read_text() if info.name == "jail" else info.name[5:].split(".")[0]))
    except ProcessLookupError:
        return True
    except (OSError, ValueError):
        return False
    return False


def running(marks) -> bool:
    """Whether a command of this session is running: a marker younger than any command can run, or a
    jail that has not ended (jail_alive)."""
    now = time.time()
    for marker in Path(marks or "/nonexistent").glob("[0-9]*"):  # markers, not cmd-*.sh scripts
        try:
            if marker.is_file() and now - marker.stat().st_mtime < SHELL_SECONDS + 10:
                return True
        except OSError:  # it went between the listing and the look: that command ended
            continue
    return any(jail_alive(j) is not None for j in jail_files(marks))


def within_limits(pr, s, said, warn):
    """Past finding's share of the clock a finder's tool calls are refused; once a turn on the Agent SDK,
    the dollars line goes beside the tool's result; once a step, near its turn or dollar limit, a note
    there asks it to answer soon."""
    if s.get("finding") and find_time_up(pr):
        return deny(TIME_UP)
    note = warning(s) if warn else ""
    if s.get("told") != s.get("request") and os.environ.get("CREW_RUNTIME", "sdk") != "managed":
        s["told"] = s.get("request")  # the dollars line, once a turn, as the CLI sent it after the results
        note = "\n\n".join(filter(None, [budget_line(s["step_usd"], s["grant"]), note]))
    if note:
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
