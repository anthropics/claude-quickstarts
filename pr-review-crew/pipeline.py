"""A crew of agents reviews one pull request: it finds bugs, proves each with a test our code runs,
scores and fixes them, tests the fixes together, and writes one comment. A person merges.

    python pipeline.py --repo . --base origin/main --head HEAD --out ../crew-out --setup balanced
"""

# Settings: the default setup names each step's model and effort, and the dollar cap
import asyncio
import os
from pathlib import Path

from claude_agent_sdk import ClaudeAgentOptions, HookMatcher, query
from dotenv import load_dotenv

import checks  # tests our code runs: proofs, fixes, every fix together
import earlier  # what a later push carries over: earlier findings, their refs and fixes
import repo  # the pull request: copies, diff, settings from base, the messages agents read
import report  # the comment and report.json
import sandbox  # the jail, what a tool call may touch, test runs, and what each call costs
import solo  # one session that finds, proves and fixes, and how our code reads its commits
import tables  # prints tables as text
import triage  # who approves: what the change touches, its risk tier, and how many people

HAIKU, SONNET, OPUS, FABLE = (
    "claude-haiku-5-5",
    "claude-sonnet-5-5",
    "claude-opus-5-5",
    "claude-fable-5-2",
)
SCORE_LINE = 40  # a proven finding the skeptic scores at this or more (of 100) is fixed
FIND_SHARE = 0.6  # of the cap, what finding may spend, so proving and fixing have money
# A bug hunting agent: its prompt and first words, model and effort, tools, and a second look on big
# changes.
FINDER = {
    "name": "finder",
    "prompt": "find",
    "start": "Run each changed behavior on varied and edge input.",
    "model": SONNET,
    "effort": "xhigh",
    "tools": True,
    "again": True,
    "again_min_lines": 300,
}
FINDER_USERS = FINDER | {
    "name": "users",
    "start": "Start from what callers and users do with the changed code,"
    " and run it the way they would.",
}  # a second finder that starts somewhere else
BALANCED = {
    "finders": [FINDER],  # two or more look at once, and findings in the same place are joined
    "fan_min_lines": 0,  # under this many changed lines, only the first finder runs
    "join": {
        "model": SONNET,
        "effort": "low",
    },  # one call with no tools groups the same fault found twice
    "notes": False,  # with two or more finders: each reads the others' findings before proving
    "notes_drop": False,  # True: a finding every other finder disputes is not proved
    "verifier": {
        "model": SONNET,
        "effort": "medium",
    },  # a fresh session proves every finding (None: the finder)
    # {"model", "effort"}: one call asks if each failing test shows the harm described
    "check_proof": None,
    "skeptic": {"model": OPUS, "effort": "medium"},
    "patcher": {
        "model": SONNET,
        "effort": "high",
        "per": "bug",
    },  # "file": one session fixes a file's bugs
    "reviewer": {"model": SONNET, "effort": "medium"},  # None: fixes are not reviewed
    # {"model", "effort"}: a review's failing test must show the harm it claims
    "check_review": None,
    "repair": {
        "most": 4
    },  # on the patcher's model and effort; None: a failed fix gets no second try
    "classifier": {"model": HAIKU, "effort": "low"},  # how many people must approve
    "one_session": None,  # {"model", "effort"}: one session does every step, and code checks it
    "cap": 6.0,
    "minutes": 30,  # dollars and minutes for one pull request; past either, the crew stops
}

# The other setups: cheap, thorough, opus_only and fan_out, each a change to the default
SETUPS = {
    "cheap": BALANCED
    | {
        "finders": [FINDER | {"effort": "high"}],
        "skeptic": {"model": HAIKU, "effort": "xhigh"},
        "patcher": {"model": HAIKU, "effort": "low", "per": "bug"},
        "cap": 3.0,
        "minutes": 25,
    },
    "balanced": BALANCED,
    "thorough": BALANCED
    | {
        "finders": [FINDER | {"model": FABLE, "effort": "high"}],
        "skeptic": {"model": FABLE, "effort": "medium"},
        "patcher": {"model": FABLE, "effort": "medium", "per": "bug"},
        "cap": 14.0,
        "minutes": 40,
    },
    "opus_only": BALANCED
    | {step: {"model": OPUS, "effort": "medium"} for step in ("verifier", "skeptic", "reviewer")}
    | {
        "finders": [FINDER | {"model": OPUS, "effort": "high"}],
        "patcher": {"model": OPUS, "effort": "high", "per": "bug"},
        "join": {"model": OPUS, "effort": "low"},
        "classifier": {"model": OPUS, "effort": "low"},
        "cap": 8.0,
    },
    # added after the first results: balanced with a second bug hunting agent that starts from
    # callers and users
    "fan_out": BALANCED | {"finders": [FINDER, FINDER_USERS], "fan_min_lines": 0, "cap": 9.0},
    # one Opus session finds, proves and fixes; our code applies the proof and fix rules
    "one_session": BALANCED
    | {step: None for step in ("verifier", "skeptic", "reviewer", "repair")}
    | {"one_session": {"model": OPUS, "effort": "high"}, "cap": 5.0},
}
TOOLS, FIX_TOOLS = ["Read", "Grep", "Glob", "Bash"], ["Read", "Grep", "Glob", "Bash", "Edit"]
# prompts/*.md by name: triage, find, again, join, notes, prove, crosscheck, skeptic, ...
PROMPTS = repo.prompt_files()
# a step that ended with no answer: the cap, the clock or the SDK stopped it
Stopped = sandbox.Stopped


