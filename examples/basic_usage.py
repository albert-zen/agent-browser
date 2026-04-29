"""Example: open arXiv, glance, read a paper abstract."""
import asyncio
from agent_browser import get_runtime


async def main():
    runtime = get_runtime()

    # Open the RecursiveMAS paper
    page = await runtime.act(
        "open",
        url="https://arxiv.org/abs/2604.25917",
        page_id="paper",
    )
    print("Opened:", page["page"]["title"])

    # Get page map (blocks + interactive targets)
    map_result = await runtime.glance("paper")
    blocks = map_result.get("blocks", [])
    print(f"\nBlocks: {len(blocks)}")
    for b in blocks:
        print(f"  {b['block_id']} [{b['kind']}] imp={b['importance']} "
              f" — {b['label'][:60]}")

    # Read the main block (the abstract)
    if blocks:
        main_block = blocks[0]
        content = await runtime.read("paper", main_block["block_id"])
        print(f"\n--- {main_block['label']} ---")
        print(content["content"][:600])

    # Clean up (close browser, free resources)
    await runtime.act("stop")
    print("\nDone.")


if __name__ == "__main__":
    asyncio.run(main())
