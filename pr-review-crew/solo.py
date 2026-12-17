"""One session finds, proves and fixes on its own, with one commit a bug. Our code reads its commits
from its folder without running anything the session could set (hooks, settings, attribute
filters, links), then the proof rule, the fix rule and every fix together decide, as for the crew.
"""

from __future__ import annotations

import ast
import os
import re
import shutil
import subprocess
from pathlib import Path

import checks
import repo
from sandbox import GIT_SAFETY, fresh_copy, inside, own_folder, private

ANSWER = repo.schema(
    items=repo.schema(
        headline=str,
        file=str,
        line=int,
        evidence=str,
        test=str,
        commit=str,
        what_changed=str,
        not_checked=str,
    )
)
SHA = re.compile(r"[0-9a-f]{7,40}")
NAME = "one_session"  # the session's name: its own folder, and its step in the costs
# git reads only our settings and our attributes; the session's objects are only data to it
READ = [*GIT_SAFETY, "-c", f"core.attributesFile={os.devnull}", "-c", "safe.bareRepository=explicit"]


def git(cwd: Path, *argv, env=None) -> subprocess.CompletedProcess:
    """git with no system or user settings, and no hooks."""
    return subprocess.run(  # noqa: S603
        ["git", *READ, *argv],  # noqa: S607
        cwd=cwd,
        env=checks.git_env(private(), **(env or {})),
        capture_output=True,
        timeout=60,
    )


def start(pr) -> str:
    """The session's folder becomes a repository with one commit, the pull request, made before
    the session starts. Returns that commit's id. With the jail, the repository's own folder is
    kept outside the session's folder (pr.repository), and the jail shows it there as .git: the
    session commits as usual, while the CLI, which runs on this machine in that folder, finds no
    repository there, so none of the settings the session could write into it runs outside the jail."""
    root = Path(pr.work_dir)
    kept = own_folder(pr, f"{NAME}-git") if getattr(pr, "sandbox", True) else root / ".git"
    git(private(), "init", "-q", "--bare", "-b", "pr", str(kept))
    (root / ".git").mkdir(exist_ok=True)  # where the jail shows it: an empty folder on this machine
    here = {"GIT_DIR": str(kept), "GIT_WORK_TREE": str(root)}
    git(root, "config", "core.bare", "false", env=here)
    (kept / "info").mkdir(exist_ok=True)
    (kept / "info" / "exclude").write_text(".crew/\n")
    with (kept / "config").open("a") as config:  # the session's commits need a name
        config.write("[user]\n\tname = crew\n\temail = crew@localhost\n")
    git(root, "add", "-A", env=here)
    listed = git(root, "ls-files", "-z", "-o", "-i", "--exclude-standard", env=here).stdout.split(b"\0")
    tracked = [n.decode("utf-8", "surrogateescape") for n in listed if n]
    tracked = [n for n in tracked if not n.startswith(".crew/")]  # the pull request's own files
    if tracked:  # files the pull request tracks though its .gitignore lists them
        git(root, "add", "-f", "--", *tracked, env=here)
    git(root, "commit", "-q", "--no-verify", "-m", "the pull request", env=here)
    pr.repository = kept
    return git(root, "rev-parse", "HEAD", env=here).stdout.decode().strip()


def objects(pr) -> Path | None:
    """The session's git objects, or None when its repository is a link, points elsewhere, or
    holds anything but folders and plain files among its objects (a link or a pipe)."""
    if not pr.repository:
        return None
    found = Path(pr.repository) / "objects"
    if found.parent.is_symlink() or not found.parent.is_dir() or found.is_symlink():
        return None
    if not found.is_dir() or (found / "info" / "alternates").exists():
        return None
    for top, dirs, files in os.walk(found):
        for p in (Path(top, n) for n in (*dirs, *files)):
            if p.is_symlink() or not (p.is_dir() or p.is_file()):
                return None
    return found


