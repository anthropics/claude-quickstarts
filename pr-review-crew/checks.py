"""What our code runs and checks: where a proof goes and its two runs, the test a finder wrote, a
fix's copy and what it changed, every fix together, and the review's tests.
"""

from __future__ import annotations

import ast
import asyncio
import builtins
import difflib
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import unittest
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from pathlib import Path

from repo import (
    FIXED,
    PROVED,
    feedback,
    fix_message,
    function_at,
    ignore_files_from_base,
    join_copies,
    public,
    session,
    where_found,
)
from sandbox import (
    CLI_RUNS,
    GIT_SAFETY,
    PROOF_SECONDS,
    SAFE_PATH,
    NoResult,
    TestRun,
    absolute_path,
    clear_crew_folder,
    clear_for_cli,
    failed_at,
    fresh_copy,
    has_line,
    inside,
    is_new_code,
    is_plain_file,
    isolated,
    matches,
    near_test_folder,
    near_tests,
    only_file,
    own_folder,
    passed_cleanly,
    pr_test_files,
    private,
    protected,
    run_test_file,
    run_tests,
    shown,
    suite_passed,
    test_place,
)


def proof_path(pr, file: str, ref: str) -> str:
    """The first place for a finding's proof: the nearest tests of the file it names."""
    if file not in pr.near_folders:
        pr.near_folders[file] = near_test_folder(pr.head_dir, str(file or ""))
    return f"{pr.near_folders[file]}/test_crew_{ref.lower()}.py"


def proof_places(root: Path, first: str) -> list[str]:
    """The first place, then the top tests folder, then the repository's root."""
    name, out = Path(first).name, []
    for folder in (str(Path(first).parent), "tests", "."):
        path = name if folder in ("", ".") else f"{folder}/{name}"
        if path not in out and (folder in ("", ".") or test_place(root, folder)):
            out.append(path)
    return out or [name]


def collects_nothing(r: TestRun) -> bool:
    return bool(r.errors) and not (r.passed or r.failed) and not r.timed_out


def prove_leg(pr, ref: str, file: str, source: str):
    """The proof run on the pull request and on base, both at once: (path, head, base). The next
    place is tried when neither side runs or collects a test; the test is saved in out/tests."""
    places = proof_places(pr.head_dir, proof_path(pr, file, ref))
    for n, path in enumerate(places):
        with ThreadPoolExecutor(2) as pool:  # a base leg may time out
            legs = [
                pool.submit(
                    run_test_file, pr, tree, path, source, PROOF_SECONDS, f"proof/{ref}-{side}"
                )
                for side, tree in (("head", pr.head_dir), ("base", pr.base_dir))
            ]
            head, base = (placed(leg) for leg in legs)
        ran_nothing = all(not (r.passed or r.failed) and not r.timed_out for r in (head, base))
        if ran_nothing and n + 1 < len(places):
            pr.log(f"prove:{ref}: {path} ran no test on either side; next place")
            continue
        if not (collects_nothing(head) and collects_nothing(base)):
            break
    if head.failed and not (head.errors or head.skipped or head.timed_out):  # it may prove
        with ThreadPoolExecutor(2) as pool:  # so both sides run a second time
            again = [
                pool.submit(
                    run_test_file, pr, tree, path, source, PROOF_SECONDS, f"proof/{ref}-{side}-2"
                )
                for side, tree in (("head", pr.head_dir), ("base", pr.base_dir))
            ]
            head, base = (
                twice(first, placed(leg)) for first, leg in zip((head, base), again, strict=True)
            )
    (pr.out / "tests").mkdir(exist_ok=True)
    (pr.out / "tests" / Path(path).name).write_text(source)
    return path, head, base


def outcome(r: TestRun) -> tuple:
    """What a run showed: its counts, whether it timed out, and which tests failed."""
    failing = sorted(str(f.get("nodeid")) for f in r.failures)
    return r.passed, r.failed, r.errors, r.skipped, r.timed_out, failing


def counts(r: TestRun) -> str:
    said = [
        f"{n} {k}"
        for k, n in zip(("passed", "failed", "errors", "skipped"), outcome(r), strict=False)
    ]
    return ", ".join([s for s in said if s[0] != "0"] + ["timed out"] * r.timed_out) or "no test"


def twice(first: TestRun, second: TestRun) -> TestRun:
    """The first run, marked flaky when the second run of the same test on the same code differs."""
    if outcome(first) == outcome(second):
        return first
    return replace(first, flaky=f"{counts(first)}, then {counts(second)}")


def placed(leg) -> TestRun:
    """A proof leg's run; a test that could not be placed (a committed link in the way) is a run
    that collected nothing, so the next place is tried and then it is not proven."""
    try:
        return leg.result()
    except NoResult:  # the clock cut it: the finding stays open, never proved
        raise
    except (ValueError, OSError) as error:
        return TestRun(4, errors=1, tail=f"the test could not be placed: {shown(str(error), 200)}")


# A proof that checks nothing, and a promise found by code
def guarded(source) -> str:
    """Why a proof could pass without checking anything, or "": every assert (or pytest.raises)
    of every test sits under an if, or in a try that has an except."""
    try:
        tree = ast.parse(str(source or ""))
    except SyntaxError:
        return ""
    checks, open_ = [], []

    def walk(nodes, under):
        for child in nodes:
            raises = isinstance(child, ast.With) and "raises" in ast.unparse(child.items[0])
            if isinstance(child, ast.Assert) or raises:
                checks.append(child)
                open_.extend([] if under else [child])
            if isinstance(child, ast.Try) and child.handlers:
                walk([*child.body, *child.handlers], True)
                walk([*child.orelse, *child.finalbody], under)
                continue
            walk(ast.iter_child_nodes(child), under or isinstance(child, ast.If | ast.IfExp))

    try:
        for fn in ast.walk(tree):
            if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef) and fn.name[:4] == "test":
                walk(fn.body, False)
    except RecursionError:
        return "its test is nested too deeply for our code to read it"
    return (
        "every check in its tests sits under an if or a try, so it can pass unchecked"
        if checks and not open_
        else ""
    )


# The control: the passing test beside a proof of new code or of a promise
STRICT_CONTROL = True  # for new code, the control must also fail on base (False: pass only)
CONTROL_RULE = {
    False: "a second test in the file that calls the same code on ordinary input, asserts what"
    " it returns, and passes",
    True: "a second test in the file that calls the new code on ordinary input, asserts what"
    " it returns, passes on the pull request and fails on base, so it reaches the new code",
}
RUNS = {"subprocess", "runpy", "importlib"}  # they run code, so a call through them counts
RUN_CALLS = {"os.system", "os.popen", "asyncio.create_subprocess_exec"}  # so do these calls
RUN_CALLS |= {"asyncio.create_subprocess_shell", "pytest.importorskip"}
TESTCASE = set(
    dir(unittest.TestCase)
)  # self.assertEqual and the like: the test's own, not the project's
PLAIN = (set(sys.stdlib_module_names) | {"pytest", "_pytest", "unittest"}) - RUNS
PYTEST_OWN = {"tmp_path", "tmp_path_factory", "tmpdir", "tmpdir_factory", "monkeypatch", "capsys"}
PYTEST_OWN |= {"capsysbinary", "capfd", "capfdbinary", "caplog", "request", "recwarn", "cache"}
PYTEST_OWN |= {"pytestconfig", "doctest_namespace", "self", "cls"}  # pytester and testdir run code
# A pytester result's own checks of what ran.
OUTPUT_CHECKS = {"fnmatch_lines", "re_match_lines", "no_fnmatch_line", "no_re_match_line"}
FUNCTION = ast.FunctionDef | ast.AsyncFunctionDef


def used(node, bound) -> set:
    """Names a piece of code reads, self.<x> as "self.x", "*" for a name bound nowhere, and "!run"
    for a call that runs code (os.system, importorskip and the like)."""
    out = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load):
            out.add(n.id if n.id in bound or n.id in dir(builtins) else "*")
        elif isinstance(n, ast.Attribute) and ast.unparse(n.value) in ("self", "cls"):
            out.add("self." + n.attr)
        elif isinstance(n, ast.Call) and ast.unparse(n.func) in RUN_CALLS:
            out.add("!run")
    return out


def member(x) -> str:
    """self.x, cls.x and request.cls.x all as "x"; any other target as written."""
    said = ast.unparse(x)
    for start in ("self.", "cls.", "request.cls."):
        said = said.removeprefix(start) if said.startswith(start) else said
    return said


