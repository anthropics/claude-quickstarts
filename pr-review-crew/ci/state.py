"""The crew's state on GitHub, for ci/review.yml. The crew's job (read-only token) asks for the last head the
crew reviewed to the end; the writing job (write token, no model key, none of the pull request's code) records
the mark for this head, updates the one comment and, in enforce mode, asks for reviewers and sets the check.

The mark is a check run, "review-crew / mark", on the head it describes: which head the crew reviewed to the end,
and how many people must approve. People cannot create or edit check runs; only apps can. Any workflow in the
repository can, though, including one on a branch that anyone with push access made, and a job in a fork's pull
request makes a check run of its own name on the fork's commits. So the mark and the check guard against mistakes
and against authors who leave workflows alone. They are not a hard gate (ci/README.md).
The comment is for people to read; nothing is decided from it.

    python state.py since      --pr N [--base REF] [--with-run]      # the last reviewed head, or nothing
    python state.py comment    --pr N --report DIR --head SHA [--base REF] [--extra FILE]
    python state.py people     --pr N --config trusted/crew.toml [--ask]
    python state.py settings   --config trusted/crew.toml            # mode= and offer_fixes=, for the workflow
    python state.py dismissals --pr N                                # the "/crew dismiss" commands that count
    python state.py dismiss                                          # one such comment (issue_comment)
    python state.py queue      --config trusted/crew.toml            # a merge queue's commit (merge_group)
    python state.py gate       --report DIR --config trusted/crew.toml  # ci/gate.yml, with the team's App token
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote, unquote

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import triage  # noqa: E402  (the critical areas and the rule for people, as the crew uses them)

BOT, MOST = "github-actions[bot]", 60_000
APP = os.environ.get("CREW_APP_SLUG") or "github-actions"  # whose marks count: Actions, or the team's own App (gate)
PEOPLE_CHECK, MARK_CHECK = "review-crew / people", "review-crew / mark"
STACKED_CHECK = "review-crew / people (stacked)"  # a pull request into a branch other than the default one
MARK = re.compile(r"review-crew pr=([0-9]+) head=([0-9a-f]{40}) approvers=([0-2]) reviewed=([0-9a-f]{40}|none)"
                  r"(?: base=([A-Za-z0-9._/~%-]{1,765}))?(?: run=([0-9]{1,20}))?")  # base (URL-quoted) and run, when the mark names them
BRANCH, RUN = re.compile(r"[A-Za-z0-9._/-]{1,255}"), re.compile(r"[0-9]{1,20}")
DISMISS = re.compile(r"/crew dismiss ([A-Z][0-9]{1,3})(?:[ \t]+(.*))?")  # the first line of a comment, whole
QUEUE = re.compile(r"(?:refs/heads/)?gh-readonly-queue/.+/pr-([0-9]+)-([0-9a-f]{40})")  # a queue branch: number, base sha
SHA, LOGIN = re.compile(r"[0-9a-f]{40}"), re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,38}")  # _ for managed users
HUMAN, EARLIER = "<!-- review-crew -->", "\n\n---\n**Earlier pushes**\n\n"  # how the writer finds its comment
FINISHED = {"clean", "found", "not_proven", "skipped"}  # a review that ran to its end: a later push starts after it
WORDS = {0: "no person needs to approve it", 1: "one person other than the author approves it",
         2: "two people other than the author approve it"}  # as report.py words them
MOST_COMMITS = 50  # how far back since and comment look for a mark
COUNTED = re.compile(r"[0-9]{1,4} of [0-2] approvals from people who wrote none of its commits")  # the title settle() gives


def api(path, *more):
    """gh api with an argument list, never a shell. A read goes through every page; the pages' lists
    come back as one list, and a single object as a list of one."""
    argv = ["gh", "api", f"repos/{os.environ['GITHUB_REPOSITORY']}/{path}", *more]
    out = subprocess.run(argv + ([] if "-X" in more else ["--paginate"]), capture_output=True, text=True,  # noqa: S603
                         check=True, timeout=120).stdout
    got, at, decode = [], 0, json.JSONDecoder().raw_decode
    while at < len(out):  # pages of JSON, one after another
        if out[at].isspace():
            at += 1
            continue
        value, at = decode(out, at)
        got += value if isinstance(value, list) else [value]
    return got


# The mark: a check run on the head it describes
def mark_on(sha, pr, app=None):
    """(head, approvers, reviewed, base, run) from the newest mark our app (APP, or app) set on this commit
    for this pull request, or None; base and run are None on older marks. Another pull request's review of
    the same commit is not this one's."""
    pages = api(f"commits/{sha}/check-runs?check_name={quote(MARK_CHECK)}&filter=all")  # all, not GitHub's latest
    runs = [r for page in pages for r in page.get("check_runs") or []
            if r.get("name") == MARK_CHECK and (r.get("app") or {}).get("slug") == (app or APP)]
    for r in sorted(runs, key=lambda r: r.get("id") or 0, reverse=True):
        got = MARK.search((r.get("output") or {}).get("summary") or "")
        if got and got[1] == str(pr) and got[2] == sha:
            head, people, reviewed, base, run = got.groups()[1:]
            return head, people, reviewed, unquote(base) if base else None, run
    return None


