"""The comment for the pull request and report.json, the clock on a whole run, and the command line.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import time
from pathlib import Path

import earlier
import land
import triage
from checks import put_together, together_is_current
from repo import check, close_runtime, finish, from_command_line
from sandbox import (
    ERA,
    JAIL_BOUND,
    Stopped,
    kill_children,
    own_thread,
    scrub_out,
    shown,
    stop_children,
)


# The comment for the pull request, and report.json for tools
def code_span(text, cap=200):
    """Model text as one line in backticks: no link, image, mention or HTML works there."""
    inner = shown(text, cap).replace("`", "'").replace("|", "/")
    return "`" + (inner or "(empty)") + "`"  # an empty span would leave the next one open


def plural(n, word):
    return f"{n} {word}" + ("" if n == 1 else "s")


def whole_sentences(text, most=2, cap=300):
    """Up to two whole sentences of a model's text within cap characters; the first whole in any case."""
    said = re.split(r"(?<=[.!?])\s+", " ".join(str(text or "").split()))
    kept = said[:1]
    for s in said[1:most]:
        if len(" ".join([*kept, s])) > cap:
            break
        kept.append(s)
    return " ".join(kept)[:1000]


def first_sentences(text, most=2, cap=400):
    """The first sentences of a model's text, never cut inside a word."""
    said = " ".join(re.split(r"(?<=[.!?])\s+", " ".join(str(text or "").split()))[:most])
    return said if len(said) <= cap else said[:cap].rsplit(" ", 1)[0] + " ..."


PEOPLE = {0: "no person needs to approve it", 1: "one person other than the author approves it",
          2: "two people other than the author approve it"}


def people_lines(t):
    """The comment's opening: the risk tier and why, then how many people approve it."""
    named = t.get("critical", [])[:3] if t["tier"] == "high" else [t["test_file"]] if t.get("test_file") else []
    why = t["why"] + (": " + ", ".join(code_span(p) for p in named) if named else "")
    why += f". The classifier: {code_span(whole_sentences(t['reason']), 1000)}" if t.get("reason") else ""
    ask = "" if t["mode"] == "enforce" else " Observe mode: this is what the crew would ask for, and it asked no one."
    if t["approvers"] is None:  # only the classifier ran: the count needs the review's result
        return [f"**Risk: {t['tier']}.** {why[0].upper() + why[1:]}.", "**People:** not counted, since the review did not run."]
    return [f"**Risk: {t['tier']}.** {why[0].upper() + why[1:]}.", f"**People:** {PEOPLE[t['approvers']]}.{ask}"]


PROOF = {"proven": "fails on this pull request and passes on base",
         "proven_new": "fails on the new code, and a control test beside it passes",
         "proven_promise": "fails against a promise the pull request states, and its control passes"}
REVIEW = {"pass": "passed, with every fix together", "fail": "failed: the reviewer's test fails on it",
          "could_not_test": "not reviewed: the reviewer could not test it",
          "objected": "the reviewer objected, but its test did not fail",
          "leftover": "its test shows harm this fix leaves in place, so the fix stands but is not complete",
          "carried": "carried from an earlier push, tests rerun, not reviewed again"}


def finding_lines(f, combined=True, reviewed=True):
    """One proven finding: where and what, then its proof, its fix and the review of that fix.
    combined: the standing fixes were put together and tested; if not (a crash, the clock), a fix
    stood only alone. reviewed: False when no review step exists (one session), so no review line
    is written."""
    fix, said = f["fix"], first_sentences(f["fix"].get("summary", ""))
    if fix.get("repaired") and fix.get("first_summary"):
        said = f"First: {first_sentences(fix['first_summary'])} Then: {said}"
    done = "left for a person, as the skeptic gave it no score" if f.get("held") else \
        "not fixed" if fix.get("status") != "fixed" else "fixed" if combined else "fixed alone, not combined with the other fixes"
    verdict = (f.get("review_verdict") or {}).get("verdict")
    review = REVIEW.get(verdict, "not reviewed") if done == "fixed" else REVIEW["fail"] if verdict == "fail" else \
        "not reviewed" if fix.get("status") == "fixed" else "none"
    return [f"- **{f['ref']}** {code_span(f['file'])} line {int(f['line'] or 0)}: {code_span(f['headline'])}",
            f"  - Proof: {code_span(f['proof']['path'])} {PROOF.get(f['status'], 'passed')}.",
            f"  - Fix: {done}." + "".join(" " + p for p in fix_words(f, said))] + \
        ([f"  - Review of the fix: {review}."] if reviewed else [])