def reaching(pr, tree) -> tuple[set, set, set]:
    """The names that reach the project's code: an import from outside the standard library,
    pytest and unittest, or from a module the repository holds (a star import too); subprocess,
    runpy and importlib; and a helper, class member or module name whose definition uses one.
    Also every name the file binds, and the imported names alone."""
    root, names, defs, seen = (
        Path(getattr(pr, "head_dir", "") or "/nonexistent"),
        {"!run"},
        {},
        set(),
    )
    for n in ast.walk(tree):
        if isinstance(n, ast.Import | ast.ImportFrom):
            for a in n.names:
                top = "." if getattr(n, "level", 0) else getattr(n, "module", "") or a.name
                top = top.split(".")[0]
                held = any((root / d / m).exists() for d in ("", "src") for m in (top, top + ".py"))
                seen.add(a.asname or a.name.split(".")[0])  # "*" for a star import
                names |= {a.asname or a.name.split(".")[0]} if top not in PLAIN or held else set()
        if isinstance(n, ast.Assign | ast.AnnAssign | ast.AugAssign):
            for x in ast.walk(n):
                if isinstance(x, ast.Attribute | ast.Name) and isinstance(x.ctx, ast.Store):
                    for k in {member(x), "self." + member(x)}:
                        defs.setdefault(k, []).append(n.value)
        if isinstance(n, FUNCTION) and any("fixture" in ast.unparse(d) for d in n.decorator_list):
            names |= {a.arg for a in n.args.args + n.args.kwonlyargs} - PYTEST_OWN  # its inputs
        for s in n.body if isinstance(n, ast.Module | ast.ClassDef) else []:
            if isinstance(s, FUNCTION | ast.ClassDef):
                defs.setdefault(s.name, []).append(s)
                defs.setdefault("self." + s.name, []).append(s)
    args = {
        a.arg
        for n in ast.walk(tree)
        if isinstance(n, ast.arguments)
        for a in ast.walk(n)
        if isinstance(a, ast.arg)
    }
    bound, first = seen | set(defs) | args | {"*"}, set(names)
    while grown := {
        k for k, v in defs.items() if k not in names and any(used(x, bound) & names for x in v if x)
    }:
        names |= grown
    return names, bound, first


def fixtures(fn) -> set:
    """The fixtures a test takes that are not pytest's own and not parametrize values."""
    given = set()
    for d in fn.decorator_list:
        if isinstance(d, ast.Call) and ast.unparse(d.func).endswith("parametrize") and d.args:
            a = d.args[0]
            words = [x.value for x in [a, *getattr(a, "elts", [])] if isinstance(x, ast.Constant)]
            given |= {w.strip() for s in words if isinstance(s, str) for w in s.split(",")}
    return {a.arg for a in fn.args.args + fn.args.kwonlyargs} - PYTEST_OWN - given


def checks_value(fn, funcs, seen=()) -> bool:
    """An assert, an assert call or pytest.raises with an argument that is not a constant, here
    or in a helper in the file that the test calls."""

    def value(x):
        return any(
            isinstance(y, ast.Name | ast.Call | ast.Attribute | ast.Subscript) for y in ast.walk(x)
        )

    for n in ast.walk(fn):
        if isinstance(n, ast.Assert) and value(n.test):
            return True
        if isinstance(n, ast.Call):
            name = ast.unparse(n.func).rsplit(".", 1)[-1]
            said = [*n.args, *(k.value for k in n.keywords)]
            mine = ast.unparse(n.func).startswith(("self.", "cls.")) or "." not in ast.unparse(
                n.func
            )
            if name in OUTPUT_CHECKS:
                return True
            if name.lower().startswith("assert") and (
                not mine or name in ("assertLogs", "assertNoLogs")
            ):
                return True  # a mock's assert or a log check checks a value whatever its arguments
            if (name in ("raises", "expect") or name.lower().startswith("assert")) and any(
                map(value, said)
            ):
                return True
            helper = funcs.get(name)
            if helper and helper not in seen and checks_value(helper, funcs, (*seen, helper)):
                return True
    return False


def unknown_self(said, bound) -> bool:
    """A self.<x> the file never sets or defines and that is not unittest's own: set elsewhere, as
    a base class or a fixture does, so our code cannot follow it and counts it."""
    return any(s.startswith("self.") and s not in bound and s[5:] not in TESTCASE for s in said)


def control_flaw(pr, source, head, base, new_code) -> str:
    """Why the proof's control does not count, or "": among the file's tests that passed on the
    pull request (by whole id, parameters and classes too), one asserts a value that is not a
    constant and reaches the project's code (and, with STRICT_CONTROL, for new code, does not
    pass on base). For new code, a control that ran on base and failed there needs no reading:
    the runs show that it reaches the new code and checks something."""
    if new_code and set(getattr(head, "passed_ids", [])) & set(getattr(base, "failed_ids", [])):
        return ""
    try:
        tree = ast.parse(str(source or ""))
        tests, funcs, bases = {}, {}, {}

        def collect(body, where):
            for s in body:
                if isinstance(s, ast.ClassDef):
                    bases[s.name] = [ast.unparse(b) for b in s.bases]
                    collect(s.body, [*where, s.name])
                elif isinstance(s, FUNCTION):
                    tests["::".join([*where, s.name])], funcs[s.name] = s, s

        def find(key):  # a test by its id, through the classes it inherits from in the file
            *where, name = key.split("::")
            if key in tests or not where:
                return tests.get(key)
            for b in bases.get(where[-1], []):
                if b not in bases or (got := find("::".join([*where[:-1], b, name]))) is not None:
                    return got if b in bases else ...  # a base from elsewhere: we cannot follow it
            return ...

        collect(tree.body, [])
        names, bound, _ = reaching(pr, tree)
        key = [
            (i, re.sub(r"\[.*\]$", "", "::".join(str(i).split("::")[1:])))
            for i in getattr(head, "passed_ids", [])
        ]
        passed = [(i, t) for i, k in key if (t := find(k)) is not None] if head.passed else []
        checking = [(i, t) for i, t in passed if t is ... or checks_value(t, funcs)]
        reach = [
            (i, t)
            for i, t in checking
            if t is ...
            and names - {"!run"}
            or t is not ...
            and (
                (used(t, bound) - {t.name}) & names
                or fixtures(t)
                or unknown_self(used(t, bound), bound)
            )
        ]
    except SyntaxError:
        return ""
    except RecursionError:
        return "its test is nested too deeply for our code to read it"
    strict = STRICT_CONTROL and new_code
    good = [i for i, _ in reach if not strict or i not in getattr(base, "passed_ids", [])]
    if good:
        return ""
    if not passed:
        problem = "no test passed beside the failing one"
    elif not checking:
        problem = "the test that passed asserts nothing, or only a constant"
    elif reach:
        problem = "the test that passed passes on base too, so it may not reach the new code"
    else:
        problem = "the test that passed never calls or reads the project's code"
    return f"its control is weak: {problem}; write instead {CONTROL_RULE[bool(strict)]}"


def reads_source(pr, source) -> str:
    """Why a proof reads the project's source text instead of running it, or "": inspect's
    getsource on a project name, or open, read_text or read_bytes on a project module's __file__
    or on a literal path to a Python file the pull request changes. Writes and paths under a
    temporary folder are not reads of the project. Other files stay readable, since a Python test
    may not be able to run them."""
    changed = getattr(pr, "first_files", None) or getattr(pr, "pr_all", None) or []
    changed = [Path(p).name for p in changed if p.endswith(".py")]
    temp = {"tmp_path", "tmpdir", "tmp_path_factory", "tmpdir_factory", "tempfile"}

    def said(node):  # the strings and names in a call
        return {c.value for c in ast.walk(node) if isinstance(c, ast.Constant)} | {
            c.id for c in ast.walk(node) if isinstance(c, ast.Name)
        }

    def writes(call):  # open(path, "w"), path.open("a") and the like
        mode = [k.value for k in call.keywords if k.arg == "mode"]
        mode += call.args[1:2] if isinstance(call.func, ast.Name) else call.args[:1]
        return any(isinstance(m, ast.Constant) and set(str(m.value)) & set("wax") for m in mode)

    try:
        tree = ast.parse(str(source or ""))
        _, _, ours = reaching(pr, tree)

        def project(x):  # a project name, or an attribute of one
            while isinstance(x, ast.Attribute):
                x = x.value
            return isinstance(x, ast.Name) and x.id in ours

        for n in ast.walk(tree):
            name = ast.unparse(n.func).rsplit(".", 1)[-1] if isinstance(n, ast.Call) else ""
            if name in ("getsource", "getsourcelines") and n.args and project(n.args[0]):
                break
            if name not in ("open", "read_text", "read_bytes") or writes(n) or said(n) & temp:
                continue
            files = [
                x for x in ast.walk(n) if isinstance(x, ast.Attribute) and x.attr == "__file__"
            ]
            if any(project(x.value) for x in files) or any(
                isinstance(v, str) and Path(v.strip()).name in changed for v in said(n)
            ):
                break
        else:
            return ""
    except SyntaxError:
        return ""
    except RecursionError:
        return "its test is nested too deeply for our code to read it"
    return (
        "its test reads the project's source text instead of running it; write"
        " instead a test that calls the code and asserts what it returns"
    )


