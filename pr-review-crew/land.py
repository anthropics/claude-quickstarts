"""How the crew's fixes reach the author, worked out by plain code with no network: small fixes inside
the pull request's diff become GitHub suggested changes, and anything else one stacked pull request.
out/fixes/landing.json says which; ci/deliver.py, in a job that holds the write token and no model
key, checks it again and posts it. A person accepts either way: nothing merges by itself.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from repo import checked_ref, git
from sandbox import SAFE_PATH

MOST_LINES, MOST_SUGGESTIONS = 15, 10  # a suggestion replaces at most 15 lines with at most 15
HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
TICK = chr(96)  # a backtick


def plan(pr, got, fixed) -> dict:
    """landing.json for the fixes that stand in the combined copy: way "suggestions" when every
    change fits as one, "stacked" otherwise, "none" with no fix. stacked.patch (the fixes and
    their proof tests) is written either way, so the writer can fall back to it."""
    try:
        return planned(pr, got, fixed)
    except Exception as error:  # noqa: BLE001 - the report is written whatever happens here
        pr.log(f"landing: not planned ({type(error).__name__}: {error})")
        return {"way": "none"}


def planned(pr, got, fixed) -> dict:
    refs = [f["ref"] for f in fixed if got and f["ref"] in got.get("applied", [])]
    folder = pr.out / "fixes"
    folder.mkdir(exist_ok=True)
    raw = (
        (folder / "together.patch").read_bytes() if refs else b""
    )  # bytes: git applies it byte for byte
    head = git(pr.repo, "rev-parse", checked_ref(pr.head)).strip()
    base = git(pr.repo, "merge-base", checked_ref(pr.base), head).strip()
    landing = {
        "way": "none",
        "head_sha": head,
        "base_sha": base,
        "suggestions": [],
        "fixes": [
            {k: f[k] for k in ("ref", "headline", "file", "line")}
            for f in fixed
            if f["ref"] in refs
        ],
    }
    if raw.strip():
        tests = [f["proof"] for f in fixed if f["ref"] in refs and f.get("proof", {}).get("source")]
        (folder / "stacked.patch").write_bytes(
            raw + "".join(new_file(t["path"], t["source"]) for t in tests).encode()
        )
        said = []
        if (
            patch := text_of(raw)
        ) is not None:  # a suggestion is text: no carriage return, nothing but UTF-8
            files = parse(patch)
            shown = {
                f["path"]: shown_lines(git(pr.repo, "diff", "-U3", base, head, "--", f["path"]))
                for f in files
            }
            said = suggestions(
                files, shown, {f["ref"]: f["file"] for f in fixed if f["ref"] in refs}
            )
        landing |= {"way": "suggestions", "suggestions": said} if said else {"way": "stacked"}
    (folder / "landing.json").write_text(json.dumps(landing, indent=1))
    return landing


def text_of(raw: bytes) -> str | None:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return None if "\r" in text else text


def fence_for(text: str) -> str:
    """Backticks that fence text: one more than its longest run, and at least three."""
    return TICK * max(3, 1 + max((len(run) for run in re.findall(TICK + "+", text)), default=0))


def preview(out) -> str:
    """What ci/deliver.py would post, read from out/fixes/landing.json; nothing is sent. Each suggested
    change as a person sees it on the pull request, or the stacked pull request's files."""
    path = Path(out) / "fixes" / "landing.json"
    if not path.exists():  # written only when a fix stood
        return "No fix stood, so there is nothing to post."
    landing = json.loads(path.read_text())
    if landing["way"] == "suggestions":
        shown = []
        for s in landing["suggestions"]:
            fence = fence_for(s["text"])
            shown.append(
                f"{s['path']}, lines {s['start_line']} to {s['line']} ({', '.join(s['refs'])}):\n"
                f"{fence}suggestion\n{s['text']}{fence}"
            )
        return "\n\n".join(shown)
    if landing["way"] == "stacked":
        patch = (Path(out) / "fixes" / "stacked.patch").read_bytes().decode("utf-8", "replace")
        refs = ", ".join(f["ref"] for f in landing["fixes"])
        return (
            f"One stacked pull request into the author's branch, fixing {refs}, with these files:\n"
            + "\n".join(f["path"] for f in parse(patch))
        )
    return "No fix to offer."


