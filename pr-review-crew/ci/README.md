# The crew in GitHub Actions

`review.yml` has five jobs.

- **crew** runs on each ready pull request from a branch of this repository. It has the model key and a read-only
  token, and runs the pull request's code only inside the sandbox. Dependabot's pull requests and pull requests
  from forks are skipped, and so are the crew's own stacked pull requests (branches `review-crew/pr-N` into
  another branch).
- **write** runs after it. It has the write token, no key, and runs none of the pull request's code. When
  `offer_fixes` is on, it offers the fixes as suggested changes or one stacked pull request. It records the mark
  for this head, updates the crew's one comment, and in enforce mode asks for reviewers and sets the check
  `review-crew / people`.
- **recount** runs on each review, and on each edit of the pull request. In enforce mode it counts approvals again; otherwise it does nothing.
- **dismiss** runs on a comment that starts with `/crew dismiss` (see "Dismissing a finding").
- **queue** runs in a merge queue (see "Merge queues").

The mark is a check run named `review-crew / mark` on the head it describes. It says which head the crew last
reviewed to the end and how many people must approve. A later push reviews only what changed since that head.
After a force push, a merge into the branch (of the base, say), or when there is no mark, the crew reviews the
whole pull request. The classifier always reads the whole pull request. A later push never lowers how many people must approve, so that a push cannot undo a count
an earlier review asked for. A force push starts the count again, so an author who force-pushes can have the
changes reviewed afresh until a run comes back clean; the hard gate below does not close that either.

Try it on a scratch repository first.

## Install

1. Copy this app's folder (`pr-review-crew/` in claude-quickstarts), without `tinyshop/` and `tests/`, into your repository as `tools/pr-crew/`. Their tests would otherwise be collected by your own pytest run.
2. Copy `ci/review.yml` to `.github/workflows/review.yml`.
3. Add your Anthropic API key as the repository secret `ANTHROPIC_API_KEY`.

In a brand new repository GitHub started no pull request runs until a workflow had run once on a push, so if nothing starts, push any workflow first.

## Start in observe mode

`mode = "observe"` in `crew.toml` is the default. The comment and `report.json` say how many people the crew
would ask for, and the crew posts its neutral mark check; nothing else changes: your branch rules stay as they are. Watch a few weeks of pull requests
before you turn on enforce mode. Look hardest at the ones it would have let through with no person.

Observe mode changes nothing but the crew's one comment and its neutral mark check. The crew's check stays green whatever it finds. A run that stopped early or reached its
cap still passes, with a warning on the run. The crew offers no fixes: no suggested change, no branch and no
stacked pull request. Its comment still lists each finding, and the fixes and their tests are in the run's
artifact. To offer fixes while you watch, set `offer_fixes = true` under `[review]`. In enforce mode fixes are
offered unless you set `offer_fixes = false`, and the check fails on a finding at or over the score line, as
the command line's exit code says (0 nothing found, 1 a finding, 2 stopped, 3 the cap).

## Later pushes

Each run saves its report as the artifact `crew-report`, kept for 30 days, and the mark names that run. The next
run on the pull request reads that report. It treats it as untrusted, since the job that wrote it ran the pull
request's code: it checks each file's size, each finding's name, path and patch, and runs the earlier tests only
inside the sandbox. The earlier report can add findings but never lowers how many people must approve.

- Earlier findings keep their names, proven or not. New findings go on from the last number, so B2 stays B2 and
  the next one is B3. A finding that was not proven stays in the folded list, with no test run again.
- Each earlier proof test runs again on the new head, with no model call. If it now passes, the comment says the
  bug was fixed since. If it still fails, the finding stays in the comment.
- An earlier fix that still applies and still passes stays in the offer, at no model cost. One that no longer
  applies or no longer passes goes back to the patcher. Fixes to one file are checked in the order they were
  made, each on top of the one before, as the patcher made them.
- A finding whose fix did not stand goes back to the patcher only when its file changed since the last review.
  Otherwise the comment keeps what the patcher said before.
- The bug hunting agent is told what is already filed, so it looks for new bugs.
- After a merge into the branch, the crew reviews the whole pull request again and keeps the earlier names. After
  a force push it reviews the whole pull request too. The names stay when an earlier commit that the crew marked is
  still in the pull request; a force push that rewrites every marked commit loses them, and the crew starts over.
- An earlier fix stays in the offer only if its earlier review did not fail it or object to it. The comment says it
  was carried from an earlier push, that its tests ran again, and that it was not reviewed again. When the run has
  new fixes to review, the carried ones are reviewed with them.
- A finding whose test no longer runs on the new head reads "its test no longer runs here; a person decides". It
  leaves the exit code and still counts for people.
- With no earlier report (the first run, or one older than 30 days), the crew reviews the whole pull request.

## Dismissing a finding

A person with write access to the repository (write, maintain or admin, as GitHub reports it) can set a finding
aside with a comment whose first line is `/crew dismiss B2` followed by a reason. The author may do it too. Bots
cannot, and neither can anyone with read or triage access.

- At once, the dismiss job lists it in the crew's comment, with who dismissed it and why.
- From the crew's next run on the pull request (the next push, or a retarget), the finding leaves the offer and
  no longer counts toward the exit code. It stays in the comment, listed as dismissed and by whom.
- It never lowers how many people must approve. A reviewer still sees it.
- A later comment for the same finding replaces the earlier one.
- A dismissal applies only to a finding filed before the comment was written. The command must start the comment's
  first line, and an edited comment does not count. A dismissed name is never given to a new finding.

## Merge queues