def first_try(f, status, why):
    """Why a finding's first proof failed, kept even when a retry proves it."""
    if f.get("first_try") or status != "not_proven":
        return
    kind = (
        "flaky"
        if why.startswith("the test is flaky")
        else "reads_source"
        if why.startswith("its test reads the project's source")
        else "trivial_control"
        if "asserts nothing" in why or "never calls" in why
        else "weak_control"
        if why.startswith("its control is weak")
        else "other"
    )
    f["first_try"] = {"kind": kind, "why": why}


def quote_where(pr, quote) -> str:
    """Where the skeptic's intent quote is found word for word, looked for as a promise is: its prompt says
    we check them. "" when it gave none."""
    words = " ".join(str(quote or "").split())
    if not words:
        return ""
    if len(words) < 12:
        return "too short to check"
    return promise_where(pr, words) or "not found"


def promise_where(pr, quote: str) -> str:
    """Where a promise is found word for word (spaces aside, comment marks dropped): in the lines
    the pull request adds, its description or the project's rules; "" when nowhere."""
    words = " ".join(str(quote or "").split())
    if len(words) < 12:
        return ""
    added = [
        ln[1:].strip().lstrip("#/*").strip()
        for ln in (pr.pr_diff or pr.diff).splitlines()
        if ln.startswith("+") and not ln.startswith("+++")
    ]
    added += [  # the docs' diff as our code kept it, not the copy in a session's folder
        ln[1:].strip()
        for ln in (getattr(pr, "docs_diff", "") or "").splitlines()
        if ln.startswith("+") and not ln.startswith("+++")
    ]
    places = (
        ("what the pull request adds", added),
        ("the pull request's description", [pr.body]),
        ("the project's rules", [pr.rules]),
    )
    return next((name for name, text in places if words in " ".join(" ".join(text).split())), "")


# The test file a finder wrote and named: read by code, never through a link
TEST_FILE_MOST = 200_000


