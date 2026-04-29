# Agent Browser — Design & Workflow

Agent Browser is not a bigger Playwright wrapper. It's a **glance → read → act** protocol designed around how LLMs understand pages.

## Why not raw Playwright / selectors?

LLMs don't see the page. They read text, make one decision, and issue one tool call. They need:

- A **low-cost page map** before diving into content
- **Stable reference IDs** (block_id, target_id) instead of fragile selectors
- **Explicit truncation signals** — never let the model *think* it has the full content when it doesn't

## The five tools

| Tool | Role |
|------|------|
| `browser_act` | Open pages and interact (click, type, scroll, ...) |
| `browser_glance` | Low-cost page map (blocks + targets) |
| `browser_read` | Read block content in resumable chunks |
| `browser_debug` | Recovery signals (console, network, errors) |
| `browser_eval` | Escape hatch — run JS when structured tools can't express the task |

## Default workflow

```
act("open") → glance() → read() or act() → debug() → eval()
```

1. **Open** the page
2. **Glance** to build a mental model (blocks, targets, pagination state)
3. If reading: pick a `block_id` → **read** it (follow `next_cursor` if `has_more`)
4. If interacting: pick a `target_id` → **act** (then glance again)
5. If something fails: **debug** for recovery hints
6. Only as last resort: **eval**

## Reading rules

- `glance()` returns a map, not full text. It tells you *what's worth reading*.
- Two different truncation signals:
  - `map_truncated=true`: the map itself is paginated (more blocks/targets via `next_cursor`)
  - `blocks[].preview_truncated=true`: that block's preview is truncated; the map may be complete
- `read()` pulls a block into context. If `has_more=true`, keep following `next_cursor`.
- Cursors are bound to page version — if the page changes, old cursors become stale.

## Interaction rules

- Prefer `target_id` from `glance()` over raw CSS selectors.
- After any action that may change the page, **glance again** — don't reuse stale IDs.
- If a target behaves unexpectedly, use `debug(mode="inspect_target")`.

## Debug rules

| Mode | When to use |
|------|-------------|
| `debug_summary` | General recovery — are pages still alive? |
| `console` | Unexpected behavior — any JS errors? |
| `page_errors` | Page appears broken |
| `inspect_target` | Target exists but behaves strangely |

## Python API

```python
from agent_browser import get_runtime

r = get_runtime()

# Open and orient
await r.act("open", url="https://example.com", page_id="main")
map = await r.glance("main")

# Read a block in full (resumable)
content = await r.read("main", "b1")
if content.get("has_more"):
    more = await r.read("main", "b1", cursor=content["next_cursor"])

# Click a target
await r.act("click", target_id="t2", page_id="main")

# Type into a field
await r.act("type", target_id="t4", text="hello world", page_id="main")

# Clean up
await r.act("close")   # close one page
await r.act("stop")    # shut down browser
```

## Design rationale

The full design document is in `AGENT_BROWSER_DESIGN.md` (from the upstream project). Key principles:

1. **Designed for LLM cognition, not human operation** — maps before content, IDs before selectors, explicit truncation
2. **Structured path as default** — glance → read → act, not guess → click → debug
3. **Explicit context cost management** — never let the model think a truncated preview is the full content
4. **Five tools, not one dispatcher** — each tool has a clear responsibility, reducing decision errors

## Non-goals

This project intentionally does **not**:

- Expose the full Playwright API surface
- Let the model default to writing arbitrary JavaScript
- Support visual/pixel-coordinate interactions
- Do downloading, performance profiling, or batch orchestration

These are valid use cases — just not part of this protocol's first principles.
