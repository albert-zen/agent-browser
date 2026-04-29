# -*- coding: utf-8 -*-
"""Zero-dependency browser runtime for agent-friendly workflows.

Usage:
    runtime = get_runtime()
    result = await runtime.glance(page_id="main")
    content = await runtime.read("main", "b1")
"""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
import hashlib
import json
import logging
import re
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_RUNTIMES: dict[str, "BrowserRuntime"] = {}

_GLANCE_PREVIEW_CHARS = 220
_DEFAULT_READ_CHUNK_SIZE = 4000
_MAX_READ_CHUNK_SIZE = 12000
_MAX_DEBUG_ITEMS = 100
_DEFAULT_NAVIGATION_TIMEOUT_MS = 60000
_FALLBACK_WAIT_TIMEOUT_MS = 10000
_ALLOWED_WAIT_STATES = {"load", "domcontentloaded", "networkidle"}
_BLOCK_KIND_PRIORITY = {
    "main": 5,
    "form": 4,
    "modal": 4,
    "list": 3,
    "table": 3,
    "nav": 2,
    "sidebar": 2,
    "comments": 2,
    "unknown": 1,
}
_TARGET_ROLE_PRIORITY = {
    "button": 5,
    "textbox": 5,
    "select": 5,
    "link": 4,
    "tab": 3,
    "menuitem": 3,
    "checkbox": 3,
    "unknown": 1,
}

_SCAN_PAGE_SCRIPT = r"""
(opts) => {
  const includeHidden = !!(opts && opts.includeHidden);
  const previewChars = (opts && opts.previewChars) || 220;

  function normalize(text) {
    return String(text || "")
      .replace(/\u00a0/g, " ")
      .replace(/\s+/g, " ")
      .trim();
  }

  function isVisible(el) {
    if (!el) return false;
    if (includeHidden) return true;
    if (el.getAttribute("aria-hidden") === "true") return false;
    const style = window.getComputedStyle(el);
    if (!style) return true;
    if (style.display === "none" || style.visibility === "hidden") return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  }

  function cssPath(el) {
    if (!(el instanceof Element)) return "";
    if (el.id) return `#${CSS.escape(el.id)}`;

    const parts = [];
    let node = el;
    while (node && node.nodeType === Node.ELEMENT_NODE) {
      const tag = (node.localName || node.tagName || "").toLowerCase();
      if (!tag) break;
      if (tag === "html") {
        parts.unshift("html");
        break;
      }
      if (tag === "body") {
        parts.unshift("body");
        break;
      }

      let selector = tag;
      const parent = node.parentElement;
      if (parent) {
        const sameTag = Array.from(parent.children).filter(
          (child) => child.localName === node.localName,
        );
        if (sameTag.length > 1) {
          selector += `:nth-of-type(${sameTag.indexOf(node) + 1})`;
        }
      }
      parts.unshift(selector);
      node = parent;
      if (parts.length >= 8) break;
    }
    return parts.join(" > ");
  }

  function labelFor(el) {
    const own = normalize(
      el.getAttribute("aria-label") ||
      el.getAttribute("title") ||
      el.getAttribute("placeholder") ||
      el.getAttribute("name") ||
      "",
    );
    if (own) return own;
    const heading = el.querySelector("h1,h2,h3,h4,h5,h6,legend,label");
    return normalize(heading ? heading.textContent : "");
  }

  function textFor(el) {
    return normalize(el.innerText || el.textContent || "");
  }

  function kindFor(el) {
    const role = String(el.getAttribute("role") || "").toLowerCase();
    const tag = String(el.localName || "").toLowerCase();
    const cls = ` ${String(el.className || "").toLowerCase()} `;
    if (role === "navigation" || tag === "nav") return "nav";
    if (role === "main" || tag === "main" || tag === "article") return "main";
    if (role === "complementary" || tag === "aside") return "sidebar";
    if (role === "form" || tag === "form") return "form";
    if (role === "dialog" || tag === "dialog" || cls.includes(" modal ")) {
      return "modal";
    }
    if (tag === "ul" || tag === "ol") return "list";
    if (tag === "table") return "table";
    if (cls.includes(" comment ")) return "comments";
    return "unknown";
  }

  function blockImportance(kind, text, el) {
    let score = 1;
    if (kind === "main") score += 5;
    else if (kind === "form" || kind === "modal") score += 4;
    else if (kind === "list" || kind === "table") score += 3;
    else if (kind === "nav" || kind === "sidebar") score += 2;
    score += Math.min(5, Math.floor((text.length || 0) / 500));
    if (el.querySelector("h1,h2,h3")) score += 1;
    return score;
  }

  function roleFor(el) {
    const explicit = String(el.getAttribute("role") || "").toLowerCase();
    if (explicit) {
      if (
        ["link", "button", "textbox", "checkbox", "select", "tab", "menuitem"]
          .includes(explicit)
      ) {
        return explicit;
      }
    }

    const tag = String(el.localName || "").toLowerCase();
    const type = String(el.getAttribute("type") || "").toLowerCase();
    if (tag === "a") return "link";
    if (tag === "button") return "button";
    if (tag === "textarea") return "textbox";
    if (tag === "select") return "select";
    if (tag === "input") {
      if (["checkbox", "radio"].includes(type)) return "checkbox";
      return "textbox";
    }
    return "unknown";
  }

  function targetImportance(role, text, label, href) {
    let score = 1;
    if (role === "button" || role === "textbox" || role === "select") score += 4;
    else if (role === "link") score += 3;
    else if (role === "tab" || role === "menuitem") score += 2;
    if ((text || label).length > 10) score += 1;
    if (href) score += 1;
    return score;
  }

  const blockCandidates = [
    "main",
    "article",
    "section",
    "nav",
    "aside",
    "form",
    "dialog",
    "[role='main']",
    "[role='navigation']",
    "[role='complementary']",
    "[role='form']",
    "[role='dialog']",
    "ul",
    "ol",
    "table",
  ];
  const targetSelector = [
    "a[href]",
    "button",
    "input",
    "textarea",
    "select",
    "[role='button']",
    "[role='link']",
    "[role='tab']",
    "[role='menuitem']",
  ].join(",");

  const blockSeen = new Set();
  const blocks = [];
  for (const selector of blockCandidates) {
    for (const el of document.querySelectorAll(selector)) {
      if (!(el instanceof Element) || !isVisible(el)) continue;
      const selectorPath = cssPath(el);
      if (!selectorPath || blockSeen.has(selectorPath)) continue;
      const text = textFor(el);
      const interactiveCount = el.querySelectorAll(targetSelector).length;
      if (text.length < 40 && interactiveCount < 2) continue;
      blockSeen.add(selectorPath);
      const kind = kindFor(el);
      const label = labelFor(el);
      blocks.push({
        selector: selectorPath,
        kind,
        label,
        preview: text.length > previewChars ? `${text.slice(0, previewChars).trimEnd()}...` : text,
        char_count_estimate: text.length,
        preview_truncated: text.length > previewChars,
        importance: blockImportance(kind, text, el),
      });
    }
  }

  const hasMainBlock = blocks.some(function (b) {
    return b.kind === "main" && b.importance >= 8;
  });
  if (!blocks.length || !hasMainBlock) {
    const body = document.querySelector("main, article, body");
    if (body instanceof Element) {
      const text = textFor(body);
      blocks.push({
        selector: cssPath(body),
        kind: "main",
        label: normalize(document.title || "Page body"),
        preview: text.length > previewChars ? `${text.slice(0, previewChars).trimEnd()}...` : text,
        char_count_estimate: text.length,
        preview_truncated: text.length > previewChars,
        importance: blockImportance("main", text, body),
      });
    }
  }

  const targetSeen = new Set();
  const targets = [];
  for (const el of document.querySelectorAll(targetSelector)) {
    if (!(el instanceof Element) || !isVisible(el)) continue;
    const selectorPath = cssPath(el);
    if (!selectorPath || targetSeen.has(selectorPath)) continue;
    const role = roleFor(el);
    const text = textFor(el) || normalize(el.getAttribute("value") || "");
    const label = labelFor(el);
    const href = el instanceof HTMLAnchorElement ? normalize(el.href) : "";
    if (!text && !label && role !== "textbox") continue;
    targetSeen.add(selectorPath);
    targets.push({
      selector: selectorPath,
      role,
      text,
      label,
      href,
      enabled:
        !el.hasAttribute("disabled") &&
        el.getAttribute("aria-disabled") !== "true",
      importance: targetImportance(role, text, label, href),
    });
  }

  const main = document.querySelector("main, article, [role='main']");
  const summarySource = main instanceof Element ? textFor(main) : textFor(document.body);
  const summary = summarySource
    ? (summarySource.length > 320
        ? `${summarySource.slice(0, 320).trimEnd()}...`
        : summarySource)
    : normalize(document.title || "");

  return {
    page: {
      url: location.href,
      title: document.title || "",
      ready_state: document.readyState,
      has_modal: !!document.querySelector("dialog, [role='dialog'], [aria-modal='true'], .modal"),
      has_form: !!document.querySelector("form, input, textarea, select"),
      scroll_state: {
        top: Math.round(window.scrollY || 0),
        viewport_height: Math.round(window.innerHeight || 0),
        scroll_height: Math.round(document.documentElement.scrollHeight || document.body.scrollHeight || 0),
      },
    },
    summary,
    blocks,
    targets,
  };
}
"""

