"""The review crew's writer, for GitHub Actions. It holds the write token, no model key, and runs none of
the pull request's code. Everything in the report folder came from the job that did, so it is checked
before use: sizes, refs, paths, protected files, binary changes, and that the pull request's head is the
one the crew reviewed. git and gh get argument lists, never a shell, and git reads no settings, hooks or
filters. The protected paths are the crew's own, with crew.toml read from the default branch's checkout, and
the crew's folder, CI, crew.toml and CODEOWNERS besides.

    python deliver.py land --report DIR --pr N --head SHA --repo-dir CHECKOUT --trusted TRUSTED

land offers the crew's fixes as suggested changes or as one stacked pull request (land.py chose),
and prints one line for the crew's comment. It never merges, approves, or pushes to the author's branch.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from land import fence_for  # noqa: E402  (the fence the preview shows too)
from repo import read_config  # noqa: E402  (the protected paths, as the crew reads them)
from sandbox import PROTECTED, matches  # noqa: E402
from triage import (  # noqa: E402  (CI, crew.toml, the crew's own files; offer_fixes)
    ALWAYS_CRITICAL,
    settings,
)

BOT, BOT_EMAIL = "github-actions[bot]", "41898282+github-actions[bot]@users.noreply.github.com"
REF, SHA = re.compile(r"[A-Z][0-9]{1,3}"), re.compile(r"[0-9a-f]{40}")
SAFE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*(/[A-Za-z0-9_][A-Za-z0-9_.-]*)*")  # no .., no hidden folder
CREW_TEST = re.compile(r"(^|/)test_crew_[a-z][0-9]{1,3}\.py$")  # the only new file a fix may add
FINISHED = {"clean", "found", "not_proven", "skipped"}  # a review that ran to its end (ci/state.py)
MOST_JSON, MOST_PATCH, MOST_SUGGESTIONS, MOST_LINES, MOST_LISTED = 256_000, 1_000_000, 20, 30, 50
HELPER = '!f() { echo username=x-access-token; echo "password=$GH_TOKEN"; }; f'  # the token stays out of argv
GIT_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0"}
QUIET = ["-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "--literal-pathspecs"]
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)
TICK = chr(96)
OFFER = "The review crew's fixes, as suggested changes. A person accepts each one; nothing changes until then."
OFF = ("The fixes were not offered, since offer_fixes is off in crew.toml (observe mode's default). They are in"
       " this run's artifact, with their tests.")


def gh(*args, data=None) -> str:
    """gh with an argument list; data goes as a JSON file (--input), never on the command line."""
    with tempfile.NamedTemporaryFile("w", suffix=".json") as sent:
        if data is not None:
            json.dump(data, sent)
            sent.flush()
            args = (*args, "--input", sent.name)
        return subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout  # noqa: S603, S607


def api(path, *more, data=None) -> list:
    """gh api on this repository: the JSON of every page, lists joined, and an object as a list of one.
    Read as JSON, never line by line: a line break inside a file's text cannot split an answer."""
    out = gh("api", f"repos/{os.environ['GITHUB_REPOSITORY']}/{path}", *more, data=data)
    got, at, decode = [], 0, json.JSONDecoder().raw_decode
    while at < len(out):
        if out[at].isspace():
            at += 1
            continue
        value, at = decode(out, at)
        got += value if isinstance(value, list) else [value]
    return got


def git(where, *args, extra=("-c", "protocol.allow=never")) -> str:
    return subprocess.run(["git", *QUIET, *extra, *args], cwd=where, check=True,  # noqa: S603, S607
                          capture_output=True, text=True, env=os.environ | GIT_ENV).stdout


def code_span(text, most=200) -> str:
    """Model or author text as one line in backticks: no link, mention or HTML works there."""
    flat = " ".join(str(text).split()).replace(TICK, "'")[:most]
    return TICK + (flat or "(empty)") + TICK


