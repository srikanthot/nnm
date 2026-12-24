"""Phase 0 — confirm we can call the configured model and get STRUCTURED output.

Run this FIRST after `az login`:
    az login
    python -m edd.smoke_test

It pins the install-time unknowns (the exact client class/kwargs, how an agent is built, how
structured output is requested). When the APIM gateway is configured (APIM_BASE_URL + APIM_RESOURCE)
it ALSO makes one raw call through the gateway to confirm — end to end — the base_url, the Entra token
audience, and the OpenAI-shaped body (model in the body + max_completion_tokens), and it probes
whether temperature/seed are accepted (the pipeline sets temperature=0, seed=7 for determinism).
"""
from __future__ import annotations
import asyncio
from pydantic import BaseModel
from .config import foundry_chat_client, settings


class Ping(BaseModel):
    model_ok: bool
    one_line: str


async def _apim_raw_checks() -> None:
    """Raw OpenAI-shape call through the APIM gateway: confirm base_url + token audience + body shape,
    and empirically check the two gpt-5-series specifics (max_completion_tokens; temperature/seed)."""
    from openai import AsyncOpenAI
    from azure.identity import DefaultAzureCredential, get_bearer_token_provider

    print(f"  base_url  : {settings.apim_base_url}")
    print(f"  audience  : {settings.apim_resource}/.default")
    print(f"  model     : {settings.foundry_model}")

    token_provider = get_bearer_token_provider(DefaultAzureCredential(), f"{settings.apim_resource}/.default")
    token = token_provider()                        # proves `az login` + the custom audience work
    print(f"  token     : acquired ({len(token)} chars)")

    client = AsyncOpenAI(base_url=settings.apim_base_url, api_key=token)
    msgs = [{"role": "user", "content": "Reply with the single word: reachable"}]

    # (a) token-limit field: the gpt-5 series requires max_completion_tokens (NOT max_tokens)
    r = await client.chat.completions.create(model=settings.foundry_model, messages=msgs,
                                             max_completion_tokens=200)
    print("  CALL OK   :", (r.choices[0].message.content or "").strip())
    print("  body OK   : model-in-body + max_completion_tokens accepted")

    # (b) determinism params: does this model accept temperature=0 + seed=7 (what the pipeline sets)?
    try:
        await client.chat.completions.create(model=settings.foundry_model, messages=msgs,
                                             max_completion_tokens=50, temperature=0, seed=7)
        print("  det params: temperature=0 + seed=7 ACCEPTED — the pipeline's _DET is fine as-is")
    except Exception as e:                          # noqa: BLE001
        print("  det params: REJECTED ->", type(e).__name__, "|", str(e)[:160])
        print("              => omit temperature/seed for this model (make the _DET options conditional)")


async def main() -> None:
    mode = settings.auth_mode()
    print(f"auth mode : {mode}  |  model: {settings.foundry_model or '(unset!)'}")

    if mode == "apim":
        print("APIM gateway checks:")
        try:
            await _apim_raw_checks()
        except Exception as e:                      # noqa: BLE001
            print("  APIM check FAILED:", type(e).__name__, "|", str(e)[:200])
            print("  (run `az login` with the right account; confirm the gateway is reachable.)")
            return

    # structured-output check through the client factory (all modes)
    from agent_framework import Agent
    agent = Agent(client=foundry_chat_client(), name="SmokeTest",
                  instructions="You are a connectivity check for an AML EDD pipeline.")
    resp = await agent.run("Reply that the model is reachable in one short line.",
                           options={"response_format": Ping})
    out = resp.value if getattr(resp, "value", None) else resp
    print("STRUCTURED:", out)
    if isinstance(out, Ping):
        print("OK  ->", out.model_ok, "|", out.one_line)


if __name__ == "__main__":
    asyncio.run(main())
