@'
import ssl, httpx
ctx = ssl.create_default_context()
ctx.minimum_version = ssl.TLSVersion.TLSv1_2
ctx.maximum_version = ssl.TLSVersion.TLSv1_2
url = "https://apim-agaipoc-dev-cc.azure-api.net/openai/chat/completions"
body = {"model":"gpt-5-1","messages":[{"role":"user","content":"hi"}],"max_completion_tokens":5}
try:
    r = httpx.post(url, json=body, timeout=15, verify=ctx)
    print("TLS1.2 OK | status:", r.status_code, "| body:", r.text[:200])
except Exception as e:
    print("TLS1.2 FAILED |", type(e).__name__, "|", e)
'@ | Out-File -Encoding ascii $env:TEMP\apim_tls12.py
python $env:TEMP\apim_tls12.py