_READ_BLOCK_SCRIPT = r"""
(selector) => {
  const el = document.querySelector(selector);
  if (!el) {
    return { found: false };
  }
  const text = String(el.innerText || el.textContent || "")
    .replace(/\u00a0/g, " ")
    .replace(/\r/g, "")
    .trim();
  return {
    found: true,
    text,
    tag: String(el.localName || ""),
    label:
      String(
        el.getAttribute("aria-label") ||
        el.getAttribute("title") ||
        el.getAttribute("name") ||
        "",
      ).trim(),
  };
}
"""

_INSPECT_SELECTOR_SCRIPT = r"""
(selector) => {
  const el = document.querySelector(selector);
  if (!el) {
    return { found: false };
  }
  const text = String(el.innerText || el.textContent || "")
    .replace(/\u00a0/g, " ")
    .replace(/\s+/g, " ")
    .trim();
  return {
    found: true,
    tag: String(el.localName || ""),
    text_preview: text.slice(0, 240),
    html_preview: String(el.outerHTML || "").slice(0, 800),
    aria_label: String(el.getAttribute("aria-label") || ""),
    role: String(el.getAttribute("role") || ""),
  };
}
"""


@dataclass(slots=True)
class BlockRecord:
    """Stable reference to a readable block in the current page state."""

    block_id: str
    selector: str
    kind: str
    label: str
    preview: str
    char_count_estimate: int
    preview_truncated: bool
    importance: int

    def to_payload(self) -> dict[str, Any]:
        return {
            "block_id": self.block_id,
            "kind": self.kind,
            "label": self.label,
            "preview": self.preview,
            "char_count_estimate": self.char_count_estimate,
            "preview_truncated": self.preview_truncated,
            "importance": self.importance,
        }


@dataclass(slots=True)
class TargetRecord:
    """Stable reference to an actionable target in the current page state."""

    target_id: str
    selector: str
    role: str
    text: str
    label: str
    href: str
    enabled: bool
    importance: int

    def to_payload(self) -> dict[str, Any]:
        return {
            "target_id": self.target_id,
            "role": self.role,
            "text": self.text,
            "href": self.href,
            "label": self.label,
            "enabled": self.enabled,
            "importance": self.importance,
        }


@dataclass(slots=True)
class PageState:
    """Per-page cache for stable block and target references."""

    block_ids_by_key: dict[str, str] = field(default_factory=dict)
    target_ids_by_key: dict[str, str] = field(default_factory=dict)
    blocks_by_id: dict[str, BlockRecord] = field(default_factory=dict)
    targets_by_id: dict[str, TargetRecord] = field(default_factory=dict)
    ordered_block_ids: list[str] = field(default_factory=list)
    ordered_target_ids: list[str] = field(default_factory=list)
    next_block_num: int = 1
    next_target_num: int = 1
    last_fingerprint: str = ""
    last_page_meta: dict[str, Any] = field(default_factory=dict)
    last_summary: str = ""

    def clear_identity_maps(self) -> None:
        self.block_ids_by_key.clear()
        self.target_ids_by_key.clear()
        self.next_block_num = 1
        self.next_target_num = 1


@dataclass(slots=True)
class ScanResult:
    """Structured page-map snapshot used by glance, read, and act."""

    page: dict[str, Any]
    summary: str
    blocks: list[BlockRecord]
    targets: list[TargetRecord]
    changed: bool


class BrowserRuntimeError(RuntimeError):
    """Domain-specific tool error with optional structured payload."""

    def __init__(self, message: str, *, payload: dict[str, Any] | None = None):
        super().__init__(message)
        self.payload = payload or {}


