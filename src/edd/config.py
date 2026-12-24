"""Central config + the chat-client factory.

Everything that talks to the model goes through `foundry_chat_client()`. It picks
auth automatically so you can test locally with JUST AN API KEY (no `az login`):

  1) AZURE_OPENAI_API_KEY + AZURE_OPENAI_ENDPOINT -> Azure OpenAI, key auth   (local, in-Canada capable)
  2) OPENAI_API_KEY                               -> public OpenAI, key auth  (dev only, NOT Canada)
  3) FOUNDRY_PROJECT_ENDPOINT + `az login`        -> Entra ID / managed identity (production)

Only the chosen path's vars need to be set. See .env.example.
"""
from __future__ import annotations
import os
from functools import lru_cache
from dotenv import load_dotenv

load_dotenv()  # Agent Framework does NOT auto-load .env — do it ourselves.


class Settings:
    foundry_model: str = os.getenv("FOUNDRY_MODEL", "")   # set in .env; model-agnostic, no hardcoded default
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
        if self.azure_openai_api_key and self.azure_openai_endpoint:
            return "azure_key"
        if self.foundry_project_endpoint:
            return "entra"
        # public OpenAI last, and ONLY behind the explicit dev flag (data residency).
        if self.openai_api_key and self.allow_public_openai:
            return "openai_key"
        return "none"


settings = Settings()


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
        "AZURE_OPENAI_API_KEY+AZURE_OPENAI_ENDPOINT (in-Canada key), or FOUNDRY_PROJECT_ENDPOINT "
        "(az login, production in-Canada). Public OpenAI (OPENAI_API_KEY) sends data out of Canada "
        "and is enabled only with EDD_ALLOW_PUBLIC_OPENAI=1 for local dev."
    )
