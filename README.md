# Agent Browser

Zero-dependency browser toolkit designed for AI agents.

**Not another Playwright wrapper.** A **glance → read → act** protocol built around how LLMs understand pages.

## Install

```bash
pip install agent-browser
playwright install chromium
```

## Quick start

```python
import asyncio
from agent_browser import get_runtime

async def main():
    r = get_runtime()

    await r.act("open", url="https://arxiv.org/abs/2604.25917", page_id="paper")

    # Low-cost page map
    map = await r.glance("paper")
    for b in map["blocks"]:
        print(f"  {b['block_id']} [{b['kind']}] {b['label']}")

    # Read the abstract
    c = await r.read("paper", map["blocks"][0]["block_id"])
    print(c["content"][:300])

    await r.act("stop")

asyncio.run(main())
```

## API

### `get_runtime(runtime_id="default")`

Singleton `BrowserRuntime`. Each ID gets its own Playwright instance.

### `BrowserRuntime`

| Method | Purpose |
|--------|---------|
| `act("open", url=..., page_id=...)` | Open a page |
| `act("close")` | Close current page |
| `act("stop")` | Shut down browser |
| `act("click", target_id=...)` | Click a target |
| `act("type", target_id=..., text=...)` | Type into a field |
| `act("scroll", ...)` | Scroll |
| `glance(page_id)` | Build page map (blocks + targets) |
| `read(page_id, block_id)` | Read block content (cursor-resumable) |
| `debug(page_id, mode)` | Recovery signals |
| `eval(page_id, code)` | Run JS (escape hatch) |

## Design

See [AGENT_BROWSER_DESIGN.md](https://github.com/.../AGENT_BROWSER_DESIGN.md) for the full rationale.

## License

MIT