@dataclass
class BrowserRuntime:
    """Browser runtime with its own Playwright instance."""

    runtime_id: str = "default"
    playwright: Any = None
    browser: Any = None
    context: Any = None
    pages: dict[str, Any] = field(default_factory=dict)
    page_states: dict[str, PageState] = field(default_factory=dict)
    current_page_id: str | None = None
    console_logs: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    network_requests: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    page_errors: dict[str, list[str]] = field(default_factory=dict)
    headed: bool = False
    last_browser_error: str | None = None

    async def ensure_started(self, *, headed: bool = False) -> None:
        """Launch Playwright lazily on first use."""
        if self.browser is not None and self.context is not None:
            return

        from playwright.async_api import async_playwright

        launch_kwargs: dict[str, Any] = {"headless": not headed}
        try:
            from qwenpaw.config import (
                get_playwright_chromium_executable_path,
                is_running_in_container,
            )

            executable_path = get_playwright_chromium_executable_path()
            if executable_path:
                launch_kwargs["executable_path"] = executable_path
            if is_running_in_container():
                launch_kwargs["args"] = [
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                ]
        except Exception:
            logger.debug("Falling back to default Playwright launch options")

        playwright = None
        browser = None
        context = None
        try:
            playwright = await async_playwright().start()
            browser = await playwright.chromium.launch(**launch_kwargs)
            context = await browser.new_context(
                viewport={"width": 1280, "height": 900},
            )
        except Exception as exc:
            self.last_browser_error = str(exc)
            if context is not None:
                try:
                    await context.close()
                except Exception:
                    pass
            if browser is not None:
                try:
                    await browser.close()
                except Exception:
                    pass
            if playwright is not None:
                try:
                    await playwright.stop()
                except Exception:
                    pass
            raise

        self.playwright = playwright
        self.browser = browser
        self.context = context
        self.headed = headed
        self.last_browser_error = None

    async def get_or_create_page(
        self,
        page_id: str,
        *,
        headed: bool = False,
    ) -> Any:
        """Return an existing page or create one inside this runtime."""
        normalized_page_id = _normalize_page_id(page_id, self.current_page_id)
        await self.ensure_started(headed=headed)

        page = self.pages.get(normalized_page_id)
        if page is not None and not _page_is_closed(page):
            self.current_page_id = normalized_page_id
            return page

        assert self.context is not None
        page = await self.context.new_page()
        self.pages[normalized_page_id] = page
        self.current_page_id = normalized_page_id
        self._attach_page_listeners(normalized_page_id, page)
        self.page_states.setdefault(normalized_page_id, PageState())
        self.console_logs.setdefault(normalized_page_id, [])
        self.network_requests.setdefault(normalized_page_id, [])
        self.page_errors.setdefault(normalized_page_id, [])
        return page

    async def require_page(self, page_id: str) -> tuple[str, Any]:
        """Return an existing page or raise a structured tool error."""
        normalized_page_id = _normalize_page_id(page_id, self.current_page_id)
        page = self.pages.get(normalized_page_id)
        if page is None or _page_is_closed(page):
            raise BrowserRuntimeError(
                (
                    f"Page '{normalized_page_id}' is not open. "
                    "Open a page first with browser_act(action='open', ...)."
                ),
                payload={"page_id": normalized_page_id},
            )
        self.current_page_id = normalized_page_id
        return normalized_page_id, page

    async def _close_page(self, page_id: str) -> None:
        page = self.pages.pop(page_id, None)
        if page is not None:
            try:
                await page.close()
            except Exception:
                pass
        self.page_states.pop(page_id, None)
        if self.current_page_id == page_id:
            self.current_page_id = None

    async def open_page(
        self,
        *,
        url: str,
        page_id: str,
        headed: bool = False,
        wait_until: str = "load",
        wait_time: float = 0.0,
        wait_for_selector: str = "",
        wait_for_text: str = "",
        timeout_ms: int = _DEFAULT_NAVIGATION_TIMEOUT_MS,
    ) -> dict[str, Any]:
        """Open or navigate a page and return post-action state feedback."""
        if not (url or "").strip():
            raise BrowserRuntimeError("url is required for browser_act(action='open')")
        normalized_page_id = _normalize_page_id(page_id, self.current_page_id)
        page = await self.get_or_create_page(normalized_page_id, headed=headed)
        wait_state = _normalize_wait_state(wait_until)
        wait_details = await self._run_navigation_action(
            page,
            action_name="open",
            wait_until=wait_state,
            timeout_ms=timeout_ms,
            url=url.strip(),
            callback=lambda nav_wait_until, nav_timeout_ms: page.goto(
                url.strip(),
                wait_until=nav_wait_until,
                timeout=nav_timeout_ms,
            ),
        )
        await self._post_action_wait(
            page,
            wait_until="",
            wait_time=wait_time,
            wait_for_selector=wait_for_selector,
            wait_for_text=wait_for_text,
            timeout_ms=timeout_ms,
        )
        payload = await self._build_action_payload(
            action="open",
            page_id=normalized_page_id,
            force_changed=True,
        )
        payload["wait_strategy"] = wait_details
        return payload

    async def act(
        self,
        action: str,
        *,
        page_id: str = "default",
        target_id: str = "",
        block_id: str = "",
        selector: str = "",
        text: str = "",
        value: str = "",
        values_json: str = "",
        url: str = "",
        wait_until: str = "",
        wait_time: float = 0.0,
        wait_for_selector: str = "",
        wait_for_text: str = "",
        timeout_ms: int = _DEFAULT_NAVIGATION_TIMEOUT_MS,
        scroll_to: str = "",
        scroll_amount: int = 0,
        max_scrolls: int = 0,
        wait_between: float = 0.0,
        headed: bool = False,
    ) -> dict[str, Any]:
        """Execute an interaction action and return updated page context."""
        normalized_action = (action or "").strip().lower()
        if normalized_action == "open":
            return await self.open_page(
                url=url,
                page_id=page_id,
                headed=headed,
                wait_until=wait_until or "load",
                wait_time=wait_time,
                wait_for_selector=wait_for_selector,
                wait_for_text=wait_for_text,
                timeout_ms=timeout_ms,
            )

        if normalized_action == "close":
            await self._close_page(page_id)
            return {
                "ok": True,
                "action": "close",
                "page_id": page_id,
            }

        if normalized_action == "stop":
            if self.context is not None:
                await self.context.close()
                self.context = None
            if self.browser is not None:
                await self.browser.close()
                self.browser = None
            if self.playwright is not None:
                await self.playwright.stop()
                self.playwright = None
            self.pages.clear()
            self.page_states.clear()
            self.console_logs.clear()
            self.network_requests.clear()
            self.page_errors.clear()
            self.current_page_id = None
            return {"ok": True, "action": "stop"}

        normalized_page_id, page = await self.require_page(page_id)

        if normalized_action == "wait":
            await self._post_action_wait(
                page,
                wait_until=wait_until,
                wait_time=wait_time,
                wait_for_selector=wait_for_selector,
                wait_for_text=wait_for_text,
                timeout_ms=timeout_ms,
            )
            return await self._build_action_payload(
                action="wait",
                page_id=normalized_page_id,
                force_changed=False,
            )

        if normalized_action == "refresh":
            wait_details = await self._run_navigation_action(
                page,
                action_name="refresh",
                wait_until=_normalize_wait_state(wait_until or "load"),
                timeout_ms=timeout_ms,
                callback=lambda nav_wait_until, nav_timeout_ms: page.reload(
                    wait_until=nav_wait_until,
                    timeout=nav_timeout_ms,
                ),
            )
            await self._post_action_wait(
                page,
                wait_until="",
                wait_time=wait_time,
                wait_for_selector=wait_for_selector,
                wait_for_text=wait_for_text,
                timeout_ms=timeout_ms,
            )
            payload = await self._build_action_payload(
                action="refresh",
                page_id=normalized_page_id,
                force_changed=True,
            )
            payload["wait_strategy"] = wait_details
            return payload

        if normalized_action == "back":
            wait_details = await self._run_navigation_action(
                page,
                action_name="back",
                wait_until=_normalize_wait_state(wait_until or "load"),
                timeout_ms=timeout_ms,
                callback=lambda nav_wait_until, nav_timeout_ms: page.go_back(
                    wait_until=nav_wait_until,
                    timeout=nav_timeout_ms,
                ),
            )
            await self._post_action_wait(
                page,
                wait_until="",
                wait_time=wait_time,
                wait_for_selector=wait_for_selector,
                wait_for_text=wait_for_text,
                timeout_ms=timeout_ms,
            )
            payload = await self._build_action_payload(
                action="back",
                page_id=normalized_page_id,
                force_changed=True,
            )
            payload["wait_strategy"] = wait_details
            return payload

        if normalized_action == "forward":
            wait_details = await self._run_navigation_action(
                page,
                action_name="forward",
                wait_until=_normalize_wait_state(wait_until or "load"),
                timeout_ms=timeout_ms,
                callback=lambda nav_wait_until, nav_timeout_ms: page.go_forward(
                    wait_until=nav_wait_until,
                    timeout=nav_timeout_ms,
                ),
            )
            await self._post_action_wait(
                page,
                wait_until="",
                wait_time=wait_time,
                wait_for_selector=wait_for_selector,
                wait_for_text=wait_for_text,
                timeout_ms=timeout_ms,
            )
            payload = await self._build_action_payload(
                action="forward",
                page_id=normalized_page_id,
                force_changed=True,
            )
            payload["wait_strategy"] = wait_details
            return payload

        if normalized_action == "scroll":
            await self._act_scroll(
                page=page,
                selector=selector,
                target_id=target_id,
                block_id=block_id,
                page_id=normalized_page_id,
                scroll_to=scroll_to,
                scroll_amount=scroll_amount,
                max_scrolls=max_scrolls,
                wait_between=wait_between,
            )
            await self._post_action_wait(
                page,
                wait_until="",
                wait_time=wait_time,
                wait_for_selector=wait_for_selector,
                wait_for_text=wait_for_text,
                timeout_ms=timeout_ms,
            )
            return await self._build_action_payload(
                action="scroll",
                page_id=normalized_page_id,
                force_changed=False,
            )

        if normalized_action == "scroll_into_view":
            resolved_selector = self.resolve_selector(
                page_id=normalized_page_id,
                target_id=target_id,
                block_id=block_id,
                selector=selector,
            )
            await page.locator(resolved_selector).first.scroll_into_view_if_needed()
            await self._post_action_wait(
                page,
                wait_until="",
                wait_time=wait_time,
                wait_for_selector=wait_for_selector,
                wait_for_text=wait_for_text,
                timeout_ms=timeout_ms,
            )
            return await self._build_action_payload(
                action="scroll_into_view",
                page_id=normalized_page_id,
                force_changed=False,
            )

        if normalized_action == "click":
            resolved_selector = self.resolve_selector(
                page_id=normalized_page_id,
                target_id=target_id,
                selector=selector,
            )
            await page.locator(resolved_selector).first.click()
            await self._post_action_wait(
                page,
                wait_until=wait_until,
                wait_time=wait_time,
                wait_for_selector=wait_for_selector,
                wait_for_text=wait_for_text,
                timeout_ms=timeout_ms,
            )
            return await self._build_action_payload(
                action="click",
                page_id=normalized_page_id,
                force_changed=True,
            )

        if normalized_action == "type":
            if text == "":
                raise BrowserRuntimeError(
                    "text is required for browser_act(action='type')",
                )
            resolved_selector = self.resolve_selector(
                page_id=normalized_page_id,
                target_id=target_id,
                selector=selector,
            )
            await page.locator(resolved_selector).first.fill(text)
            await self._post_action_wait(
                page,
                wait_until="",
                wait_time=wait_time,
                wait_for_selector=wait_for_selector,
                wait_for_text=wait_for_text,
                timeout_ms=timeout_ms,
            )
            return await self._build_action_payload(
                action="type",
                page_id=normalized_page_id,
                force_changed=False,
            )

        if normalized_action == "select":
            resolved_selector = self.resolve_selector(
                page_id=normalized_page_id,
                target_id=target_id,
                selector=selector,
            )
            selection = _parse_selection_values(value=value, values_json=values_json)
            await page.locator(resolved_selector).first.select_option(selection)
            await self._post_action_wait(
                page,
                wait_until="",
                wait_time=wait_time,
                wait_for_selector=wait_for_selector,
                wait_for_text=wait_for_text,
                timeout_ms=timeout_ms,
            )
            return await self._build_action_payload(
                action="select",
                page_id=normalized_page_id,
                force_changed=False,
            )

        if normalized_action == "submit":
            resolved_selector = self.resolve_selector(
                page_id=normalized_page_id,
                target_id=target_id,
                block_id=block_id,
                selector=selector,
            )
            await page.locator(resolved_selector).first.press("Enter")
            await self._post_action_wait(
                page,
                wait_until=wait_until,
                wait_time=wait_time,
                wait_for_selector=wait_for_selector,
                wait_for_text=wait_for_text,
                timeout_ms=timeout_ms,
            )
            return await self._build_action_payload(
                action="submit",
                page_id=normalized_page_id,
                force_changed=True,
            )

        if normalized_action == "open_link":
            href = ""
            wait_details: dict[str, Any] | None = None
            if target_id:
                target = self.get_target(page_id=normalized_page_id, target_id=target_id)
                href = target.href
            if href:
                wait_details = await self._run_navigation_action(
                    page,
                    action_name="open_link",
                    wait_until=_normalize_wait_state(wait_until or "load"),
                    timeout_ms=timeout_ms,
                    url=href,
                    callback=lambda nav_wait_until, nav_timeout_ms: page.goto(
                        href,
                        wait_until=nav_wait_until,
                        timeout=nav_timeout_ms,
                    ),
                )
                await self._post_action_wait(
                    page,
                    wait_until="",
                    wait_time=wait_time,
                    wait_for_selector=wait_for_selector,
                    wait_for_text=wait_for_text,
                    timeout_ms=timeout_ms,
                )
            else:
                resolved_selector = self.resolve_selector(
                    page_id=normalized_page_id,
                    target_id=target_id,
                    selector=selector,
                )
                await page.locator(resolved_selector).first.click()
                await self._post_action_wait(
                    page,
                    wait_until=wait_until or "load",
                    wait_time=wait_time,
                    wait_for_selector=wait_for_selector,
                    wait_for_text=wait_for_text,
                    timeout_ms=timeout_ms,
                )
            payload = await self._build_action_payload(
                action="open_link",
                page_id=normalized_page_id,
                force_changed=True,
            )
            if wait_details is not None:
                payload["wait_strategy"] = wait_details
            return payload

        raise BrowserRuntimeError(
            (
                "Unsupported browser_act action. "
                "Use one of: open, click, type, select, submit, scroll, "
                "scroll_into_view, open_link, back, forward, refresh, wait, close, stop."
            ),
            payload={"action": normalized_action},
        )

    async def glance(
        self,
        page_id: str,
        *,
        focus: str = "auto",
        max_blocks: int = 8,
        max_targets: int = 12,
        include_hidden: bool = False,
        cursor: str = "",
    ) -> dict[str, Any]:
        """Return a page map with explicit map-pagination metadata."""
        normalized_page_id, _page = await self.require_page(page_id)
        snapshot = await self.scan_page(
            page_id=normalized_page_id,
            include_hidden=include_hidden,
        )

        focus_mode = (focus or "auto").strip().lower() or "auto"
        blocks = [block for block in snapshot.blocks if _focus_matches_block(block, focus_mode)]
        targets = [
            target
            for target in snapshot.targets
            if _focus_matches_target(target, focus_mode)
        ]
        if not blocks:
            blocks = snapshot.blocks
        if not targets:
            targets = snapshot.targets

        page_state = self.page_states.setdefault(normalized_page_id, PageState())
        page_fingerprint = page_state.last_fingerprint
        block_offset, target_offset = _decode_glance_cursor(
            cursor,
            page_fingerprint=page_fingerprint,
        )
        limited_blocks = max(1, max_blocks or 8)
        limited_targets = max(1, max_targets or 12)

        paged_blocks = blocks[block_offset:block_offset + limited_blocks]
        paged_targets = targets[target_offset:target_offset + limited_targets]
        next_block_offset = block_offset + len(paged_blocks)
        next_target_offset = target_offset + len(paged_targets)
        has_more_blocks = next_block_offset < len(blocks)
        has_more_targets = next_target_offset < len(targets)
        map_truncated = has_more_blocks or has_more_targets
        next_cursor = (
            _encode_cursor(
                {
                    "kind": "glance",
                    "block_offset": next_block_offset,
                    "target_offset": next_target_offset,
                    "page_fingerprint": page_fingerprint,
                },
            )
            if map_truncated
            else ""
        )

        return {
            "ok": True,
            "page": {**snapshot.page, "page_id": normalized_page_id, "changed": snapshot.changed},
            "summary": snapshot.summary,
            "blocks": [block.to_payload() for block in paged_blocks],
            "targets": [target.to_payload() for target in paged_targets],
            "map_truncated": map_truncated,
            "has_more_blocks": has_more_blocks,
            "has_more_targets": has_more_targets,
            "next_cursor": next_cursor,
        }

    async def read(
        self,
        page_id: str,
        block_id: str,
        *,
        cursor: str = "",
        chunk_size: int = 4000,
        format_name: str = "text",
    ) -> dict[str, Any]:
        """Read a selected block in explicit, resumable chunks."""
        normalized_page_id, page = await self.require_page(page_id)
        block = self.get_block(page_id=normalized_page_id, block_id=block_id)
        page_state = self.page_states.setdefault(normalized_page_id, PageState())
        offset = _decode_read_cursor(
            cursor,
            block_id=block.block_id,
            page_fingerprint=page_state.last_fingerprint,
        )
        safe_chunk_size = _clamp(chunk_size or _DEFAULT_READ_CHUNK_SIZE, 200, _MAX_READ_CHUNK_SIZE)

        raw = await page.evaluate(_READ_BLOCK_SCRIPT, block.selector)
        if not isinstance(raw, dict) or not raw.get("found"):
            raise BrowserRuntimeError(
                (
                    f"Block '{block.block_id}' is no longer available on the page. "
                    "Run browser_glance again to refresh the page map."
                ),
                payload={"page_id": normalized_page_id, "block_id": block.block_id},
            )

        full_text = _normalize_text(raw.get("text", ""))
        total_chars = len(full_text)
        chunk_end = offset + safe_chunk_size
        if chunk_end < total_chars:
            # Align to the last newline before chunk_end so chunks
            # don't cut mid-line or mid-word.
            last_nl = full_text.rfind("\n", offset, chunk_end)
            if last_nl > offset + safe_chunk_size // 2:
                chunk_end = last_nl + 1
        content = full_text[offset:chunk_end]
        next_offset = chunk_end
        has_more = next_offset < total_chars
        next_cursor = (
            _encode_cursor(
                {
                    "kind": "read",
                    "block_id": block.block_id,
                    "offset": next_offset,
                    "page_fingerprint": page_state.last_fingerprint,
                },
            )
            if has_more
            else ""
        )

        segments = _chunk_to_segments(content)
        rendered_content = _render_read_content(content, format_name=format_name)
        payload: dict[str, Any] = {
            "ok": True,
            "page_id": normalized_page_id,
            "block_id": block.block_id,
            "content": rendered_content,
            "truncated": has_more,
            "has_more": has_more,
            "next_cursor": next_cursor,
            "char_count": total_chars,
            "read_hint": (
                "This block still has more content. Continue with the returned next_cursor."
                if has_more
                else ""
            ),
        }
        if format_name == "structured":
            payload["segments"] = segments
        return payload

    async def debug(
        self,
        *,
        page_id: str,
        mode: str,
        target_id: str = "",
        block_id: str = "",
        limit: int = 20,
    ) -> dict[str, Any]:
        """Return debugging signals without exposing a full devtools surface."""
        safe_limit = _clamp(limit or 20, 1, _MAX_DEBUG_ITEMS)
        normalized_mode = (mode or "debug_summary").strip().lower() or "debug_summary"

        if normalized_mode == "runtime_status":
            return {
                "ok": True,
                "mode": "runtime_status",
                "runtime": {
                    "runtime_id": self.runtime_id,
                    "running": self.browser is not None and self.context is not None,
                    "current_page_id": self.current_page_id,
                    "open_pages": [
                        page_id
                        for page_id, page in self.pages.items()
                        if not _page_is_closed(page)
                    ],
                    "headed": self.headed,
                    "last_browser_error": self.last_browser_error,
                },
            }

        normalized_page_id, page = await self.require_page(page_id)

        if normalized_mode == "console":
            messages = self.console_logs.get(normalized_page_id, [])
            return {
                "ok": True,
                "mode": "console",
                "console_messages": messages[-safe_limit:],
            }

        if normalized_mode == "network":
            requests = self.network_requests.get(normalized_page_id, [])
            return {
                "ok": True,
                "mode": "network",
                "network_requests": requests[-safe_limit:],
            }

        if normalized_mode == "page_errors":
            errors = self.page_errors.get(normalized_page_id, [])
            return {
                "ok": True,
                "mode": "page_errors",
                "page_errors": errors[-safe_limit:],
                "recovery_hints": _build_recovery_hints(
                    console_logs=self.console_logs.get(normalized_page_id, []),
                    page_errors=errors,
                    has_targets=bool(self.page_states.get(normalized_page_id, PageState()).targets_by_id),
                ),
            }

        if normalized_mode == "inspect_target":
            selector = self.resolve_selector(
                page_id=normalized_page_id,
                target_id=target_id,
                block_id=block_id,
            )
            inspect = await page.evaluate(_INSPECT_SELECTOR_SCRIPT, selector)
            if not isinstance(inspect, dict) or not inspect.get("found"):
                raise BrowserRuntimeError(
                    "The requested target could not be inspected. Re-run browser_glance and retry.",
                    payload={
                        "page_id": normalized_page_id,
                        "target_id": target_id,
                        "block_id": block_id,
                    },
                )
            return {
                "ok": True,
                "mode": "inspect_target",
                "inspect": inspect,
            }

        if normalized_mode != "debug_summary":
            raise BrowserRuntimeError(
                (
                    "Unsupported browser_debug mode. "
                    "Use one of: console, network, inspect_target, debug_summary, page_errors, runtime_status."
                ),
                payload={"mode": normalized_mode},
            )

        state = self.page_states.get(normalized_page_id, PageState())
        return {
            "ok": True,
            "mode": "debug_summary",
            "summary": {
                "page_id": normalized_page_id,
                "current_url": state.last_page_meta.get("url", ""),
                "title": state.last_page_meta.get("title", ""),
                "known_blocks": len(state.blocks_by_id),
                "known_targets": len(state.targets_by_id),
                "console_count": len(self.console_logs.get(normalized_page_id, [])),
                "network_count": len(self.network_requests.get(normalized_page_id, [])),
                "page_error_count": len(self.page_errors.get(normalized_page_id, [])),
            },
            "recovery_hints": _build_recovery_hints(
                console_logs=self.console_logs.get(normalized_page_id, []),
                page_errors=self.page_errors.get(normalized_page_id, []),
                has_targets=bool(state.targets_by_id),
            ),
        }

    async def evaluate(
        self,
        *,
        page_id: str,
        code: str,
        target_id: str = "",
        selector: str = "",
        timeout_ms: int = 5000,
        return_mode: str = "auto",
    ) -> dict[str, Any]:
        """Evaluate JavaScript as an advanced escape hatch."""
        normalized_page_id, page = await self.require_page(page_id)
        stripped = (code or "").strip()
        if not stripped:
            raise BrowserRuntimeError("code is required for browser_eval")

        element_bound = bool(target_id or selector)
        prepared_code, mode = _prepare_evaluate_code(
            stripped,
            element_bound=element_bound,
            return_mode=return_mode,
        )
        timeout_seconds = max(0.1, timeout_ms / 1000.0)
        selector_to_use = ""
        if element_bound:
            selector_to_use = self.resolve_selector(
                page_id=normalized_page_id,
                target_id=target_id,
                selector=selector,
            )

        try:
            if element_bound:
                result = await asyncio.wait_for(
                    page.eval_on_selector(selector_to_use, prepared_code),
                    timeout=timeout_seconds,
                )
            else:
                result = await asyncio.wait_for(
                    page.evaluate(prepared_code),
                    timeout=timeout_seconds,
                )
        except asyncio.TimeoutError as exc:
            raise BrowserRuntimeError(
                "browser_eval timed out before the page script returned.",
                payload={"timeout_ms": timeout_ms},
            ) from exc
        except Exception as exc:  # pragma: no cover - provider-specific messages vary
            line, column = _extract_js_error_location(str(exc))
            return {
                "ok": False,
                "error": str(exc),
                "line": line,
                "column": column,
                "suggestions": _build_eval_suggestions(
                    code=stripped,
                    mode=mode,
                    error_text=str(exc),
                ),
            }

        payload: dict[str, Any] = {"ok": True, "result": _json_safe(result)}
        if mode == "statement" and result is None and "return" not in stripped:
            payload["hint"] = (
                "This snippet ran as a statement block. Add `return ...` if you need a value back."
            )
        return payload

    async def scan_page(
        self,
        *,
        page_id: str,
        include_hidden: bool,
    ) -> ScanResult:
        """Collect a new page map and preserve stable ids while unchanged."""
        normalized_page_id, page = await self.require_page(page_id)
        scan_input = {
            "includeHidden": include_hidden,
            "previewChars": _GLANCE_PREVIEW_CHARS,
        }
        raw = await self._evaluate_scan_with_recovery(
            page=page,
            page_id=normalized_page_id,
            scan_input=scan_input,
        )
        if not isinstance(raw, dict):
            raise BrowserRuntimeError("Failed to build a structured page map")

        page_state = self.page_states.setdefault(normalized_page_id, PageState())
        raw_page = raw.get("page") or {}
        raw_summary = _normalize_text(raw.get("summary", ""))
        raw_blocks = list(raw.get("blocks") or [])
        raw_targets = list(raw.get("targets") or [])

        fingerprint = _fingerprint_snapshot(
            page=raw_page,
            blocks=raw_blocks,
            targets=raw_targets,
        )
        changed = bool(page_state.last_fingerprint and page_state.last_fingerprint != fingerprint)
        if changed or not page_state.last_fingerprint:
            page_state.clear_identity_maps()

        page_state.blocks_by_id.clear()
        page_state.targets_by_id.clear()
        page_state.ordered_block_ids.clear()
        page_state.ordered_target_ids.clear()

        for item in raw_blocks:
            selector = _normalize_text(item.get("selector", ""))
            if not selector:
                continue
            key = selector
            block_id = page_state.block_ids_by_key.get(key)
            if not block_id:
                block_id = f"b{page_state.next_block_num}"
                page_state.next_block_num += 1
                page_state.block_ids_by_key[key] = block_id
            block = BlockRecord(
                block_id=block_id,
                selector=selector,
                kind=_normalize_block_kind(item.get("kind", "")),
                label=_normalize_text(item.get("label", "")),
                preview=_normalize_text(item.get("preview", "")),
                char_count_estimate=max(0, int(item.get("char_count_estimate", 0) or 0)),
                preview_truncated=bool(
                    item.get("preview_truncated", item.get("truncated")),
                ),
                importance=max(
                    1,
                    int(
                        item.get(
                            "importance",
                            _BLOCK_KIND_PRIORITY.get(item.get("kind", ""), 1),
                        )
                        or 1,
                    ),
                ),
            )
            page_state.blocks_by_id[block_id] = block
            page_state.ordered_block_ids.append(block_id)

        for item in raw_targets:
            selector = _normalize_text(item.get("selector", ""))
            if not selector:
                continue
            key = selector
            target_id = page_state.target_ids_by_key.get(key)
            if not target_id:
                target_id = f"t{page_state.next_target_num}"
                page_state.next_target_num += 1
                page_state.target_ids_by_key[key] = target_id
            target = TargetRecord(
                target_id=target_id,
                selector=selector,
                role=_normalize_target_role(item.get("role", "")),
                text=_normalize_text(item.get("text", "")),
                label=_normalize_text(item.get("label", "")),
                href=_normalize_text(item.get("href", "")),
                enabled=bool(item.get("enabled", True)),
                importance=max(
                    1,
                    int(
                        item.get(
                            "importance",
                            _TARGET_ROLE_PRIORITY.get(item.get("role", ""), 1),
                        )
                        or 1,
                    ),
                ),
            )
            page_state.targets_by_id[target_id] = target
            page_state.ordered_target_ids.append(target_id)

        page_state.last_page_meta = {
            "url": _normalize_text(raw_page.get("url", "")),
            "title": _normalize_text(raw_page.get("title", "")),
            "ready_state": _normalize_text(raw_page.get("ready_state", "")),
            "has_modal": bool(raw_page.get("has_modal")),
            "has_form": bool(raw_page.get("has_form")),
            "scroll_state": raw_page.get("scroll_state") or {},
        }
        page_state.last_summary = raw_summary
        page_state.last_fingerprint = fingerprint

        return ScanResult(
            page=page_state.last_page_meta,
            summary=raw_summary,
            blocks=[page_state.blocks_by_id[item_id] for item_id in page_state.ordered_block_ids],
            targets=[page_state.targets_by_id[item_id] for item_id in page_state.ordered_target_ids],
            changed=changed,
        )

    async def _evaluate_scan_with_recovery(
        self,
        *,
        page: Any,
        page_id: str,
        scan_input: dict[str, Any],
    ) -> Any:
        """Evaluate the scan script with bounded recovery for navigation races."""
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                return await page.evaluate(_SCAN_PAGE_SCRIPT, scan_input)
            except Exception as exc:
                if not _is_navigation_context_error(exc):
                    raise
                last_error = exc
                await self._wait_for_navigation_settle(page, attempt=attempt)

        raise BrowserRuntimeError(
            (
                "The page changed while building the page map, so the browser context was replaced during scan. "
                "Wait for the page to settle, then run browser_glance again."
            ),
            payload={
                "page_id": page_id,
                "error_code": "page_context_changed",
                "retryable": True,
                "recovery_hints": [
                    "Run browser_glance again after the page finishes navigating.",
                    "If this followed browser_act(open/open_link/click), add or increase wait_time or a wait_for_text target.",
                    "Discard old block_id, target_id, and cursor values after navigation-heavy pages.",
                ],
                "raw_error": str(last_error) if last_error is not None else "",
            },
        ) from last_error

    async def _wait_for_navigation_settle(self, page: Any, *, attempt: int) -> None:
        """Best-effort settle after a navigation-related execution-context reset."""
        try:
            await page.wait_for_load_state("load")
        except Exception:
            pass
        await asyncio.sleep(0.1 * (attempt + 1))

    def get_block(self, *, page_id: str, block_id: str) -> BlockRecord:
        """Return a cached block reference or raise a structured error."""
        state = self.page_states.get(page_id)
        if state is None or block_id not in state.blocks_by_id:
            raise BrowserRuntimeError(
                (
                    f"Unknown block_id '{block_id}'. "
                    "Run browser_glance first to refresh block references."
                ),
                payload={"page_id": page_id, "block_id": block_id},
            )
        return state.blocks_by_id[block_id]

    def get_target(self, *, page_id: str, target_id: str) -> TargetRecord:
        """Return a cached target reference or raise a structured error."""
        state = self.page_states.get(page_id)
        if state is None or target_id not in state.targets_by_id:
            raise BrowserRuntimeError(
                (
                    f"Unknown target_id '{target_id}'. "
                    "Run browser_glance first to refresh target references."
                ),
                payload={"page_id": page_id, "target_id": target_id},
            )
        return state.targets_by_id[target_id]

    def resolve_selector(
        self,
        *,
        page_id: str,
        target_id: str = "",
        block_id: str = "",
        selector: str = "",
    ) -> str:
        """Resolve a user-facing target or block id to a concrete selector."""
        explicit_selector = (selector or "").strip()
        if explicit_selector:
            return explicit_selector
        if target_id:
            return self.get_target(page_id=page_id, target_id=target_id).selector
        if block_id:
            return self.get_block(page_id=page_id, block_id=block_id).selector
        raise BrowserRuntimeError(
            "Provide target_id, block_id, or selector for this browser action.",
            payload={"page_id": page_id},
        )

    def _attach_page_listeners(self, page_id: str, page: Any) -> None:
        """Capture console, network, and page-error signals for debug tooling."""
        if not hasattr(page, "on"):
            return

        def _record_console(message: Any) -> None:
            text = _normalize_text(getattr(message, "text", ""))
            entry = {
                "type": _normalize_text(getattr(message, "type", "")),
                "text": text,
            }
            self.console_logs.setdefault(page_id, []).append(entry)
            self.console_logs[page_id] = self.console_logs[page_id][-_MAX_DEBUG_ITEMS:]

        def _record_response(response: Any) -> None:
            request = getattr(response, "request", None)
            entry = {
                "method": _normalize_text(getattr(request, "method", "")),
                "url": _normalize_text(getattr(response, "url", "")),
                "status": getattr(response, "status", None),
                "resource_type": _normalize_text(
                    getattr(request, "resource_type", ""),
                ),
                "ok": bool(getattr(response, "ok", False)),
            }
            self.network_requests.setdefault(page_id, []).append(entry)
            self.network_requests[page_id] = self.network_requests[page_id][-_MAX_DEBUG_ITEMS:]

        def _record_request_failed(request: Any) -> None:
            failure = getattr(request, "failure", None)
            entry = {
                "method": _normalize_text(getattr(request, "method", "")),
                "url": _normalize_text(getattr(request, "url", "")),
                "status": None,
                "resource_type": _normalize_text(
                    getattr(request, "resource_type", ""),
                ),
                "ok": False,
                "failure": _normalize_text(
                    getattr(failure, "error_text", "") if failure else "request failed",
                ),
            }
            self.network_requests.setdefault(page_id, []).append(entry)
            self.network_requests[page_id] = self.network_requests[page_id][-_MAX_DEBUG_ITEMS:]

        def _record_page_error(error: Any) -> None:
            self.page_errors.setdefault(page_id, []).append(_normalize_text(error))
            self.page_errors[page_id] = self.page_errors[page_id][-_MAX_DEBUG_ITEMS:]

        page.on("console", _record_console)
        page.on("response", _record_response)
        page.on("requestfailed", _record_request_failed)
        page.on("pageerror", _record_page_error)

    async def _run_navigation_action(
        self,
        page: Any,
        *,
        action_name: str,
        wait_until: str,
        timeout_ms: int,
        callback,
        url: str = "",
    ) -> dict[str, Any]:
        """Run a navigation action with timeout-aware fallback messaging."""
        try:
            await callback(wait_until, timeout_ms)
            return _build_wait_strategy_payload(
                requested=wait_until,
                effective=wait_until,
                timeout_ms=timeout_ms,
                degraded=False,
            )
        except Exception as exc:
            if not _is_playwright_timeout(exc):
                raise

        fallback_wait_until = _fallback_wait_state(wait_until)
        if fallback_wait_until:
            try:
                await page.wait_for_load_state(
                    fallback_wait_until,
                    timeout=min(timeout_ms, _FALLBACK_WAIT_TIMEOUT_MS),
                )
                logger.warning(
                    "browser %s timed out waiting for %s after %sms; "
                    "continued after %s",
                    action_name,
                    wait_until,
                    timeout_ms,
                    fallback_wait_until,
                )
                return _build_wait_strategy_payload(
                    requested=wait_until,
                    effective=fallback_wait_until,
                    timeout_ms=timeout_ms,
                    degraded=True,
                    reason=(
                        f"Timed out waiting for '{wait_until}'. "
                        f"Continued after '{fallback_wait_until}' became ready."
                    ),
                )
            except Exception as fallback_exc:
                if not _is_playwright_timeout(fallback_exc):
                    raise

        raise _build_navigation_timeout_error(
            action_name=action_name,
            wait_until=wait_until,
            timeout_ms=timeout_ms,
            url=url,
            fallback_wait_until=fallback_wait_until,
        )

    async def _act_scroll(
        self,
        *,
        page: Any,
        selector: str,
        target_id: str,
        block_id: str,
        page_id: str,
        scroll_to: str,
        scroll_amount: int,
        max_scrolls: int,
        wait_between: float,
    ) -> None:
        """Handle coarse scrolling patterns that work well for agents."""
        normalized_scroll_to = (scroll_to or "").strip().lower()
        if normalized_scroll_to == "top":
            await page.evaluate("() => window.scrollTo({ top: 0, behavior: 'instant' })")
            return
        if normalized_scroll_to == "bottom":
            await page.evaluate(
                "() => window.scrollTo({ top: document.documentElement.scrollHeight, behavior: 'instant' })",
            )
            return
        if normalized_scroll_to:
            resolved_selector = self.resolve_selector(
                page_id=page_id,
                selector=selector if not target_id and not block_id else "",
                target_id=target_id,
                block_id=block_id,
            )
            await page.locator(resolved_selector).first.scroll_into_view_if_needed()
            return

        delta = scroll_amount or 800
        steps = max(1, max_scrolls or 1)
        for _ in range(steps):
            await page.evaluate("(distance) => window.scrollBy(0, distance)", delta)
            if wait_between > 0:
                await asyncio.sleep(wait_between)

    async def _post_action_wait(
        self,
        page: Any,
        *,
        wait_until: str,
        wait_time: float,
        wait_for_selector: str,
        wait_for_text: str,
        timeout_ms: int,
    ) -> None:
        """Wait for a page state that is more meaningful to an agent."""
        normalized_wait_until = _normalize_wait_state(wait_until, allow_blank=True)
        try:
            if normalized_wait_until:
                await self._run_navigation_action(
                    page,
                    action_name="wait",
                    wait_until=normalized_wait_until,
                    timeout_ms=timeout_ms,
                    callback=lambda nav_wait_until, nav_timeout_ms: page.wait_for_load_state(
                        nav_wait_until,
                        timeout=nav_timeout_ms,
                    ),
                )
            if (wait_for_selector or "").strip():
                await page.wait_for_selector(
                    wait_for_selector.strip(),
                    timeout=timeout_ms,
                )
            if (wait_for_text or "").strip():
                await page.wait_for_function(
                    "(needle) => document.body && document.body.innerText.includes(needle)",
                    arg=wait_for_text.strip(),
                    timeout=timeout_ms,
                )
        except Exception as exc:
            if not _is_playwright_timeout(exc):
                raise
            raise BrowserRuntimeError(
                "Browser action timed out while waiting for the page to become ready.",
                payload={
                    "error_code": "browser_wait_timeout",
                    "retryable": True,
                    "timeout_ms": timeout_ms,
                    "requested_wait_until": normalized_wait_until,
                    "wait_for_selector": wait_for_selector.strip(),
                    "wait_for_text": wait_for_text.strip(),
                    "recovery_hints": [
                        "Increase timeout_ms for slower pages.",
                        "Use wait_until='domcontentloaded' when full load is unnecessary.",
                        "Prefer wait_for_selector or wait_for_text for the exact content you need.",
                    ],
                },
            ) from exc
        if wait_time > 0:
            await asyncio.sleep(wait_time)

    async def _build_action_payload(
        self,
        *,
        action: str,
        page_id: str = "default",
        force_changed: bool,
    ) -> dict[str, Any]:
        """Return post-action summaries that suggest a natural next step."""
        snapshot = await self.scan_page(page_id=page_id, include_hidden=False)
        return {
            "ok": True,
            "action": action,
            "page": {**snapshot.page, "page_id": page_id},
            "changed": bool(force_changed or snapshot.changed),
            "new_blocks_summary": [
                block.to_payload()
                for block in snapshot.blocks[:5]
            ],
            "new_targets_summary": [
                target.to_payload()
                for target in snapshot.targets[:8]
            ],
            "suggested_next_step": _suggest_next_step(action=action),
        }