def last_mark(pr, finished=False, base=None):
    """The newest mark on the pull request's commits, newest commit first, or None; with finished,
    only a mark of a review that ran to its end; with base, only a mark made while the pull request
    went into that branch (an older mark, which names no base, counts for the default branch)."""
    commits = [c.get("sha") for c in api(f"pulls/{pr}/commits")]
    for sha in reversed([c for c in commits if c and SHA.fullmatch(c)][-MOST_COMMITS:]):
        if (got := mark_on(sha, pr)) and (not finished or got[2] == got[0]) and same_base(got, base):
            return got
    return None


def same_base(got, base):
    """Whether a mark was made for a pull request into base. With no base given, any mark will do."""
    if not base:
        return True
    if got[3] is None and got[4]:  # a mark that names a run but no base was made for another branch
        return False
    return (got[3] or default_branch() or base) == base


def default_branch():
    """The repository's default branch, from the event that started this job, or "" if it does not say."""
    try:
        event = json.loads(Path(os.environ.get("GITHUB_EVENT_PATH", "")).read_text())
    except (OSError, ValueError):
        return ""
    name = (event.get("repository") or {}).get("default_branch") if isinstance(event, dict) else ""
    return name if isinstance(name, str) else ""  # GitHub's own value, only compared


def since(args):
    """The last head the crew reviewed to the end while the pull request went into its current base,
    so a pull request moved to another base is reviewed whole. The crew itself checks that this push
    only adds to it (repo.later_push): after a force push it reviews the whole pull request. With
    --with-run it prints two lines for GITHUB_OUTPUT, since= and run=: run is the workflow run whose
    artifact holds the crew's last report on this pull request, whatever its base."""
    got = last_mark(args.pr, base=args.base)
    head = got[2] if got and got[2] != "none" else ""
    if not args.with_run:
        return print(head)
    newest = last_mark(args.pr)
    # an edit goes on when the base changed since the crew's newest mark, or when this head has no mark
    # (GitHub cancels a pending run in the same group, so an edit can take a push's place)
    unmarked = bool(args.head) and SHA.fullmatch(args.head) and mark_on(args.head, args.pr) is None \
        and mark_on(args.head, args.pr, app="github-actions") is None  # the App's mark lands a minute after the run's
    go = args.action != "edited" or bool(newest and args.base and not same_base(newest, args.base)) or bool(unmarked)
    red = bool(args.head) and SHA.fullmatch(args.head) and crew_failed(args.head)
    print(f"since={head}\nrun={(newest[4] or '') if newest else ''}\ngo={'true' if go else 'false'}"
          f"\nred={'true' if red else 'false'}")


def crew_failed(head):
    """Whether the newest finished run of the crew job on this head failed: an edit's run must not turn it green."""
    pages = api(f"commits/{head}/check-runs?check_name=crew&filter=all")
    runs = [r for page in pages for r in page.get("check_runs") or [] if r.get("name") == "crew"
            and r.get("status") == "completed" and (r.get("app") or {}).get("slug") == "github-actions"]
    return max(runs, key=lambda r: r.get("id") or 0, default={}).get("conclusion") == "failure"


