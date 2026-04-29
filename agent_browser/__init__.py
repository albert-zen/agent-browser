# -*- coding: utf-8 -*-
"""Agent Browser — zero-dependency browser toolkit for AI agents.

Core workflow::

    from agent_browser import get_runtime

    runtime = get_runtime()
    page = await runtime.open("https://arxiv.org/abs/2604.25917")
    await runtime.glance(page_id="arxiv")
    content = await runtime.read("arxiv", "b1")
    await runtime.act("stop")
"""

from agent_browser.runtime import (
    BrowserRuntime,
    BrowserRuntimeError,
    build_error_response,
    build_tool_response,
    get_runtime,
    reset_runtimes,
)

__all__ = [
    "BrowserRuntime",
    "BrowserRuntimeError",
    "build_error_response",
    "build_tool_response",
    "get_runtime",
    "reset_runtimes",
]
