"""Prints the measured results tables from results/page.json, as GUIDE.md shows them.

    python tables.py            # every table
    python tables.py fix final  # the tables of the steps named (see PAGES)

Numbers are means over runs where a row pools more than one run.
"""

import json
import sys
from pathlib import Path

PAGE = Path(__file__).resolve().parent / "results" / "page.json"
_OUT = []


def say(text=""):
    _OUT.append(("text", str(text).strip("\n")))


def show(head, rows):
    if not rows:  # nothing to print: no empty table
        return
    width = max([len(head), *(len(r) for r in rows)])
    head = list(head) + [""] * (width - len(head))  # a row longer than the head gets an unnamed column
    rows = [["-" if c is None else c for c in r] + [""] * (width - len(r)) for r in rows]  # no None; a short row gets empty cells
    seen, kept = set(), []
    for r in rows:  # a row printed twice (the same run under two names) shows once
        key = tuple(map(str, r))
        if key not in seen:
            seen.add(key)
            kept.append(r)
    _OUT.append(("table", (head, kept)))


def _emit():
    parts, _OUT[:] = list(_OUT), []
    for kind, x in parts:
        if kind == "text":
            print(x)
        else:
            head, rows = x
            print(_text_table(head, rows))


def _text_table(head, rows):
    rows = [[f"{str(r[0])[2:-2]} *" if str(r[0]).startswith("**") else r[0], *r[1:]] for r in rows]
    w = [max(len(str(r[i])) for r in [head, *rows]) for i in range(len(head))]

    def line(r):
        return "  ".join(str(c).ljust(n) if i == 0 else str(c).rjust(n) for i, (c, n) in enumerate(zip(r, w, strict=True)))

    return "\n".join([line(head), "  ".join("-" * n for n in w)] + [line(r) for r in rows])


def _emits(f):
    def wrapped(*a, **k):
        try:
            return f(*a, **k)
        finally:
            _emit()
    wrapped.__doc__, wrapped.__name__ = f.__doc__, f.__name__
    return wrapped


PAGES = {  # the tables each printing function shows, in order, by their names in results/page.json
    "classifier": ["classifier"], "find": ["find"], "fan_out": ["fan_out"], "compare_notes": ["notes", "notes_final"],
    "prove": ["prove_who", "prove_kinds", "cross_check", "prove_rules"], "skeptic": ["skeptic", "score_line", "under_line"],
    "fix": ["fix", "fix_lost"], "review": ["review", "review_counts"], "repair": ["repair"], "setups": ["setups"], "final": ["final_sdk"], "checks": ["checks", "before_after"], "one_session": ["one_session_steps"], "parity": ["parity"],
    "fan_out_final": ["fan_out_final"], "notes_final": ["notes_final"],
    "large": ["large"], "release": ["release", "by_release", "release_date", "checks_newer"], "classifier_fresh": ["classifier_fresh"],
}


def _page(name):
    """One table from results/page.json, or None if it has no rows."""
    data = json.loads(PAGE.read_text())
    got = (data.get("page") or data).get(name)
    return got if got and got.get("rows") else None


def _print_pages(key):
    """Prints every curated table for key; False when there is none, so the caller falls back."""
    pages = [p for p in (_page(n) for n in PAGES.get(key, [])) if p]
    for n, p in enumerate(pages):
        if n:
            say("")
        if p.get("caption"):
            say(p["caption"])
        picks = set(p.get("pick") or [])
        show(list(p["head"]), [[f"**{r[0]}**" if i in picks else r[0], *r[1:]] for i, r in enumerate(p["rows"])])
        if p.get("note"):
            say(p["note"])
    return bool(pages)


@_emits
def step(name):
    """What we tested at one step."""
    _print_pages(name)


@_emits
def setups():
    """The setups you can start from, as pipeline.py's SETUPS holds them."""
    _print_pages("setups")


@_emits
def final(runtime=None):
    """The final test on fresh pull requests, one row a setup."""
    _print_pages("final")


@_emits
def parity():
    """Each setup on Claude Managed Agents beside the same setup on the Agent SDK."""
    _print_pages("parity")


@_emits
def classifier():
    """Who would have skipped a person on the fresh pull requests, by rule."""
    _print_pages("classifier_fresh")


@_emits
def large():
    """Cost on large pull requests in a big repository."""
    _print_pages("large")


@_emits
def table(head, rows, caption="", note=""):
    """One table printed as the others are."""
    if caption:
        say(caption)
    show(list(head), [list(r) for r in rows])
    if note:
        say(note)


if __name__ == "__main__":
    names = sys.argv[1:] or list(PAGES)
    unknown = [n for n in names if n not in PAGES]
    if unknown:
        raise SystemExit(f"no such table: {', '.join(unknown)}; the names are {', '.join(PAGES)}")
    for n in names:
        print(f"\n== {n}")
        step(n)