# The comment, and the mark for this head
def comment(args):
    """Records the mark for this head, then posts or updates the one comment, newest push on top. A later
    push never lowers how many people approve: the crew cannot tell whether an earlier finding was fixed."""
    if not SHA.fullmatch(args.head):
        raise SystemExit("--head must be a full commit sha")
    folder = Path(args.report)
    report = read_json(folder / "report.json")
    text = inert(read_text(folder / "comment.md")) or "The review crew stopped before it wrote a report: see the run's log."
    text += read_text(Path(args.extra)) if args.extra else ""
    people = report.get("approvers") if report.get("approvers") in (0, 1, 2) else 1  # any doubt: one person
    later = bool(report.get("since")) or not report
    before, done, newest = last_mark(args.pr, base=args.base or None), last_mark(args.pr, finished=True), last_mark(args.pr)
    if done and int(done[1]) > people:  # carried from a review that ran to its end, a merge in between or not
        people = int(done[1])
        said = f"**People:** {WORDS[people]}, as an earlier push's review asked; a later push never lowers it."
        text = re.sub(r"^\*\*People:\*\* [^.\n]*\.", lambda _: said, text, count=1, flags=re.MULTILINE)
    reviewed = args.head if report.get("status") in FINISHED else (before[2] if before else "none")
    run = os.environ.get("GITHUB_RUN_ID", "") if report else (newest[4] or "") if newest else ""  # the last run with a report
    summary = post_mark(args.pr, args.head, people, reviewed, args.base, run)
    old = ours(args.pr)
    body = f"{HUMAN}\n{text.strip()}"
    if old and later:  # the earlier pushes' text stays, under one heading, newest first
        main, _, items = old["body"].removeprefix(HUMAN).strip().partition(EARLIER.strip())
        body += EARLIER + main.strip().removesuffix("---").strip() + (f"\n\n{items.strip()}" if items.strip() else "")
    body = body[:MOST] + ("\n\n(cut: the full text is in the run's artifact)" if len(body) > MOST else "")
    if old:
        api(f"issues/comments/{old['id']}", "-X", "PATCH", "-f", f"body={body}")
    else:
        api(f"issues/{args.pr}/comments", "-X", "POST", "-f", f"body={body}")
    print(summary)


def post_mark(pr, head, people, reviewed, base="", run=""):
    """The mark for this head, as a check run of whichever app's token this runs with: base is the branch
    the pull request goes into, and run the workflow run whose artifact holds the crew's report."""
    summary = f"review-crew pr={pr} head={head} approvers={people} reviewed={reviewed}"
    summary += f" base={quote(base, safe='/')}" if base and len(base) <= 255 else ""
    summary += f" run={run}" if run and RUN.fullmatch(str(run)) else ""
    api("check-runs", "-X", "POST", "-f", f"name={MARK_CHECK}", "-f", f"head_sha={head}", "-f", "status=completed",
        "-f", "conclusion=neutral", "-f", f"output[title]={'Reviewed' if reviewed == head else 'Not finished'}",
        "-f", f"output[summary]={summary}")
    return summary


def ours(pr):
    """The crew's one comment, for updating it: the bot's, opening with our marker."""
    found = [c for c in api(f"issues/{pr}/comments")
             if (c.get("user") or {}).get("login") == BOT and (c.get("body") or "").startswith(HUMAN)]
    return found[-1] if found else None


# Enforce mode: reviewers, and the approvals check
def people(args):
    """Enforce mode only: ask for reviewers (with --ask) and set one check that passes once enough people
    who wrote none of the pull request's commits approved its current head. Observe mode changes nothing.
    With gate = "app" in [review], the team's own App sets the check (ci/gate.yml) and this only asks."""
    rules, review = settings_from(args.config)
    if rules["mode"] != "enforce":
        return print("observe mode: no reviewers asked for and no check set")
    pull = api(f"pulls/{args.pr}")[0]
    head = pull["head"]["sha"]
    got = mark_on(head, args.pr)
    fresh = got and same_base(got, (pull.get("base") or {}).get("ref"))  # a retarget waits for the new base's count
    needed = floor(args.pr, rules, max(int(got[1]), on_commit(head))) if fresh else None
    settle(args.pr, pull, needed, rules, args.ask, post=not (review.get("gate") == "app" and APP == "github-actions"))


