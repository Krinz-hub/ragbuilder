"""Stage A+B: discover pages, fetch, extract clean Markdown."""
import asyncio, html as html_lib, os, re, hashlib
from collections import deque
from urllib.parse import urlparse, urljoin
from urllib.robotparser import RobotFileParser
import httpx, trafilatura

UA = "RagBuilderBot/0.1 (+respects robots.txt)"
SKIP = re.compile(r"\.(png|jpe?g|gif|svg|webp|pdf|zip|css|js|ico|mp4|xml)(\?|$)", re.I)

def extract(html: str):
    md = trafilatura.extract(html, output_format="markdown", include_tables=True,
                             favor_recall=True, include_comments=False) or ""
    meta = trafilatura.extract_metadata(html)
    title = (meta.title if meta and meta.title else "") or ""
    return title.strip(), md.strip()

async def render_js(url: str) -> str:
    """Playwright fallback, only used when USE_PLAYWRIGHT=1 and static extraction is thin."""
    from playwright.async_api import async_playwright
    async with async_playwright() as p:
        b = await p.chromium.launch()
        page = await b.new_page()
        await page.goto(url, wait_until="networkidle", timeout=30000)
        html = await page.content()
        await b.close()
        return html

async def crawl(start: str, max_pages: int = 40, on_progress=None):
    u0 = urlparse(start); host = u0.netloc; bare = host.removeprefix("www.")
    allowed_hosts = {host, bare, "www." + bare}
    origin = f"{u0.scheme}://{host}"
    pages, seen, hashes = [], set(), set()
    async with httpx.AsyncClient(follow_redirects=True, timeout=20, headers={"User-Agent": UA}) as c:
        rp = RobotFileParser()
        try:
            r = await c.get(origin + "/robots.txt")
            rp.parse(r.text.splitlines() if r.status_code == 200 else [])
        except Exception:
            rp.parse([])
        queue = deque([start])
        try:  # sitemap seeds
            r = await c.get(origin + "/sitemap.xml")
            if r.status_code == 200:
                queue.extend(x for x in re.findall(r"<loc>\s*(.*?)\s*</loc>", r.text)
                             if urlparse(x).netloc in allowed_hosts and not x.endswith(".xml"))
        except Exception:
            pass
        while queue and len(pages) < max_pages:
            url = queue.popleft().split("#")[0].rstrip("/") or start
            if url in seen or SKIP.search(url) or not rp.can_fetch(UA, url):
                continue
            seen.add(url)
            try:
                r = await c.get(url)
                if r.status_code >= 400 or "html" not in r.headers.get("content-type", "").lower():
                    continue
                html = r.text
                title, md = extract(html)
                if len(md) < 200 and os.getenv("USE_PLAYWRIGHT"):
                    html = await render_js(url); title, md = extract(html)
            except Exception:
                continue
            h = hashlib.md5(md.encode()).hexdigest()
            if md and h not in hashes:           # dedupe identical content
                hashes.add(h); pages.append((str(r.url).rstrip("/") or url, title or url, md))
                if on_progress: on_progress(len(pages))
            base_url = str(r.url)
            for href in re.findall(r'href=["\']([^"\']+)["\']', html):
                link = urljoin(base_url, html_lib.unescape(href.strip())).split("#")[0]
                if urlparse(link).netloc in allowed_hosts and link.startswith("http"):
                    queue.append(link)
            await asyncio.sleep(0.15)             # politeness
    return pages
