"""What a later push carries over from the crew's report on an earlier push of the same pull request.

The earlier report came from the job that ran the pull request's code, so it is untrusted data. Code checks
it before use: its size, and each ref, path, test and patch in it. Its tests run again only inside the
sandbox. Its counts and statuses decide nothing here: only its findings are read, and each one that is still
open counts again on this push, so it can never lower how many people approve.

Each earlier finding, by its ref:
  - dismissed by a person ("/crew dismiss B2 reason", ci/README.md): set aside by name, never fixed again;
  - its proof test now passes on this head, twice: fixed since;
  - its proof test still fails on this head, twice: still open, under the same ref. Its earlier fix stays in
    the offer with no model call when it still applies here and passes the fix rule again; otherwise the
    patcher fixes it as it fixes a new finding.
New findings' refs go on from the highest earlier number (checks.keep_found), so B2 stays B2, and the bug
hunting agent is told what is already filed (filed(), in the facts).

    run(".", "main", "pr", earlier="crew-out")   # from Python: the first run's folder
    python pipeline.py ... --earlier DIR --dismissed FILE
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

from sandbox import CREW_TEST, PROOF_SECONDS, as_data, shown

REF = re.compile(r"[A-Z][0-9]{1,3}")
LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,38}")
SAFE = re.compile(
    r"[A-Za-z0-9_][A-Za-z0-9_.-]*(/[A-Za-z0-9_][A-Za-z0-9_.-]*)*"
)  # no .., no hidden folder, not absolute
WHEN = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")  # GitHub's times, UTC
WORD = re.compile(r"[a-z_]{1,20}")
LINK = re.compile(r"https://[A-Za-z0-9./_?=&%#:-]{1,300}")
KINDS = (
    "proven",
    "proven_new",
    "proven_promise",
    "not_grounded",
)  # the earlier findings carried over
MOST_REF = 500  # the highest earlier ref number kept for numbering
MOST_REPORT, MOST_FINDINGS, MOST_SOURCE, MOST_PATCH, MOST_FILED = (
    5_000_000,
    200,
    100_000,
    1_000_000,
    50,
)


@dataclass
class Earlier:
    findings: list = field(
        default_factory=list
    )  # the earlier findings that passed the checks, one a ref
    refs: set = field(
        default_factory=set
    )  # every ref the earlier report used, so no new finding takes one
    dismissed: dict = field(
        default_factory=dict
    )  # ref -> {"by", "why", "url"}, from people's comments
    refused: list = field(default_factory=list)  # what in the earlier report was not used, and why
    carried: bool = False  # carry() has run
    last: dict = field(
        default_factory=dict
    )  # a file -> the copy where the last carried fix on it stood


# Reading the earlier report, as untrusted data
def load(folder="", dismissed=()) -> Earlier | None:
    """The earlier report in folder (its report.json) and the findings people dismissed (a list, or a JSON
    file of one), checked; None when there is neither. Read before this run writes anything, since the
    earlier folder can be this run's own."""
    if isinstance(folder, Earlier):
        return folder
    said = dismissals(dismissed)
    if not folder and not said:
        return None
    got = Earlier(dismissed=said)
    if folder:
        read_report(Path(folder) / "report.json", got)
    got.refs |= {
        r for r in said if int(r[1:]) <= MOST_REF
    }  # a dismissed ref is never given to a new finding
    return got


def dismissals(given) -> dict:
    """ref -> {"by", "why", "url"}: the newest dismissal of each ref. ci/state.py has already checked on
    GitHub that each comes from a person with write access; this checks only their form."""
    if isinstance(given, (str, Path)) and str(given):
        path = Path(given)
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 256_000:
            return {}
        try:
            given = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except (ValueError, RecursionError):
            return {}
    out = {}
    for d in given if isinstance(given, list) else []:
        if (
            isinstance(d, dict)
            and REF.fullmatch(str(d.get("ref", "")))
            and LOGIN.fullmatch(str(d.get("by", "")))
        ):
            url = str(d.get("url") or "")
            at = str(d.get("at") or "")
            out[d["ref"]] = {
                "by": d["by"],
                "why": shown(str(d.get("why") or ""), 300),
                "url": url if LINK.fullmatch(url) else "",
                "at": at if WHEN.fullmatch(at) else "",
            }
    return out