def settle(pr, pull, needed, rules, ask=False, post=True, recheck=False):
    """Asks for reviewers (with ask) and sets the people check on the head. needed None: the crew has not
    marked this head yet, so the check waits. recheck: set nothing if the head moved while we read."""
    head, name = pull["head"]["sha"], check_name(pull)
    if needed is None:
        return check(head, False, "Waiting for the crew to review this head", name=name) if post else None
    commits = [c for c in api(f"pulls/{pr}/commits")  # "Update branch" merges, made and signed by GitHub, write nothing
               if not (len(c.get("parents") or []) > 1 and (c.get("committer") or {}).get("login") == "web-flow"
                       and ((c.get("commit") or {}).get("verification") or {}).get("verified"))]
    writers = {(pull.get("user") or {}).get("login", "").lower()} | {
        (c.get(who) or {}).get("login", "").lower() for c in commits for who in ("author", "committer")}
    writers -= {"", "web-flow"}  # web-flow commits for GitHub's own web editor
    have = approvals(pr, head, writers)
    if ask:  # one at a time, until enough are asked or have approved; a refused login is passed over
        asked = {(u.get("login") or "").lower() for u in pull.get("requested_reviewers") or []}
        short = needed - len(have) - len(asked - writers)
        for login in [r for r in rules["reviewers"] if r.lower() not in writers | asked | set(have)]:
            if short <= 0:
                break
            try:
                api(f"pulls/{pr}/requested_reviewers", "-X", "POST", "-f", f"reviewers[]={login}")
                short -= 1
            except subprocess.CalledProcessError as error:
                print(f"could not ask {login}: {' '.join((error.stderr or '').split())[:200]}")
    title = f"{len(have)} of {needed} approvals from people who wrote none of its commits"
    if recheck and api(f"pulls/{pr}")[0]["head"]["sha"] != head:
        return print("the pull request moved on while the gate read it: nothing set")
    return check(head, len(have) >= needed, title, name=name) if post else print(f"{title} (the team's App sets the check)")


def check_name(pull):
    """The required check only for a pull request into the default branch, or one that GitHub's own stack
    data ties to it (its rules then apply to every layer, GITHUB-DOCS.md); any other pull request reports
    under a name of its own, so a pass earned against a side branch never stands for the default branch."""
    default = default_branch()
    base = (pull.get("base") or {}).get("ref", default)  # GitHub always names the base
    stack = (((pull.get("stack") or {}).get("base") or {}).get("ref")) if isinstance(pull.get("stack"), dict) else None
    return PEOPLE_CHECK if default and default in (base, stack) else STACKED_CHECK


def floor(pr, rules, needed, changed=None):
    """Two whenever GitHub's own list of changed files, old names included, touches a critical area, or
    when the list is shorter than the pull request's count of changed files (GitHub stops at 3000)."""
    listed = api(f"pulls/{pr}/files")
    files = [p for f in listed for p in (f.get("filename"), f.get("previous_filename")) if p]
    cut = changed is not None and changed > len(listed)
    return 2 if cut or any(triage.matches(p, rules["critical"]) for p in files) else needed


def settings_from(path):
    """[review] of crew.toml (the default branch's checkout), as triage reads it with the project's
    rules files, and the table itself."""
    config = tomllib.loads(read_text(Path(path))) if Path(path).is_file() else {}
    review = config.get("review") if isinstance(config.get("review"), dict) else {}
    project = config.get("project") if isinstance(config.get("project"), dict) else {}
    rules = project.get("rules") or ""
    rules = "\n".join(map(str, rules)) if isinstance(rules, list) else str(rules)  # as repo.read_config joins them
    return triage.settings(SimpleNamespace(review=review, rules=rules)), review


# The hard gate: the team's own App checks the run and sets the check (ci/gate.yml)
WORKFLOW = ".github/workflows/review.yml"


