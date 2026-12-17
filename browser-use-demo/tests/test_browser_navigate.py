"""Tests for URL handling in BrowserTool._navigate."""

from unittest.mock import AsyncMock

import pytest
from browser_use_demo.tools.base import ToolError
from browser_use_demo.tools.browser import BrowserTool


def _tool_with_page():
    tool = BrowserTool()
    tool._page = AsyncMock()
    tool._take_screenshot = AsyncMock(return_value="shot")
    return tool


@pytest.mark.parametrize("url", ["file:///etc/hostname", "FILE:///etc/hostname"])
async def test_navigate_rejects_file_urls(url):
    tool = _tool_with_page()

    with pytest.raises(ToolError, match="file:// URLs are not allowed"):
        await tool._navigate(url)

    tool._page.goto.assert_not_called()


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("example.com", "https://example.com"),
        ("http://example.com", "http://example.com"),
        ("https://example.com", "https://example.com"),
        ("about:blank", "about:blank"),
    ],
)
async def test_navigate_keeps_other_urls(url, expected):
    tool = _tool_with_page()

    await tool._navigate(url)

    tool._page.goto.assert_awaited_once_with(expected, wait_until="domcontentloaded")