# Find: each finder looks at the pull request, and on a big one looks again in the same session
async def find(pr):
    """Two or more finders run at once, 4 s apart, so the first writes the cache the others read.
    Returns each finder's session by name: it proves what it found, unless a verifier does."""
    finders = pr.setup["finders"][
        : 1 if repo.changed_lines(pr) < pr.setup["fan_min_lines"] else None
    ]
    sessions, letters = {}, checks.Letters([spec["name"] for spec in finders])

    async def one(spec, delay):
        await asyncio.sleep(delay)
        name, first, second = (
            spec["name"],
            room(spec, 1.3, 80, OPUS, "high"),
            room(spec, 0.6, 80, OPUS, "high"),
        )
        prove = room(spec, 1.5 if len(finders) == 1 else 1.3, 0, OPUS, "high")[
            "dollars"
        ]  # at least, to prove
        tools = (
            TOOLS if spec["tools"] else []
        )  # no tools: one call on the title, description and diff
        s = sessions[name] = repo.session(
            spec["model"],
            PROMPTS[spec["prompt"]],
            tools,
            pr.work_dir,
            repo.FOUND,
            effort=spec["effort"],
            prove_dollars=prove,
            name=name,
            **first,
        )
        s["settings"] = '{"bashOutputMaxChars": 128000}'  # its hook sees all of a command's output
        s["hooks"] = guard(
            pr, s, own=sandbox.own_folder(pr, name), shell_most=sandbox.SHELL_MOST, warn=True
        )
        again = spec["again"] and repo.changed_lines(pr) >= spec["again_min_lines"]
        looks = [
            (
                f"find:{name}",
                repo.find_message(pr, spec["start"], letters.of(name), paste=not tools),
                first["dollars"],
                name,
            ),
            (f"find:{name}:again", PROMPTS["again"], second["dollars"], f"{name}:again"),
        ]
        for step, message, dollars, role in looks[: 1 + again]:
            if step.endswith(":again") and not s["id"]:
                break  # the first look never answered: nothing to look at again
            s.update(dollars=dollars, finding=True)
            try:
                items = (await ask(pr, step, message, s)).get("items", [])
            except Stopped as stop:
                pr.incomplete.append(f"{step} ({stop})")
                items = []
            checks.keep_found(
                pr, items, step, letters.of(role)
            )  # B1, B2 ... for the first look, C1 ... next
        s.update(finding=False, dollars=first["dollars"])

    await asyncio.gather(*(one(spec, 4 * i) for i, spec in enumerate(finders)))
    return sessions


# Join copies: findings two finders raised in one function, grouped by one call with no tools
async def join(pr, sessions):
    async def one(fs):
        spec = pr.setup["join"]
        s = repo.session(
            spec["model"],
            PROMPTS["join"],
            [],
            sandbox.no_files(),  # no tools: an empty folder, never a copy
            repo.GROUPS,
            effort=spec["effort"],
            **room(spec, 0.1, 2, SONNET, "low"),
        )
        try:
            answer = await ask(pr, f"join:{fs[0]['ref']}", repo.join_message(fs), s)
        except Stopped as stop:
            return pr.incomplete.append(f"join:{fs[0]['ref']} ({stop})")
        checks.join_groups(
            pr, fs, answer, sessions, pr.setup["finders"]
        )  # kept by the cheapest finder working

    await checks.at_once(pr, [one(fs) for fs in checks.shared_places(pr)])


# Compare notes: each finder reads the others' findings in its own session, before any proving
async def notes(pr, sessions):
    """Only when finders compare notes and someone found something. Each finder's session says of
    each other finder's finding whether it agrees, disputes or is unsure, backed by a line or a run,
    and files what the notes made it notice. Two are joined only when fixing one fixes the other."""
    found = [f for f in pr.findings.values() if f["status"] == "open"]
    if not (pr.setup["notes"] and found and len(sessions) > 1):
        return
    names = list(sessions)
    letters = checks.Letters(
        [*names, *(f"{n}:again" for n in names), *(f"{n}:notes" for n in names)]
    )

    async def one(name, s):
        theirs = [f for f in found if checks.owner_of(f) != name]
        if not (theirs and s["id"]):
            return
        s.update(
            schema=repo.FOUND, **room(s, 0.6, 80, OPUS, "high")
        )  # the session's own model and effort
        try:
            answer = await ask(
                pr, f"find:{name}:notes", repo.notes_message(PROMPTS["notes"], theirs), s
            )
        except Stopped as stop:
            return pr.incomplete.append(f"find:{name}:notes ({stop})")
        items = [i for i in answer.get("items") or [] if isinstance(i, dict)]
        checks.take_notes(
            pr, name, items, theirs, sessions, pr.setup["finders"]
        )  # stances and joins
        new = [i for i in items if i.get("stance") == "found"]
        checks.keep_found(
            pr, new, f"find:{name}:notes", letters.of(f"{name}:notes")
        )  # what the notes made it see

    await checks.at_once(pr, [one(name, s) for name, s in sessions.items()])
    if pr.setup["notes_drop"]:  # a finding every other finder disputed is not proved
        checks.drop_disputed(pr, [name for name, s in sessions.items() if s["id"]])


# Prove: a test for each finding, by its finder or by the verifier; our code runs every test
async def prove(pr, sessions, copies=True):
    """A finding is proved in the session that found it (or, with a verifier, in one fresh session),
    eight at a time, with one more try for those whose test did not prove them. A finding no test
    proves is listed in the comment, folded away."""
    if (spec := pr.setup["verifier"]) and "verifier" not in sessions:
        sessions["verifier"] = verifier(pr, spec)

    async def own(name, s):
        s["tools"] = TOOLS  # a finder that looked with no tools proves with them
        todo_all = [
            f
            for f in pr.findings.values()
            if f["status"] == "open" and name in (checks.owner_of(f), "verifier")
        ]
        if todo_all and not s["id"] and name != "verifier":
            return [
                checks.settle(pr, f, "not_proven", "the finder's session had stopped")
                for f in todo_all
            ]
        checks.room_to_prove(s, len(todo_all))  # more findings, more turns and dollars
        lead = (
            repo.first_message(pr) + "\n" if not s["id"] else ""
        )  # a fresh verifier reads the pull request first
        for step, todo, message in checks.proving_turns(
            pr, todo_all, PROMPTS["prove"], f"find:{name}", lead
        ):
            try:
                answer = await ask(pr, step, message, s)
            except Stopped as stop:
                pr.incomplete.append(f"{step} ({stop})")
                return [
                    checks.settle(
                        pr, f, "not_proven", f"proving stopped before its test ran ({stop})"
                    )
                    for f in todo_all
                    if f["status"] == "open"
                ]
            await asyncio.to_thread(
                checks.run_proofs, pr, s, todo, answer.get("items") or [], proof_rule
            )

    proving = (
        {"verifier": sessions["verifier"]} if spec else sessions
    )  # who proves: the verifier, or each finder
    await checks.at_once(pr, [own(name, s) for name, s in proving.items()])
    if copies and checks.next_copies(
        pr, sessions
    ):  # a kept finding not proven gives way to its first copy
        await prove(pr, sessions, copies=False)
    checks.unproven(pr)  # any left open: no finder's session was left to prove it


