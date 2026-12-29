"""Central config + the chat-client factory.

Everything that talks to the model goes through `foundry_chat_client()`. It picks
auth automatically (first match wins):

  0) APIM_BASE_URL + APIM_RESOURCE + `az login`    -> APIM gateway, Entra Bearer for a custom audience
                                                      (OpenAI-shaped: model in the body). PREFERRED.
  1) AZURE_OPENAI_API_KEY + AZURE_OPENAI_ENDPOINT  -> Azure OpenAI, key auth   (local)
  2) OPENAI_API_KEY                                -> public OpenAI, key auth  (dev only, NOT Canada)
  3) FOUNDRY_PROJECT_ENDPOINT + `az login`         -> Entra ID / managed identity

Only the chosen path's vars need to be set. See .env.example.
"""
from __future__ import annotations
import os
from functools import lru_cache
from dotenv import load_dotenv

load_dotenv()  # Agent Framework does NOT auto-load .env — do it ourselves.


class Settings:
    foundry_model: str = os.getenv("FOUNDRY_MODEL", "")   # set in .env; model-agnostic, no hardcoded default
    # Option 0 — APIM gateway (OpenAI-shaped: model in the body; Entra Bearer for a custom audience)
    apim_base_url: str = os.getenv("APIM_BASE_URL", "")   # e.g. https://<apim>.azure-api.net/openai
    apim_resource: str = os.getenv("APIM_RESOURCE", "")   # Entra audience, e.g. api://<app-id>
    # Option 1 — Azure OpenAI key
    azure_openai_endpoint: str = os.getenv("AZURE_OPENAI_ENDPOINT", "")
    azure_openai_api_key: str = os.getenv("AZURE_OPENAI_API_KEY", "")
    azure_openai_api_version: str = os.getenv("AZURE_OPENAI_API_VERSION", "")
    # Option 2 — public OpenAI key
    openai_api_key: str = os.getenv("OPENAI_API_KEY", "")
    # Option 3 — Entra ID
    foundry_project_endpoint: str = os.getenv("FOUNDRY_PROJECT_ENDPOINT", "")
    # adverse media
    adverse_media_provider: str = os.getenv("ADVERSE_MEDIA_PROVIDER", "stub")
    serp_api_key: str = os.getenv("SERP_API_KEY", "")
    vital4_api_key: str = os.getenv("VITAL4_API_KEY", "")
    reference_dir: str = os.getenv("REFERENCE_DIR", "./data/reference")
    # Public OpenAI sends data OUT of Canada — off unless this dev flag is explicitly set.
    allow_public_openai: bool = os.getenv("EDD_ALLOW_PUBLIC_OPENAI", "").lower() in ("1", "true", "yes")

    def auth_mode(self) -> str:
        # APIM gateway wins when configured (Entra Bearer for a custom audience; az login / managed identity).
        if self.apim_base_url and self.apim_resource:
            return "apim"
        if self.azure_openai_api_key and self.azure_openai_endpoint:
            return "azure_key"
        if self.foundry_project_endpoint:
            return "entra"
        # public OpenAI last, and ONLY behind the explicit dev flag (data residency).
        if self.openai_api_key and self.allow_public_openai:
            return "openai_key"
        return "none"


settings = Settings()

# Reasoning models (gpt-5 / o-series) reject a non-default temperature and `seed`.
_NO_SAMPLING_PREFIXES = ("gpt-5", "gpt5", "o1", "o3", "o4")


def sampling_options() -> dict:
    """Deterministic sampling for the pipeline — temperature 0 + a fixed seed, so identical runs give
    the same output. EXCEPT gpt-5 / reasoning models reject those params; for them return {} so the
    options are omitted instead of erroring. Keyed off the configured model (`FOUNDRY_MODEL`)."""
    if (settings.foundry_model or "").lower().startswith(_NO_SAMPLING_PREFIXES):
        return {}
    return {"temperature": 0, "seed": 7}


@lru_cache(maxsize=1)
def foundry_chat_client():
    """Return a chat client bound to the configured model deployment, auth auto-selected.

    NOTE (verify on install): the exact Agent-Framework client class/kwargs were
    doc-ambiguous in research. `smoke_test.py` confirms them. If an import or kwarg
    differs on your pinned version, fix it HERE only — nothing else imports a client.
    """
    mode = settings.auth_mode()

    if not settings.foundry_model:
        raise RuntimeError("Set FOUNDRY_MODEL in .env to your chat-model deployment name "
                           "(the pipeline is model-agnostic — no model is hardcoded).")

    if mode == "apim":
        # OpenAI-shaped gateway: the path is /openai/chat/completions with the model in the BODY, so use
        # the OpenAI client (base_url) — NOT the Azure client, which would append the model to the URL.
        # Auth is an Entra Bearer token for a CUSTOM audience that MUST refresh (~1h expiry). On the
        # pinned agent-framework, OpenAIChatClient.api_key accepts a Callable[[], str]; we pass the token
        # PROVIDER so the SDK resolves a fresh token per request (-> "Authorization: Bearer <token>").
        # DefaultAzureCredential works from `az login` now and from VM managed identity later (no hardcoding).
        from agent_framework.openai import OpenAIChatClient
        # async provider: the OpenAI SDK AWAITS the api_key callable, so it must come from the aio
        # package (the sync provider returns a str and triggers "object str can't be used in 'await'").
        from azure.identity.aio import DefaultAzureCredential, get_bearer_token_provider
        token_provider = get_bearer_token_provider(
            DefaultAzureCredential(), f"{settings.apim_resource}/.default")
        return OpenAIChatClient(
            model=settings.foundry_model,
            base_url=settings.apim_base_url,   # the SDK appends /chat/completions
            api_key=token_provider,            # callable -> refreshing Bearer token
        )

    if mode == "azure_key":
        from agent_framework.openai import OpenAIChatClient
        kwargs = dict(model=settings.foundry_model,
                      azure_endpoint=settings.azure_openai_endpoint,
                      api_key=settings.azure_openai_api_key)
        if settings.azure_openai_api_version:
            kwargs["api_version"] = settings.azure_openai_api_version
        return OpenAIChatClient(**kwargs)

    if mode == "openai_key":
        from agent_framework.openai import OpenAIChatClient
        return OpenAIChatClient(model=settings.foundry_model, api_key=settings.openai_api_key)

    if mode == "entra":
        from agent_framework.foundry import FoundryChatClient
        from azure.identity import DefaultAzureCredential
        return FoundryChatClient(project_endpoint=settings.foundry_project_endpoint,
                                 model=settings.foundry_model,
                                 credential=DefaultAzureCredential())

    raise RuntimeError(
        "No model auth configured. Copy .env.example to .env and set ONE of: "
        "APIM_BASE_URL+APIM_RESOURCE (APIM gateway via az login / managed identity), or "
        "AZURE_OPENAI_API_KEY+AZURE_OPENAI_ENDPOINT (Azure OpenAI key), or FOUNDRY_PROJECT_ENDPOINT "
        "(Entra ID). Public OpenAI (OPENAI_API_KEY) sends data out of Canada and is enabled only "
        "with EDD_ALLOW_PUBLIC_OPENAI=1 for local dev."
    )
