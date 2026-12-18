"""Tests for agents.utils: token accounting and tool execution errors.

Run with: pytest agents/test_utils.py
"""

import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agents.utils.history_util import MessageHistory
from agents.utils.tool_util import execute_tools


class _OfflineClient:
    class messages:
        @staticmethod
        def count_tokens(**_kwargs):
            raise RuntimeError("offline")


def _history() -> MessageHistory:
    return MessageHistory(
        model="claude-test",
        system="",
        context_window_tokens=10_000,
        client=_OfflineClient(),
    )


def test_add_message_accepts_none_cache_counters():
    """The SDK's Usage types the cache counters as Optional[int]."""
    history = _history()
    usage = SimpleNamespace(
        input_tokens=120,
        output_tokens=30,
        cache_read_input_tokens=None,
        cache_creation_input_tokens=None,
    )

    asyncio.run(history.add_message("assistant", "hi", usage=usage))

    assert history.message_tokens == [(120, 30)]
    assert history.total_tokens == 150


def test_add_message_counts_cache_tokens_as_input():
    history = _history()
    usage = SimpleNamespace(
        input_tokens=10,
        output_tokens=5,
        cache_read_input_tokens=100,
        cache_creation_input_tokens=20,
    )

    asyncio.run(history.add_message("assistant", "hi", usage=usage))

    assert history.message_tokens == [(130, 5)]


class _Tool:
    def __init__(self, fn):
        self._fn = fn

    async def execute(self, **kwargs):
        return self._fn(**kwargs)


def _call(name, **tool_input):
    return SimpleNamespace(id=f"toolu_{name}", name=name, input=tool_input)


def test_unknown_tool_is_reported_as_not_found():
    [result] = asyncio.run(execute_tools([_call("missing")], {}))
    assert result["is_error"] is True
    assert result["content"] == "Tool 'missing' not found"


def test_key_error_inside_a_tool_is_a_tool_error_not_a_missing_tool():
    def lookup(key):
        return {"a": 1}[key]

    tools = {"lookup": _Tool(lookup)}
    [result] = asyncio.run(execute_tools([_call("lookup", key="b")], tools))

    assert result["is_error"] is True
    assert result["content"] == "Error executing tool: 'b'"
    assert "not found" not in result["content"]


def test_successful_tool_result():
    tools = {"echo": _Tool(lambda text: text.upper())}
    [result] = asyncio.run(execute_tools([_call("echo", text="hi")], tools))
    assert result == {"type": "tool_result", "tool_use_id": "toolu_echo", "content": "HI"}