def verifier(pr, spec):
    """The verifier's fresh session: the prove step's limits, its own folder and the finder's
    hook."""
    lim = room(spec, 1.5, 40, OPUS, "high")
    s = repo.session(
        spec["model"],
        PROMPTS["verify"],
        TOOLS,
        pr.work_dir,
        repo.PROVED,
        effort=spec["effort"],
        prove_dollars=lim["dollars"],
        name="verifier",
        **lim,
    )
    s["settings"] = '{"bashOutputMaxChars": 128000}'
    s["hooks"] = guard(
        pr, s, own=sandbox.own_folder(pr, "verifier"), shell_most=sandbox.SHELL_MOST, warn=True
    )
    return s


# The proof rule: three kinds of proof, decided by code from two runs of the test
def proof_rule(head, base, new_code, promise_at=None):
    """head and base: the test file's runs on the pull request and on base. A regression fails
    on the pull request and passes on base. New code, which base lacks, fails while a control test
    beside it passes. A broken promise fails on both sides, its control passes, and the promise it
    quotes is found by code where the pull request states it (promise_at; None: none quoted).
    Each side that could prove runs twice; two runs that differ prove nothing."""
    for side, r in (("the pull request", head), ("base", base)):
        if r.flaky:
            return "not_proven", f"the test is flaky: its two runs on {side} differ ({r.flaky})"
    if head.errors or head.skipped or not head.failed:
        return "not_proven", sandbox.not_a_clean_failure(head)
    if new_code:
        status, why = (
            ("proven_new", "fails on the new code, and its control passes")
            if head.passed
            else ("not_proven", "new code needs a control test that passes")
        )
    elif base.failed or base.errors or base.skipped or not base.passed:
        status, why = (
            "not_proven",
            "the test does not pass on base, so it does not isolate this change",
        )
    else:
        return "proven", "fails on the pull request and passes on base"
    if status != "not_proven" or promise_at is None:
        return status, why
    if not promise_at:
        return status, (
            f"{why}; its promise is not found word for word in what the pull request"
            " adds, its description or the project's rules"
        )
    if not head.passed:
        return status, "a promise's proof needs a control test that passes"
    if base.errors or not base.failed:
        return status, why
    return "proven_promise", (
        f"fails on the pull request and on base alike, against a promise"
        f" quoted from {promise_at}, and its control passes"
    )


# Cross-check: one call with no tools asks whether a failing test shows the harm claimed
async def crosscheck(pr, step, claim, test, output, spec):
    """(shows, why): shows is False only when the call says the failure does not show the harm."""
    s = repo.session(
        spec["model"],
        PROMPTS["crosscheck"],
        [],
        sandbox.no_files(),  # no tools: an empty folder, never a copy
        repo.CHECKED,
        effort=spec["effort"],
        **room(spec, 0.1, 2, SONNET, "low"),
    )
    try:
        answer = await ask(pr, step, repo.crosscheck_message(claim, test, output), s)
    except Stopped as stop:  # no answer: the step after decides, as if it said unsure
        pr.incomplete.append(f"{step} ({stop})")
        return True, ""
    return answer.get("shows") != "no", str(answer.get("why") or "")


async def check_proofs(pr):
    """After proving: a proof whose failing assertion does not show the harm its finding describes
    is set aside as not proven."""
    if not (spec := pr.setup.get("check_proof")):
        return
    proven = [f for f in pr.findings.values() if f["status"].startswith("proven")]
    said = await checks.at_once(
        pr,
        [
            crosscheck(
                pr,
                f"check:{f['ref']}",
                f"{f['headline']}\n{f['evidence']}",
                f["proof"]["source"],
                f["proof"].get("head_tail", ""),
                spec,
            )
            for f in proven
        ],
    )
    for f, (shows, why) in zip(proven, said, strict=True):
        f["proof_check"] = why
        if not shows:
            checks.settle(
                pr, f, "not_proven", f"its failing test does not show the harm described: {why}"
            )


async def review_holds(pr, f, said, runs):
    """After a review's fail: False when the cross-check says the failure does not show the harm
    the review claims, so the fix stands."""
    if not (spec := pr.setup.get("check_review")):
        return True
    shows, f["review_check"] = await crosscheck(
        pr, f"check:review:{f['ref']}", said["harm"], said["test"], runs["fixed"].tail, spec
    )
    return shows


# The skeptic: one session scores every proven finding; one line decides
async def skeptic(pr):
    """Scores from 0 to 100 the chance that the maintainers would call each proven finding a bug
    worth fixing. At SCORE_LINE or more it is fixed; under it, set aside; a copy joins its first."""
    proven = [f for f in pr.findings.values() if f["status"].startswith("proven")]
    if not (n := len(proven)):
        return
    spec = pr.setup["skeptic"]  # more findings, more turns and dollars
    s = repo.session(
        spec["model"],
        PROMPTS["skeptic"],
        TOOLS,
        pr.work_dir,
        repo.SCORED,
        effort=spec["effort"],
        **room(spec, round(min(3.0, 0.3 + 0.12 * n), 2), min(120, 10 + 4 * n), OPUS, "medium"),
    )
    s["hooks"] = guard(pr, s, own=sandbox.own_folder(pr, "skeptic"))
    said, text = {}, repo.skeptic_message(pr, proven)
    for step in ("skeptic", "skeptic:again"):  # once more for any finding it left out
        try:
            answer = await ask(pr, step, text, s)
        except Stopped as stop:  # what it said stands; the rest are held for a person
            pr.incomplete.append(f"{step} ({stop})")
            break
        said |= {str(i.get("ref")): i for i in answer.get("items") or [] if isinstance(i, dict)}
        if not (left := ", ".join(f["ref"] for f in proven if f["ref"] not in said)):
            break
        text = repo.LEFT_OUT.format(refs=left)
    for f in proven:
        item, into = (
            said.get(f["ref"]) or {},
            repo.copy_of(said, f["ref"], {g["ref"] for g in proven}),
        )
        f["skeptic"], f["intent_quote_found"] = (
            item,
            checks.quote_where(pr, item.get("intent_quote")),
        )
        if into:  # the same fault as another: shown under it, and checked by test after fixing
            f.update(status="merged", why=f"same bug as {into}", joined_status=f["status"])
        elif not isinstance(item.get("score"), int):
            f["held"] = (
                "the skeptic gave it no score: shown as proven and left for a person, not fixed"
            )
            pr.incomplete += [] if item else [f"skeptic (no entry for {f['ref']})"]
        elif item["score"] < SCORE_LINE:
            f.update(
                status="not_grounded",
                why=f"score {item['score']} is under the line of {SCORE_LINE}"
                " at which a finding is fixed",
            )
        repo.reword(pr, f, item)  # the skeptic's clearer headline, where it names a real line


