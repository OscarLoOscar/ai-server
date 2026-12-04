"""python -m app.warmup — load the chat model before a demo."""
from __future__ import annotations

import asyncio

from app.config import get_settings
from app.ollama_client import stream_chat


async def main() -> None:
    settings = get_settings()
    async for _chunk in stream_chat(
        settings.llm_model,
        [{"role": "user", "content": "hi"}],
        think=False,
    ):
        pass
    print(f"warm ok: {settings.llm_model}")


if __name__ == "__main__":
    asyncio.run(main())