def read_plain(root: Path, path: str):
    """(text, "") or ("", why) for a plain file at path inside root; None when there is none."""
    if not (Path(root).is_dir() and is_plain_file(Path(root), path)):
        return None
    try:
        fd = os.open(inside(Path(root), path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except (OSError, ValueError):
        return None
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        return None
    with open(fd, encoding="utf-8", errors="replace") as handle:
        if os.fstat(handle.fileno()).st_size > TEST_FILE_MOST:
            return "", f"the test file {path} is over {TEST_FILE_MOST} bytes"
        return handle.read(), ""


def own_home(pr, s) -> Path:
    """The home a finder's shell had (sandbox.jailed: its own folder's), where a file it wrote may sit."""
    return own_folder(pr, s.get("name", "finder")) / "home"


def own_test(pr, s: dict, named) -> tuple[str, str]:
    """The test file a finder named in its answer: from its shell's copy, its file tools' tree,
    its own /tmp or its home; else the one file of that name in them. A whole test is kept."""
    text = str(named or "")
    if "\n" in text.strip():
        return text, ""
    path = text.strip().removeprefix("./")
    for root in (pr.work_dir, Path(pr.work_dir).resolve()):
        path = path.removeprefix(f"{root}/")
    every = [
        own_folder(pr, s.get("name", "finder")) / "tree",
        Path(pr.work_dir),
        *([Path(s["tmp"])] if s.get("tmp") else []),
        own_home(pr, s),
    ]
    roots = every
    for home in (str(own_home(pr, s)), str(own_home(pr, s).resolve())):
        if path.startswith(f"{home}/"):
            path, roots = path.removeprefix(f"{home}/"), [own_home(pr, s)]
            break
    else:
        if path.startswith("/tmp/") and s.get("tmp"):  # noqa: S108 - its own /tmp, seen from outside
            path, roots = path.removeprefix("/tmp/"), [Path(s["tmp"])]  # noqa: S108
    if (
        not (path.endswith(".py") and SAFE_PATH.fullmatch(path))
        or ".." in path.split("/")
        or path.startswith("/")
    ):
        return "", f"its answer named no test file it wrote ({shown(text, 80) or 'nothing'})"
    for root in roots:
        if (got := read_plain(root, path)) is not None:
            return got
    found = [
        (root, place.relative_to(root).as_posix())
        for root in every
        if root.is_dir()
        for place in root.rglob(path.rsplit("/", 1)[-1])
        if not ({".git", "node_modules"} & set(place.relative_to(root).parts) or place.is_symlink())
        and SAFE_PATH.fullmatch(place.relative_to(root).as_posix())
        and place.is_file()
    ]
    if len(found) == 1:  # written somewhere else in its own folders: the one file of that name
        return read_plain(*found[0]) or ("", f"no plain file {path} was found in its folder")
    return "", f"no plain file {path} was found in its folder"


def fix_copy(pr, ref: str, start=None, proof=None, fresh: bool = True) -> Path:
    """A fix's copy: from the pull request, or from where the last fix on its file stood; the proof
    written in, and base's code read-only in .crew/base. Its files are noted before the fix."""
    tree = pr.out / "work" / "fix" / ref
    if fresh:
        fresh_copy(Path(start or pr.head_dir), tree)
        if proof and proof.get("path"):
            try:
                inside(tree, proof["path"]).parent.mkdir(parents=True, exist_ok=True)
                inside(tree, proof["path"]).write_text(proof["source"])
            except ValueError as error:  # a path that leads outside the copy
                raise OSError(str(error)) from error
        clear_crew_folder(tree)
        clear_for_cli(tree)  # the patcher's CLI starts here
        ignore_files_from_base(
            pr, tree
        )  # no ignore file of the pull request's blinds the patcher's Grep
        old = fresh_copy(pr.base_dir, tree / ".crew" / "base")
        pr.read_only.append(old)
        pr.before[ref] = snapshot(tree)
    return tree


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


def snapshot(root: Path) -> dict:
    """Each file's kind, mode and hash; a file that can't be read is marked so."""
    seen = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            seen[rel] = ("link", os.readlink(path))
        elif path.is_file():
            try:
                seen[rel] = (
                    "file",
                    stat.S_IMODE(path.stat().st_mode),
                    hashlib.sha256(path.read_bytes()).hexdigest(),
                )
            except OSError:
                seen[rel] = ("file", 0, "unreadable")
    return seen


def run_leftover(rel: str) -> bool:
    """Coverage data and caches a test run leaves: never bytecode or plugin data."""
    parts = rel.split("/")
    return bool({".pytest_cache", ".mypy_cache", ".ruff_cache", "htmlcov"} & set(parts)) or (
        parts[-1].startswith(".coverage") or parts[-1] in ("coverage.xml", "coverage.json")
    )


def tree_changes(root: Path, before: dict, guard: list, added: list):
    """(changed files, broken rules), read from the files, not from git. A protected, linked, oddly
    named, deleted or hard-linked file breaks a rule; a new file is left out of the patch."""
    after, changed, broken = snapshot(root), [], []
    for rel in sorted(set(before) | set(after)):
        old, new = before.get(rel), after.get(rel)
        if old == new or "__pycache__" in rel.split("/") or (old is None and run_leftover(rel)):
            continue
        if old is None:
            added.append(rel)  # a fix is made of files the code already had
            continue
        if new and new[0] == "file" and new[2] == "unreadable":
            raise PermissionError(f"{rel} could not be read")
        path, odd = root / rel, False
        if new and new[0] == "file":
            want = old[1] if old[0] == "file" else 0o644
            now = path.lstat()
            odd = now.st_nlink > 1 or path.resolve() != root.resolve() / rel
            if not odd and stat.S_IMODE(now.st_mode) != want:
                path.chmod(want)
            if ("file", want, new[2]) == old and not odd:
                continue  # only the mode had changed
        changed.append(rel)
        if (
            odd
            or matches(rel, guard)
            or not SAFE_PATH.fullmatch(rel)
            or not new
            or "file" != new[0]
            or "file" != old[0]
        ):
            broken.append(rel)
    return changed, broken


def make_patch(before: Path, after: Path, files) -> bytes:
    """A patch git applies byte for byte."""
    out = []
    for rel in files:
        sides = [r / rel for r in (before, after)]
        old, new = ([] if not p.is_file() else byte_lines(p.read_bytes()) for p in sides)
        names = [
            os.fsencode(f"{x}/{rel}") if p.is_file() else b"/dev/null"
            for x, p in zip("ab", sides, strict=True)
        ]
        for line in difflib.diff_bytes(difflib.unified_diff, old, new, *names):
            out.append(line if line.endswith(b"\n") else line + b"\n\\ No newline at end of file\n")
    return b"".join(out)


def byte_lines(data: bytes) -> list[bytes]:
    parts = data.split(b"\n")
    return [p + b"\n" for p in parts[:-1]] + ([parts[-1]] if parts[-1] else [])


def git_env(home, **more) -> dict:
    """An environment for git that reads no system or user settings."""
    return {
        "PATH": absolute_path(os.environ.get("PATH", "")),  # never a git of the copy's
        "HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
    } | more


def apply(pr, tree: Path, patch) -> bool:
    """One fix's patch on the files in tree, in the jail; git reads no repository or attributes."""
    data = patch.encode("utf-8", "surrogateescape") if isinstance(patch, str) else patch
    if not data.strip():
        return True
    git_dir = private() / "git"
    if not git_dir.is_dir():
        subprocess.run(  # noqa: S603
            ["git", *GIT_SAFETY, "init", "-q", str(git_dir)],  # noqa: S607
            check=True,
            capture_output=True,
            timeout=60,
            env=git_env(private()),
        )
        (git_dir / ".git" / "info").mkdir(exist_ok=True)
        (git_dir / ".git" / "info" / "attributes").write_text(
            "* -text -eol -crlf -filter -ident -working-tree-encoding -diff -merge\n"
        )
    env = git_env(
        git_dir, GIT_DIR=str(git_dir / ".git"), GIT_WORK_TREE=str(tree), GIT_ATTR_NOSYSTEM="1"
    )
    argv = [
        "git",
        *GIT_SAFETY,
        "-c",
        f"core.attributesFile={os.devnull}",
        "apply",
        "--whitespace=nowarn",
        "-",
    ]
    try:
        done = subprocess.run(  # noqa: S603
            isolated(pr, argv, tree, readable=[git_dir]),
            cwd=tree,
            input=data,
            env=env,
            capture_output=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0


def merge(ours: Path, base: Path, theirs: Path, files) -> bool:
    """What a fix made from base into theirs, put on ours file by file with a three-way merge;
    False, and nothing written, on any conflict."""
    plan = {}
    for rel in files:
        o, b, t = (inside(r, rel) for r in (ours, base, theirs))
        ob, bb, tb = (
            p.read_bytes() if p.is_file() and not p.is_symlink() else None for p in (o, b, t)
        )
        if tb is None:  # the fix deleted it
            if ob is not None and ob != bb:
                return False
            plan[rel] = None
        elif ob is None:  # the fix added it
            if bb is not None:
                return False
            plan[rel] = tb
        elif ob in (bb, tb) or tb == bb:
            plan[rel] = ob if tb == bb else tb
        else:
            done = subprocess.run(  # noqa: S603
                ["git", *GIT_SAFETY, "merge-file", "-p", str(o), str(b), str(t)],  # noqa: S607
                env=git_env(private()),
                capture_output=True,
                timeout=60,
            )
            if bb is None or done.returncode != 0:
                return False
            plan[rel] = done.stdout
    for rel, data in plan.items():
        path = inside(ours, rel)
        if data is None:
            path.unlink(missing_ok=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
    return True


def write_together(pr, copy: Path, files) -> str:
    """The combined patch of every standing fix, as out/fixes/together.patch; its path in out."""
    (pr.out / "fixes").mkdir(exist_ok=True)
    (pr.out / "fixes" / "together.patch").write_bytes(make_patch(pr.head_dir, copy, files))
    return "fixes/together.patch"


HEAD_SUITE_LOCK = threading.Lock()


def head_failures(pr, near=()):
    """The test ids that fail on the untouched head (the whole suite, or the same near tests),
    cached; None when that run timed out or could not run."""
    key = tuple(near or ())
    with HEAD_SUITE_LOCK:  # runs at once would share one folder, and one run serves them all
        if key not in pr.head_suite:
            try:
                copy = fresh_copy(pr.head_dir, pr.out / "work" / f"head-suite-{len(pr.head_suite)}")
                paths = [q for q in key if is_plain_file(copy, q)]
                if key and not paths:
                    pr.head_suite[key] = set()
                else:
                    r = run_tests(
                        pr,
                        copy,
                        paths,
                        pr.config.test if key else pr.config.suite,
                        pr.config.timeout,
                    )
                    pr.head_suite[key] = None if r.timed_out else {f["nodeid"] for f in r.failures}
                    if not key and not r.timed_out and r.files:
                        pr.suite_files = set(r.files)
                    unread = r.errors and r.unreadable
                    if not (key or r.timed_out or r.passed or r.failed or unread):
                        # a silent review would read as a pass: the run stops instead
                        pr.suite_ran_nothing = (
                            "the test suite on head ran no test, so nothing could be proven;"
                            f" it said: {shown(r.tail[-300:], 300) if r.tail else 'no output'}"
                        )
            except (OSError, shutil.Error, ET.ParseError):
                pr.head_suite[key] = None
            pr.log(f"suite on head: {len(pr.head_suite[key] or ())} failing")
        return pr.head_suite[key]


def outside_the_fix(pr, suite: TestRun, check: Path, touched, near=()):
    """The suite failed on the fix. Not the fix's fault if no failing test is in a file it touched
    and, run again, the suite passes ("flaky") or fails the same way on the pull request ("on_pr")."""

    def mine(r):
        return (
            r.timed_out
            or not r.failures
            or any(f["nodeid"].split("::")[0] in touched for f in r.failures)
        )

    def suite_in(tree, name):
        copy = fresh_copy(tree, check.with_name(f"{check.name}-{name}"))
        return run_tests(
            pr, copy, list(near), pr.config.test if near else pr.config.suite, pr.config.timeout
        )

    if mine(suite):
        return [], ""
    again = suite_in(check, "again")
    if again.exit_code == 0 and again.passed > 0:
        return [f["nodeid"] for f in suite.failures], "flaky"
    if mine(again):
        return [], ""
    on_pr = {(f["nodeid"], failed_at(f)) for f in suite_in(pr.head_dir, "pr").failures}
    if any((f["nodeid"], failed_at(f)) not in on_pr for f in again.failures):
        return [], ""
    return [f["nodeid"] for f in again.failures], "on_pr"


def check_fix(pr, tree: Path, start, proof: dict) -> dict:
    """Trust no claim: what really changed in tree since start, then the proof and the tests near
    the change run on a fresh copy. The facts a fix rule decides on; it decides nothing itself."""
    ref, path, start, new = proof["ref"], proof["path"], Path(start or pr.head_dir), []
    changed, broken = tree_changes(tree, pr.before[ref], protected(pr), new)
    for rel in new:  # files the code did not have: no part of the patch, so not of the check
        if (tree / rel).is_symlink() or (tree / rel).is_file():
            (tree / rel).unlink()
    try:
        check = tested_copy(pr, tree, tree.with_name(tree.name + "-check"))
        inside(check, path).parent.mkdir(parents=True, exist_ok=True)
        inside(check, path).write_text(proof["source"])  # afresh, whatever the patcher's copy holds
    except ValueError as error:  # a path that leads outside the copy: the fix is not checked, and fails
        raise OSError(str(error)) from error
    keep = [p for p in changed if p not in broken]
    patch = make_patch(start, tree, keep)
    proof_run = only_file(run_tests(pr, check, [path], pr.config.test, 300), path)
    near = near_tests(pr, check, [*changed, path])
    suite = run_tests(pr, check, near, pr.config.test, pr.config.timeout) if near else proof_run
    green, outside, how = suite_passed(suite), [], ""
    ids, known = {f["nodeid"] for f in suite.failures}, None if green else head_failures(pr, near)
    if not green and known is not None and ids and ids <= known and not suite.timed_out:
        outside, how = sorted(ids), "on_head"
    if not green and not outside:
        outside, how = outside_the_fix(pr, suite, check, [*changed, path], near)
    failed, own = [f["nodeid"] for f in suite.failures], set(pr_test_files(pr))
    only_pr_tests = failed and all(n.split("::")[0] in own for n in failed)
    pinned = failed if only_pr_tests and not (green or outside or suite.timed_out) else []
    ran = suite.passed + (proof_run.passed if suite is not proof_run else 0)
    # the tests near the change collected or ran nothing: the proof decides now, the whole suite
    # later
    idle = suite is not proof_run and not (
        suite.timed_out or suite.passed or suite.failed or suite.errors
    )
    n = len(pr.attempts.setdefault(ref, [])) + 1
    pr.attempts[ref].append(n)
    (pr.out / "fixes").mkdir(exist_ok=True)
    (pr.out / "fixes" / f"{ref}.{n}.patch").write_bytes(patch)
    return {
        "tree": str(tree),
        "patch": patch.decode("utf-8", "replace"),
        "patch_path": f"fixes/{ref}.{n}.patch",
        "changed": keep,
        "broken": broken,
        "left_out": new,
        "proof_run": proof_run,
        "suite_ok": green or (bool(outside) and ran > 0) or (idle and passed_cleanly(proof_run)),
        "no_test_ran": bool(outside) and not ran,
        "pinned": pinned,
        "suite_failures": failed[:10],
        "suite_tail": suite.tail[-1500:],
        "suite_outside": outside,
        "suite_outside_how": how,
        "near": near,
    }


def proof_passes_on(pr, finding: dict, tree: Path) -> bool:
    """Whether this finding's proof already passes where an earlier fix on its file stood."""
    p = finding["proof"]
    return passed_cleanly(
        run_test_file(pr, tree, p["path"], p["source"], 300, f"proof/{finding['ref']}-after")
    )


def failing_on(pr, tree: Path, nodeids) -> set:
    """Those tests run on a copy of tree: the ones that fail there."""
    files = [t.split("::")[0] for t in nodeids]
    ids = [
        t
        for t, f in zip(nodeids, files, strict=True)
        if SAFE_PATH.fullmatch(f) and is_plain_file(tree, f)
    ][:20]
    if not ids:
        return set()
    copy = tested_copy(pr, tree, pr.out / "work" / "culprit" / tree.name)
    return {
        f["nodeid"] for f in run_tests(pr, copy, ids, pr.config.test, pr.config.timeout).failures
    } & set(ids)


def fails_on(pr, tree: Path, nodeids) -> bool:
    return bool(failing_on(pr, tree, nodeids))


# Every standing fix together on one copy, and the suite once
NEAR_MOST = 50  # test files run in place of a whole suite that ran out of time


def together(pr, fixes, rebase=None) -> dict:
    """Each fix's patch in the order given on a fresh copy of head (a three-way merge from its own
    copy when the patch does not apply); each applied fix's proof, then the suite, on that copy."""
    copy, applied, left, proofs = fresh_copy(pr.head_dir, pr.out / "work" / "together"), [], [], {}
    for f in fixes:
        ok, theirs = apply(pr, copy, f["fix"].get("patch", "")), pr.out / "work" / "fix" / f["ref"]
        if not ok and theirs.is_dir():
            ok = merge(
                copy, Path(f.get("fix_from") or pr.head_dir), theirs, f["fix"].get("changed", [])
            )
        if not ok and f["fix"].get(
            "rebase_tree"
        ):  # made again on an earlier combined copy: merged from there
            ok = merge(
                copy,
                Path(f["fix"]["rebase_from"]),
                Path(f["fix"]["rebase_tree"]),
                f["fix"].get("rebased", []),
            )
        if (
            not ok and rebase
        ):  # the patcher once more, on this combined copy (first build and after repair)
            ok = rebase(f, copy)
        (applied if ok else left).append(f["ref"])
    for f in [
        f for f in fixes if f["ref"] in applied
    ]:  # on copies: what tests write stays out of the patch
        r = run_test_file(
            pr, copy, f["proof"]["path"], f["proof"]["source"], 300, f"together-{f['ref']}"
        )
        proofs[f["ref"]] = "passes" if passed_cleanly(r) else "fails"

    def tests(name, args=(), command=""):
        return run_tests(
            pr,
            fresh_copy(copy, copy.with_name(name)),
            list(args),
            command or pr.config.suite,
            pr.config.timeout,
        )

    first, narrowed, decided = tests("together-suite"), [], "suite"
    if first.timed_out:  # the whole suite did not finish: the tests near every fix decide
        near = [t for f in fixes if f["ref"] in applied for t in f["fix"].get("near") or []]
        narrowed = [p for p in dict.fromkeys(near) if is_plain_file(copy, p)][:NEAR_MOST]
        first = tests("together-near", narrowed, pr.config.test) if narrowed else first
        decided = "near" if narrowed else "proofs"  # no test near: each fix's proof decides
    known = {t for f in fixes for t in f["fix"].get("suite_outside", [])} | (
        head_failures(pr) or set()
    )
    failing = [x["nodeid"] for x in first.failures if x["nodeid"] not in known]
    if failing:  # once more before blame, trusted only if it ended normally
        files = list(
            dict.fromkeys(
                t.split("::")[0] for t in failing if SAFE_PATH.fullmatch(t.split("::")[0])
            )
        )
        args, command = (
            (narrowed, pr.config.test)
            if narrowed
            else (files, pr.config.test)
            if decided == "proofs"
            else ((), "")
        )
        again = tests("together-again", args, command)
        if again.exit_code in (0, 1) and not (again.errors or again.timed_out):
            failing = [x["nodeid"] for x in again.failures if x["nodeid"] not in known]
    ok = first.passed > 0 and (
        first.exit_code == 0 or bool(first.failures and not failing and not first.timed_out)
    )
    if (
        decided == "proofs" and applied
    ):  # as for one fix alone: its proof passes and nothing else fails
        ok = bool(proofs) and "fails" not in proofs.values() and not failing
    changed = sorted(
        {
            p
            for f in fixes
            if f["ref"] in applied  # a rebased fix's files too
            for p in [*f["fix"].get("changed", []), *(f["fix"].get("rebased") or [])]
        }
    )
    path = write_together(pr, copy, changed) if applied else ""
    if not applied:
        (pr.out / "fixes" / "together.patch").unlink(missing_ok=True)
    pr.log(f"together: {', '.join(applied) or 'none'}; suite {'green' if ok else 'fails'}")
    return {
        "copy": copy,
        "applied": applied,
        "left": left,
        "proofs": proofs,
        "suite_ok": ok,
        "failures": failing[:10],
        "timed_out": first.timed_out,
        "decided_by": decided,
        "narrowed": narrowed,
        "patch_path": path,
    }


# Proving: batches of PROVE_MOST, one more try for each, and our code running every test
PROVE_MOST, PROOF_TRIES = 8, 2  # findings proved in one batch; tries for each batch


def settle(pr, f, status, why):
    f["status"], f["why"] = status, why
    f["proof"]["why"] = why
    pr.log(f"prove:{f['ref']}: {status}: {why}")


def room_to_prove(s, n):
    """The finder's session proves in its own answer shape, with more room for more findings."""
    s.update(
        schema=PROVED,
        turns=max(s["turns"], min(150, 20 + 10 * n)),
        dollars=max(s.get("prove_dollars") or s["dollars"], min(4.0, 0.4 + 0.3 * n)),
    )


def proving_turns(pr, todo_all, prompt, prefix="find", lead=""):
    """(step, todo, message) for each proving turn. todo shrinks as proofs are settled; a batch
    whose todo is empty gets no second try, and what is left of it is settled as not proven.
    lead goes before the first message: the pull request, for a session that did not find them."""
    words, n = " ".join(prompt.split()), len(todo_all)
    rule = CONTROL_RULE[STRICT_CONTROL]  # the rule a control must meet
    where = "; ".join(f"{f['ref']} as {proof_path(pr, f['file'], f['ref'])}" for f in todo_all)
    for b in range(0, n, PROVE_MOST):
        todo = {f["ref"]: f for f in todo_all[b : b + PROVE_MOST]}
        for attempt in range(PROOF_TRIES):
            step = (
                f"{prefix}:prove"
                + ("2" if attempt else "")
                + (f"-b{b // PROVE_MOST + 1}" if b else "")
            )
            if attempt == 0:
                refs = json.dumps([public(f) for f in todo.values()], indent=1)
                said = words.format(where=where, test=pr.test, most=PROVE_MOST, control=rule)
                yield step, todo, f"{lead}{said}\n{refs}\n"
                lead = ""  # said once: the next batch goes on in the same session
            else:
                yield step, todo, feedback(todo)
            if not todo:
                break
        for f in todo.values():
            settle(pr, f, "not_proven", f["why"] or "the finder wrote no test for it")


def next_copies(pr, sessions) -> bool:
    """A kept finding whose proof failed gives way to its first copy (one joined into it as the
    same bug): the copy is opened again, to be proved, and the kept finding joins it. True if any."""
    reopened = False
    for f in list(pr.findings.values()):
        if f["status"] != "not_proven" or f.get("copy_of"):
            continue
        same = "same bug as " + f["ref"]
        g = next(
            (
                g
                for g in pr.findings.values()
                if g["status"] == "merged"
                and g["why"] == same
                and (sessions.get("verifier") or sessions.get(owner_of(g)) or {}).get("id")
            ),
            None,
        )  # who can prove it
        if g:
            g.update(status="open", why="", copy_of=f["ref"])
            g["found_by"] += [b for b in f["found_by"] if b not in g["found_by"]]
            f.update(status="merged", why="same bug as " + g["ref"])
            pr.log(
                "prove:" + f["ref"] + ": its proof failed; its copy " + g["ref"] + " is tried next"
            )
            reopened = True
    return reopened


def run_proofs(pr, s, todo, items, rule):
    """Each test the finder wrote, read from its folder and run on the pull request and on base
    (four at once); rule (the proof rule) decides what each pair of runs proves."""
    tests = []
    for item in join_copies(pr, todo, items):
        f = todo.get(str(item.get("ref", "")))
        if f is None:
            continue
        if item.get("stance") == "withdrawn":  # only when its own run shows the finding wrong
            settle(pr, f, "withdrawn", item.get("evidence", ""))
            todo.pop(f["ref"])
            continue
        if promise := str(item.get("promise") or "").strip():
            f["promise"] = promise
        if note := str(item.get("intent_note") or "").strip():
            f["intent_note"] = shown(note, 300)  # the skeptic reads it beside the test
        source, f["why"] = (
            own_test(pr, s, item["test"]) if item.get("test") else ("", "no test given")
        )
        tests += [(f, source)] if source else []
    with ThreadPoolExecutor(4) as pool:
        legs = list(pool.map(lambda t: prove_leg(pr, t[0]["ref"], t[0]["file"], t[1]), tests))
    for (f, source), (path, head, base) in zip(tests, legs, strict=True):
        new = is_new_code(head, base)
        f["proof"] = {
            "path": path,
            "source": source,
            "head": asdict(head),
            "base": asdict(base),
            "head_tail": head.tail,
            "new_code": new,
        }
        status, why = rule(
            head, base, new, promise_where(pr, f["promise"]) if f.get("promise") else None
        )
        if status.startswith("proven") and (flaw := reads_source(pr, source) or guarded(source)):
            status, why = "not_proven", flaw  # it reads the code's text, or could pass unchecked
        if status in ("proven_new", "proven_promise") and (
            flaw := control_flaw(pr, source, head, base, new and status == "proven_new")
        ):
            status, why = "not_proven", flaw
        first_try(f, status, why)
        settle(pr, f, status, why)
        if status != "not_proven":
            todo.pop(f["ref"])


# A fix judged: what really changed and what ran, then the rule
def judge_fix(pr, f, tree, answer, rule):
    """Our code reads what the patcher changed, runs the proof and the tests near it, and
    rule (the fix rule) decides whether the fix stands."""
    said, own = answer.get("summary", ""), own_words(answer)
    if answer.get("verdict") == "not_a_bug":  # it must point at a real line of the code
        real = has_line(tree, answer.get("file", ""), answer.get("line", 0))
        return {
            "status": "not_a_bug" if real else "stuck",
            "patch": "",
            "suite_ok": None,
            "patcher_verdict": "not_a_bug",
            "summary": said,
            **own,
        }
    try:
        got = check_fix(pr, tree, f["fix_from"], f["proof"] | {"ref": f["ref"]})
    except OSError as error:  # an unreadable copy, or tests that could not run: this fix fails
        return {
            "status": "not_fixed",
            "patch": "",
            "suite_ok": None,
            "patcher_verdict": answer.get("verdict"),
            "summary": f"{said} Not fixed: its copy could not be checked ({shown(str(error), 200)}).",
            **own,
        }
    why = rule(
        answer.get("verdict"),
        got["broken"],
        got["proof_run"],
        f["proof"]["head"],
        got["suite_ok"],
        got["patch"],
        got["pinned"],
    )
    judged = {
        "status": "not_fixed" if why else "fixed",
        "summary": said + (f" Not fixed: {why}." if why else ""),
        "patch": got["patch"],
        "patch_path": got["patch_path"],
        "changed": got["changed"],
        "suite_ok": got["suite_ok"],
        "patcher_verdict": answer.get("verdict"),
        "tree": got["tree"],
        **own,
    } | {
        k: got[k]
        for k in (
            "left_out",
            "suite_failures",
            "suite_tail",
            "suite_outside",
            "suite_outside_how",
            "near",
        )
    }
    f.setdefault("attempts", []).append({"fix": dict(judged)})
    return judged


def own_words(answer) -> dict:
    """The patcher's own account, kept for the comment: what its edit changed and what it did not
    check."""
    return {k: str(answer.get(k) or "").strip() for k in ("what_changed", "not_checked")}


def repair_copy(pr, f, partial):
    """Repair works on the fix it has (partial) or on a fresh copy of where the fix started."""
    f.setdefault("fix_from", pr.head_dir)
    return Path(f["fix"]["tree"]) if partial else fix_copy(pr, f["ref"], f["fix_from"], f["proof"])


# Every standing fix on one copy: a fix that clashes, fails its proof or breaks the suite comes out
def standing(fixing):
    return [f for f in fixing if f["fix"].get("status") == "fixed" and not f["fix"].get("fixed_by")]


async def put_together(pr, fixing, rebase=None):
    """Returns the combined copy's facts (with "built": each fix's patch in it), or None when no
    fix stands. A fix that clashes or fails its proof together comes out, and so does the one
    fix that breaks the suite; a suite that fails with no fix to blame leaves none standing.
    After a jail that did not end (pr.stuck), no fix's copy is read: none stands."""
    if getattr(pr, "stuck", False):
        (pr.out / "fixes" / "together.patch").unlink(missing_ok=True)
        return None
    got = None
    while green := standing(fixing):
        got = await asyncio.to_thread(together, pr, green, in_thread(rebase))
        got["built"] = {
            f["ref"]: f["fix"].get("patch", "") for f in green if f["ref"] in got["applied"]
        }
        out = [
            (f, "it did not go into the combined copy with the other fixes")
            for f in green
            if f["ref"] in got["left"]
        ]
        out = out or [
            (f, "its proof test fails with the other fixes together")
            for f in green
            if got["proofs"].get(f["ref"]) == "fails"
        ]
        if not out and (got["suite_ok"] or not got["failures"]):
            break  # green, or nothing named to blame: never run the suite again for nothing
        if (
            not out
            and got["failures"]
            and set(got["failures"]) <= failing_on(pr, pr.head_dir, got["failures"])
        ):
            # every one fails on the pull request too, without any fix, in one more run: no fix is
            # to blame
            got["suite_ok"], got["failing_on_head"] = True, got["failures"]
            pr.log(
                f"together: {', '.join(got['failures'][:5])} fail on the pull request too; no fix is blamed"
            )
            break
        if not out:  # the first fix whose own copy fails those tests; else the last one put in
            culprit = next(
                (f for f in green if fails_on(pr, Path(f["fix"]["tree"]), got["failures"])), None
            )
            if culprit is None and len(green) == 1:
                break
            why = f"the whole suite fails with this fix among the others ({', '.join(got['failures'][:5])})"
            if culprit is None:
                culprit = next(f for f in reversed(green) if f["ref"] == got["applied"][-1])
                why = "no single fix breaks the suite; the last one put in came out first"
            out = [(culprit, why)]
        for f, why in out:  # its patch stays in the report, for a person to read
            take_out(pr, f, why)
    if got and not got["suite_ok"]:  # nothing counts as fixed: the suite does not pass with them
        tests = ", ".join(got["failures"][:5]) or "the whole suite did not run cleanly"
        for f in standing(fixing):
            take_out(pr, f, f"the whole suite does not pass with the fixes together ({tests})")
    if not standing(fixing):  # no fix stands: no combined patch
        (pr.out / "fixes" / "together.patch").unlink(missing_ok=True)
        return None
    return got


def take_out(pr, f, why):
    """A fix that does not stand after all: not counted, left for a person with its patch; a
    finding it also fixed (fixed_by) goes out with it."""
    f["fix"] |= {
        "status": "not_fixed",
        "taken_out": why,
        "summary": f"{f['fix'].get('summary', '')} Not counted: {why}; a person decides.".strip(),
    }
    pr.log(f"fix:{f['ref']}: taken out: {why}")
    followers_out(pr, f["ref"], f"its fix is {f['ref']}'s: {why}")


def followers_out(pr, ref, why):
    """Each finding whose fix is ref's (fixed_by) goes out too, for the same reason."""
    for other in list(pr.findings.values()):
        if other.get("fix", {}).get("fixed_by") == ref and other["fix"].get("status") == "fixed":
            take_out(pr, other, why)


def together_is_current(pr, got) -> bool:
    """Whether the combined patch still holds exactly the fixes that stand, as they stand now."""
    now = {f["ref"]: f["fix"].get("patch", "") for f in standing(list(pr.findings.values()))}
    return bool(got) and got.get("built") == now


def check_joins(pr, got, line):
    """A finding the skeptic called a copy is checked by test, with the kept finding's fix in the
    combined copy: if its proof fails cleanly there, it is another fault, and goes back to be
    fixed if its own score reaches the line; if it passes, or does not run cleanly, the join stands."""
    if not got:
        return
    for f in [
        f for f in pr.findings.values() if f["status"] == "merged" and f.get("joined_status")
    ]:
        kept, proof = f["why"].removeprefix("same bug as "), f["proof"]
        if not (proof.get("path") and proof.get("source")) or kept not in got["applied"]:
            continue
        run = run_test_file(
            pr, got["copy"], proof["path"], proof["source"], 300, f"joined-{f['ref']}"
        )
        if run.failed and not (run.errors or run.timed_out):
            f.update(status=f["joined_status"], why="", unjoined=kept, held=False)
            pr.log(f"join check: {f['ref']} is not the same fault as {kept}; shown again")
            score = (f.get("skeptic") or {}).get("score")
            if not isinstance(score, int):  # the skeptic's rule, as for any finding
                f["held"] = (
                    "the skeptic gave it no score: shown as proven and left for a person, not fixed"
                )
            elif score < line:
                f.update(
                    status="not_grounded",
                    why=f"score {score} is under the line of {line} at which a finding is fixed",
                )


# The review's tests, run by our code
def review_copy(pr, got):
    """The reviewer's copy: every fix applied, and base's code read-only in .crew/base."""
    here = fresh_copy(got["copy"], pr.out / "work" / "review-together" / "fixed")
    ignore_files_from_base(pr, here)  # nor the reviewer's
    clear_crew_folder(here)  # the pull request may commit .crew, even as a link
    clear_for_cli(here)  # the reviewer's CLI starts here
    pr.read_only.append(fresh_copy(pr.base_dir, here / ".crew" / "base"))
    return here


def review_runs(pr, f, test, copy):
    """The review's test on the combined copy twice, before this fix, and on base."""
    path = str(Path(f["proof"]["path"]).parent / f"test_crew_review_{f['ref'].lower()}.py")
    return {
        k: run_test_file(pr, tree, path, test)
        for k, tree in (
            ("fixed", copy),
            ("again", copy),
            ("pr", f["fix_from"]),
            ("base", pr.base_dir),
        )
    }


BROKEN = re.compile(r"^(ImportError|ModuleNotFoundError|AttributeError|NameError)\b")


def does_not_pass(r: TestRun) -> bool:
    """The test fails, errors or runs out of time."""
    return bool(r.failed or r.errors or r.timed_out)


def fails_cleanly(r: TestRun) -> bool:
    """The test fails, with no error, skip or hang, and not from a break in the review's own file
    (a missing import, name or attribute raised there)."""
    own = [
        at
        for x in r.failures
        if (at := failed_at(x)) and at[0].split("/")[-1].startswith("test_crew_review_")
    ]
    return bool(r.failed) and not (
        r.errors or r.skipped or r.timed_out or any(BROKEN.match(at[2]) for at in own)
    )


def run_account(r: TestRun) -> str:
    """A test run in a few words, for report.json."""
    said = [
        f"{n} {k}" for k in ("passed", "failed", "errors", "skipped") if (n := getattr(r, k, 0))
    ]
    return ", ".join(said + (["timed out"] if r.timed_out else [])) or "ran nothing"


def keep_review_test(f, said, runs, verdict):
    """report.json keeps each test the reviewer failed this fix with, what the review rule made of
    it, and its four runs: twice with every fix, before this fix, and on base."""
    words = {"fixed": "with every fix", "again": "again", "pr": "before the fix", "base": "on base"}
    f.setdefault("review_tests", []).append(
        said | {"rule": verdict, "runs": {words[k]: run_account(r) for k, r in runs.items()}}
    )


def recheck_kept(pr, repaired, got, rule):
    """A repaired fix meets the review's test that failed it before (rule: the review rule);
    returns the refs that pass, for one more review."""
    passed = set()
    for f in [pr.findings[r] for r in repaired if pr.findings[r]["fix"].get("status") == "fixed"]:
        kept = f.get("kept_review") if f["ref"] in got["applied"] else None
        runs = review_runs(pr, f, kept["test"], got["copy"]) if kept else None
        verdict = rule(runs, kept["kind"]) if kept else "pass"
        if kept:
            keep_review_test(f, kept, runs, verdict)
        if verdict == "fail":  # a second fail: a person decides
            f["review"] = kept
            take_out(pr, f, "the review's test still fails on it")
            continue
        if verdict == "leftover":  # the fix stands, incomplete: its test goes with it
            f["leftover"] = {"kind": "leftover", "harm": kept.get("harm", ""), "test": kept["test"]}
        passed.add(f["ref"])
    return passed


def test_code(text: str, folder: Path) -> str:
    """The test file an agent meant: the text, the first fenced block in it, or the file it names
    in folder (agents sometimes save the file and send its path)."""
    fenced = re.search(r"```(?:python|py)?\n(.*?)```", text, re.S)
    if fenced:
        return fenced.group(1)
    name = text.strip()
    if "\n" not in name and name.endswith(".py") and is_plain_file(folder, name):
        return inside(folder, name).read_text(encoding="utf-8", errors="replace")
    return text


def named_fails(pr, answer, members, here) -> list:
    """The review's fails that name a fix and carry a test: (finding, item, test), the first for
    each fix, and only leftover or break (a harm next door fails no fix)."""
    by_ref, out = {f["ref"]: f for f in members}, {}
    for item in answer.get("fails") or []:
        f = by_ref.get(str(item.get("ref", "")))
        test = test_code(str(item.get("test") or ""), here).strip()
        if f and test and item.get("kind") in ("leftover", "break") and f["ref"] not in out:
            out[f["ref"]] = (f, item, test)
    return list(out.values())


# Copies across finders: where two finders raised a finding in one function, and the join
PRICE_RANK = {
    "claude-haiku-5-5": 0,
    "claude-sonnet-5-5": 1,
    "claude-opus-5-5": 2,
}  # another model ranks 3
EFFORT_RANK = {"high": 1, "xhigh": 2, "max": 3}


def owner_of(f) -> str:
    """The finder whose session found it: the first name, without a later look's mark."""
    return (str((f.get("found_by") or ["find:"])[0]).split(":") + [""])[
        1
    ]  # "find:<name>" or "find:<name>:again"


def shared_places(pr) -> list:
    """Open findings by file and function, where more than one finder raised one."""
    at = {}
    for f in pr.findings.values():
        where = function_at(pr.work_dir, f.get("file"), f.get("line"))
        if f["status"] == "open" and where not in ("", "<file>", "<module>"):  # a function only
            at.setdefault((f.get("file"), where), []).append(f)
    return [fs for fs in at.values() if len({owner_of(f) for f in fs}) > 1]


def join_groups(pr, fs, answer, sessions, finders):
    """Each group the join call named is joined under the finding the cheapest live finder raised;
    the others' words go with it, for whoever proves and fixes it."""
    spec = {f["name"]: f for f in finders}

    def rank(name):
        live = (sessions.get(name) or {}).get("id")
        return (
            PRICE_RANK.get(spec.get(name, {}).get("model"), 3) * 2
            + EFFORT_RANK.get(spec.get(name, {}).get("effort"), 0)
            if live
            else 99
        )

    by = {f["ref"]: f for f in fs}
    groups = answer.get("groups") if isinstance(answer.get("groups"), list) else []
    for g in [
        g for g in groups if isinstance(g, dict) and isinstance(g.get("refs"), list)
    ]:  # an odd answer joins nothing
        members = [
            by[r]
            for r in dict.fromkeys(str(r) for r in g["refs"])
            if r in by and by[r]["status"] == "open"
        ]
        if len(members) < 2:
            continue
        keep = min(members, key=lambda f: rank(owner_of(f)))
        for f in members:
            if f is not keep:
                keep["found_by"] += [b for b in f["found_by"] if b not in keep["found_by"]]
                f.update(status="merged", why=f"same bug as {keep['ref']}")
                said = f"Also reported as the same fault: {f.get('headline', '')}"
                keep["notes"] = [
                    *keep.get("notes", []),
                    shown(said + (f" ({f['evidence']})" if f.get("evidence") else ""), 600),
                ]
        keep["found_by"] = sorted(keep["found_by"], key=lambda b: rank(owner_of({"found_by": [b]})))
        pr.log(
            f"join: {keep['ref']} keeps {', '.join(f['ref'] for f in members if f is not keep)}; proved by {owner_of(keep)}"
        )


# Bookkeeping the crew's steps call: letters, findings, calls at once, fixes and repairs
class Letters:
    """Each finder's look names its findings with a letter of its own: B for the first finder's
    first look, C for the next ... (no A)."""

    def __init__(self, names):
        self.given = {}
        for name in names:
            self.of(name)

    def of(self, role):
        return self.given.setdefault(role, "BCDFHKLMNOPQSTXYZ"[len(self.given)])


def take_notes(pr, name, items, theirs, sessions, finders):
    """One finder's notes on the others' findings: each stance is kept on the finding with what
    backs it, and two it says one fix would mend (same_as) are joined as the join call joins them."""
    by, groups = {f["ref"]: f for f in theirs}, []
    for i in items:
        f = by.get(str(i.get("ref", "")))
        if f is None or i.get("stance") not in ("agree", "dispute", "unsure"):
            continue
        said = {
            "by": name,
            "stance": i["stance"],
            "evidence": shown(str(i.get("evidence") or ""), 400),
        }
        f["notes_said"] = [*f.get("notes_said", []), said]
        if (other := str(i.get("same_as") or "")) in pr.findings and other != f["ref"]:
            groups.append({"refs": [f["ref"], other]})
    if groups:
        join_groups(
            pr,
            [g for g in pr.findings.values() if g["status"] == "open"],
            {"groups": groups},
            sessions,
            finders,
        )


def drop_disputed(pr, live):
    """With notes_drop on: a finding that every other finder still working (live) disputed is not
    proved. One that others were joined into stays, so its copies are not lost."""
    for f in [f for f in pr.findings.values() if f["status"] == "open" and f.get("notes_said")]:
        others = {name for name in live if name != owner_of(f)}
        disputed = {n["by"] for n in f["notes_said"] if n["stance"] == "dispute"}
        copies = any(
            g["status"] == "merged" and g["why"] == f"same bug as {f['ref']}"
            for g in pr.findings.values()
        )
        if others and others <= disputed and not copies:
            settle(
                pr,
                f,
                "dropped",
                shown(
                    "disputed in notes: " + "; ".join(n["evidence"] for n in f["notes_said"]), 600
                ),
            )


def keep_found(pr, items, step, letter):
    """A look's findings, each under the next ref of its letter (B1, B2 ...), open to be proved."""
    for item in [i for i in items if i.get("stance") != "withdrawn"]:
        taken = [
            *pr.findings,
            *getattr(getattr(pr, "earlier", None), "refs", ()),
        ]  # an earlier push's refs too
        ref = f"{letter}{max([int(r[1:]) for r in taken if r[:1] == letter and r[1:].isdigit()] or [0]) + 1}"
        file, line = where_found(
            pr, item.get("file", ""), item.get("line", 0), item.get("evidence", "")
        )
        pr.findings[ref] = {
            "ref": ref,
            "headline": item.get("headline", ""),
            "file": file,
            "line": line,
            "evidence": item.get("evidence", ""),
            "status": "open",
            "why": "",
            "found_by": [step],
            "proof": {},
            "fix": {},
            "notes": [],
        }


async def at_once(pr, calls):
    """Runs the calls together; while they run they share what is left of the cap."""
    pr.parallel = max(1, len(calls))
    try:
        return await asyncio.gather(*calls)
    finally:
        pr.parallel = 1


def unproven(pr):
    for f in [f for f in pr.findings.values() if f["status"] == "open"]:
        settle(pr, f, "not_proven", "no finder's session was left to prove it")


async def fixed_by_earlier(pr, f, start) -> bool:
    """Whether the last fix that stood on this file (its copy is start) already passes f's proof."""
    if not await asyncio.to_thread(proof_passes_on, pr, f, start):
        return False
    earlier = next(
        g for g in pr.findings.values() if (g.get("fix") or {}).get("tree") == str(start)
    )
    f["fix"] = {
        "status": "fixed",
        "fixed_by": earlier["ref"],
        "patch": "",
        "summary": f"The fix for {earlier['ref']} already makes its test pass.",
    }
    return True


async def copy_for_fix(pr, f, start):
    """The patcher's copy for f: from the pull request, or from where the last fix on its file stood."""
    f["fix_from"] = (
        await asyncio.to_thread(fresh_copy, start, pr.out / "work" / "fix" / f"{f['ref']}-from")
        if start
        else pr.head_dir
    )
    return await asyncio.to_thread(fix_copy, pr, f["ref"], f["fix_from"], f["proof"])


def capped(pr, f, stop):
    f["fix"] = {"status": "capped", "summary": str(stop), "patch": ""}
    pr.incomplete.append(f"fix:{f['ref']} ({stop})")


def review_limits(members) -> dict:
    """One review of n fixes: 20 turns and 40 cents, plus 8 turns and 20 cents a fix and 10 cents
    for each 10,000 characters of patch, within 30 to 120 turns and 80 cents to 3 dollars."""
    n, size = len(members), sum(len(f["fix"]["patch"]) for f in members)
    return {
        "turns": max(30, min(120, 20 + 8 * n)),
        "dollars": round(max(0.8, min(3.0, 0.4 + 0.2 * n + 0.1 * (size // 10_000))), 2),
    }


def repair_session(sessions, f, patcher, prompt, tools):
    """The session that wrote f's fix (or its kept finding's); none yet: a fresh patcher. None when
    that session never started."""
    s = sessions.get(f["ref"]) or sessions.get(f.get("unjoined", ""))
    if s is None:
        from repo import FIXED, session  # noqa: PLC0415 - repo's own shape and settings

        return session(patcher["model"], prompt, tools, None, FIXED, effort=patcher["effort"])
    return s if s.get("id") else None


def take_repair(pr, f, partial, judged):
    """A repaired fix, judged as a first fix is. One that extended a standing fix and failed leaves
    that fix as it was; the review's test that failed it is kept, to be run again."""
    before = dict(f["fix"]) if partial else None
    first = (f.get("fix") or {}).get("summary")  # the first attempt's words, for the comment
    f["fix"] = judged | {"repaired": True} | ({"first_summary": first} if first else {})
    if before and f["fix"]["status"] != "fixed":
        f["fix"] = before | {"repair_failed": shown(str(f["fix"]["summary"]), 300)}
    f["kept_review"] = f.pop("review", None) or f.pop("leftover", None)


# A fix that neither applies nor merges beside the others: the patcher once more on the combined copy
REBASE = (
    "The fixes for other bugs in this pull request are already made in this copy, and your fix"
    " for this bug, made on the pull request alone, does not go on top of them. Fix this bug here,"
    " keeping those other fixes."
)


def rebaser(pr, ask, guard, patcher, prompt, tools):
    """rebase(f, copy) for together(): a fresh patcher session fixes f again on a copy of the combined
    tree; its fix goes in when it changed only what a fix may and its proof passes there."""

    async def rebase(f, copy):
        pr.calls.add(
            call := asyncio.current_task()
        )  # it runs in its own task: stopped at the clock
        try:
            return await rebase_once(f, copy)
        finally:
            pr.calls.discard(call)

    async def rebase_once(f, copy):
        f["fix"].pop("rebase_tree", None)  # this rebase writes that folder again: until it stands, nothing merges from it
        tree, start = (
            pr.out / "work" / "fix" / f"{f['ref']}-rebase",
            pr.out / "work" / "fix" / f"{f['ref']}-rebase-from",
        )
        await asyncio.to_thread(
            fresh_copy, copy, start
        )  # what it was made on, for a later three-way merge
        try:
            before = await asyncio.to_thread(rebase_copy, pr, f, copy, tree)
        except (OSError, ValueError) as error:  # a proof path that leads outside the copy: no rebase
            pr.log(f"fix:{f['ref']}:rebase: {shown(str(error), 200)}")
            return False
        s = session(
            patcher["model"],
            prompt,
            tools,
            tree,
            FIXED,
            effort=patcher["effort"],
            turns=patcher["turns"],
            dollars=patcher["dollars"],
        )
        s["hooks"] = guard(pr, s, protected=protected(pr))
        try:
            answer = await ask(
                pr, f"fix:{f['ref']}:rebase", f"{fix_message(pr, f, tree, near=False)}\n{REBASE}", s
            )
        except Exception as stop:  # noqa: BLE001 - a stopped rebase leaves the fix out, as before
            pr.log(f"fix:{f['ref']}:rebase: {shown(str(stop), 200)}")
            return False
        took = answer.get("verdict") == "fixed" and await asyncio.to_thread(
            take_rebase, pr, f, tree, before, copy
        )
        if took:  # later builds (after a review, at the clock) merge it again from these copies
            f["fix"] |= {"rebase_from": str(start), "rebase_tree": str(tree)}
        return took

    return rebase


def in_thread(rebase):
    """rebase, callable from together()'s thread: it waits on the crew's own event loop."""
    if rebase is None:
        return None
    loop = asyncio.get_running_loop()
    return lambda f, copy: asyncio.run_coroutine_threadsafe(rebase(f, copy), loop).result()


def rebase_copy(pr, f, copy, tree):
    """A copy of the combined tree with f's proof in; what its files were, to read the fix from."""
    fresh_copy(copy, tree)
    inside(tree, f["proof"]["path"]).parent.mkdir(parents=True, exist_ok=True)
    inside(tree, f["proof"]["path"]).write_text(f["proof"]["source"])
    ignore_files_from_base(pr, tree)
    clear_for_cli(tree)  # before the snapshot: the patcher's CLI starts here
    return snapshot(tree)


def take_rebase(pr, f, tree, before, copy) -> bool:
    """The fix made again goes into the combined copy when it changed only what a fix may and its
    proof test passes there; the files it changed are recorded, so that the combined patch holds them."""
    new = []
    try:
        changed, broken = tree_changes(tree, before, protected(pr), new)
        if broken or not changed:
            return False
        for rel in new:
            (tree / rel).unlink(missing_ok=True)
        check = tested_copy(pr, tree, tree.with_name(tree.name + "-check"))
    except (OSError, shutil.Error):
        return False
    if not passed_cleanly(
        run_test_file(
            pr, check, f["proof"]["path"], f["proof"]["source"], 300, f"rebase-{f['ref']}"
        )
    ):
        return False
    files = {
        rel: (inside(tree, rel).read_bytes() if inside(tree, rel).is_file() else None)
        for rel in changed
    }
    f["fix"]["rebased"] = sorted(changed)  # the files its fix changed in this combined copy
    return write_files(copy, files, f["proof"])


def write_files(copy, files, proof) -> bool:
    """A fix's files as they came out, and its proof, written into copy (never through a link)."""
    try:
        for rel, data in files.items():
            path = inside(copy, rel)
            if data is None:
                path.unlink(missing_ok=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
        inside(copy, proof["path"]).parent.mkdir(parents=True, exist_ok=True)
        inside(copy, proof["path"]).write_text(proof["source"])
    except (OSError, ValueError):
        return False
    return True


def needs_rebuild(pr, fixing, got) -> bool:
    """After a review: put the fixes together again only if it failed one, or the build is stale."""
    failed = any((f.get("review_verdict") or {}).get("verdict") == "fail" for f in fixing)
    return failed or not together_is_current(pr, got)
