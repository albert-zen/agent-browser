"""Smoke test: open arXiv, glance, read, close."""
import asyncio
from agent_browser import get_runtime


async def main():
    r = get_runtime()
    await r.act("open", url="https://arxiv.org/abs/2604.25917", page_id="t")
    m = await r.glance("t")
    blocks = m.get("blocks", [])
    print(f"Blocks: {len(blocks)}")
    for b in blocks:
        print(f"  {b['block_id']} [{b['kind']}] imp={b['importance']} {b['label'][:60]}")
    if blocks:
        c = await r.read("t", blocks[0]["block_id"])
        print(f"\nChars: {c['char_count']}")
        print(c["content"][:400])
    await r.act("stop")
    print("\nDone.")

asyncio.run(main())
