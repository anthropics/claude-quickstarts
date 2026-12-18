import json
from pathlib import Path

from progress import count_passing_tests


def write_feature_list(tmp_path: Path, content: str) -> Path:
    (tmp_path / "feature_list.json").write_text(content, encoding="utf-8")
    return tmp_path


def test_count_passing_tests(tmp_path: Path) -> None:
    project_dir = write_feature_list(
        tmp_path,
        json.dumps([{"passes": True}, {"passes": False}, {}]),
    )
    assert count_passing_tests(project_dir) == (1, 3)


def test_count_passing_tests_tolerates_malformed_entries(tmp_path: Path) -> None:
    project_dir = write_feature_list(
        tmp_path,
        json.dumps([None, "x", {"passes": True}, {"passes": "false"}]),
    )
    assert count_passing_tests(project_dir) == (1, 4)


def test_count_passing_tests_tolerates_non_list_json(tmp_path: Path) -> None:
    for content in ('{"features": []}', "123", '"hello"'):
        project_dir = write_feature_list(tmp_path, content)
        assert count_passing_tests(project_dir) == (0, 0)


def test_count_passing_tests_tolerates_invalid_utf8(tmp_path: Path) -> None:
    (tmp_path / "feature_list.json").write_bytes(b"\xff\xfe{")
    assert count_passing_tests(tmp_path) == (0, 0)