def _normalize_page_id(page_id: str, current_page_id: str | None) -> str:
    normalized = (page_id or "").strip()
    if normalized:
        return normalized
    if current_page_id:
        return current_page_id
    return "default"


def _normalize_text(value: Any) -> str:
    return str(value or "").replace("\u00a0", " ").replace("\r", "").strip()


def _normalize_block_kind(kind: str) -> str:
    value = (kind or "").strip().lower()
    return value if value in _BLOCK_KIND_PRIORITY else "unknown"


def _normalize_target_role(role: str) -> str:
    value = (role or "").strip().lower()
    return value if value in _TARGET_ROLE_PRIORITY else "unknown"


def _normalize_wait_state(wait_until: str, *, allow_blank: bool = False) -> str:
    normalized = (wait_until or "").strip().lower()
    if not normalized and allow_blank:
        return ""
    if not normalized:
        return "load"
    if normalized not in _ALLOWED_WAIT_STATES:
        raise BrowserRuntimeError(
            "wait_until must be one of: load, domcontentloaded, networkidle",
            payload={"wait_until": wait_until},
        )
    return normalized


def _fallback_wait_state(wait_until: str) -> str:
    if wait_until in {"load", "networkidle"}:
        return "domcontentloaded"
    return ""


def _is_playwright_timeout(exc: Exception) -> bool:
    return exc.__class__.__name__ == "TimeoutError"


