# Pull request review crew

A crew of Claude agents reviews each pull request that's ready for review. A bug hunting agent finds bugs, a verifier proves each one with a failing test that our code runs, a skeptic scores whether it's worth fixing, a patcher fixes it and a reviewer tries to break the fix. The crew leaves one comment, with a risk rating and a fix for each proven bug, and a person decides what merges.

[GUIDE.md](GUIDE.md) walks through every step, with its prompt, its code and what we measured.

## Results

We tested the crew on 98 pull requests with 73 known bugs. On those, it does about as well as a single Opus session, fixing about 53 compared to 50, and it costs more at \$1.03 a pull request compared to \$0.70. The crew pulls ahead on real bugs that weren’t on our list. It fixed about 117 of those compared to 88. Claude models graded those.

| Setup | Known bugs fixed, of 73 | Other real faults fixed | Dollars a pull request |
| :- | -: | -: | -: |
| Balanced (default) | 52.7 | 117.3 | 1.03 |
| The plain Fable session | 55.0 | 110.0 | 1.39 |
| The plain Opus session | 50.0 | 88.0 | 0.70 |

These are means over runs on 98 fresh pull requests from public Python projects, 58 of them with 73 known bugs. Each project's own later tests judged the known bugs. The full table, with every setup, and how we measured are in [GUIDE.md](GUIDE.md).

The plain Fable session fixed a few more known bugs than the default, but Fable's model calls are kept at least 30 days, so it isn't the default.

These runs used dontAsk mode. One run of the default in auto mode matched them, and where Claude Code runs its own classifier, that classifier added about \$0.74 a pull request; where the server checks, it's free ([results/auto_run.json](results/auto_run.json)).

## Setup

You need Linux (on a Mac, a Linux virtual machine or container), Python 3.11 or later, git and an Anthropic API key.

```bash
git clone https://github.com/anthropics/claude-quickstarts.git
cd claude-quickstarts/pr-review-crew
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m playwright install --with-deps chromium   # the demo's page tests need it
echo "ANTHROPIC_API_KEY=your-key" > .env
```

Install `bubblewrap` from your package manager. Every command an agent runs, and every test our code runs, goes inside it, with no network and no key. On a Mac, use a Linux virtual machine, or a container where bubblewrap can make user namespaces (Docker's default profile blocks them). To run on Claude Managed Agents instead (`CREW_RUNTIME=managed`), also install `ripgrep`, which its search tools use.

## Run the demo

The demo is a small shop, `tinyshop/`, and a pull request that adds a button to quote postage. The change has a bug that none of its own tests catch.

```bash
python demo.py
```

It builds a copy of the shop with the pull request, runs the crew on it and prints the comment the crew would post. In our test setup, it took about 14 minutes and cost \$0.68, plus \$0.40 for Claude Code's own classifier. Its comment opened like this:

```text
**Risk: medium.** If it is wrong, one feature breaks. The classifier: `tinyshop/static/app.js and index.html add a postage quote form that only displays a server-returned quote via textContent, so the worst case is a wrong or missing quote on the order screen.`.
**People:** one person other than the author approves it. Observe mode: this is what the crew would ask for, and it asked no one.
**Review crew:** 5 findings: 4 proven by a failing test, 3 fixed, 2 set aside (every fix together: `fixes/together.patch`).
- **B1** `tinyshop/static/app.js` line 171: `Ticking Fragile or Keep cold sends flags as a comma string; API iterates characters and refuses with "unknown handling flag 'f'"`
  - Proof: `tests/test_crew_b1.py` fails on the new code, and a control test beside it passes.
```

The folder it names also holds `report.json`, with every finding and why it stood or not. To see how the crew reviews a second push to the same pull request, run `python demo.py --later FOLDER` with that folder. Both take `--setup`, such as `cheap` or `thorough`.

## Run it on your repository

Put a `crew.toml` on your default branch. It says how to run your tests, which files no fix may edit and where your project's rules live. Every key is optional, and `tinyshop/crew.toml` is an example. Then, from your repository's root:

```bash
python /path/to/pipeline.py --repo . --base origin/main --head HEAD
```

The comment and `report.json` go to `../crew-out`.

The crew runs pytest only. It reads its settings from the base branch, so a pull request can't change the rules it's judged by. `--setup` picks one of six setups, such as `cheap` or `thorough`, and GUIDE.md says when to pick each.

The crew never merges and never pushes to the author's branch. Commands can still read files your user can read, so run it on a machine or CI runner with no secrets in files.

The crew runs in auto mode. Where Claude Code checks commands with its own classifier, instead of on the server, those requests are billed and count toward the comment's cost and the caps, so a step can reach its limit sooner. If a gateway or proxy between the crew and the API drops auto mode's check, Claude Code can refuse the commands that need the check, and the crew then reports the run as not finished. Have it [pass the check through](https://code.claude.com/docs/en/auto-mode-classifier-billing#make-the-session-eligible), or set `CREW_PERMISSION_MODE=dontAsk`.

## Run it in CI

`ci/review.yml` runs the crew on each pull request that's ready for review. Put it in `.github/workflows/`, put this folder without `tinyshop/` and `tests/` in `tools/pr-crew/` on your default branch, and store your key as the secret `ANTHROPIC_API_KEY`. Anyone who can push a branch can edit the workflow in their own pull request, so keep the key in an environment with required reviewers, or use a key with a low spend limit. [ci/README.md](ci/README.md) says what your repository must set. Start in observe mode and read every comment before you turn on its fixes.

## Claude Managed Agents

`CREW_RUNTIME=managed` runs the same crew with the model loop on Claude Managed Agents. It's an adapter: every tool still runs in your own job, so it needs the same setup as the default. To build the crew natively on Managed Agents, with each step's tools in the cloud sandbox, read the [Managed Agents notebook](https://github.com/anthropics/claude-cookbooks/blob/main/managed_agents/CMA_review_pull_requests.ipynb).

## Files

- `pipeline.py`: the crew's steps, their setups and the command line.
- `repo.py`: the pull request, its copies, diff and settings, and what each agent reads.
- `sandbox.py`: the jail for every command, the hook on every tool call, and each step's limits.
- `checks.py`: what our code runs: each proof, each fix and all the fixes together.
- `triage.py`: the risk tier and how many people approve.
- `report.py`, `land.py`, `earlier.py`: the comment and `report.json`, how fixes go out, and what a later push carries over.
- `solo.py`: the one-session setup.
- `managed.py`, `managed_tools.py`: the Managed Agents adapter.
- `tables.py` and `results/`: the measured tables. `python tables.py` prints them.
- `prompts/`: each agent's prompt.
- `ci/`: the workflow and the code it runs on GitHub.
- `demo.py` and `tinyshop/`: the demo and its shop, with its pull requests.
- `tests/`: offline tests, with no model call.
- `GUIDE.md` and `images/`: the full walkthrough.

## Notebooks

- [Unblocking Code Review with the Claude Agent SDK](https://github.com/anthropics/claude-cookbooks/blob/main/claude_agent_sdk/pr_review_crew/pr_review_crew.ipynb): find, prove and fix on the demo pull request.
- [Unblocking Code Review with Claude Managed Agents](https://github.com/anthropics/claude-cookbooks/blob/main/managed_agents/CMA_review_pull_requests.ipynb): the same steps, built natively on Managed Agents.