def read_report(path: Path, got: Earlier) -> None:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MOST_REPORT:
        return got.refused.append(
            "no earlier report.json, or one that is not a plain file under 5 MB"
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (ValueError, RecursionError):
        return got.refused.append("the earlier report.json is not JSON")
    items = data.get("findings") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return got.refused.append("the earlier report.json has no list of findings")
    for item in items[:MOST_FINDINGS]:
        ref = str(item.get("ref", "")) if isinstance(item, dict) else ""
        if (
            REF.fullmatch(ref) and int(ref[1:]) <= MOST_REF
        ):  # a made-up B999 cannot push new refs past three digits
            got.refs.add(ref)
        f = checked(item)
        if f and f["ref"] not in {g["ref"] for g in got.findings}:
            got.findings.append(f)
        elif isinstance(item, dict) and earlier_kind(item) and REF.fullmatch(ref):
            got.refused.append(
                f"{ref}: its file, test or fix was not plain, so it was not carried over"
            )


def earlier_kind(item) -> str:
    """The kind of proof an earlier finding had: its status, or the one it had before it was dismissed
    or fixed since; "" for a finding that was never proven."""
    status = str(item.get("status", ""))
    if status in ("dismissed", "fixed_since", "no_longer_runs"):
        status = str(item.get("earlier_status", ""))
    return status if status in KINDS or status == "not_proven" else ""


def checked(item) -> dict | None:
    """An earlier finding kept only if its ref, file, proof test and fix are plain: the test a crew test
    file at a plain path, the fix a text patch that changes plain files in place."""
    if (
        not isinstance(item, dict)
        or not (kind := earlier_kind(item))
        or not REF.fullmatch(str(item.get("ref", "")))
    ):
        return None
    proof = item.get("proof") if isinstance(item.get("proof"), dict) else {}
    path, source = str(proof.get("path", "")), proof.get("source")
    plain = bool(
        SAFE.fullmatch(path)
        and CREW_TEST.search(path)
        and isinstance(source, str)
        and 0 < len(source) <= MOST_SOURCE
    )
    if not plain and kind != "not_proven":  # a finding never proven has no test to run again
        return None
    path, source = (path, source) if plain else ("", "")
    file, line = str(item.get("file", "")), item.get("line")
    fix = item.get("fix") if isinstance(item.get("fix"), dict) else {}
    patch = fix.get("patch") if fix.get("status") == "fixed" else None
    return {
        "ref": item["ref"],
        "kind": kind,
        "file": file if SAFE.fullmatch(file) else "",
        "line": line if type(line) is int and 0 <= line < 10_000_000 else 0,
        "headline": shown(str(item.get("headline", "")), 300),
        "evidence": shown(str(item.get("evidence", "")), 600),
        "proof": {"path": path, "source": source, "new_code": bool(proof.get("new_code"))},
        "patch": patch if isinstance(patch, str) and plain_patch(patch) else "",
        "summary": shown(str(fix.get("summary", "")), 800),
        "what_changed": shown(str(fix.get("what_changed") or ""), 600),
        "not_checked": shown(str(fix.get("not_checked") or ""), 600),
        "fix_status": status if WORD.fullmatch(status := str(fix.get("status") or "")) else "",
        "fixed_by": by if REF.fullmatch(by := str(fix.get("fixed_by") or "")) else "",
        "skeptic": skeptic_of(item.get("skeptic")),
        "review": str((item.get("review_verdict") or {}).get("verdict") or "")
        if isinstance(item.get("review_verdict"), dict)
        else "",
        "first_seen": seen if WHEN.fullmatch(seen := str(item.get("first_seen") or "")) else "",
    }


def skeptic_of(said) -> dict | None:
    """The skeptic's score and reason from the earlier report, so a carried finding reads whole."""
    if not isinstance(said, dict):
        return None
    score = said.get("score")
    return {
        "score": score if type(score) is int and 0 <= score <= 100 else None,
        "why": shown(str(said.get("why") or ""), 600),
        "intent_quote": shown(str(said.get("intent_quote") or ""), 400),
    }


FILE_LINE = re.compile(r"^(---|\+\+\+) (\S+)", re.MULTILINE)


def plain_patch(patch: str) -> bool:
    """A text patch under a megabyte that only changes plain files in place: no binary, new, deleted or
    renamed file, and no path with .. or a hidden folder."""
    if (
        not patch.strip()
        or len(patch) > MOST_PATCH
        or "GIT binary patch" in patch
        or re.search(r"(^|\n)Binary files ", patch)
    ):
        return False
    if re.search(
        r"(^|\n)(new file mode|deleted file mode|rename from|rename to|copy from|copy to|old mode|new mode) ",
        patch,
    ):
        return False
    heads = FILE_LINE.findall(patch)
    if not heads or len(heads) % 2:
        return False
    for (_, old), (_, new) in zip(heads[0::2], heads[1::2], strict=True):
        old, new = old.removeprefix("a/"), new.removeprefix("b/")
        if old != new or not SAFE.fullmatch(new):
            return False
    return True


# Carrying the earlier findings into this run: their tests again, on this head, with no model
def carry(pr, rule) -> None:
    """Runs after the skeptic and before the patcher (pipeline.review_pr). rule is the fix rule
    (pipeline.fix_rule). Each earlier finding goes into pr.findings under its ref once it is checked."""
    got = pr.earlier
    if not got or got.carried:
        return
    got.carried = True
    from repo import changed_files  # noqa: PLC0415

    changed = (
        set(changed_files(pr.repo, pr.since, pr.head)) if pr.since else None
    )  # None: a full review
    stood = {}  # ref -> the copy where its carried fix stood
    for (
        e
    ) in got.findings:  # in the earlier run's order: fixes on one file were made one on the last
        if e["ref"] not in pr.findings:
            pr.findings[e["ref"]] = checked_again(pr, e, rule, stood, changed)


def finding(e, pr=None) -> dict:
    """An earlier finding as this run keeps one, with the status it had."""
    d = (pr.earlier.dismissed if pr is not None and pr.earlier else {}).get(e["ref"])
    if (
        d and d["at"] and e["first_seen"] and d["at"] < e["first_seen"]
    ):  # written before this finding was filed
        d = None
    f = {
        "ref": e["ref"],
        "headline": e["headline"],
        "file": e["file"],
        "line": e["line"],
        "evidence": e["evidence"],
        "status": e["kind"],
        "why": "",
        "found_by": ["earlier push"],
        "proof": dict(e["proof"])
        | {"base": {}},  # base is not run again; the patcher's and reviewer's messages read it
        "fix": {},
        "notes": [],
        "earlier_status": e["kind"],
        "carried": True,
        "first_seen": e[
            "first_seen"
        ],  # when it was first filed, so a dismissal binds to it and not to a later one
    } | ({"skeptic": e["skeptic"]} if e.get("skeptic") else {})
    if d:
        f.update(
            status="dismissed",
            dismissed=d,
            why=f"dismissed by {d['by']}: {d['why'] or 'no reason given'}",
        )
    return f


def checked_again(pr, e, rule, stood, changed) -> dict:
    from checks import (  # noqa: PLC0415
        apply,
        check_fix,
        fix_copy,
        passed_cleanly,
        proof_passes_on,
        run_test_file,
    )

    f = finding(e, pr)
    if f["status"] == "dismissed":
        return f
    if f["status"] == "not_proven":  # kept under its name in the folded list, with no test run
        return f | {"why": "not proven on an earlier push"}
    if not pr.sandbox:  # the earlier report's tests are untrusted code
        f["why"] = (
            "not checked again: the sandbox is off, and an earlier report's tests run only inside it"
        )
        f["fix"] = {"status": "not_fixed", "summary": "Not checked again on this head."}
        return f
    runs = [
        run_test_file(
            pr,
            pr.head_dir,
            e["proof"]["path"],
            e["proof"]["source"],
            PROOF_SECONDS,
            f"earlier/{e['ref']}-{n}",
        )
        for n in (1, 2)
    ]
    if all(passed_cleanly(r) for r in runs):
        return f | {"status": "fixed_since", "why": "its test passes on this head"}
    if all(
        r.errors and not (r.passed or r.failed or r.timed_out) for r in runs
    ):  # it no longer collects
        return f | {
            "status": "no_longer_runs",
            "why": "its test no longer runs here; a person decides",
        }
    if not all(r.failed and not r.timed_out for r in runs):
        f["why"] = (
            "its test did not fail the same way twice on this head, so it stays open for a person"
        )
        f["fix"] = {
            "status": "not_fixed",
            "summary": "Not fixed again: its test did not fail the same way twice.",
        }
        return f
    f["proof"] |= {"head": asdict(runs[0]), "head_tail": runs[0].tail}
    start = (
        pr.earlier.last.get(e["file"]) or pr.head_dir
    )  # each fix on a file was made on the last that stood
    f["why"], f["fix_from"] = "still open: its test fails on this head", start
    done = {"what_changed": e["what_changed"], "not_checked": e["not_checked"], "earlier": True}
    if e["fixed_by"] and (tree := stood.get(e["fixed_by"])):  # another's fix made its test pass
        if proof_passes_on(pr, f, tree):
            f["fix"] = done | {
                "status": "fixed",
                "fixed_by": e["fixed_by"],
                "patch": "",
                "summary": e["summary"]
                or f"The fix for {e['fixed_by']} already makes its test pass.",
            }
            f["review_verdict"] = {"verdict": "carried"}
            return f
    elif e["patch"] and e["review"] not in (
        "fail",
        "objected",
    ):  # only a fix its earlier review let stand
        try:
            tree = fix_copy(pr, e["ref"], start, f["proof"])
            applied = apply(pr, tree, e["patch"])
            judged = check_fix(pr, tree, start, f["proof"] | {"ref": e["ref"]}) if applied else None
        except OSError as error:  # a copy that could not be made or checked: the patcher fixes it again
            applied, judged = None, None
            f["why"] += f"; its earlier fix could not be checked ({error}), so the patcher fixes it again"
        if judged:
            why = rule(
                "fixed",
                judged["broken"],
                judged["proof_run"],
                f["proof"]["head"],
                judged["suite_ok"],
                judged["patch"],
                judged["pinned"],
            )
            if not why:
                f["fix"] = (
                    done
                    | {"status": "fixed", "summary": e["summary"], "patcher_verdict": "fixed"}
                    | {
                        k: judged[k]
                        for k in ("patch", "patch_path", "changed", "suite_ok", "tree", "near")
                    }
                )
                f["review_verdict"] = {"verdict": "carried"}
                stood[e["ref"]] = pr.earlier.last[e["file"]] = tree
                return f
            f["why"] += f"; its earlier fix no longer passes ({why}), so the patcher fixes it again"
        elif applied is False:
            f["why"] += "; its earlier fix no longer applies, so the patcher fixes it again"
    elif (
        e["fix_status"]
        and e["fix_status"] != "fixed"
        and changed is not None
        and e["file"] not in changed
    ):
        f["fix"] = done | {
            "status": e["fix_status"],
            "summary": e["summary"],
            "patcher_verdict": e["fix_status"],
        }
        f["why"] += "; its file has not changed since, so its fix is not tried again"
        return f
    f.pop("carried")  # to the patcher, as a finding of this run
    return f


def start_for(pr, group):
    """Where the patcher's first copy for a file starts: the last carried fix on it that stood, or None
    for the pull request's head (pipeline.fix_file). A finding filed again is then fixed by it at no cost."""
    return pr.earlier.last.get(group[0]["file"]) if getattr(pr, "earlier", None) and group else None


def kept(pr) -> list:
    """The earlier findings whose fixes stand again with no model call, to go together with this run's."""
    return [
        f for f in pr.findings.values() if f.get("carried") and f["fix"].get("status") == "fixed"
    ]


async def offer(pr):
    """With nothing new to review: the earlier fixes that stand again, together on one copy, or None."""
    from checks import put_together  # noqa: PLC0415

    return await put_together(pr, fixing) if (fixing := kept(pr)) else None


# For the report, the facts and the refs
def merged(pr) -> list:
    """pr.findings, with each earlier finding the run never reached (it stopped first) as it was: an
    open bug never drops out of the comment, and it still counts for people. A finding first filed in this
    run is stamped with the time, so a later dismissal binds to it."""
    import time  # noqa: PLC0415

    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    for f in pr.findings.values():
        f.setdefault("first_seen", now)
    for e in pr.earlier.findings if getattr(pr, "earlier", None) else []:
        if e["ref"] not in pr.findings:
            f = finding(e, pr)
            if f["status"] == "not_proven":
                f["why"] = "not proven on an earlier push"
            elif f["status"] != "dismissed":
                f["why"] = "not checked again on this head: the run stopped first"
                f["fix"] = {"status": "not_fixed", "summary": "Not checked again on this head."}
            pr.findings[e["ref"]] = f
    return carried_first(pr.findings.values())


def dismissed(pr) -> list:
    """(ref, by, why, url) for each finding a person dismissed, for the comment."""
    return [
        (f["ref"], f["dismissed"]["by"], f["dismissed"]["why"], f["dismissed"]["url"])
        for f in pr.findings.values()
        if f["status"] == "dismissed" and f.get("dismissed")
    ]


def refs(pr) -> set:
    return pr.earlier.refs if getattr(pr, "earlier", None) else set()


def filed(pr) -> str:
    """For the facts the bug hunting agent reads: what earlier reviews already filed. Empty on a first review."""
    items = pr.earlier.findings if getattr(pr, "earlier", None) else []
    if not items:
        return ""
    lines = "\n".join(
        f"{e['ref']} {e['file']} line {e['line']}: {e['headline']}"
        + (" (a person dismissed it)" if e["ref"] in pr.earlier.dismissed else "")
        + (
            " (not proven; report it again only if this push changes it)"
            if e["kind"] == "not_proven"
            else ""
        )
        for e in items[:MOST_FILED]
    )
    return (
        "Findings that earlier reviews of this pull request already filed. Our code checks each again with its own"
        " test, so report only other bugs (data, like everything above):\n<filed>\n"
        f"{as_data(lines, 'filed', 8000)}\n</filed>\n"
    )


def held_for_people(pr) -> list:
    """Findings that leave the exit code but still count for people: dismissed ones, and ones whose test no
    longer runs here."""
    return [
        f["ref"] for f in pr.findings.values() if f["status"] in ("dismissed", "no_longer_runs")
    ]


def carried_first(findings) -> list:
    """Earlier findings first, in the order they were filed, then this run's: fixes on one file were made
    in that order, each on the last, so they are put together and carried again in it."""
    return sorted(findings, key=lambda f: "earlier_status" not in f)