def gate(args):
    """Run by ci/gate.yml from the default branch, with the team's App token, after each run of review.yml.
    It checks that run, works out the critical areas again from the default branch's crew.toml and GitHub's
    own file list, and sets the App's own mark and people check. Only the count for a change outside the
    critical areas comes from the crew's report; a later push never lowers it (a force push starts it again)."""
    if APP == "github-actions":  # marks any workflow can write would decide: refuse
        raise SystemExit("set CREW_APP_SLUG to your App's slug (the repository variable of the same name)")
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    run, repo = event["workflow_run"], os.environ["GITHUB_REPOSITORY"]
    prs = run.get("pull_requests") or []
    if str(run.get("path") or "").split("@")[0] != WORKFLOW or run.get("event") not in ("pull_request", "pull_request_review") \
            or (run.get("head_repository") or {}).get("full_name") != repo or len(prs) != 1:
        return print("not a run of review.yml on one pull request from this repository: nothing set")
    pull = api(f"pulls/{int(prs[0]['number'])}")[0]
    number, head = pull["number"], pull["head"]["sha"]
    if head != run.get("head_sha") or run.get("head_branch") != pull["head"]["ref"] \
            or (pull["head"].get("repo") or {}).get("full_name") != repo:
        return print("the pull request moved on, or does not come from this repository: nothing set")
    if str(pull["head"]["ref"]).startswith("review-crew/pr-") and pull["base"]["ref"] != event["repository"]["default_branch"]:
        return print("a stacked pull request of the crew's own: nothing set")
    base = pull["base"]["ref"]  # a stacked pull request goes into another branch; crew.toml is still the default branch's
    rules, _ = settings_from(args.config)
    if rules["mode"] != "enforce":
        return print("observe mode: nothing set")
    report = read_json(Path(args.report) / "report.json") if run["event"] == "pull_request" else {}
    if report and moved_after(number, str(run.get("created_at") or "")):  # reviewed against the old base
        report = {}
    if report:  # the App's own marks only: before for since, done for the count carried
        before, done = last_mark(number, base=base), last_mark(number, finished=True)  # done: any base, never lower
        crew = report.get("approvers") if type(report.get("approvers")) is int and report["approvers"] in (0, 1, 2) else 1
        if doubt(number, pull, report, before):
            crew = max(crew, 1)
        needed = floor(number, rules, max(crew, int(done[1]) if done else 0, on_commit(head)), pull.get("changed_files"))
        reviewed = head if str(report.get("status")) in FINISHED else (before[2] if before else "none")
        if api(f"pulls/{number}")[0]["head"]["sha"] != head:  # it moved while we read: set nothing on the old head
            return print("the pull request moved on while the gate read it: nothing set")
        post_mark(number, head, needed, reviewed, base, str(run.get("id") or ""))
    else:  # a review, an edit that left the base alone, or a run with no report: recount against the App's
        # mark for this head, or wait for the crew's run
        got = mark_on(head, number)
        fresh = got and same_base(got, base)  # after a retarget the check waits for the new base's count
        needed = floor(number, rules, max(int(got[1]), on_commit(head)), pull.get("changed_files")) if fresh else None
    settle(number, pull, needed, rules, recheck=True)


def moved_after(number, started):
    """Whether the pull request's base changed after a run started (or when the run's start is unknown)."""
    changed = [str(e["created_at"]) for e in api(f"issues/{number}/events")
               if e.get("event") == "base_ref_changed" and e.get("created_at")]
    return bool(changed) and (not started or max(changed) > started)


def doubt(number, pull, report, before):
    """Why this run's count of 0 cannot stand, or "": the base was ever changed (a run may have used another
    branch's workflow), another pull request from the same branch goes elsewhere, or the crew reviewed from a
    head the App never marked."""
    owner = os.environ["GITHUB_REPOSITORY"].split("/")[0]
    if any(e.get("event") == "base_ref_changed" for e in api(f"issues/{number}/events")):
        return "its base was changed"
    siblings = api(f"pulls?head={quote(owner)}:{quote(pull['head']['ref'])}&state=all")
    if any((p.get("base") or {}).get("ref") != pull["base"]["ref"] for p in siblings):
        return "another pull request from this branch has another base"
    if report.get("since") and report.get("since") != (before[2] if before else None):
        return "the crew reviewed from a head the App never marked"
    return ""