def fix_words(f, said):
    """A fix that stood: the files and lines its patch changes, then the patcher's words on what it
    changed and what it did not check (whole, up to 600 characters). The patcher's summary only
    when the fix did not stand or those words are missing."""
    fix, words = f["fix"], []
    stood = fix.get("status") == "fixed" and not f.get("held")
    where = changed_lines(fix.get("patch")) if stood else []
    words += ["Changed " + "; ".join(where) + "."] if where else []
    did = first_sentences(fix.get("what_changed"), cap=300)
    unchecked = " ".join(str(fix.get("not_checked") or "").split())
    if stood and (did or unchecked):
        words += [code_span(did, 400)] if did else []
        return words + ([f"Not checked: {code_span(unchecked, 600)}"] if unchecked else [])
    if not stood and not f.get("held"):  # a fix that did not stand: the patcher's whole summary
        whole = " ".join(str(fix.get("summary") or "").split())
        return words + ([code_span(whole, 700)] if whole else [])
    return words + ([code_span(said, 800)] if said and not f.get("held") else [])


HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def changed_lines(patch, most=5):
    """Each file a patch changes, with the lines it adds or removes, numbered as in the fixed
    file. A file the patch deletes or empties has no line to name. Lines are split on newline
    alone, as the hunk counts are."""
    places, gone, file, at, old, new = {}, set(), None, 0, 0, 0
    for line in str(patch or "").split("\n"):
        if old > 0 or new > 0:  # inside a hunk
            sign = line[:1]
            if sign == "\\":  # the note that a line has no newline at its end
                continue
            if sign in ("+", "-"):
                lines = places.setdefault(file, [])
                lines += [at] if at > 0 else []  # at 0 the file is left empty
            at, old, new = at + (sign != "-"), old - (sign != "+"), new - (sign != "-")
        elif line.startswith(("--- a/", "+++ b/")):
            file = line[6:].split("\t")[0]
        elif line.startswith("+++ /dev/null"):
            gone.add(file)
        elif m := HUNK.match(line):
            old, at, new = int(m[1] or 1), int(m[2]), int(m[3] or 1)
    where = {p: line_runs(sorted(set(ns))) if ns else "deleted" if p in gone else "emptied"
             for p, ns in places.items() if p}
    shown_ = [f"{code_span(p)} {said}" for p, said in where.items()]
    more = len(shown_) - most
    return shown_[:most] + ([plural(more, "more file")] if more > 0 else [])


def line_runs(ns):
    runs = []
    for n in ns:
        if runs and n == runs[-1][1] + 1:
            runs[-1][1] = n
        else:
            runs.append([n, n])
    text = ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in runs)
    return ("line " if len(ns) == 1 else "lines ") + text


ASIDE = {"not_proven": "not proven", "not_grounded": "proven but scored under the skeptic's line",
         "merged": "the same as another", "withdrawn": "withdrawn by the finder", "open": "never proved",
         "dropped": "disputed by the other finders", "fixed_since": "fixed since an earlier push", "dismissed": "dismissed by a person",
         "no_longer_runs": "its test no longer runs here; a person decides"}


def score_of(f):
    said = (f.get("skeptic") or {}).get("score")
    return said if isinstance(said, (int, float)) else -1