With a merge queue, GitHub asks for the required checks again on the queue's own commit. The queue job answers for
`review-crew / people`. It checks out only the default branch, holds no model key and runs none of the pull
request's code. It passes the check on the queue's commit only when the pull request's own people check passed, on
the same head, set by the same app. Otherwise it fails the check, so the queue drops the pull request with a
reason. It always fails a pull request from a fork, and one whose people check does not carry the crew's own
title. The number of approvals needed still comes from the pull request's own list of changed files, and the queue
does not bring a branch up to date before that count. In observe mode it sets nothing. With the hard gate,
`gate.yml`'s queue job does this with your App. It runs after the queue job's run, from the default branch, so
your App's key never reaches the queue's branch, which holds the pull request's code.

## Stacked pull requests

A pull request into another branch is reviewed against that branch, so the crew sees only its own change. Its
`crew.toml`, rules files and protected paths still come from the default branch, never from the branch below it.
Its count goes on a check of its own, `review-crew / people (stacked)`, so a pass earned against another branch never
satisfies the required check on the default branch. The one exception is a stack that GitHub itself keeps: when
GitHub ties the pull request to a stack whose base is the default branch, that branch's required checks apply to
every layer, so the crew sets `review-crew / people` there.

When a pull request is retargeted (to the default branch after the one below merges, say), its check waits until
the crew has reviewed it whole and counted people for the new base. That count never drops below an earlier one.
The crew's own stacked pull requests are skipped, unless they go into the default branch.

## Edits of the title or description

An edit reruns the crew only when the base changed or the head has no review yet. It never turns a failed crew job
green: if the crew's last review of this head failed, the edit's run fails too.

## What enforce mode needs from your repository

1. In `crew.toml` on the default branch, set `mode = "enforce"` and list `reviewers` (GitHub logins).
2. In branch protection or a ruleset for the default branch, require the check `review-crew / people`, with
   GitHub Actions as its source, and turn on "Require branches to be up to date before merging". The crew counts
   people from GitHub's list of the pull request's changed files, and a branch that is behind can merge changes
   that list does not show, such as edits to a file that an earlier merged commit moved.
3. Set GitHub's own count of required approvals to 0. That count is one number for every pull request on the
   branch, and no workflow can change it per pull request, so the crew's check does the counting: none for a low risk change with no finding a test proved,
   one for medium or any proven finding, two for high. If you want a person on every change, keep GitHub's count at 1 instead.
4. List `.github/` and `tools/pr-crew/` in `CODEOWNERS` and turn on "Require review from Code Owners", so a
   change to the workflow or the crew needs its owners.
5. For the stacked pull request, you may turn on "Allow GitHub Actions to create and approve pull requests" in
   the repository's Actions settings. It is off by default, and it also lets any workflow approve pull requests.
   With it off, the crew still pushes the branch and the comment links to GitHub's form to open the pull request.
   A pull request opened with the Actions token gets a workflow run that waits as "Action required", with no
   jobs, until someone approves it. So the stacked pull request shows no checks until a person approves that run,
   pushes to it, or closes and reopens it. The crew rewrites `review-crew/pr-N` on each run, so
   commit your own changes elsewhere. When a later push offers its fixes as suggested changes, or no fix remains,
   the crew closes its own stacked pull request with a comment saying why. A suggestion already on the pull request
   is not posted again.
6. With the check required, pull requests the crew skips (Dependabot's and forks') never get it from the crew,
   and the recount job skips them too. They need an admin to merge, or a ruleset exception for those authors.
   With GitHub Actions as the check's source, though, a fork can pass it with a job of that name in a workflow in
   its own commits, unless your Actions settings hold its runs for approval. The hard gate below stops that.

If your repository belongs to an organization, a ruleset's "Required reviewers" rule can also ask a team for
approvals on paths you choose. That covers your critical areas without the crew.

## What the check guards against

The check guards against honest mistakes. People cannot create or edit check runs; only apps can. But every
workflow in the repository runs as the same GitHub Actions app, and anyone who can push a branch can add a
workflow that sets the same check on any pull request. A fork's workflow runs can set it on the fork's own commits.
So with GitHub's count at 0, someone who sets out to skip review can.

For a hard gate, `gate.yml` moves the check to your own GitHub App. Copy `ci/gate.yml` into `.github/workflows/`. Make an App with checks write and pull
requests read, and install it. Put its id and key as the secrets `CREW_APP_ID` and `CREW_APP_KEY` of an
environment named `crew-gate` that only the default branch may use, and its slug in the variable
`CREW_APP_SLUG`. Set `gate = "app"` under `[review]` and pin the required check `review-crew / people` to
your App. Keep branches required to be up to date: the App counts from the same list of changed files. The gate runs from the default branch when each review run starts, while the check waits, and after it ends. It checks that run's file, pull request,
branch and head, works out the critical areas again from the default branch and GitHub's own list of changed
files, treats a changed base as doubt, and never lowers the App's earlier count. Two gate runs for the same head can overlap, and the one that posts last sets
the check. For the few seconds between reading approvals and posting, a dismissed approval can still count until
the next review event, or a waiting check can land after the result; the next event sets it right.

## What the check counts

- People with write access who wrote none of the pull request's commits, whose latest review approves the current
  head. The person who opened it never counts, and neither does anyone who committed to it, accepting one of the
  crew's suggested changes included. Who wrote a commit comes from its author and committer as GitHub links them,
  so someone can pass as another, and GitHub lists at most 250 commits. An approval of an older head does not count, a later request for changes
  takes an approval back, and bots never count.
- How many are needed comes from the mark for this head. It is two whenever GitHub's own list of changed files,
  old names included, touches a critical area. Until the crew has marked the current head, the check waits.
- The count for low and medium changes comes from the crew's report, written by the job that ran the pull
  request's code in the sandbox. Keep the sandbox on.