# The patcher: a session a bug (or a file) fixes each finding, from the last fix that stood
async def fix_all(pr):
    """Every finding the skeptic passed, fixed file by file; the files at the same time."""
    fixing = [
        f
        for f in pr.findings.values()
        if f["status"].startswith("proven") and not f.get("held") and not f.get("carried")
    ]
    by_file = {}
    for f in fixing:
        f["notes"] += repo.sibling_notes(pr, f)  # other findings in its file, and any intent quoted
        by_file.setdefault(f["file"], []).append(f)
    sessions = {}
    for made in await checks.at_once(pr, [fix_file(pr, group) for group in by_file.values()]):
        sessions |= made
    return fixing, sessions


async def fix_file(pr, group):
    """Per "file", one session fixes each finding in turn; per "bug", each gets a fresh session.
    Either way each copy starts from the last fix on this file that stood."""
    s, start = None, earlier.start_for(pr, group)  # a carried fix on this file stood there
    spec, made = pr.setup["patcher"], {}
    for f in group:
        if start and await checks.fixed_by_earlier(
            pr, f, start
        ):  # an earlier fix already passes its test
            continue
        tree = await checks.copy_for_fix(
            pr, f, start
        )  # the pull request, or where the last fix stood
        if later := s is not None and spec.get("per") != "bug":
            s["cwd"] = tree
        else:
            s = repo.session(
                spec["model"],
                PROMPTS["patch"],
                FIX_TOOLS,
                tree,
                repo.FIXED,
                effort=spec["effort"],
                **patcher_room(pr),
            )
            s["hooks"] = guard(pr, s, protected=sandbox.protected(pr))
        made[f["ref"]] = s
        try:
            answer = await ask(
                pr,
                f"fix:{f['ref']}",
                repo.patch_message(pr, f, tree, later and start is not None),
                s,
            )
        except Stopped as stop:  # the cap ends this fix, not the others
            checks.capped(pr, f, stop)
            continue
        f["fix"] = await asyncio.to_thread(checks.judge_fix, pr, f, tree, answer, fix_rule)
        start = (
            tree if f["fix"]["status"] == "fixed" else start
        )  # the next fix on this file starts here
    return {
        f["ref"]: made.get(f["ref"], s) for f in group
    }  # repair resumes the session that wrote each fix


# The fix rule: a fix stands on what changed and what ran, never on the patcher's word
def fix_rule(verdict, broken, proof, head, suite_ok, patch, pinned=()):
    """Why the fix does not stand, or "" when it does. proof: the proof file's run on the fix;
    head: its run on the pull request. Every test that failed there must pass now, and as many
    others pass as passed there; the tests near the change pass (or fail only as they did before
    the fix); tests are never edited. pinned: the pull request's own tests that fail with it."""
    if broken:
        return (
            "it made changes a fix may not (protected, deleted, linked or oddly named files, or"
            " a mode the file system won't set back): " + ", ".join(broken)
        )
    claimed = {x.get("nodeid") for x in head.get("failures") or []}
    still = {x.get("nodeid") for x in proof.failures}
    if (
        not claimed
        or proof.timed_out
        or claimed & still
        or proof.passed < len(claimed) + (head.get("passed") or 0)
    ):
        return "the tests that failed for the reported reason do not all pass"
    if pinned:  # either the code or the pull request's own test is wrong: a person decides which
        return (
            f"the pull request's own tests fail with it ({', '.join(pinned[:5])});"
            " a person decides which is right"
        )
    if not suite_ok:
        return "the suite fails or did not run"
    if not patch:
        return "no change"
    if verdict != "fixed":
        return "the patcher did not fix it"
    return ""


# The review: one reviewer reads every fix together, and fails a fix only with a test
async def review(pr, fixing, got, only=None):
    """The reviewer may fail a fix only with a test, which our code runs on the combined copy twice,
    before that fix and on base; the review rule decides what the runs show."""
    members = [
        f for f in fixing if f["ref"] in got["applied"] and (only is None or f["ref"] in only)
    ]
    # carried fixes ride along with new ones
    members = members if any(not f.get("carried") for f in members) else []
    if not members or not (spec := pr.setup["reviewer"]):  # reviewer None: no review
        return
    lim = room(
        spec, **checks.review_limits(members), model=SONNET, effort="medium"
    )  # more fixes, more room
    s = repo.session(
        spec["model"],
        PROMPTS["review"],
        TOOLS,
        await asyncio.to_thread(checks.review_copy, pr, got),
        repo.REVIEWED,
        effort=spec["effort"],
        **lim,
    )
    s["hooks"] = guard(pr, s, protected=["**"], warn=True)  # reads, runs, writes only its folder
    try:
        answer = await ask(pr, "review", repo.review_message(pr, members), s)
    except Stopped as stop:  # each fix then reads as not reviewed
        answer = {"verdict": "could_not_test"}
        pr.incomplete.append(f"review ({stop})")
    said_all = answer.get("verdict") or "could_not_test"
    for f in members:  # a fix the reviewer did not name with a test passed its review
        f["review_verdict"] = {"verdict": "pass" if said_all == "fail" else said_all}
    for f, item, test in checks.named_fails(pr, answer, members, s["cwd"]):  # one test a fix
        runs = await asyncio.to_thread(checks.review_runs, pr, f, test, got["copy"])
        said = {"kind": item["kind"], "harm": item.get("harm", ""), "test": test}
        verdict = review_rule(runs, item["kind"])
        checks.keep_review_test(f, said, runs, verdict)  # report.json: the test and its four runs
        f["review_verdict"] = {"verdict": "objected"}  # named, but its test failed nothing
        if verdict == "leftover":
            f["leftover"], f["review_verdict"] = (
                said,
                {"verdict": "leftover"},
            )  # stands, incomplete: repair extends it
        elif verdict == "fail" and await review_holds(pr, f, said, runs):
            f["review_verdict"], f["review"] = {"verdict": "fail", "kind": item["kind"]}, said
            checks.take_out(
                pr, f, "the review's test fails on it"
            )  # with any fix that leaned on it


