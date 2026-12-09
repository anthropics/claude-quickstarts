"""Offline tables of cases for the crew's decision rules and its hook: proof_rule, fix_rule,
review_rule, tier_of and approvers, and guard() refusing a protected edit and a read outside the
folder. No model call, no key and no network."""

import asyncio
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

LEAN = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(LEAN))
pytest.importorskip("claude_agent_sdk")
import pipeline  # noqa: E402
import repo  # noqa: E402
import sandbox  # noqa: E402
from triage import approvers, tier_of  # noqa: E402


def run(passed=0, failed=0, errors=0, skipped=0, timed_out=False, flaky="", ids=()):
    """One test file's run, as sandbox.run_tests counts it."""
    r = sandbox.TestRun(1 if failed or errors else 0, passed, failed, errors, skipped)
    r.timed_out, r.flaky = timed_out, flaky
    r.failures = [{"nodeid": i, "message": "", "text_tail": ""} for i in ids]
    return r


FAILS, PASSES = run(failed=1, ids=["t"]), run(passed=1)
WITH_CONTROL = run(failed=1, passed=1, ids=["t"])


# The proof rule: a regression, new code and a broken promise, and each refusal
@pytest.mark.parametrize(
    "head,base,new_code,promise_at,status",
    [
        (FAILS, PASSES, False, None, "proven"),
        (run(errors=1), PASSES, False, None, "not_proven"),
        (run(failed=1, skipped=1), PASSES, False, None, "not_proven"),
        (PASSES, PASSES, False, None, "not_proven"),
        (run(failed=1, flaky="1 failed, then 1 passed"), PASSES, False, None, "not_proven"),
        (FAILS, FAILS, False, None, "not_proven"),
        (WITH_CONTROL, run(errors=1), True, None, "proven_new"),
        (FAILS, run(errors=1), True, None, "not_proven"),
        (WITH_CONTROL, WITH_CONTROL, False, "the pull request's description", "proven_promise"),
        (WITH_CONTROL, WITH_CONTROL, False, "", "not_proven"),
        (FAILS, WITH_CONTROL, False, "the pull request's description", "not_proven"),
        (WITH_CONTROL, run(errors=1), False, "the project's rules", "not_proven"),
    ],
)
def test_proof_rule(head, base, new_code, promise_at, status):
    assert pipeline.proof_rule(head, base, new_code, promise_at)[0] == status


# The fix rule: "" when the fix stands, else why not
HEAD = {"passed": 1, "failures": [{"nodeid": "t::a"}]}


def fix(verdict="fixed", broken=(), proof=None, head=HEAD, suite_ok=True, patch="p", pinned=()):
    return pipeline.fix_rule(
        verdict, list(broken), proof or run(passed=2), head, suite_ok, patch, pinned
    )


@pytest.mark.parametrize(
    "given,why",
    [
        ({}, ""),
        ({"broken": ["tests/test_a.py"]}, "made changes a fix may not"),
        ({"proof": run(passed=1, failed=1, ids=["t::a"])}, "do not all pass"),
        ({"proof": run(passed=1)}, "do not all pass"),
        ({"proof": run(passed=2, timed_out=True)}, "do not all pass"),
        ({"head": {"passed": 1, "failures": []}}, "do not all pass"),
        ({"pinned": ("tests/test_web.py::t",)}, "own tests fail"),
        ({"suite_ok": False}, "the suite fails"),
        ({"patch": ""}, "no change"),
        ({"verdict": "stuck"}, "did not fix it"),
    ],
)
def test_fix_rule(given, why):
    said = fix(**given)
    assert (why in said) if why else said == ""


# The review rule: a fix fails only on a test that fails with it twice and passes without it
BREAK = run(failed=1, ids=["tests/test_crew_x.py::r"])


@pytest.mark.parametrize(
    "fixed,again,pr,base,kind,result",
    [
        (BREAK, BREAK, PASSES, PASSES, "break", "fail"),
        (BREAK, PASSES, PASSES, PASSES, "break", "pass"),
        (PASSES, PASSES, PASSES, PASSES, "break", "pass"),
        (run(errors=1), run(errors=1), PASSES, PASSES, "break", "fail"),
        (BREAK, BREAK, BREAK, BREAK, "break", "pass"),
        (BREAK, BREAK, BREAK, PASSES, "leftover", "leftover"),
        (BREAK, BREAK, PASSES, PASSES, "leftover", "fail"),
    ],
)
def test_review_rule(fixed, again, pr, base, kind, result):
    runs = {"fixed": fixed, "again": again, "pr": pr, "base": base}
    assert pipeline.review_rule(runs, kind) == result