def on_commit(sha):
    """The most any of the App's finished marks on this commit asks for, whichever pull request it was made for."""
    pages = api(f"commits/{sha}/check-runs?check_name={quote(MARK_CHECK)}&filter=all")
    found = [MARK.search((r.get("output") or {}).get("summary") or "") for page in pages for r in page.get("check_runs") or []
             if (r.get("app") or {}).get("slug") == APP]
    return max([int(m[3]) for m in found if m and m[2] == sha and m[4] == sha] or [0])  # an unfinished run's count is not carried


def approvals(pr, head, writers):
    """People with write access, who wrote none of the commits, whose latest review approves this very
    head. Bots and deleted accounts never count."""
    latest = {}
    for r in api(f"pulls/{pr}/reviews"):
        user = r.get("user") or {}
        if user.get("login") and user.get("type") != "Bot" and r.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            latest[user["login"].lower()] = r
    return sorted(u for u, r in latest.items()
                  if r["state"] == "APPROVED" and r.get("commit_id") == head and u not in writers and can_write(u))


def can_write(login) -> bool:
    """Write, maintain or admin on this repository, as GitHub's own required reviews count."""
    if not LOGIN.fullmatch(login):
        return False
    try:
        got = api(f"collaborators/{login}/permission")[0]
    except subprocess.CalledProcessError:
        return False
    return got.get("permission") in ("admin", "write")  # GitHub reports maintain, and custom roles, as write


def check(head, passed, title, failed=False, name=PEOPLE_CHECK):
    """One check run on the head: passed, failed, or still waiting (in progress, which a required check
    blocks on)."""
    done = ["-f", "status=completed", "-f", f"conclusion={'failure' if failed else 'success'}"] if passed or failed \
        else ["-f", "status=in_progress"]
    api("check-runs", "-X", "POST", "-f", f"name={name}", "-f", f"head_sha={head}", *done,
        "-f", f"output[title]={title}", "-f", f"output[summary]={title}.")
    print(title)


# Observe or enforce, and whether to offer fixes, for the workflow's own steps
def settings(args):
    """Two lines for GITHUB_OUTPUT from the default branch's crew.toml: mode (observe or enforce) and
    offer_fixes (true or false)."""
    rules, _ = settings_from(args.config)
    print(f"mode={rules['mode']}\noffer_fixes={'true' if rules['offer_fixes'] else 'false'}")


# Dismissal: "/crew dismiss B2 reason", from someone with write access
DISMISSED = ("\n\n**Dismissed by people.** The crew's next run leaves these out of its offer and its exit code,"
             " and lists them as dismissed; how many people must approve does not drop.\n\n")


def dismissed_by(comment, allowed=None):
    """{ref, by, why, url} when a comment's first line is "/crew dismiss <ref> <reason>" from a person
    with write access to this repository, else None. Bots never count."""
    user = comment.get("user") or {} if isinstance(comment, dict) else {}
    login = str(user.get("login") or "")
    first = str(comment.get("body") or "").split("\n", 1)[0].rstrip("\r") if isinstance(comment, dict) else ""
    if isinstance(comment, dict) and comment.get("updated_at") != comment.get("created_at"):  # edited: not counted
        return None
    got = DISMISS.fullmatch(first)
    if not got or user.get("type") == "Bot" or not LOGIN.fullmatch(login):
        return None
    if not (allowed[login] if allowed is not None and login in allowed else can_write(login)):
        if allowed is not None:
            allowed[login] = False
        return None
    if allowed is not None:
        allowed[login] = True
    return {"ref": got[1], "by": login, "why": " ".join((got[2] or "").split())[:300], "at": str(comment.get("created_at") or ""),
            "url": str(comment.get("html_url") or "")}


def dismissals(args):
    """Every dismissal on the pull request that counts, as JSON for pipeline.py --dismissed: the newest
    for each finding."""
    found, allowed = {}, {}
    for c in sorted(api(f"issues/{args.pr}/comments"), key=lambda c: c.get("id") or 0):
        if got := dismissed_by(c, allowed):
            found[got["ref"]] = got
    print(json.dumps(list(found.values())))