def aside_lines(aside, dismissed=(), most=20):
    """Every finding set aside, in one collapsed block: those proven but scored under the line
    first, highest score first, with the skeptic's reason and the test; then those a person set
    aside by name on a later push, as (ref, by, why, url); then the rest by headline and why. Copies
    of another finding are counted, not listed. Past most rows, the rest are in report.json."""
    copies = [f for f in aside if f["status"] == "merged"]
    rows = []
    under = [f for f in aside if f["status"] == "not_grounded"]
    for f in sorted(under, key=score_of, reverse=True):
        said = f.get("skeptic") or {}
        why = code_span(whole_sentences(said.get("why", "")), 400)
        rows.append(f"- **{f['ref']}** {code_span(f['headline'])}: proven, score"
                    f" {said.get('score')} under the line. Skeptic: {why}"
                    f" Test: {code_span(f['proof']['path'])}.")
    for ref, by, why, url in dismissed:
        real = re.fullmatch(r"https://github\.com/[\w./#-]+", url or "")
        link = f" ([comment]({url}))" if real else ""
        name = f"**{ref}**" if re.fullmatch(r"[A-Z]+[0-9]+", str(ref)) else code_span(ref, 40)
        rows.append(f"- {name} dismissed by {code_span(by, 60)}: {code_span(why, 300)}{link}")
    for f in aside:
        if f["status"] not in ("merged", "not_grounded", "dismissed"):  # dismissed ones are listed above
            why = f" Why: {code_span(f['why'], 200)}" if f.get("why") else ""
            word = ASIDE.get(f["status"], "set aside")
            rows.append(f"- **{f['ref']}** {code_span(f['headline'])}: {word}.{why}")
    if not rows and not copies:
        return []
    total, more = len(rows) + len(copies), len(rows) - most
    rows = rows[:most] + ([f"- And {more} more in report.json."] if more > 0 else [])
    rows += [f"- Copies of another finding, counted and not listed: {len(copies)}."] * bool(copies)
    return [f"<details><summary>Set aside: {plural(total, 'finding')}</summary>", "", *rows, "",
            "</details>"]


