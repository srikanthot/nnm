"""Capture web-page screenshots as supporting evidence (headless Chromium via Playwright).

The analyst's manual EDD keeps screenshots of adverse-media hits and the member's business
website as supporting documents. This captures them automatically where it can.

GRACEFUL BY DESIGN: if Playwright / Chromium isn't installed, every call returns False and
the report falls back to keeping the link — the pipeline never breaks over a missing browser.
Install on the run machine with:  pip install playwright  &&  playwright install chromium
"""
from __future__ import annotations
import os
import re


def available() -> bool:
    try:
        from playwright.sync_api import sync_playwright  # noqa: F401
        return True
    except Exception:
        return False


def capture(url: str, out_path: str, full_page: bool = False, timeout_ms: int = 15000) -> dict | None:
    """Screenshot one URL to out_path (PNG). Returns {"status": <http code or None>} when an image
    was written, else None (missing browser / navigation failed / no image).

    We capture the page EVEN when it returns an error (404 / 502 / 503 …): a member whose business
    website is down is itself evidence the analyst needs to see and keep. The caller captions the
    image honestly from the returned HTTP status — never passing an error page off as a live site."""
    if not url or not url.startswith(("http://", "https://")):
        return None
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        return None
    try:
        os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
        status = None
        with sync_playwright() as p:
            browser = p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
            page = browser.new_page(viewport={"width": 1280, "height": 900},
                                    user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                                "AppleWebKit/537.36 (KHTML, like Gecko) "
                                                "Chrome/120.0 Safari/537.36"))
            resp = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            status = resp.status if resp is not None else None
            page.wait_for_timeout(1800)                    # let late content paint
            page.screenshot(path=out_path, full_page=full_page)
            browser.close()
        if os.path.exists(out_path) and os.path.getsize(out_path) > 0:
            return {"status": status}
        return None
    except Exception:
        return None


_SKIP_HOST = re.compile(
    r"(facebook|linkedin|instagram|twitter|x\.com|myheritage|anywho|instantcheckmate|"
    r"spokeo|whitepages|researchgate|wiley|ncbi|google\.|bing\.)", re.I)

def find_business_website(entity_name: str, search_fn=None) -> str | None:
    """Find the member's OWN business website from a search. Returns a URL only when its DOMAIN
    plausibly belongs to the member (the entity's distinctive name tokens appear in the host) — so a
    random, unrelated search result (a news article, a government page, a people-finder) is NEVER
    passed off as the member's website. If nothing plausibly matches, returns None and the report
    keeps the analyst-attach slot. search_fn(query)->list[url]; without it, returns None."""
    from urllib.parse import urlparse
    if not search_fn:
        return None
    # distinctive name tokens: drop legal/industry generic words, keep the identifying ones
    core = re.sub(r"\b(ltd|inc|corp|incorporated|limited|company|co|dba|holdings|group|the|and|"
                  r"cannabis|canna|marijuana|retail|retailer|store|dispensary|b\.?c\.?)\b",
                  " ", entity_name or "", flags=re.I)
    toks = [t for t in re.sub(r"[^a-z0-9 ]", " ", core.lower()).split() if len(t) >= 3]
    if not toks:
        return None
    joined = "".join(toks)                        # e.g. "summitridge"
    need = max(2, (len(toks) + 1) // 2)           # a majority of the distinctive tokens
    try:
        for url in (search_fn(f"{entity_name} official website") or []):
            if not url.startswith(("http://", "https://")) or _SKIP_HOST.search(url):
                continue
            host = re.sub(r"[^a-z0-9]", "", (urlparse(url).netloc or "").lower())
            # accept ONLY when the member's name is in the DOMAIN (their own site), not just the path
            # (a directory/news page can contain the name in a path but is not the member's website).
            if joined in host or sum(1 for t in toks if t in host) >= need:
                return url
    except Exception:
        return None
    return None


if __name__ == "__main__":
    # feasibility self-test: capture a couple of public pages
    import tempfile
    print("Playwright available:", available())
    d = tempfile.mkdtemp()
    for i, u in enumerate(["https://example.com", "https://www.canada.ca/en/health-canada.html"]):
        ok = capture(u, os.path.join(d, f"shot{i}.png"))
        sz = os.path.getsize(os.path.join(d, f"shot{i}.png")) if ok else 0
        print(f"  {u}: {'OK' if ok else 'FAILED'} ({sz} bytes)")
    print("out dir:", d)