def dismiss(args):
    """Run on issue_comment from the default branch: a dismissal by someone with write access is listed
    in the crew's comment at once. The crew's next run on the pull request reads it again from the
    comments (state.py dismissals) and leaves the finding out of its offer and its exit code."""
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    issue, said = event.get("issue") or {}, event.get("comment") or {}
    if not isinstance(issue.get("pull_request"), dict):  # GitHub sends it only for a pull request's comments
        return print("not a pull request: nothing changed")
    got = dismissed_by(said)
    if not got:
        return print("not a dismissal from someone with write access: nothing changed")
    old = ours(int(issue["number"]))
    if not old:
        return print("the crew has not commented yet; its next run reads the dismissal")
    line = f"- **{got['ref']}** by {span(got['by'])}: {span(got['why'] or 'no reason given')}"
    main, sep, rest = old["body"].partition(EARLIER)
    top, _, listed = main.partition(DISMISSED)
    kept = [x for x in listed.strip().splitlines() if x.strip() and not x.startswith(f"- **{got['ref']}** ")]
    body = top.rstrip() + DISMISSED + "\n".join([*kept, line]) + (sep + rest if sep else "")
    body = body[:MOST] + ("\n\n(cut: the full text is in the run's artifact)" if len(body) > MOST else "")
    api(f"issues/comments/{old['id']}", "-X", "PATCH", "-f", f"body={body}")
    print(f"{got['ref']} dismissed by {got['by']}")


def span(text, most=200):
    """Text as one line in backticks: no link, mention or HTML works there."""
    flat = " ".join(str(text).split()).replace("`", "'")[:most]
    return "`" + (flat or "(empty)") + "`"


# A merge queue: the queue's commit gets the people check only when the pull request's own check stands
def queue(args):
    """Run on merge_group (checks_requested) from the default branch, with no model key and none of the
    pull request's code. GitHub names the queue's branch after the pull request at its end
    (gh-readonly-queue/<base>/pr-<N>-<sha>, where sha is the commit the group was built on); only N is read.
    The people check goes on the queue's commit as passed only when the same app's newest people check on
    that pull request's current head passed and carries the title the crew gives it; otherwise as failed, so
    the queue drops it with a reason. A pull request from a fork always fails here: the crew never reviews one,
    so any people check on its head came from a workflow in the fork's own commits."""
    rules, review = settings_from(args.config)
    if rules["mode"] != "enforce":
        return print("observe mode: nothing set")
    if review.get("gate") == "app" and APP == "github-actions":
        return print("the team's App sets the check (ci/gate.yml): nothing set")
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    group = event.get("merge_group") or {}
    if run := event.get("workflow_run"):  # gate.yml, from the default branch, after review.yml's run in the queue
        if str(run.get("path") or "").split("@")[0] != WORKFLOW or run.get("event") != "merge_group" \
                or (run.get("head_repository") or {}).get("full_name") != os.environ["GITHUB_REPOSITORY"]:
            return print("not a merge queue run of review.yml in this repository: nothing set")
        group = {"head_sha": run.get("head_sha"), "head_ref": run.get("head_branch"), "base_ref": ""}
    sha, got = str(group.get("head_sha") or ""), QUEUE.fullmatch(str(group.get("head_ref") or ""))
    if not SHA.fullmatch(sha):
        raise SystemExit("the event names no merge queue commit")
    if not got:
        return check(sha, False, "The merge queue's branch names no pull request", failed=True)
    number = int(got[1])  # the sha in the branch's name is the group's base, not the pull request's head
    pull = api(f"pulls/{number}")[0]
    head = pull["head"]["sha"]
    into = str(group.get("base_ref") or "").removeprefix("refs/heads/")
    if into and pull["base"]["ref"] != into:
        return check(sha, False, f"Pull request #{number} no longer goes into the queue's branch", failed=True)
    if (pull["head"].get("repo") or {}).get("full_name") != os.environ["GITHUB_REPOSITORY"]:
        return check(sha, False, f"Pull request #{number} comes from a fork, which the crew does not review", failed=True)
    runs = [r for page in api(f"commits/{head}/check-runs?check_name={quote(PEOPLE_CHECK)}&filter=all")
            for r in page.get("check_runs") or [] if r.get("name") == PEOPLE_CHECK and (r.get("app") or {}).get("slug") == APP]
    newest = max(runs, key=lambda r: r.get("id") or 0, default={})
    title = str((newest.get("output") or {}).get("title") or "")  # a workflow job's own check run has none
    if newest.get("status") == "completed" and newest.get("conclusion") == "success" and COUNTED.fullmatch(title):
        return check(sha, True, f"Pull request #{number} has the approvals it needs")
    return check(sha, False, f"Pull request #{number} does not have the approvals it needs", failed=True)