def parse(patch: str) -> list[dict]:
    """A unified diff as files and hunks, read by the counts in each @@ line, so that a line of
    code that begins with --- or @@ is never taken for a header. Lines end at a newline alone: a
    form feed or another break inside the author's code never starts a line of the patch."""
    files, lines, i = [], patch.split("\n"), 0
    lines = lines[:-1] if lines and lines[-1] == "" else lines
    while i < len(lines):
        m = HUNK.match(lines[i])
        if lines[i].startswith("--- ") and i + 1 < len(lines) and lines[i + 1].startswith("+++ "):
            old, new = lines[i][4:].split("\t")[0], lines[i + 1][4:].split("\t")[0]
            files.append(
                {"old": old, "new": new, "path": new.removeprefix("b/"), "hunks": [], "odd": False}
            )
            i += 2
            continue
        i += 1
        if not (m and files):
            continue
        left, right, rows = count(m[2]), count(m[4]), []
        while (left > 0 or right > 0) and i < len(lines) and lines[i][:1] in (" ", "-", "+"):
            kind = lines[i][:1]
            rows.append((kind, lines[i][1:]))
            left, right, i = left - (kind != "+"), right - (kind != "-"), i + 1
        while i < len(lines) and lines[i].startswith("\\"):  # "\ No newline at end of file"
            files[-1]["odd"], i = True, i + 1
        files[-1]["hunks"].append({"start": int(m[1]), "new_start": int(m[3]), "rows": rows})
    return files


def count(text) -> int:
    return 1 if text is None else int(text)  # "@@ -3 +3 @@" means one line


def new_file(path: str, source: str) -> str:
    """A proof test as a new file in a patch, for the stacked pull request."""
    lines = source.split("\n")
    lines = [line + "\n" for line in lines[:-1]] + ([lines[-1]] if lines[-1] else [])
    body = "".join(
        "+" + (line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
        for line in lines
    )
    return f"--- /dev/null\n+++ b/{path}\n@@ -0,0 +1,{len(lines)} @@\n{body}"


def shown_lines(diff: str) -> list[tuple[int, int]]:
    """The head's line ranges, first and last, of each hunk of the pull request's own diff: the
    lines GitHub shows, and so the only ones a suggestion may replace."""
    ranges = []
    for f in parse(diff):
        for hunk in f["hunks"]:
            n = sum(1 for kind, _ in hunk["rows"] if kind != "-")
            ranges += [(hunk["new_start"], hunk["new_start"] + n - 1)] if n else []
    return ranges


# Suggested changes or one stacked pull request: the rule, by code
def suggestions(files: list[dict], shown: dict, fixed_files: dict) -> list[dict]:
    """One suggestion a hunk of the combined patch, or [] when any change does not fit one: a new,
    deleted or oddly named file, a missing newline, too many lines, or a line outside the diff."""
    out = []
    for f in files:
        path = f["path"]
        if (
            "/dev/null" in (f["old"], f["new"])
            or f["odd"]
            or f["old"].removeprefix("a/") != path
            or not SAFE_PATH.fullmatch(path)
        ):
            return []
        for hunk in f["hunks"]:
            one = suggestion(path, hunk, shown.get(path, []))
            if one is None:
                return []
            out.append(one | {"refs": [r for r, p in fixed_files.items() if p == path]})
    return out if len(out) <= MOST_SUGGESTIONS else []


def suggestion(path: str, hunk: dict, shown) -> dict | None:
    """The head's lines a hunk replaces, without the context around the change (one line of it kept
    when the change only adds), and the text that replaces them, each line ending in a newline (an
    empty text deletes the lines); None when it does not fit."""
    rows = hunk["rows"]
    changed = [i for i, (kind, _) in enumerate(rows) if kind != " "]
    if not changed:
        return None
    first, last = changed[0], changed[-1]
    if all(
        kind == "+" for kind, _ in rows[first : last + 1]
    ):  # only adds: take in the line before, or after
        if first > 0:
            first -= 1
        elif last + 1 < len(rows):
            last += 1
        else:
            return None
    start = hunk["start"] + sum(1 for kind, _ in rows[:first] if kind != "+")
    old = [text for kind, text in rows[first : last + 1] if kind != "+"]
    new = [text for kind, text in rows[first : last + 1] if kind != "-"]
    end = start + len(old) - 1
    if len(old) > MOST_LINES or len(new) > MOST_LINES:
        return None
    if not any(a <= start and end <= b for a, b in shown):  # inside one hunk GitHub shows
        return None
    return {
        "path": path,
        "start_line": start,
        "line": end,
        "text": "".join(line + "\n" for line in new),
    }
