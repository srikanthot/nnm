# EDD pipeline config - APIM gateway path

# APIM gateway (Entra bearer token for a custom audience; no key stored)
APIM_BASE_URL=https://apim-agaipoc-dev-cc.azure-api.net/openai
APIM_RESOURCE=api://3d455a5d-d189-404a-aa18-cfac50a231f9

# Model deployment name, sent in the request body
FOUNDRY_MODEL=gpt-5-1

# Azure OpenAI key path - left off so APIM is used
# AZURE_OPENAI_ENDPOINT=
# AZURE_OPENAI_API_KEY=
# AZURE_OPENAI_API_VERSION=2024-10-21

# Adverse media search - stubbed for now
ADVERSE_MEDIA_PROVIDER=stub
SERP_API_KEY=
VITAL4_API_KEY=

# Reference data location
REFERENCE_DIR=./data/reference
