"""The merge queue's step counts only the crew's own people check: never one on a fork's pull request, and
never a check run without the title the crew gives it. Offline: a stand-in answers the GitHub calls."""

import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(HERE / "ci"), str(HERE)]
import state  # noqa: E402

HEAD, QUEUED = "a" * 40, "b" * 40
TITLE = "1 of 1 approvals from people who wrote none of its commits"


def people_check(title=TITLE):
    return {"id": 1, "name": state.PEOPLE_CHECK, "app": {"slug": "github-actions"}, "status": "completed",
            "conclusion": "success", "output": {"title": title}}


def run_queue(tmp_path, monkeypatch, head_repo, checks):
    pull = {"number": 7, "head": {"sha": HEAD, "ref": "topic", "repo": head_repo}, "base": {"ref": "main"}}
    posted = []

    def api(path, *more):
        if "-X" in more:
            posted.append(dict(m.split("=", 1) for m in more if "=" in m))
            return [{}]
        return [pull] if path == "pulls/7" else [{"check_runs": checks}] if path.startswith(f"commits/{HEAD}/") else []

    (tmp_path / "crew.toml").write_text('[review]\nmode = "enforce"\n')
    (tmp_path / "event.json").write_text(json.dumps({"merge_group": {
        "head_sha": QUEUED, "head_ref": f"refs/heads/gh-readonly-queue/main/pr-7-{'c' * 40}", "base_ref": "refs/heads/main"}}))
    monkeypatch.setenv("GITHUB_REPOSITORY", "octo/shop")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(tmp_path / "event.json"))
    monkeypatch.setattr(state, "api", api)
    monkeypatch.setattr(state, "APP", "github-actions")
    state.main(["queue", "--config", str(tmp_path / "crew.toml")])
    return posted[-1]["conclusion"]


def test_the_crews_own_pass_counts(tmp_path, monkeypatch):
    assert run_queue(tmp_path, monkeypatch, {"full_name": "octo/shop"}, [people_check()]) == "success"


@pytest.mark.parametrize("head_repo", [{"full_name": "someone/shop"}, None])
def test_a_pass_on_a_forks_pull_request_does_not_count(tmp_path, monkeypatch, head_repo):
    assert run_queue(tmp_path, monkeypatch, head_repo, [people_check()]) == "failure"


def test_a_check_run_without_the_crews_title_does_not_count(tmp_path, monkeypatch):
    assert run_queue(tmp_path, monkeypatch, {"full_name": "octo/shop"}, [people_check(title=None)]) == "failure"