def review_rule(runs, kind):
    """ "fail" when the review's test does not pass with the fix, twice (it fails, errors or hangs),
    and passes cleanly without it, before the fix or on base. "leftover" when the reviewer says the
    harm was there before the fix and the test fails cleanly with the fix and before it, not from a
    break in its own file: the fix stays and goes to repair. Otherwise "pass"."""
    with_fix = (runs["fixed"], runs["again"])
    if kind == "leftover" and all(map(checks.fails_cleanly, (*with_fix, runs["pr"]))):
        return "leftover"
    if not all(map(checks.does_not_pass, with_fix)):
        return "pass"
    if any(map(sandbox.passed_cleanly, (runs["pr"], runs["base"]))):
        return "fail"
    return "pass"  # it fails without the fix too: not a harm this fix made


# Repair: a fix that did not stand gets one more turn, in the session that wrote it
def why_again(f):
    """Why a fix gets one more turn, or "" when it stands or the patcher called it no bug; the
    reason goes into the repair's message."""
    fix = f.get("fix") or {}
    if fix.get("fixed_by") and fix.get("taken_out"):  # its own turn, now that the shared fix is out
        return f"the fix it shared, {fix['fixed_by']}'s, was taken out: {fix['taken_out']}"
    if f.get("unjoined") and not fix:
        return (
            f"it was joined into {f['unjoined']} as the same fault, but its proof still fails with"
            " every fix together, so it is another fault and has no fix yet"
        )
    if f.get("leftover") and fix.get("status") == "fixed":
        return (
            "the review's test still fails with your fix in: "
            f"{sandbox.shown(f['leftover']['test'], 800)}"
        )
    if f.get("review"):
        return f"the review's test fails on it: {sandbox.shown(f['review']['test'], 800)}"
    if fix.get("patcher_verdict") == "stuck":
        return f"you answered stuck: {sandbox.shown(str(fix.get('summary', '')), 300)}"
    if (
        fix
        and fix.get("status") != "fixed"
        and fix.get("patcher_verdict") != "not_a_bug"
        and not fix.get("fixed_by")
    ):
        return sandbox.shown(str(fix.get("summary") or "it did not pass its checks"), 400)
    return ""


async def repair(pr, sessions):
    """At most spec["most"] fixes, one at a time, each checked as a first fix is; the refs repaired.
    The session that wrote the fix goes on, on the repair's model and effort (on Managed Agents, a
    different model or effort starts a fresh session)."""
    if pr.setup["repair"] is None:  # a fix that did not stand stays out
        return []
    spec = (
        pr.setup["patcher"] | pr.setup["repair"]
    )  # the patcher's model and effort, unless it names its own
    todo = [
        (f, why, checks.repair_session(sessions, f, spec, PROMPTS["patch"], FIX_TOOLS))
        for f in pr.findings.values()
        if f["status"].startswith("proven") and not f.get("held") and (why := why_again(f))
    ]
    todo = [(f, why, s) for f, why, s in todo if s][: spec["most"]]
    for f, why, s in todo:
        partial = (
            bool(f.get("leftover")) and f["fix"].get("status") == "fixed"
        )  # extend the fix it has
        try:
            tree = await asyncio.to_thread(checks.repair_copy, pr, f, partial)
        except OSError as error:  # a proof path that leads outside the copy: no repair
            pr.log(f"fix:{f['ref']}:repair: {sandbox.shown(str(error), 200)}")
            continue
        s.update(
            cwd=tree,
            model=spec["model"],
            effort=spec["effort"],
            schema=repo.FIXED,
            **room(spec, 0.5, 30, SONNET, "medium"),
        )
        s["hooks"] = guard(pr, s, protected=sandbox.protected(pr))
        try:
            answer = await ask(
                pr, f"fix:{f['ref']}:repair", repo.repair_message(pr, f, tree, why, partial), s
            )
        except Stopped as stop:
            pr.incomplete.append(f"fix:{f['ref']}:repair ({stop})")
            continue
        checks.take_repair(
            pr, f, partial, await asyncio.to_thread(checks.judge_fix, pr, f, tree, answer, fix_rule)
        )
    return [f["ref"] for f, _, _ in todo]


# The classifier: code measures the change, Claude names the worst case, code sets the tier
RISK = repo.schema(
    worst=list(triage.WORST), reason=str
)  # the classifier's answer (not triage.WORST, its words)