# The tier: what code measured, then the classifier's worst case
def measured(**given):
    m = {"critical": False, "not_docs": False, "edits_tests": "", "unread": False, "kind": "code"}
    return m | {"cut": False, "lines": 10, "logic_unchanged": True} | given


@pytest.mark.parametrize(
    "m,worst,low_needs,tier",
    [
        (measured(critical=True, kind="docs"), "cosmetic", "no_logic_change", "high"),
        (measured(not_docs=True), "cosmetic", "no_logic_change", "medium"),
        (measured(edits_tests="it edits tests"), "cosmetic", "no_logic_change", "medium"),
        (measured(unread=True, kind="docs"), "cosmetic", "no_logic_change", "medium"),
        (measured(kind="docs"), None, "no_logic_change", "low"),
        (measured(kind="tests"), "cosmetic", "no_logic_change", "medium"),
        (measured(), None, "no_logic_change", "medium"),
        (measured(cut=True), "cosmetic", "no_logic_change", "medium"),
        (measured(), "money_or_data", "no_logic_change", "medium"),
        (measured(), "feature", "no_logic_change", "medium"),
        (measured(lines=101), "cosmetic", "model", "medium"),
        (measured(lines=101, logic_unchanged=False), "cosmetic", "no_logic_change", "medium"),
        (measured(lines=100, logic_unchanged=False), "cosmetic", "model", "low"),
        (measured(lines=500), "cosmetic", "no_logic_change", "low"),
    ],
)
def test_tier_of(m, worst, low_needs, tier):
    assert tier_of(m, worst, low_needs)[0] == tier


@pytest.mark.parametrize(
    "tier,status,flagged,people",
    [
        ("high", "clean", False, 2),
        ("low", "clean", False, 0),
        ("low", "not_proven", False, 0),
        ("low", "skipped", False, 0),
        ("low", "clean", True, 1),
        ("low", "found", False, 1),
        ("low", "error", False, 1),
        ("medium", "clean", False, 1),
    ],
)
def test_approvers(tier, status, flagged, people):
    assert approvers(tier, status, flagged) == people


# The hook: no read outside the session's folder and no edit of a protected file
@pytest.fixture(scope="module")
def pr():
    shop = Path(tempfile.mkdtemp(prefix="tinyshop-")) / "repo"
    shutil.copytree(
        LEAN / "tinyshop", shop, ignore=shutil.ignore_patterns("*.patch", "__pycache__")
    )
    who = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]

    def git(*args):
        subprocess.run(["git", "-C", str(shop), *args], check=True, capture_output=True)  # noqa: S603, S607

    git("init", "-q", "-b", "main")
    git("add", "-A")
    git(*who, "commit", "-q", "-m", "tinyshop")
    git("checkout", "-q", "-b", "pr")
    git(*who, "am", "-q", str(LEAN / "tinyshop" / "demo_pr.patch"))
    made = repo.start(
        shop, "main", "pr", shop.parent / "out", sandbox=False, setup=pipeline.BALANCED
    )
    yield made
    repo.finish(made)


@pytest.mark.parametrize(
    "tool,given,refused",
    [
        ("Read", {"file_path": "/etc/passwd"}, True),
        ("Grep", {"pattern": "key", "path": "../../"}, True),
        ("Edit", {"file_path": "tests/test_web.py", "old_string": "a", "new_string": "b"}, True),
        ("Write", {"file_path": ".github/workflows/ci.yml", "content": ""}, True),
        ("Read", {"file_path": "tinyshop/money.py"}, False),
        ("Edit", {"file_path": "tinyshop/money.py", "old_string": "a", "new_string": "b"}, False),
    ],
)
def test_guard(pr, tool, given, refused):
    s = repo.session(pipeline.SONNET, "x", pipeline.FIX_TOOLS, pr.work_dir, repo.FIXED)
    before = pipeline.guard(pr, s, protected=sandbox.protected(pr))["PreToolUse"][0].hooks[0]
    call = {"tool_name": tool, "tool_input": given, "cwd": str(pr.work_dir)}
    said = asyncio.run(before(call, None, None)).get("hookSpecificOutput") or {}
    assert (said.get("permissionDecision") == "deny") is refused
