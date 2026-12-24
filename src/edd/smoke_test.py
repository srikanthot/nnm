"""Phase 0 — confirm we can call the configured model locally and get STRUCTURED output.

Run this FIRST after `az login`. It pins three install-time unknowns:
  1) the exact Foundry client class/import,
  2) how an agent is constructed,
  3) how structured (Pydantic) output is requested/read.
If the import or call shape differs on your installed agent-framework version,
fix it here + in config.py, then everything else follows.

    az login
    python -m edd.smoke_test
"""
from __future__ import annotations
import asyncio
from pydantic import BaseModel
from .config import foundry_chat_client


class Ping(BaseModel):
    model_ok: bool
    one_line: str


async def main() -> None:
    from agent_framework import Agent  # verify import on install

    agent = Agent(
        client=foundry_chat_client(),
        name="SmokeTest",
        instructions="You are a connectivity check for an AML EDD pipeline.",
    )
    # Structured output: pass the Pydantic model; read resp.value.
    resp = await agent.run(
        "Reply that the model is reachable in one short line.",
        options={"response_format": Ping},
    )
    out = resp.value if getattr(resp, "value", None) else resp
    print("RAW:", out)
    if isinstance(out, Ping):
        print("OK  ->", out.model_ok, "|", out.one_line)


if __name__ == "__main__":
    asyncio.run(main())