async def classify(pr):
    """Runs beside find. Only docs, lockfiles or tests: code alone rates it. Any other change goes
    to the model once, with the diff and what code measured; code turns its answer into low, medium
    or high. The tier sets how many people approve (report.py), never which models review."""
    rules = triage.settings(
        pr.config
    )  # crew.toml on base: mode, critical areas, reviewers, low_needs
    try:
        m = await asyncio.to_thread(
            triage.measure, pr, rules["critical"]
        )  # the import graph, no model
    except Exception as error:  # noqa: BLE001 - then code alone decides (triage.verdict)
        return pr.log(f"classify: not measured ({type(error).__name__}: {error})")
    answer = {}
    if m["kind"] == "code":
        spec = pr.setup["classifier"]
        s = repo.session(
            spec["model"],
            PROMPTS["triage"],
            [],
            sandbox.no_files(),  # no tools: an empty folder, never a copy
            RISK,
            effort=spec["effort"],
            **room(spec, 0.2, 2, HAIKU, "low"),
        )
        try:
            answer = await ask(pr, "classify", triage.message(pr, m), s)
        except Stopped as stop:
            pr.log(f"classify: {stop}")
        pr.incomplete[:] = [
            i for i in pr.incomplete if not i.startswith("classify")
        ]  # no answer: medium
    tier, why = triage.tier_of(m, answer.get("worst"), rules["low_needs"])
    tiers = {
        need: triage.tier_of(m, answer.get("worst"), need)[0] for need in triage.LOW_NEEDS
    }  # for comparing
    pr.triage = m | {
        "worst": answer.get("worst"),
        "reason": answer.get("reason", ""),
        "tier": tier,
        "why": why,
        "tiers": tiers,
    }
    pr.log(f"classify: {tier}, {why}")


# review_pr(): the whole crew for one pull request
async def review_pr(pr):
    classified = asyncio.create_task(classify(pr))  # beside find: it picks people, not models
    pr.calls.add(classified)  # stopped at the clock with the rest
    if pr.stop_after == "classify":
        pr.skip_reason = "only the classifier ran (--stop-after classify)"
    # nothing to review (only docs or lockfiles, nothing new since the last review) or classify only
    if pr.skip_reason:
        await classified
        # earlier findings' tests again, no model
        await asyncio.to_thread(earlier.carry, pr, fix_rule)
        return report.write(pr, await earlier.offer(pr))
    if pr.setup.get("one_session"):  # one session does every step; our code checks what it claims
        return await alone(pr, classified)
    head = asyncio.create_task(
        asyncio.to_thread(checks.head_failures, pr)
    )  # the suite on the PR, once
    patcher = pr.setup["patcher"] | patcher_room(pr)
    got, rebase = (
        None,
        checks.rebaser(pr, ask, guard, patcher, PROMPTS["patch"], FIX_TOOLS),
    )  # for fixes that clash
    try:
        sessions = await find(pr)
        if len(sessions) > 1:
            await join(pr, sessions)
            await notes(pr, sessions)
        await prove(pr, sessions)
        await check_proofs(pr)
        await skeptic(pr)
        # earlier findings' tests again, no model
        await asyncio.to_thread(earlier.carry, pr, fix_rule)
        fixing, by_ref = await fix_all(pr)
        # earlier fixes that stand again go first, as they were made first
        fixing = earlier.kept(pr) + fixing
        sessions |= by_ref
        got = pr.together = await checks.put_together(
            pr, fixing, rebase
        )  # every fix on one copy, tested
        await asyncio.to_thread(checks.check_joins, pr, got, SCORE_LINE)
        if got:
            await review(pr, fixing, got)
            if checks.needs_rebuild(
                pr, fixing, got
            ):  # a fix the review failed comes out; no rebase now
                got = pr.together = await checks.put_together(pr, fixing)
        if repaired := await repair(pr, sessions):
            fixing = earlier.carried_first(
                f
                for f in pr.findings.values()
                if f["status"].startswith("proven") and not f.get("held")
            )
            got = pr.together = await checks.put_together(pr, fixing, rebase)
            if got:  # the repaired fixes are checked as the first ones were
                again = await asyncio.to_thread(checks.recheck_kept, pr, repaired, got, review_rule)
                await review(pr, fixing, got, only=again)
                if checks.needs_rebuild(pr, fixing, got):
                    got = pr.together = await checks.put_together(pr, fixing)
    except Stopped as stop:
        pr.incomplete.append(str(stop))
    try:
        await head
    except Stopped as stop:  # the suite's run on the pull request was the one whose jail did not end
        pr.incomplete.append(str(stop))
    await classified
    if pr.suite_ran_nothing:  # silence would mean nothing: the project's tests ran no test
        pr.incomplete.append(pr.suite_ran_nothing)
    return report.write(pr, got)


# Run the crew on one pull request (from Python: await run(".", "main", "pr", setup="cheap"))
async def run(
    repo_dir, base, head, out=None, setup="balanced", **given
):  # copies, diff and facts, then the crew
    chosen = SETUPS[setup] if isinstance(setup, str) else setup  # a name, or a setup of your own
    pr = repo.start(
        repo_dir,
        base,
        head,
        out,
        **{"setup": chosen, "cap": chosen["cap"], "minutes": chosen.get("minutes", 25)} | given,
    )
    return await report.within_minutes(pr, review_pr(pr))


# Limits: each step's dollars and turns follow its model's price and its effort by one rule
EFFORT = {"low": 0.5, "medium": 0.75, "high": 1.0, "xhigh": 1.5, "max": 2.0}


def room(spec, dollars, turns, model, effort):
    """dollars and turns, written for model at effort, moved to spec's model and effort. Dollars
    follow price and effort; turns follow effort and never shrink. A session given too small a
    budget stops early and reports less, so at the same effort no model gets less than a quarter of
    Opus's dollars."""
    more = EFFORT.get(spec["effort"], 1.0) / EFFORT.get(effort, 1.0)
    weight = sandbox.price_weight(spec["model"]) / sandbox.price_weight(model) * more
    return {"dollars": round(dollars * weight, 2), "turns": round(turns * max(1.0, more))}


def patcher_room(pr):
    """A patcher's dollars and turns, written for Sonnet at medium effort."""
    return room(pr.setup["patcher"], 1.0, 40, SONNET, "medium")


# ask(): every step is one query() on the Agent SDK; what it costs counts against the cap
async def ask(pr, step, message, s):
    """One query in session s: a new session when s["id"] is None, else that session resumed.
    Returns the step's structured answer, or {} when it gave none. However it ends, it returns or
    raises only once no command of it runs in the session's folder, which our code reads next."""
    try:
        answer = await one_query(pr, step, message, s)
    finally:
        ended = await sandbox.own_thread(sandbox.commands_ended, pr, s)
    if not ended:
        raise Stopped(f"a command's jail did not end after {step}, so this step stops")
    return answer


