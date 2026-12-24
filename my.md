@'
import ssl, socket, httpx
print("=== APIM TLS DIAGNOSTIC v2 ===")
host = "apim-agaipoc-dev-cc.azure-api.net"
url = f"https://{host}/openai/chat/completions"
body = {"model":"gpt-5-1","messages":[{"role":"user","content":"hi"}],"max_completion_tokens":5}

def try_post(label, verify):
    try:
        with httpx.Client(verify=verify, timeout=15) as client:
            r = client.post(url, json=body)
        print(f"[{label}] OK | status {r.status_code} | {r.text[:150]}")
    except Exception as e:
        print(f"[{label}] FAILED | {type(e).__name__} | {e}")

try_post("default-tls", True)

c12 = ssl.create_default_context()
c12.minimum_version = ssl.TLSVersion.TLSv1_2
c12.maximum_version = ssl.TLSVersion.TLSv1_2
try_post("tls1.2", c12)

cno = ssl.create_default_context()
cno.check_hostname = False
cno.verify_mode = ssl.CERT_NONE
cno.minimum_version = ssl.TLSVersion.TLSv1_2
cno.maximum_version = ssl.TLSVersion.TLSv1_2
try_post("tls1.2-noverify", cno)

try:
    probe = ssl.create_default_context()
    probe.check_hostname = False
    probe.verify_mode = ssl.CERT_NONE
    probe.minimum_version = ssl.TLSVersion.TLSv1_2
    probe.maximum_version = ssl.TLSVersion.TLSv1_2
    with socket.create_connection((host,443),timeout=10) as s:
        with probe.wrap_socket(s, server_hostname=host) as ss:
            der = ss.getpeercert(binary_form=True)
    pem = ssl.DER_cert_to_PEM_cert(der)
    from cryptography import x509
    cert = x509.load_pem_x509_certificate(pem.encode())
    print("[cert] issuer :", cert.issuer.rfc4514_string())
    print("[cert] subject:", cert.subject.rfc4514_string())
except Exception as e:
    print("[cert] probe FAILED |", type(e).__name__, "|", e)
'@ | Out-File -Encoding ascii $env:TEMP\apim_diag.py
python $env:TEMP\apim_diag.py
