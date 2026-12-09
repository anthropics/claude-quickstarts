"""GUIDE.md shows the prompts, settings files and four short rules as the code holds them, and each
function it names is defined in the file it links. Offline: no model call."""

import ast
import re
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
GUIDE = (HERE / "GUIDE.md").read_text()
BLOCK = re.compile(
    r"<!-- (prompt|rule|file|words): ([\w./]+) -->\n(\x60{3}|~{4})\w*\n(.*?)\n\3", re.S
)
RULES = {
    "proof_rule": "pipeline.py",
    "fix_rule": "pipeline.py",
    "tier_of": "triage.py",
    "approvers": "triage.py",
}


def blocks(kind):
    return [(m.group(2), m.group(4)) for m in BLOCK.finditer(GUIDE) if m.group(1) == kind]


def control():
    import checks

    return checks.CONTROL_RULE[checks.STRICT_CONTROL]


def source_of(path, name):
    text = (HERE / path).read_text()
    for node in ast.parse(text).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return ast.get_source_segment(text, node)
    return None


def test_every_marked_block_is_found():
    assert len(BLOCK.findall(GUIDE)) == GUIDE.count("<!-- ")


@pytest.mark.parametrize("name,shown", blocks("prompt"))
def test_prompt_is_whole(name, shown):
    text = (HERE / "prompts" / f"{name}.md").read_text()
    if name == "prove":
        text = text.replace("{control}", control())
    if name == "one_session":
        text = text.format(control=control())
    assert shown == text.rstrip()


@pytest.mark.parametrize("name,shown", blocks("rule"))
def test_rule_matches_code(name, shown):
    assert shown == source_of(RULES[name], name)


def test_all_four_rules_shown():
    assert sorted(n for n, _ in blocks("rule")) == sorted(RULES)


@pytest.mark.parametrize("path,shown", blocks("file"))
def test_file_is_whole(path, shown):
    assert shown == (HERE / path).read_text().rstrip()


WORDS = {
    "repair": lambda: "\n".join(
        f"[{k}]\n{w}\n" for k, w in __import__("repo").REPAIR_WORDS.items()
    ),
    "managed_lines": lambda: (lambda m: "\n\n".join([m.WHERE + m.NOT_GIT, m.BUDGET_RULE]))(
        __import__("managed_tools")
    ),
}


@pytest.mark.parametrize("name,shown", blocks("words"))
def test_words_match_code(name, shown):
    assert shown == WORDS[name]().rstrip()


def test_linked_names_are_defined():
    missing = []
    for m in re.finditer(r"In \[\x60([\w.]+)\x60\]\(\1\): (.*?)\.(?: |$)", GUIDE, re.M):
        tree = ast.parse((HERE / m.group(1)).read_text())
        names = {
            n.name
            for n in tree.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        }
        names |= {
            t.id
            for n in tree.body
            if isinstance(n, ast.Assign)
            for t in n.targets
            if isinstance(t, ast.Name)
        }
        for name in re.findall(r"\x60(\w+)(?:\(\))?\x60", m.group(2)):
            if name not in names:
                missing.append(f"{name} in {m.group(1)}")
    assert not missing