UNCHECKED = ("no_check_in_session", "no_verdict")  # "nobody_to_ask" is a person's approval, not auto mode's check
UNCHECKED_HELP = (
    " did not run. Run the review again, have any gateway or proxy pass auto mode's check through,"
    " or set CREW_PERMISSION_MODE=dontAsk"
)


def note_unchecked(pr, step, result):
    """A step with calls that auto mode could not check did not finish, since those calls did not run. A command
    whose check timed out is listed only when no command ran after it. Each result adds one short note, and only
    the first note says what to do. Results on Managed Agents have no such list."""
    n = sum(
        isinstance(d, dict) and d.get("auto_mode_unchecked") in UNCHECKED
        for d in getattr(result, "permission_denials", None) or ()
    )
    if n:
        told = any(UNCHECKED_HELP in i for i in pr.incomplete)
        note = f"{step.removesuffix(':last')} (auto mode could not check {n} call{'s' if n > 1 else ''}"
        pr.incomplete.append(f"{note})" if told else f"{note}, so {'they' if n > 1 else 'it'}{UNCHECKED_HELP})")


async def one_query(pr, step, message, s):
    budget = sandbox.grant(pr, step, s, FIND_SHARE)  # within the cap
    sandbox.new_query(s)  # no call of an earlier query of this session starts now
    try:  # a command of the last call, or of the pull request's tests, may have left them here
        sandbox.clear_for_cli(Path(s["cwd"]), keep=(".git",) if s.get("name") == solo.NAME else ())
    except OSError as error:  # the CLI never starts in a folder that still holds them
        raise sandbox.Stopped(f"what the CLI would run could not be taken out of its folder ({error})") from error
    if os.environ.get("CREW_RUNTIME", "sdk") == "managed":  # the same step on Claude Managed Agents
        import managed  # noqa: PLC0415 - only this runtime needs it

        stream = managed.query_managed(pr, step, message, s)
    else:
        auto = sandbox.auto_mode()  # auto mode decides which commands and edits run
        shell = (
            {  # the jail, and the time limit that guard's rewrite sets in dontAsk mode
                "CLAUDE_CODE_SHELL_PREFIX": sandbox.session_prefix(pr, s),
                "BASH_DEFAULT_TIMEOUT_MS": str(sandbox.SHELL_SECONDS * 1000),
            }
            if auto and "Bash" in s["tools"]
            else {}
        )
        options = ClaudeAgentOptions(
            model=s["model"],
            system_prompt=s["system"],
            tools=s["tools"],
            allowed_tools=[t for t in s["tools"] if t in ("Read", "Grep", "Glob")]
            if auto
            else s["tools"],
            hooks=s["hooks"],
            cwd=str(s["cwd"]),
            resume=s.get("id"),
            effort=s.get("effort"),
            max_turns=s["turns"],
            max_budget_usd=budget,
            include_partial_messages=True,  # each reply's end: the dollars line counts the output of every reply but the current one
            output_format={"type": "json_schema", "schema": s["schema"]},  # the answer's shape
            setting_sources=[],  # no settings or CLAUDE.md from the pull request's checkout
            settings=s.get("settings"),
            verbatim_prompts=True,  # an @path in its text is only text
            permission_mode=sandbox.PERMISSION_MODE,
            env=sandbox.agent_env(pr, s["model"]) | shell,
            stderr=pr.log,
        )
        line = sandbox.budget_line(0, budget)  # the CLI's line on the dollars, where it sat: after the message
        message = f"{message}\n\n{line}" if isinstance(message, str) else [*message, {"type": "text", "text": line}]
        stream = query(prompt=repo.as_stream(message), options=options)
    result = await sandbox.meter(pr, step, s, stream)
    note_unchecked(pr, step, result)  # its answer still counts
    if result.structured_output is None and sandbox.stopped_by_limits(result, step):
        return await sandbox.closing_turn(
            ask, pr, step, s, result
        )  # one more turn, every tool refused
    if result.structured_output is None:
        said = f": {sandbox.shown(result.result, 160)}" if result.is_error and result.result else ""
        pr.incomplete.append(
            f"{step} (no structured answer{said})"
        )  # said: the CLI's own error, if any
    return result.structured_output or {}


# The hook: before every tool call our code decides, not the model
def guard(pr, s, protected=(), own=None, shell_most=None, warn=False):
    """A file tool reads only inside the session's folder; no edit touches a protected path (tests,
    fixtures, CI files, settings); a command runs in the sandbox, with no network and no API key: the
    hook rewrites it into the jail, or in auto mode on the Agent SDK the session's shell prefix runs it
    there (sandbox.session_prefix)."""

    async def before(call, tool_use_id, context):
        me = tool_use_id or call.get("tool_use_id")
        try:
            return await check(call, me)
        except BaseException:  # the call is blocked: it has ended, so no later call waits on it
            sandbox.result_came(s, me)
            raise

    async def check(call, me):
        tool, given, cwd, ticket = call["tool_name"], call["tool_input"], call["cwd"], None
        if (own is None or tool == "Bash") and not await sandbox.alone(s, me, pr=pr):  # one command at a time, each
            # after the session's earlier jails have ended; and where its commands write its file tools' folder,
            # one call of any kind
            said = sandbox.deny(sandbox.CALL_BUSY)
        elif tool == "Bash" and sandbox.auto_mode():  # auto mode decides; the shell prefix jails it
            if (
                0
                < int(given.get("timeout") or sandbox.SHELL_SECONDS * 1000)
                < sandbox.SHELL_SECONDS * 1000
            ):
                said = sandbox.deny(
                    sandbox.SHORT_TIMEOUT
                )  # not rewritten: auto mode can deny a changed call
            else:
                said = {}  # the session's shell prefix is written for this command below, if it runs
        elif (
            tool == "Bash"
        ):  # in the sandbox, writing only to this session's own copy of the folder
            ticket = sandbox.new_ticket(pr, s)
            said = sandbox.allow(
                given
                | {
                    "timeout": sandbox.SHELL_SECONDS * 1000,  # the CLI's limit, past the jail's
                    "command": sandbox.jailed(
                        pr, given["command"], cwd, own, sandbox.own_tmp(pr, s), ticket
                    ),
                }
            )
        elif not await sandbox.shells_done(
            s, sandbox.marks_of(pr, own, s.get("tmp"))
        ):  # see shells_done
            said = sandbox.deny(sandbox.SHELL_BUSY)
        elif why := sandbox.refusal(pr, tool, given, cwd, protected)[
            0
        ]:  # outside the folder, or protected
            said = sandbox.deny(why)
        else:
            said = {}
        said = sandbox.within_limits(
            pr, s, said, warn
        )  # finding's time is up: refused; near a limit: a warning
        refused = (said.get("hookSpecificOutput") or {}).get("permissionDecision") == "deny"
        if tool == "Bash" and sandbox.auto_mode() and not refused:
            ticket = sandbox.new_ticket(pr, s)
            sandbox.session_prefix(pr, s, cwd, ticket)  # this command's jail, built now for its folder
        sandbox.call_started(s, me, said, ticket)
        return sandbox.shell_started(s, tool, me, said)

    s["own"] = own  # the jail's own folder, for the session's shell prefix
    ended = HookMatcher(
        matcher=sandbox.TOOL_NAMES, hooks=[sandbox.call_ended(s)]
    )  # a call that ran, or failed
    auto = (
        {"PermissionDenied": [ended]} if sandbox.auto_mode() else {}
    )  # a call auto mode refused
    return auto | {
        "PreToolUse": [HookMatcher(matcher=sandbox.TOOL_NAMES, hooks=[before], on_failure="block", timeout=sandbox.HOOK_SECONDS)],
        "PostToolUse": [
            HookMatcher(matcher=sandbox.TOOL_NAMES, hooks=[sandbox.as_data_hook(shell_most)]),
            ended,
        ],
        "PostToolUseFailure": [ended],
    }