def write(pr, got, dismissed=()):
    findings = earlier.merged(pr)  # an earlier push's findings stay, checked again or as they were
    dismissed = dismissed or earlier.dismissed(pr)
    shown_ = [f for f in findings if f["status"].startswith("proven")]
    proven = [f for f in findings if f["status"].startswith("proven") or f["status"] == "not_grounded"
              or f.get("joined_status")]  # a proof that passed, whatever the skeptic made of it
    fixed = [f for f in shown_ if f["fix"].get("status") == "fixed"] if got else []  # no combined copy: none counts
    since = [f for f in findings if f["status"] == "fixed_since"]  # good news, shown in one line above the findings
    unrun = [f for f in findings if f["status"] == "no_longer_runs"]  # a person decides, so shown outside the fold
    aside = [f for f in findings if f not in shown_ and f not in since and f not in unrun]
    capped = [i for i in pr.incomplete if "cap of" in i]
    status = ("classified" if pr.stop_after == "classify" else "found" if shown_ and pr.skip_reason  # an open carried bug
              else "skipped" if pr.skip_reason
              else "capped" if capped else "incomplete" if pr.incomplete
              else "found" if shown_ else "not_proven" if any(f["status"] == "not_proven" for f in findings) else "clean")
    people = triage.verdict(pr, status, bool(proven or earlier.held_for_people(pr)))  # a finding a test proved means a person
    lines = people_lines(people) + [f"**Review crew:** {plural(len(findings), 'finding')}: {len(proven)} proven by a failing test,"
             f" {len(fixed)} fixed, {len(aside)} set aside"
             + (f", {len(since)} fixed since an earlier push" if since else "")
             + (f", {len(unrun)} whose test no longer runs" if unrun else "")
             + (" (every fix together: `fixes/together.patch`)." if got and fixed else ".")]
    lines += [f"Not reviewed: {pr.skip_reason}."] if pr.skip_reason else []
    reviewed = not (getattr(pr, "setup", None) or {}).get("one_session")  # one session: no review
    lines += [] if reviewed or not shown_ else [
        "One session found, proved and fixed these. No skeptic or reviewer looked at its fixes."]
    lines += (["The whole suite did not finish in time, so the tests near each fix, or each fix's proof, decided."]
              if got and got.get("decided_by") in ("near", "proofs") else [])
    lines += [f"Later push: only what changed since {code_span(pr.since[:12])} was reviewed; the risk covers the whole"
              " pull request."] if pr.since else []
    lines += ["Fixed since an earlier push: " + "; ".join(f"**{f['ref']}** {code_span(f['headline'])}" for f in since)
              + "."] if since else []
    for f in shown_:
        lines += finding_lines(f, got is not None, reviewed)
    for f in unrun:
        lines += [f"- **{f['ref']}** {code_span(f['file'])} line {int(f['line'] or 0)}: {code_span(f['headline'])}",
                  "  - Its test no longer runs here; a person decides."]
    lines += [f"- The cap of ${pr.cap:.2f} was reached; what was not done is listed in report.json."] if capped else []
    lines += [f"- Not finished: {code_span('; '.join(pr.incomplete), 600)}"] if pr.incomplete and not capped else []
    lines += [f"- Not reviewed (no agent could read them): {code_span(', '.join(pr.unseen), 400)}"] if pr.unseen else []
    if got and fixed:
        land.plan(pr, got, fixed)  # fixes/landing.json: suggested changes or one stacked pull request (ci/deliver.py)
    folded = aside_lines(aside, dismissed)
    lines += folded
    kinds = [f"{sum(f['status'] == k for f in aside)} {word}" for k, word in ASIDE.items() if any(f["status"] == k for f in aside)]
    counts = "" if folded else f"Set aside, with reasons in report.json: {', '.join(kinds) or 'none'}. "  # the fold lists them
    lines.append(f"_{counts}Silent does not mean safe. A person reviews and merges every fix. Cost ${pr.spent:.2f}._")
    (pr.out / "comment.md").write_text("\n".join(lines) + "\n")

    def keep(f):  # a finding as report.json holds it, without our own folders
        return {k: v for k, v in f.items() if k != "fix_from"} | {"fix": {k: v for k, v in f["fix"].items() if k != "tree"}}

    (pr.out / "report.json").write_text(json.dumps({
        "status": status, "approvers": people["approvers"], "triage": people, "since": pr.since,
        "handover": "; ".join(pr.incomplete), "findings": [keep(f) for f in findings],
        "not_reviewed": pr.unseen, "together": {k: (got or {}).get(k) for k in ("applied", "suite_ok", "patch_path", "decided_by")},
        "steps": pr.rows, "usd": round(pr.spent, 4), "minutes": round((time.monotonic() - pr.started) / 60, 2),
        "cap": pr.cap}, indent=1, default=str))
    scrub_out(pr.out)  # no key in the comment, report.json, patches, tests or log
    return status