def _build_wait_strategy_payload(
    *,
    requested: str,
    effective: str,
    timeout_ms: int,
    degraded: bool,
    reason: str = "",
) -> dict[str, Any]:
    payload = {
        "requested": requested,
        "effective": effective,
        "timeout_ms": timeout_ms,
        "degraded": degraded,
    }
    if reason:
        payload["reason"] = reason
    return payload


def _build_navigation_timeout_error(
    *,
    action_name: str,
    wait_until: str,
    timeout_ms: int,
    url: str = "",
    fallback_wait_until: str = "",
) -> BrowserRuntimeError:
    message = (
        f"Browser action '{action_name}' timed out after {timeout_ms}ms "
        f"while waiting for '{wait_until}'."
    )
    recovery_hints = [
        "Increase timeout_ms for slower pages.",
        "Use wait_until='domcontentloaded' when you only need the page shell or article text.",
        "Add wait_for_selector or wait_for_text to wait for a specific element instead of the full page load.",
    ]
    if fallback_wait_until:
        recovery_hints.insert(
            0,
            f"This tool also tried to recover via '{fallback_wait_until}', but the page was still not ready.",
        )
    payload = {
        "error_code": "navigation_timeout",
        "retryable": True,
        "timeout_ms": timeout_ms,
        "requested_wait_until": wait_until,
        "suggested_wait_until": fallback_wait_until or "domcontentloaded",
        "recovery_hints": recovery_hints,
    }
    if url:
        payload["url"] = url
    return BrowserRuntimeError(message, payload=payload)