# One session: it finds, proves and fixes with one commit a bug; our code checks every claim
async def alone(pr, classified):
    """No skeptic, review or repair: the proof rule, the fix rule and every fix together decide."""
    head = asyncio.create_task(asyncio.to_thread(checks.head_failures, pr))
    spec, got = pr.setup["one_session"], None
    first = await asyncio.to_thread(solo.start, pr)  # the pull request, committed
    lim = room(spec, 4.0, 100, OPUS, "high")
    s = repo.session(
        spec["model"],
        PROMPTS["one_session"].format(control=checks.CONTROL_RULE[checks.STRICT_CONTROL]),
        FIX_TOOLS,
        pr.work_dir,
        solo.ANSWER,
        effort=spec["effort"],
        name=solo.NAME,
        **lim,
    )
    s["hooks"] = guard(pr, s, protected=sandbox.protected(pr), warn=True)  # no test is edited
    try:
        answer = await ask(pr, solo.NAME, repo.first_message(pr), s)
        items = answer.get("items") or []
        commits = await asyncio.to_thread(solo.prove, pr, s, items, proof_rule, first)
        # earlier findings' tests again, no model
        await asyncio.to_thread(earlier.carry, pr, fix_rule)
        fixing = await asyncio.to_thread(solo.fix, pr, commits, fix_rule, first)
        solo.keep_words(fixing)  # what each commit changed and did not check, in its words
        # earlier fixes that stand again go first, as they were made first
        fixing = earlier.kept(pr) + fixing
        got = pr.together = await checks.put_together(pr, fixing)  # every fix together, tested
    except Stopped as stop:
        pr.incomplete.append(f"{solo.NAME} ({stop})")
    try:
        await head
    except Stopped as stop:  # the suite's run on the pull request was the one whose jail did not end
        pr.incomplete.append(str(stop))
    await classified
    if pr.suite_ran_nothing:
        pr.incomplete.append(pr.suite_ran_nothing)
    return report.write(pr, got)


# What it will cost you: a month of reviews, from measured costs and your own numbers
YOURS = {
    "prs_a_month": 100,
    "later_pushes_a_pr": 2,
    "ci_dollars_a_minute": 0.01,  # your numbers: replace them
    "upkeep_hours_a_month": 4,
    "dollars_an_hour": 100,
}


def worksheet(setup="balanced", results="results/final_test.json", **yours):
    """Shows a month of the crew: API dollars for first reviews and later pushes, CI minutes, and
    upkeep. A first review's dollars and minutes are measured (read from results), a later push's
    are estimated from them, and every other number is yours. CI minutes count the crew's own
    time; add your runner's set-up time to the minutes a run."""
    mine, cost = (
        YOURS | yours,
        report.measured(results, setup),
    )  # dollars and minutes a run, with their source
    first, later = mine["prs_a_month"], mine["prs_a_month"] * mine["later_pushes_a_pr"]
    rows = [
        ("First reviews", first * cost["usd"], f"{first} (yours) x {cost['usd_from']}"),
        ("Later pushes", later * cost["later_usd"], f"{later} (yours) x {cost['later_from']}"),
        (
            "CI minutes",
            (first * cost["minutes"] + later * cost["later_minutes"]) * mine["ci_dollars_a_minute"],
            f"{first * cost['minutes'] + later * cost['later_minutes']:,.0f} minutes a month"
            " (from mean minutes a run, partly estimated)"
            f" x ${mine['ci_dollars_a_minute']} (yours)",
        ),
        (
            "Upkeep",
            mine["upkeep_hours_a_month"] * mine["dollars_an_hour"],
            f"{report.plural(mine['upkeep_hours_a_month'], 'hour')}"
            f" x ${mine['dollars_an_hour']} (both yours)",
        ),
    ]
    rows.append(("A month", sum(r[1] for r in rows), ""))
    tables.table(
        ["", "Dollars", "From"], [(name, f"{usd:,.2f}", source) for name, usd, source in rows]
    )


# The command line
# It exits 1 on a finding at or over the score line, 0 on none, 2 when stopped and 3 at the cap.
def main(argv=None):
    load_dotenv(Path(__file__).resolve().parent / ".env")  # ANTHROPIC_API_KEY from the .env beside this file only
    return report.command_line(argv, review_pr, SETUPS)


if __name__ == "__main__":
    raise SystemExit(main())