async def within_minutes(pr, work):
    """Runs the crew's work for pr.minutes at most. Past the clock, the tests still running are
    stopped, fixes that already stood are put together with no paid call (unless the combined
    copy is current), and the report says the run stopped."""
    try:
        return await asyncio.wait_for(work, pr.minutes * 60)
    except TimeoutError:
        jails = await own_thread(kill_children, pr)  # a hung test cannot hold the run past its clock, nor start another
        calls = list(pr.calls)
        for call in calls:  # nor a model call running beside the work (its cost is still counted)
            call.cancel()
        if not await own_thread(stop_children, pr, jails):
            pr.incomplete.append("a test's jail did not end, so the fixes were not put together")
        if calls and (await asyncio.wait(calls, timeout=3 * JAIL_BOUND))[1]:  # their ask() ends their jails
            pr.stuck = True
            pr.incomplete.append("a model call did not end after the clock, so the fixes were not put together")
        era = ERA.set((id(pr), pr.era))  # what follows here may still run tests
        pr.incomplete.append(f"stopped: past {pr.minutes} minutes; a person takes over")
        fixing = earlier.carried_first(f for f in pr.findings.values() if f.get("fix"))
        try:
            current = pr.together is not None and together_is_current(pr, pr.together)
            if getattr(pr, "stuck", False):  # a jail or a call that did not end may still write a copy
                got = None
            else:
                got = pr.together if current else await asyncio.wait_for(put_together(pr, fixing), 120)
        except TimeoutError:
            await own_thread(stop_children, pr)
            got = None
        except Stopped as stop:  # a test's jail did not end while they were put together
            pr.incomplete.append(str(stop))
            got = None
        if got is None and pr.out is not None:  # the report says none was put together, so no earlier copy stays
            (pr.out / "fixes" / "together.patch").unlink(missing_ok=True)
        ERA.reset(era)
        return write(pr, got)
    finally:
        await asyncio.to_thread(close_runtime, pr)  # Managed Agents' sessions, deleted however the run ended
        scrub_out(pr.out)  # no key in anything the run wrote, however it ended
        finish(pr)


def command_line(argv, review_pr, setups, minutes=None):
    """python pipeline.py --repo --base --head --test --out --title --body-file --setup --cap --minutes
    --sandbox --since --stop-after: the crew on one pull
    request. A crash still leaves a report. Exit 0 nothing at or over the score line, 1 a finding
    at or over it, 2 stopped or not finished, 3 the cap."""
    try:
        pr = from_command_line(argv, setups, minutes)  # removes an earlier run's reports first
    except Exception as error:  # noqa: BLE001 - no run started, so no report: say why
        print(f"the crew did not start: {type(error).__name__}: {shown(str(error), 400)}", file=sys.stderr)
        return 2
    problems = check(sandbox=pr.sandbox)  # what this machine lacks, and the step that fixes each
    for problem in problems:
        print(f"note: {problem}", file=sys.stderr)
    if any(p.startswith("ripgrep") for p in problems):  # Grep and Glob would fail at every call
        print("the crew did not start: ripgrep is missing", file=sys.stderr)
        return 2
    try:
        status = asyncio.run(within_minutes(pr, review_pr(pr)))
    except Exception as error:  # noqa: BLE001 - the crash goes in the report
        pr.incomplete.append(f"stopped: the crew crashed ({type(error).__name__}: {shown(str(error), 300)})")
        status = write(pr, None)
    print(status, pr.out / "comment.md")
    return {"found": 1, "capped": 3, "incomplete": 2}.get(status, 0)


def measured(results, setup) -> dict:
    """A first review's dollars and minutes for one setup, read from a results file beside this one, and a
    later push estimated from them: times the ratio of a later push to the whole pull request reviewed
    again, as measured on the large pull requests for that setup (large_prs.later_push)."""
    got = json.loads((Path(__file__).resolve().parent / results).read_text())
    run, pushed = got["setups"][setup], ((got.get("large_prs") or {}).get("later_push") or {}).get(setup) or {}

    def ratio(part, whole):  # None when not measured
        return pushed[part] / pushed[whole] if pushed.get(part) is not None and (pushed.get(whole) or 0) > 0 else None

    usd, minutes = ratio("usd_new_diff_only", "usd_whole_pr_again"), ratio("minutes_new_diff_only", "minutes_whole_pr_again")
    return {"usd": run["usd_pr"], "usd_from": f"${run['usd_pr']:.3f} (measured)",
            "later_usd": run["usd_pr"] * (1 if usd is None else usd), "minutes": run["minutes_mean"],
            "later_minutes": run["minutes_mean"] * (1 if minutes is None else minutes),
            "later_from": f"${run['usd_pr']:.3f} x {usd:.3f} (estimate: the ratio on large pull requests)" if usd is not None
            else f"${run['usd_pr']:.2f} (a first review's; no later push measured)"}