def _page_is_closed(page: Any) -> bool:
    is_closed = getattr(page, "is_closed", None)
    return bool(callable(is_closed) and is_closed())


def _clamp(value: int, minimum: int, maximum: int) -> int:
    return max(minimum, min(maximum, int(value)))


def _focus_matches_block(block: BlockRecord, focus: str) -> bool:
    if focus == "auto":
        return True
    if focus == "content":
        return block.kind in {"main", "list", "table", "comments"}
    if focus == "navigation":
        return block.kind in {"nav", "sidebar"}
    if focus == "forms":
        return block.kind in {"form", "modal"}
    if focus == "links":
        return block.kind in {"main", "list", "nav"}
    return True


def _focus_matches_target(target: TargetRecord, focus: str) -> bool:
    if focus == "auto":
        return True
    if focus == "content":
        return target.role == "link"
    if focus == "navigation":
        return target.role in {"link", "tab", "menuitem"}
    if focus == "forms":
        return target.role in {"textbox", "checkbox", "select", "button"}
    if focus == "links":
        return target.role == "link"
    return True


def _parse_selection_values(*, value: str, values_json: str) -> Any:
    if (values_json or "").strip():
        try:
            parsed = json.loads(values_json)
        except json.JSONDecodeError as exc:
            raise BrowserRuntimeError(
                "values_json must be valid JSON when provided.",
                payload={"values_json": values_json},
            ) from exc
        if isinstance(parsed, (list, str)):
            return parsed
        raise BrowserRuntimeError(
            "values_json must decode to a string or a JSON array of strings.",
            payload={"values_json": values_json},
        )
    if value == "":
        raise BrowserRuntimeError(
            "value or values_json is required for browser_act(action='select')",
        )
    return value