FOLD = re.compile(r"<details><summary>([^<>]*)</summary>")  # a whole line: the one collapsed block report.py writes


def inert(text):
    """The crew's comment as the artifact holds it, unable to mention, link, embed or add HTML: a word joiner
    (U+2060, unseen) goes after each @, inside each ](, after each <, after each http, after the [ that opens
    a reference definition and inside each owner/repo#12. The job that wrote it ran the pull request's code,
    so this holds even if that job was broken into. Only one balanced pair of lines, exactly
    <details><summary>text</summary> and a later </details> with no other such line between, keeps its tags,
    so findings set aside can be listed collapsed; the text in the summary is made inert too."""
    def flat(line):
        line = line.replace("@", "@\u2060").replace("](", "]\u2060(").replace("<", "<\u2060").replace("http", "http\u2060")
        return re.sub(r"(\w)#(\d)", "\\1#\u2060\\2", re.sub(r"^( {0,3})\[", "\\1[\u2060", line))

    lines = text.split("\n")
    start = next((i for i, line in enumerate(lines) if FOLD.fullmatch(line)), None)
    end = next((i for i in range(len(lines) - 1, -1, -1) if lines[i] == "</details>"), None)
    pair = start is not None and end is not None and start < end and not any(
        FOLD.fullmatch(line) or line == "</details>" for line in lines[start + 1:end])
    out = [flat(line) for line in lines]
    if pair:
        out[start], out[end] = f"<details><summary>{flat(FOLD.fullmatch(lines[start])[1])}</summary>", "</details>"
    return "\n".join(out)

def read_text(path, most=MOST):
    """A file from the crew's artifact: plain, small and text, else empty."""
    if not path.is_file() or path.is_symlink() or path.stat().st_size > most:
        return ""
    return path.read_text(encoding="utf-8", errors="replace")


def read_json(path):
    try:
        got = json.loads(read_text(path, 5_000_000) or "{}")
    except (ValueError, RecursionError):
        return {}
    return got if isinstance(got, dict) else {}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="step", required=True)
    for name in ("since", "comment", "people", "gate", "settings", "dismissals", "dismiss", "queue"):
        s = sub.add_parser(name)
        if name in ("since", "comment", "people", "dismissals"):  # the others take it from their event, or need none
            s.add_argument("--pr", required=True, type=int)
        if name in ("settings", "queue"):
            s.add_argument("--config", default="crew.toml")
    for name in ("since", "comment"):
        sub.choices[name].add_argument("--base", default="", help="the branch the pull request goes into")
    sub.choices["since"].add_argument("--with-run", action="store_true", help="print since=, run= and go= for GITHUB_OUTPUT")
    sub.choices["since"].add_argument("--action", default="", help="the pull_request event's action")
    sub.choices["since"].add_argument("--head", default="", help="the pull request's head, for go= and red=")
    sub.choices["comment"].add_argument("--report", required=True)
    sub.choices["comment"].add_argument("--head", required=True)
    sub.choices["comment"].add_argument("--extra", default="")
    sub.choices["people"].add_argument("--config", default="crew.toml")
    sub.choices["people"].add_argument("--ask", action="store_true", help="also ask for reviewers (after a review run)")
    sub.choices["gate"].add_argument("--report", required=True)
    sub.choices["gate"].add_argument("--config", default="crew.toml")
    args = p.parse_args(argv)
    {"since": since, "comment": comment, "people": people, "gate": gate, "settings": settings,
     "dismissals": dismissals, "dismiss": dismiss, "queue": queue}[args.step](args)


if __name__ == "__main__":
    main()