def read_json(path: Path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MOST_JSON:
        return None
    try:
        data = json.loads(path.read_text(errors="replace"))
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def why_not(error: subprocess.CalledProcessError) -> str:
    return " ".join((error.stderr or "").split())[:200] or "no reason given"


# land: suggested changes, or one stacked pull request
def land(args) -> str:
    repo = os.environ["GITHUB_REPOSITORY"]
    landing = read_json(Path(args.report) / "fixes" / "landing.json")
    config = read_config(Path(args.trusted), "HEAD")  # crew.toml from the default branch
    if not settings(config)["offer_fixes"]:
        return OFF if landing else ""  # no suggestion, branch or pull request
    if not landing or landing.get("way") not in ("suggestions", "stacked"):
        done = read_json(Path(args.report) / "report.json") or {}
        if done.get("status") not in FINISHED:  # it stopped, crashed or uploaded nothing: the offer stands as it was
            return ""
        return close_stacked(repo, args.pr, "the crew's latest review offers no fix")  # no fix to offer now
    live = api(f"pulls/{args.pr}")[0]
    head = live["head"]["sha"]
    if live.get("state", "open") != "open":
        return "The fixes were not offered: the pull request is closed."
    if not (SHA.fullmatch(args.head) and landing.get("head_sha") == args.head == head):  # the artifact, the event, GitHub
        return f"The fixes were not offered: the pull request moved on to {code_span(head[:7])} while the crew worked."
    if (live["head"].get("repo") or {}).get("full_name") != repo:
        return "The fixes were not offered: the pull request comes from another repository."
    fixes = [f for f in landing.get("fixes") or [] if isinstance(f, dict) and REF.fullmatch(str(f.get("ref")))]
    rules = config.protected + ALWAYS_CRITICAL
    why = ""
    if landing["way"] == "suggestions":
        said, why = suggest(args.pr, head, landing.get("suggestions"), fixes, rules)
        if said:
            return said + close_stacked(repo, args.pr, "the crew's latest review offers its fixes as suggested changes")
    said = stack(repo, args, live, fixes, rules)
    return f"{said} (They did not go out as suggestions: {why}.)" if why else said


def suggest(number, head, items, fixes, rules):
    """One review with a suggested change a hunk, each re-checked against GitHub's own diff: every
    line it replaces is shown there. Returns (the line for the comment, "") or ("", why not)."""
    if not isinstance(items, list) or not 0 < len(items) <= MOST_SUGGESTIONS:
        return "", "too many or none"
    shown = {}
    for f in api(f"pulls/{number}/files", "--paginate"):
        if isinstance(f, dict) and isinstance(f.get("filename"), str):
            shown[f["filename"]] = [(int(m[1]), int(m[1]) + int(m[2] or 1) - 1)
                                    for m in HUNK.finditer(f.get("patch") or "") if m[2] != "0"]
    headlines = {f["ref"]: f.get("headline", "") for f in fixes}
    posted = {(c.get("path"), c.get("line"), c.get("body")) for c in api(f"pulls/{number}/comments", "--paginate")
              if isinstance(c, dict) and (c.get("user") or {}).get("login") == BOT}  # the crew's suggestions already up
    comments, kept = [], 0
    for s in items:
        s = s if isinstance(s, dict) else {}
        path, start, end, text = s.get("path"), s.get("start_line"), s.get("line"), s.get("text")
        if not (isinstance(path, str) and SAFE.fullmatch(path) and not matches(path, rules)):
            return "", f"a path that is not plain or is protected, {code_span(path, 80)}"
        if not (type(start) is int and type(end) is int and 0 < start <= end):
            return "", "a line range that is not plain numbers"
        if not (isinstance(text, str) and (text == "" or text.endswith("\n")) and "\r" not in text):
            return "", "a change that is not whole lines"
        if end - start >= MOST_LINES or text.count("\n") > MOST_LINES:
            return "", "a change too long for a suggestion"
        if not any(a <= start and end <= b for a, b in shown.get(path, [])):
            return "", f"lines {start} to {end} of {code_span(path, 80)} are not all in the diff GitHub shows"
        fence = fence_for(text)
        refs = [r for r in s.get("refs") or [] if isinstance(r, str) and r in headlines]
        about = "; ".join(f"**{r}** {code_span(headlines[r], 160)}" for r in refs) or "A fix from the review crew"
        body = f"{about}\n\n{fence}suggestion\n{text}{fence}"  # an empty text deletes the lines
        if (path, end, body) in posted:  # the same suggestion on the same line is already offered
            kept += 1
            continue
        comments.append({"path": path, "line": end, "side": "RIGHT", "body": body}
                        | ({"start_line": start, "start_side": "RIGHT"} if start < end else {}))
    if not comments:
        return f"The fixes are already offered as {kept} suggested {'change' if kept == 1 else 'changes'} on this pull request.", ""
    try:
        review = api(f"pulls/{number}/reviews", "-X", "POST", data={
            "commit_id": head, "event": "COMMENT", "comments": comments, "body": OFFER})[0]
    except subprocess.CalledProcessError as error:
        return "", f"GitHub refused the review ({code_span(why_not(error), 160)})"
    link = f"[this review]({review.get('html_url', '')})"
    return f"The fixes are offered as {len(comments)} suggested {'change' if len(comments) == 1 else 'changes'} in {link}.", ""


def close_stacked(repo, number, why) -> str:
    """Closes the crew's own open stacked pull request for this pull request, with a comment saying why, and
    returns a sentence for the crew's comment, or "" when there is none."""
    branch = f"review-crew/pr-{number}"
    try:
        open_ = [p for p in api(f"pulls?head={quote(repo.split('/')[0])}:{quote(branch)}&state=open", "--paginate")
                 if (p.get("user") or {}).get("login") == BOT]
        for p in open_:
            api(f"issues/{p['number']}/comments", "-X", "POST", data={"body": f"Closed by the review crew: {why}."})
            api(f"pulls/{p['number']}", "-X", "PATCH", data={"state": "closed"})
    except (subprocess.CalledProcessError, KeyError):
        return ""
    return f" The crew closed its stacked pull request, since {why}." if open_ else ""


def stack(repo, args, live, fixes, rules) -> str:
    """The fixes and their proof tests as one commit on head, pushed to review-crew/pr-N, then one
    pull request from that branch into the author's. The patch goes into the index alone: nothing
    of the pull request is checked out, so none of its filters or hooks can run."""
    patch, head, into = Path(args.report) / "fixes" / "stacked.patch", live["head"]["sha"], live["head"]["ref"]
    if patch.is_symlink() or not patch.is_file() or patch.stat().st_size > MOST_PATCH:
        return "The fixes were not offered: no patch, or one over a megabyte."
    raw = patch.read_bytes()
    if b"GIT binary patch" in raw or re.search(rb"(^|\n)Binary files ", raw):
        return "The fixes were not offered: their patch holds a binary change, which GitHub would not show."
    branch = f"review-crew/pr-{args.pr}"
    open_ = api(f"pulls?head={quote(repo.split('/')[0])}:{quote(branch)}&state=open", "--paginate")
    if theirs := [p for p in open_ if (p.get("base") or {}).get("ref") != into or (p.get("user") or {}).get("login") != BOT]:
        return (f"The fixes were not offered: a pull request from {code_span(branch)} that the crew did not open, or"
                f" into another branch, is open ({code_span('#' + str(theirs[0].get('number')))}).")
    with tempfile.TemporaryDirectory() as tmp:
        tree = Path(tmp) / "fix"
        git(args.repo_dir, "worktree", "add", "--detach", "--no-checkout", "--quiet", str(tree), head)
        try:
            why = commit_and_push(repo, args, tree, patch, head, branch, fixes, rules)
        finally:
            git(args.repo_dir, "worktree", "remove", "--force", str(tree))
    return f"The fixes were not offered: {why}." if why else opened(repo, args.pr, branch, into, fixes, open_)


def commit_and_push(repo, args, tree, patch, head, branch, fixes, rules) -> str:
    """Why nothing was pushed, or "" once the branch is pushed (forced: it is the crew's own)."""
    try:
        git(tree, "read-tree", head)
        git(tree, "apply", "--cached", "--whitespace=nowarn", str(patch.resolve()))
    except subprocess.CalledProcessError:
        return "their patch does not apply to the pull request's head"
    refs = " ".join(f["ref"] for f in fixes) or "the crew's findings"
    git(tree, "-c", f"user.name={BOT}", "-c", f"user.email={BOT_EMAIL}", "-c", "commit.gpgsign=false",
        "commit", "-q", "-m", f"Fix {refs}, found by the review crew on #{args.pr}")
    commit = git(tree, "rev-parse", "HEAD").strip()
    if bad := refused(git(tree, "diff-tree", "-r", "--raw", "--no-renames", "--ignore-submodules=none", "-z", head, commit), rules):
        return bad
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    try:
        git(tree, "-c", "credential.helper=", "-c", f"credential.{server}.helper={HELPER}", "push", "-q",
            "--force", f"{server}/{repo}", f"{commit}:refs/heads/{branch}", extra=())
    except subprocess.CalledProcessError as error:
        print(f"push: {why_not(error)}", file=sys.stderr)
        return "their branch could not be pushed (see this run's log)"
    return ""


def refused(raw: str, rules) -> str:
    """Why git's own account of the commit is not a plain fix, or "": each file changed in place
    (same mode, not protected), or a new proof test of the crew's own where no other rule protects."""
    fields, others = raw.split("\0"), [g for g in rules if g not in PROTECTED]  # the rules beyond test files
    for meta, path in zip(fields[0::2], fields[1::2], strict=False):
        old_mode, new_mode, *_, kind = meta.lstrip(":").split()
        new_test = kind == "A" and new_mode == "100644" and CREW_TEST.search(path) and not matches(path, others)
        plain = kind == "M" and old_mode == new_mode and new_mode in ("100644", "100755") and not matches(path, rules)
        if not SAFE.fullmatch(path) or not (new_test or plain):
            return f"it changes {code_span(path, 120)}, which a fix may not"
    return ""


def opened(repo, number, branch, into, fixes, open_) -> str:
    """Opens the stacked pull request, or updates the one the crew already opened from this branch."""
    listed = []
    for f in fixes[:MOST_LISTED]:
        where = code_span(f"{f.get('file')}:{f.get('line')}", 120)
        listed.append(f"- **{f['ref']}** {where}: {code_span(f.get('headline', ''), 160)}")
    listed += [f"- and {len(fixes) - MOST_LISTED} more, listed in the crew's report"] if len(fixes) > MOST_LISTED else []
    body = (f"The review crew proved these bugs in #{number} and wrote these fixes, each with its test. An agent wrote"
            f" them. A person reviews this pull request and merges it into {code_span(into, 120)}; nothing merges by"
            " itself.\n\n" + "\n".join(listed))
    try:
        if open_:
            made = api(f"pulls/{open_[0]['number']}", "-X", "PATCH", data={"body": body})[0]
        else:
            made = api("pulls", "-X", "POST", data={
                "title": f"Fixes from the review crew for #{number}", "head": branch, "base": into, "body": body})[0]
    except subprocess.CalledProcessError:  # for example, the repository does not let Actions open one
        server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
        compare = f"{server}/{repo}/compare/{quote(into, safe='/')}...{quote(branch, safe='/')}?expand=1"  # the author named it
        return f"The fixes and their tests are on branch {code_span(branch)}; [open a pull request]({compare}) to take them."
    link = f"[#{made['number']}]({made.get('html_url', '')})"
    return f"The fixes and their tests are offered as one stacked pull request, {link}."


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="The review crew's writer: it posts what the crew's run produced.")
    sub = p.add_subparsers(dest="command", required=True)
    one = sub.add_parser("land", help="offer the fixes: suggested changes or one stacked pull request")
    one.add_argument("--report", required=True)
    one.add_argument("--pr", required=True, type=int)
    one.add_argument("--head", required=True, help="the head the workflow ran on (its event)")
    one.add_argument("--repo-dir", required=True)
    one.add_argument("--trusted", required=True, help="a checkout of the default branch, for crew.toml")
    args = p.parse_args(argv)
    print({"land": land}[args.command](args))
    return 0


if __name__ == "__main__":
    sys.exit(main())
