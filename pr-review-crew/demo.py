"""The demo in one command: tinyshop with its demo pull request in a new temporary folder, the crew's
review, and the comment it would post.

    python demo.py                  # the first review; prints the folder it used
    python demo.py --later FOLDER   # the author's second push in that folder, reviewed since the first

The patch files stay out of the shop's copy, since the second push shows the fix.
"""

import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import repo

HERE = Path(__file__).resolve().parent
SHOP = HERE / "tinyshop"


def git(repo: Path, *args: str) -> str:
    """git in the demo's copy, as a fixed author, with no signing."""
    fixed = [
        "-c",
        "user.name=demo",
        "-c",
        "user.email=demo@example.com",
        "-c",
        "commit.gpgsign=false",
    ]
    done = subprocess.run(  # noqa: S603 - our own arguments
        ["git", *fixed, *args],  # noqa: S607 - git from PATH, as the README's steps use it
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


def review(work: Path, out: str, *extra: str) -> int:
    argv = [
        sys.executable,
        str(HERE / "pipeline.py"),
        "--repo",
        str(work / "shop"),
        "--base",
        "main",
        "--head",
        "pr",
        "--out",
        str(work / out),
        *extra,
    ]
    code = subprocess.run(argv, check=False).returncode  # noqa: S603 - this folder's pipeline.py
    comment = work / out / "comment.md"
    if comment.is_file():  # no comment when the crew did not start; it said why
        print(comment.read_text())
    return code


def subject(patch: Path) -> str:
    """A patch's commit subject, as git am makes it."""
    line = next(x for x in patch.read_text().splitlines() if x.startswith("Subject: "))
    return line.removeprefix("Subject: ").removeprefix("[PATCH] ")


def main(argv: list[str] | None = None) -> int:
    args = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    args.add_argument(
        "--later",
        metavar="FOLDER",
        help="the folder a first run printed: add the second push there",
    )
    args.add_argument("--setup", default="balanced", help="a setup from pipeline.py's SETUPS")
    a = args.parse_args(argv)
    problems = (
        repo.check()
    )  # the demo's bug is in a web page: without Chromium its tests prove nothing
    if problems:
        print("\n".join(["The demo cannot run here yet:", *problems]), file=sys.stderr)
        return 2
    if a.later:
        work, push = Path(a.later), SHOP / "later_push.patch"
        if subject(push) in git(work / "shop", "log", "--format=%s", "main..pr").splitlines():
            print(
                f"The second push is already in {work}; its review is in {work / 'crew-out-later'}."
            )
            return 0
        first = git(work / "shop", "rev-parse", "HEAD")
        git(work / "shop", "am", "-q", str(push))
        since = ["--since", first, "--earlier", str(work / "crew-out")]
        return review(work, "crew-out-later", "--setup", a.setup, *since)
    work = Path(tempfile.mkdtemp(prefix="crew-demo-"))
    shutil.copytree(SHOP, work / "shop", ignore=shutil.ignore_patterns("*.patch"))
    for step in (
        ["init", "-q", "-b", "main"],
        ["add", "-A"],
        ["commit", "-qm", "base"],
        ["checkout", "-qb", "pr"],
    ):
        git(work / "shop", *step)
    git(
        work / "shop", "am", "-q", str(SHOP / "demo_pr.patch")
    )  # the pull request, with its title and description
    code = review(work, "crew-out", "--setup", a.setup)
    print(f"Folder: {work}\nThe second push: python demo.py --later {work}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