def borrowed(pr):
    """git in a bare repository of ours that borrows only the session's objects, so no hook,
    setting or attribute the session wrote is read and nothing it wrote runs; None when its
    objects are a link."""
    found = objects(pr)
    if found is None:
        return None
    ours = private() / f"{pr.home.name}-{NAME}.git"
    if not ours.is_dir():
        git(private(), "init", "-q", "--bare", str(ours))
    env = {"GIT_DIR": str(ours), "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(found)}
    env |= {"GIT_ATTR_NOSYSTEM": "1"}
    return lambda *argv: git(ours, *argv, env=env)


def read_commit(pr, sha: str, first: str) -> tuple[bytes, str, str]:
    """(patch, message, why): what the commit changed against its parent, and its message, read
    with borrowed(). why: what is wrong, or ""."""
    sha = str(sha or "").strip().lower()
    if not SHA.fullmatch(sha):
        return b"", "", "it named no commit"
    if (run := borrowed(pr)) is None:
        return b"", "", "its repository was changed in a way our code does not read (a link)"
    got = run("rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}")
    full = got.stdout.decode().strip()
    if got.returncode or not SHA.fullmatch(full):
        return b"", "", f"its commit {sha} was not found"
    if full == first or run("merge-base", "--is-ancestor", first, full).returncode:
        return b"", "", f"its commit {sha} does not come after the pull request"
    diff = ["diff-tree", "-p", "--binary", "--no-textconv", "--no-ext-diff", "--no-renames"]
    if not (files := in_the_pr(pr, run, full)):
        return b"", "", f"its commit {sha} changes no file the pull request has"
    patch = run(*diff, "-r", f"{full}^", full, "--", *files)
    said = run("log", "-1", "--format=%B", full).stdout.decode("utf-8", "replace").strip()
    if patch.returncode:
        return b"", "", f"its commit {sha} could not be read"
    return patch.stdout, said[:500], ""


def full_id(pr, sha) -> str:
    """The commit's full id, however the session spelled it; as given when it is not found."""
    sha = str(sha or "").strip().lower()
    try:
        run = borrowed(pr) if SHA.fullmatch(sha) else None
        got = run("rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}") if run else None
    except (OSError, subprocess.SubprocessError):
        return sha
    full = got.stdout.decode().strip() if got and not got.returncode else ""
    return full if SHA.fullmatch(full) else sha


def in_the_pr(pr, run, sha: str) -> list[str]:
    """The files the commit changed that the pull request has. A file it added is no part of a
    fix (the fix rule leaves new files out), so a test it wrote never blocks a later commit."""
    names = run("diff-tree", "-r", "-z", "--name-only", "--no-renames", "--ignore-submodules=none", f"{sha}^", sha)
    files = [n for n in names.stdout.decode("utf-8", "surrogateescape").split("\0") if n]
    return [n for n in files if has(Path(pr.head_dir), n)]


def has(root: Path, rel: str) -> bool:
    """rel is a file or link in root; a name outside root or in .git is not."""
    try:
        return os.path.lexists(inside(root, rel))
    except ValueError:
        return False


def merged(pr, tree: Path, sha: str) -> bool:
    """The commit's change put on tree by a three-way merge from its parent, file by file, as
    every fix together is built. False, and nothing written, on a conflict, a link or a
    submodule."""
    if (run := borrowed(pr)) is None:
        return False
    files = in_the_pr(pr, run, sha)
    sides = private() / f"{pr.home.name}-{NAME}-merge"
    shutil.rmtree(sides, ignore_errors=True)
    for rel in files:
        for side, rev in (("base", f"{sha}^"), ("theirs", sha)):
            mode = run("ls-tree", "-z", rev, "--", rel).stdout.split(b" ", 1)[0]
            if mode and mode not in (b"100644", b"100755"):
                return False  # a link or a submodule: no fix of ours writes one
            if mode:
                path = inside(sides / side, rel)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(run("cat-file", "blob", f"{rev}:{rel}").stdout)
    return checks.merge(tree, sides / "base", sides / "theirs", files)


def test_in_commit(pr, item, first="") -> str:
    """The test file the item names, as the commit it names holds it ("" when it does not), less
    the tests an earlier commit of the session wrote there, so it proves only this bug."""
    sha, path = full_id(pr, item.get("commit")), str(item.get("test") or "").strip()
    path = path.removeprefix("./").removeprefix(f"{pr.work_dir}/")
    if not (SHA.fullmatch(sha) and path.endswith(".py")) or (run := borrowed(pr)) is None:
        return ""
    mode = run("ls-tree", "-z", sha, "--", path).stdout.split(b" ", 1)[0]
    if mode not in (b"100644", b"100755"):
        return ""
    try:
        text = run("cat-file", "blob", f"{sha}:{path}").stdout.decode()
        old = run("cat-file", "blob", f"{sha}^:{path}").stdout.decode()
        ours = run("cat-file", "blob", f"{first}:{path}").stdout.decode() if first else ""
    except UnicodeDecodeError:
        return ""
    return own_tests(text, old, ours)


def own_tests(text: str, old: str, ours: str) -> str:
    """text less the tests an earlier commit of the session wrote: top-level tests pytest collects
    that are the same in old, not in ours, and used by nothing left in the file. The whole text
    when no test would remain, or when the file cannot be read."""
    try:
        body = ast.parse(text).body
        earlier = {ast.unparse(n) for n in tests_in(old)} - {ast.unparse(n) for n in tests_in(ours)}
        gone = [n for n in body if is_test(n) and ast.unparse(n) in earlier]
        while used := [n for n in gone if n.name in names_in(x for x in body if x not in gone)]:
            gone = [n for n in gone if n not in used]  # a base class or helper the rest still reads
        if not gone or not [n for n in body if is_test(n) and n not in gone]:
            return text
    except (SyntaxError, ValueError, RecursionError):
        return text
    lines = text.split("\n")
    for n in reversed(gone):
        del lines[min([d.lineno for d in n.decorator_list] + [n.lineno]) - 1 : n.end_lineno]
    return "\n".join(lines)


def tests_in(src: str) -> list:
    """The top-level tests pytest collects in src."""
    return [n for n in ast.parse(src).body if is_test(n)] if src.strip() else []


def is_test(n) -> bool:
    """A test function that is not a fixture, or a Test class."""
    if isinstance(n, ast.ClassDef):
        return n.name.startswith("Test")
    return (
        isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        and n.name.startswith("test")
        and not any("fixture" in ast.unparse(d) for d in n.decorator_list)
    )


def names_in(nodes) -> set:
    """Every name and attribute the nodes read."""
    return {
        x.id if isinstance(x, ast.Name) else x.attr
        for n in nodes
        for x in ast.walk(n)
        if isinstance(x, (ast.Name, ast.Attribute))
    }


def prove(pr, s, items, rule, first="") -> dict:
    """Each bug the session named becomes a finding (B1, B2 ...), proved by our code from its test.
    Returns the commit each finding names, by ref."""
    kept = [  # as keep_found keeps them; a promise is for the crew's finders, not this session
        {k: v for k, v in i.items() if k != "promise"}
        for i in items
        if isinstance(i, dict) and i.get("stance") != "withdrawn"
    ]
    before = set(pr.findings)
    checks.keep_found(pr, kept, NAME, "B")
    refs = [r for r in pr.findings if r not in before]
    todo = {r: pr.findings[r] for r in refs}
    named = [
        i | {"ref": r, "stance": "found", "same_as": ""} for i, r in zip(kept, refs, strict=True)
    ]
    for i in named:  # what the session says its commit changed, and what it did not check
        pr.findings[i["ref"]]["own_words"] = checks.own_words(i)
    for i in named:  # a whole file is read as the test
        try:
            i["test"] = test_in_commit(pr, i, first) or i.get("test")
        except (OSError, subprocess.SubprocessError):
            pass  # the folder's file, as the crew's proofs are read
    checks.run_proofs(pr, s, dict(todo), [i for i in named if i.get("test")], rule)
    for f in todo.values():
        if f["status"] == "open":
            checks.settle(pr, f, "not_proven", f["why"] or "the session wrote no test for it")
    return {i["ref"]: full_id(pr, i.get("commit")) for i in named}


def keep_words(fixing):
    """Each fix keeps the session's own account of it, as a patcher's fix does."""
    for f in fixing:
        if f.get("fix") and f.get("own_words"):
            f["fix"] |= f["own_words"]


def fix(pr, commits, rule, first):
    """Each proven finding's commit, judged by the fix rule on the copy where the last fix that
    stood ended, as the patcher's fixes chain on one file. A commit that does not apply there is
    merged three ways from its parent. A commit that fixes two bugs is applied once: the second
    bug stands on the first's copy when its own test passes there. Work the session did not
    commit is in no fix."""
    fixing = [f for f in pr.findings.values() if f["status"].startswith("proven")]
    done, start = {}, None  # a commit: the finding whose fix it made; the last copy that stood
    for f in fixing:
        sha = str(commits.get(f["ref"]) or "")  # its full id, when it was found
        if (g := done.get(sha)) and checks.proof_passes_on(pr, f, Path(g["fix"]["tree"])):
            f["fix_from"] = pr.head_dir
            f["fix"] = {
                "status": "fixed",
                "fixed_by": g["ref"],
                "patch": "",
                "summary": f"The fix for {g['ref']} already makes its test pass.",
            }
            continue
        f["fix_from"] = (
            fresh_copy(Path(start), pr.out / "work" / "fix" / f"{f['ref']}-from")
            if start
            else pr.head_dir
        )
        try:
            patch, said, why = read_commit(pr, sha, first)
            tree = checks.fix_copy(pr, f["ref"], f["fix_from"])  # the proof is written when checked
            if not why and not (checks.apply(pr, tree, patch) or merged(pr, tree, sha)):
                why = (
                    f"its commit {sha} does not apply to the pull request with the fixes before it"
                )
        except (OSError, subprocess.SubprocessError) as e:
            why = f"its commit {sha} could not be read ({type(e).__name__})"
        if why:
            f["fix"] = {"status": "not_fixed", "patch": "", "suite_ok": None, "summary": why}
            continue
        f["fix"] = checks.judge_fix(pr, f, tree, {"verdict": "fixed", "summary": said}, rule)
        if f["fix"]["status"] == "fixed":
            done.setdefault(sha, f)
            start = f["fix"]["tree"]
    return fixing