def _fingerprint_snapshot(
    *,
    page: dict[str, Any],
    blocks: list[dict[str, Any]],
    targets: list[dict[str, Any]],
) -> str:
    payload = {
        "page": {
            "url": _normalize_text(page.get("url", "")),
            "title": _normalize_text(page.get("title", "")),
        },
        "blocks": [
            {
                "selector": _normalize_text(item.get("selector", "")),
                "kind": _normalize_text(item.get("kind", "")),
                "label": _normalize_text(item.get("label", "")),
                "preview": _normalize_text(item.get("preview", "")),
            }
            for item in blocks
        ],
        "targets": [
            {
                "selector": _normalize_text(item.get("selector", "")),
                "role": _normalize_text(item.get("role", "")),
                "text": _normalize_text(item.get("text", "")),
                "href": _normalize_text(item.get("href", "")),
            }
            for item in targets
        ],
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha1(encoded).hexdigest()


def _encode_cursor(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor(cursor: str) -> dict[str, Any]:
    if not (cursor or "").strip():
        return {}
    padded = cursor + "=" * (-len(cursor) % 4)
    try:
        decoded = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
        payload = json.loads(decoded)
    except Exception as exc:  # pragma: no cover - defensive branch
        raise BrowserRuntimeError(
            "The supplied cursor is invalid or corrupted.",
            payload={"cursor": cursor},
        ) from exc
    if not isinstance(payload, dict):
        raise BrowserRuntimeError(
            "The supplied cursor is invalid or corrupted.",
            payload={"cursor": cursor},
        )
    return payload


def _decode_glance_cursor(
    cursor: str,
    *,
    page_fingerprint: str = "",
) -> tuple[int, int]:
    if not (cursor or "").strip():
        return 0, 0
    payload = _decode_cursor(cursor)
    if payload.get("kind") != "glance":
        raise BrowserRuntimeError(
            "This cursor does not belong to browser_glance.",
            payload={"cursor": cursor},
        )
    if (
        page_fingerprint
        and payload.get("page_fingerprint")
        and payload.get("page_fingerprint") != page_fingerprint
    ):
        raise BrowserRuntimeError(
            "This browser_glance cursor is stale because the page changed. Run browser_glance again without the old cursor.",
            payload={"cursor": cursor},
        )
    return int(payload.get("block_offset", 0) or 0), int(
        payload.get("target_offset", 0) or 0,
    )


def _decode_read_cursor(
    cursor: str,
    *,
    block_id: str,
    page_fingerprint: str = "",
) -> int:
    if not (cursor or "").strip():
        return 0
    payload = _decode_cursor(cursor)
    if payload.get("kind") != "read" or payload.get("block_id") != block_id:
        raise BrowserRuntimeError(
            "This cursor does not belong to the requested block read.",
            payload={"cursor": cursor, "block_id": block_id},
        )
    if (
        page_fingerprint
        and payload.get("page_fingerprint")
        and payload.get("page_fingerprint") != page_fingerprint
    ):
        raise BrowserRuntimeError(
            "This browser_read cursor is stale because the page changed. Re-run browser_glance and start a fresh read.",
            payload={"cursor": cursor, "block_id": block_id},
        )
    return max(0, int(payload.get("offset", 0) or 0))


def _chunk_to_segments(content: str) -> list[dict[str, Any]]:
    segments = []
    for idx, piece in enumerate(
        [part.strip() for part in re.split(r"\n\s*\n", content) if part.strip()],
        start=1,
    ):
        segments.append({"index": idx, "text": piece})
    return segments


def _render_read_content(content: str, *, format_name: str) -> str:
    normalized = (format_name or "text").strip().lower() or "text"
    if normalized == "markdown":
        paragraphs = [part.strip() for part in re.split(r"\n\s*\n", content) if part.strip()]
        return "\n\n".join(paragraphs)
    return content


def _build_recovery_hints(
    *,
    console_logs: list[dict[str, Any]],
    page_errors: list[str],
    has_targets: bool,
) -> list[str]:
    hints: list[str] = []
    if page_errors:
        hints.append("The page reported runtime errors. Inspect the latest page_errors output.")
    if any(entry.get("type") == "error" for entry in console_logs):
        hints.append("Console errors are present. Check browser_debug(mode='console').")
    if not has_targets:
        hints.append("No targets are cached right now. Re-run browser_glance before interacting.")
    if not hints:
        hints.append("If the page changed after an interaction, run browser_glance to refresh ids.")
    return hints


def _suggest_next_step(*, action: str) -> str:
    normalized = (action or "").strip().lower()
    if normalized in {"open", "open_link", "refresh", "back", "forward"}:
        return "Run browser_glance next to refresh the page map before choosing a block or target."
    if normalized in {"click", "submit"}:
        return "Run browser_glance again if the page changed, then browser_read on the relevant block."
    if normalized in {"type", "select"}:
        return "If you need to verify surrounding content, use browser_glance or browser_read next."
    if normalized in {"scroll", "scroll_into_view", "wait"}:
        return "Use browser_glance if the visible content may have changed."
    return "Run browser_glance to refresh state before the next step."


def _looks_like_function_code(code: str) -> bool:
    stripped = code.strip()
    if not stripped:
        return False
    if stripped.startswith("(") or stripped.startswith("function"):
        return True
    if stripped.startswith("async function") or stripped.startswith("async ("):
        return True
    return bool(
        re.match(r"^(async\s+)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>", stripped),
    )


def _looks_like_statement_block(code: str) -> bool:
    stripped = code.strip()
    if not stripped:
        return False
    if "\n" in stripped or ";" in stripped:
        return True
    if stripped.startswith("{") and stripped.endswith("}"):
        return True
    return any(
        stripped.startswith(prefix)
        for prefix in (
            "const ",
            "let ",
            "var ",
            "return ",
            "if ",
            "for ",
            "while ",
            "switch ",
            "try ",
            "do ",
            "class ",
            "import ",
            "export ",
        )
    )


def _prepare_evaluate_code(
    code: str,
    *,
    element_bound: bool,
    return_mode: str,
) -> tuple[str, str]:
    stripped = code.strip()
    normalized_return_mode = (return_mode or "auto").strip().lower() or "auto"
    if _looks_like_function_code(stripped):
        return stripped, "callable"

    arg_list = "element" if element_bound else ""
    if normalized_return_mode == "explicit" or _looks_like_statement_block(stripped):
        return f"({arg_list}) => {{\n{stripped}\n}}", "statement"
    return f"({arg_list}) => ({stripped})", "expression"


def _extract_js_error_location(error_text: str) -> tuple[int | None, int | None]:
    match = re.search(r"[: ](\d+):(\d+)\)?$", error_text)
    if match:
        return int(match.group(1)), int(match.group(2))
    return None, None


def _build_eval_suggestions(
    *,
    code: str,
    mode: str,
    error_text: str,
) -> list[str]:
    hints: list[str] = []
    if mode == "statement" and "return" not in code:
        hints.append("Add `return ...` if you expect browser_eval to produce a value.")
    if "document is not defined" in error_text.lower():
        hints.append("Run browser_eval against an open page. The DOM is only available inside the page context.")
    if not hints:
        hints.append("Prefer browser_glance/browser_read/browser_act when a structured capability already exists.")
    return hints


def _is_navigation_context_error(exc: Exception) -> bool:
    """Return True when page evaluation failed because navigation replaced the JS context."""
    text = str(exc).lower()
    return (
        "execution context was destroyed" in text
        or "most likely because of a navigation" in text
        or "cannot find context with specified id" in text
    )


def _json_safe(value: Any) -> Any:
    try:
        json.dumps(value, ensure_ascii=False)
        return value
    except TypeError:
        return str(value)


def build_tool_response(payload: dict[str, Any]) -> dict[str, Any]:
    """Return a plain dict. Wrappers in each framework can convert as needed."""
    return payload


def build_error_response(message: str, **payload: Any) -> dict[str, Any]:
    """Return a consistent error envelope."""
    body: dict[str, Any] = {"ok": False, "error": message}
    body.update(payload)
    return body


def get_runtime(runtime_id: str = "default") -> BrowserRuntime:
    """Return (or create) a BrowserRuntime keyed by *runtime_id*."""
    runtime = _RUNTIMES.get(runtime_id)
    if runtime is None:
        runtime = BrowserRuntime(runtime_id=runtime_id)
        _RUNTIMES[runtime_id] = runtime
    return runtime


def reset_runtimes() -> None:
    """Discard all cached runtimes (useful between tests)."""
    _RUNTIMES.clear()
