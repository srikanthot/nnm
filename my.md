@'
import httpx, traceback
url = "https://apim-agaipoc-dev-cc.azure-api.net/openai/chat/completions"
body = {"model":"gpt-5-1","messages":[{"role":"user","content":"hi"}],"max_completion_tokens":5}
try:
    r = httpx.post(url, json=body, timeout=15)
    print("ROUND-TRIP OK | status:", r.status_code)
    print("body:", r.text[:300])
except Exception as e:
    print("FAILED |", type(e).__name__, "|", e)
    traceback.print_exc()
'@ | Out-File -Encoding ascii $env:TEMP\apim_check.py
python $env:TEMP\apim_check.py
