"""Stage A+B: discover pages & documents, fetch, extract clean Markdown (standard & deep mode)."""
from __future__ import annotations
import asyncio, html as html_lib, io, json, os, re, hashlib
from collections import deque
from html.parser import HTMLParser
from urllib.parse import urlparse, urljoin, parse_qsl, urlencode, urlunparse
from urllib.robotparser import RobotFileParser
import httpx, trafilatura

UA = "RagBuilderBot/0.1 (+respects robots.txt)"
SKIP_STATIC = re.compile(r"\.(png|jpe?g|gif|svg|webp|zip|css|js|ico|mp4|mp3|woff2?|ttf|eot)(\?|$)", re.I)
SKIP_STD = re.compile(r"\.(png|jpe?g|gif|svg|webp|pdf|zip|css|js|ico|mp4|mp3|woff2?|ttf|eot|xml)(\?|$)", re.I)
DOC_EXT = re.compile(r"\.(pdf|txt|md|csv|json)(\?|$)", re.I)

class _TextFallback(HTMLParser):
    """Lightweight HTML text extractor for hidden tabs/accordions/articles missed by main-content heuristics."""
    def __init__(self):
        super().__init__()
        self._skip = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "svg", "nav"):
            self._skip += 1
        elif tag in ("p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "br", "section", "article"):
            self._parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "svg", "nav") and self._skip > 0:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            t = data.strip()
            if t:
                self._parts.append(t + " ")

def _extract_jsonld(html: str) -> list[str]:
    blocks = re.findall(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', html, re.I | re.S)
    lines: list[str] = []
    def walk(obj):
        if isinstance(obj, list):
            for x in obj: walk(x)
        elif isinstance(obj, dict):
            vals = []
            for k in ("@type", "name", "headline", "title", "description", "text", "telephone", "email", "url", "streetAddress", "addressLocality", "startDate"):
                v = obj.get(k)
                if isinstance(v, str) and v.strip():
                    vals.append(f"{k}: {v.strip()}")
            if vals:
                lines.append(" | ".join(vals))
            for k, v in obj.items():
                if isinstance(v, (dict, list)):
                    walk(v)
    for b in blocks:
        try:
            walk(json.loads(html_lib.unescape(b.strip())))
        except Exception:
            continue
    return lines

def _same_site(netloc: str, allowed_hosts: set[str], bare: str, deep: bool) -> bool:
    host = netloc.split(":")[0].lower()
    if host in {h.split(":")[0].lower() for h in allowed_hosts}:
        return True
    return deep and (host == bare or host.endswith("." + bare))

def _extract_contact_signals(html: str) -> list[str]:
    """Capture tel:/mailto: links and contact lines often stripped by boilerplate removal in header/footer."""
    out: list[str] = []
    for t in re.findall(r'href=["\']tel:([^"\']+)["\']', html, re.I):
        out.append(f"Phone: {html_lib.unescape(t).strip()}")
    for m in re.findall(r'href=["\']mailto:([^"\'?]+)', html, re.I):
        out.append(f"Email: {html_lib.unescape(m).strip()}")
    return list(dict.fromkeys(out))

def _extract_hidden_supplement(html: str, existing_md: str, unlimited: bool = False) -> str:
    extra: list[str] = []
    contacts = _extract_contact_signals(html)
    if contacts:
        extra.append("### Contact Links\n" + "\n".join(contacts))
    jsonld = _extract_jsonld(html)
    if jsonld:
        extra.append("### Structured Data\n" + "\n".join(dict.fromkeys(jsonld)))
    parser = _TextFallback()
    try:
        parser.feed(html)
    except Exception:
        pass
    norm_existing = re.sub(r"\s+", " ", existing_md).lower()
    missed = []
    for raw_line in "".join(parser._parts).splitlines():
        ln = re.sub(r"\s+", " ", raw_line).strip()
        if len(ln) >= 25 and ln[:35].lower() not in norm_existing:
            missed.append(ln)
    if missed:
        items = list(dict.fromkeys(missed))
        extra.append("### Additional Page Content\n" + "\n".join(items if unlimited else items[:120]))
    return "\n\n".join(extra)

def extract(html: str, deep: bool = False, unlimited: bool = False):
    md = trafilatura.extract(html, output_format="markdown", include_tables=True,
                             favor_recall=True, include_comments=False) or ""
    meta = trafilatura.extract_metadata(html)
    title = (meta.title if meta and meta.title else "") or ""
    if not title:
        m = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
        if m:
            title = html_lib.unescape(re.sub(r"\s+", " ", m.group(1))).strip()
    if deep:
        supp = _extract_hidden_supplement(html, md, unlimited=unlimited)
        if supp:
            md = (md + "\n\n" + supp).strip()
    return title.strip(), md.strip()

def extract_pdf(raw: bytes, url: str) -> tuple[str, str]:
    title = os.path.basename(urlparse(url).path) or url
    try:
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(raw))
        if reader.metadata and reader.metadata.title:
            title = str(reader.metadata.title).strip() or title
        pages = []
        for idx, page in enumerate(reader.pages[:60], 1):
            txt = (page.extract_text() or "").strip()
            if txt:
                pages.append(f"## Page {idx}\n{txt}")
        return title, "\n\n".join(pages).strip()
    except Exception:
        return title, ""

async def render_js(url: str) -> str:
    """Playwright fallback, used when USE_PLAYWRIGHT=1 (or Playwright is installed in deep mode) and static extraction is thin."""
    from playwright.async_api import async_playwright
    async with async_playwright() as p:
        b = await p.chromium.launch()
        page = await b.new_page()
        await page.goto(url, wait_until="networkidle", timeout=30000)
        html = await page.content()
        await b.close()
        return html

def _discover_links(html: str, base_url: str, allowed_hosts: set[str], bare: str, deep: bool) -> list[str]:
    patterns = [r'href=["\']([^"\']+)["\']']
    if deep:
        patterns += [
            r'(?:data-href|data-url|action)=["\']([^"\']+)["\']',
            r'<iframe[^>]+src=["\']([^"\']+)["\']',
            r'(?:location\.href|window\.location(?:\.href)?)\s*=\s*["\']([^"\']+)["\']',
            r'window\.open\(\s*["\']([^"\']+)["\']',
        ]
    out = []
    for pat in patterns:
        for raw in re.findall(pat, html, re.I):
            link = urljoin(base_url, html_lib.unescape(raw.strip())).split("#")[0]
            if link.startswith("http") and _same_site(urlparse(link).netloc, allowed_hosts, bare, deep):
                out.append(link)
    if deep:
        # Prioritize high-signal pages & PDFs ahead of repetitive query pagination (?id=...)
        hi = [u for u in out if "?" not in u and not re.search(r"/(news|blog|gallery|tag|page)/", u, re.I)]
        lo = [u for u in out if u not in hi]
        return hi + lo
    return out

_SOFT404_RE = re.compile(r"\b(404\s*(error|not\s*found)|page\s+not\s+found|web\s+server\s+is\s+down|access\s+denied|just\s+a\s+moment)\b", re.I)
_PII_RE = re.compile(r"(biodata|ssn|passport|tax[_-]?id|credit[_-]?card|private[_-]?key|payroll|salary[_-]?slip|employee[_-]?records?|student[_-]?records?)", re.I)

def _is_junk_content(title: str, md: str, url: str) -> bool:
    if not md or len(md.strip()) < 30:
        return True
    if _PII_RE.search(url) or _PII_RE.search(title):
        return True
    head = f"{title} {md[:300]}"
    if len(md) < 1200 and _SOFT404_RE.search(head):
        return True
    if len(md) > 100:
        alpha = sum(1 for ch in md if ch.isalpha())
        if alpha / len(md) < 0.30:
            return True
    return False

def _doc_key(url: str) -> str | None:
    path = urlparse(url).path.lower()
    if not path.endswith(".pdf"):
        return None
    name = os.path.basename(path)
    return re.sub(r"^\d{10,14}[-_]", "", name)

_TRACK_PARAMS = {"fbclid", "gclid", "mc_cid", "mc_eid"}

def _clean_url(url: str, fallback: str) -> str:
    u = url.split("#")[0].strip()
    if not u:
        return fallback
    p = urlparse(u)
    if p.query:
        q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
             if not k.lower().startswith("utm_") and k.lower() not in _TRACK_PARAMS]
        u = urlunparse((p.scheme, p.netloc, p.path, p.params, urlencode(q), ""))
    return u.rstrip("/") or fallback

async def _seed_discovery(c: httpx.AsyncClient, origin: str, allowed_hosts: set[str], bare: str, robots_text: str, deep: bool, unlimited: bool = False) -> list[str]:
    seeds: list[str] = []
    sitemaps = [origin + "/sitemap.xml"]
    if deep:
        sitemaps += [origin + "/sitemap_index.xml", origin + "/wp-sitemap.xml"]
        for line in robots_text.splitlines():
            if line.lower().startswith("sitemap:"):
                sm = line.split(":", 1)[1].strip()
                if _same_site(urlparse(sm).netloc, allowed_hosts, bare, deep):
                    sitemaps.append(sm)
    seen_sm, sm_queue = set(), deque(dict.fromkeys(sitemaps))
    sm_cap = None if (deep and unlimited) else (15 if deep else 1)
    while sm_queue and (sm_cap is None or len(seen_sm) < sm_cap):
        sm_url = sm_queue.popleft()
        if sm_url in seen_sm:
            continue
        seen_sm.add(sm_url)
        try:
            r = await c.get(sm_url)
            if r.status_code != 200:
                continue
            for loc in re.findall(r"<loc>\s*(.*?)\s*</loc>", r.text, re.I):
                loc = html_lib.unescape(loc.strip())
                if not _same_site(urlparse(loc).netloc, allowed_hosts, bare, deep):
                    continue
                if loc.endswith(".xml") and deep:
                    sm_queue.append(loc)
                elif not loc.endswith(".xml"):
                    seeds.append(loc)
        except Exception:
            continue
    if deep:
        for feed in ("/feed", "/rss.xml", "/atom.xml"):
            try:
                r = await c.get(origin + feed)
                if r.status_code == 200 and ("<rss" in r.text.lower() or "<feed" in r.text.lower()):
                    for loc in re.findall(r"<link[^>]*>([^<]+)</link>|<link[^>]+href=[\"']([^\"']+)[\"']", r.text, re.I):
                        u = html_lib.unescape((loc[0] or loc[1]).strip())
                        if u.startswith("http") and _same_site(urlparse(u).netloc, allowed_hosts, bare, deep):
                            seeds.append(u)
            except Exception:
                continue
    return seeds

_LOW_PRIO_RE = re.compile(r"(\?|/(news|blog|gallery|tag|page)/)", re.I)

async def crawl(start: str, max_pages: int = 40, on_progress=None, deep: bool = False, stop_check=None):
    """Crawl site starting at `start`. `max_pages <= 0` disables page and depth caps."""
    u0 = urlparse(start); host = u0.netloc; bare = host.removeprefix("www.")
    allowed_hosts = {host, bare, "www." + bare}
    origin = f"{u0.scheme}://{host}"
    pages, seen, seen_docs, hashes = [], set(), set(), set()
    unlimited = max_pages <= 0
    skip_re = SKIP_STATIC if deep else SKIP_STD
    delay = 0.05 if deep else 0.15

    async with httpx.AsyncClient(follow_redirects=True, timeout=25 if deep else 20, headers={"User-Agent": UA}) as c:
        rp = RobotFileParser()
        robots_text = ""
        try:
            r = await c.get(origin + "/robots.txt")
            if r.status_code == 200:
                robots_text = r.text
                rp.parse(robots_text.splitlines())
            else:
                rp.parse([])
        except Exception:
            rp.parse([])
        hi_queue, lo_queue = deque([start]), deque()
        for s_url in await _seed_discovery(c, origin, allowed_hosts, bare, robots_text, deep, unlimited=unlimited):
            (lo_queue if deep and _LOW_PRIO_RE.search(s_url) else hi_queue).append(s_url)

        while (hi_queue or lo_queue) and (unlimited or len(pages) < max_pages):
            if stop_check and stop_check():
                break
            raw_u = hi_queue.popleft() if hi_queue else lo_queue.popleft()
            url = _clean_url(raw_u, start)
            p_u = urlparse(url)
            seen_key = f"{p_u.netloc.lower()}{p_u.path}{('?' + p_u.query) if p_u.query else ''}"
            dkey = _doc_key(url)
            if seen_key in seen or (dkey and dkey in seen_docs) or skip_re.search(url) or not rp.can_fetch(UA, url):
                continue
            seen.add(seen_key)
            if dkey:
                seen_docs.add(dkey)
            try:
                r = await c.get(url)
                if r.status_code >= 400:
                    continue
                ctype = r.headers.get("content-type", "").lower()
                final_url = _clean_url(str(r.url), url)

                if deep and ("application/pdf" in ctype or url.lower().endswith(".pdf")):
                    if len(r.content) <= 15_000_000:
                        title, md = extract_pdf(r.content, final_url)
                        html = ""
                    else:
                        continue
                elif deep and any(t in ctype for t in ("text/plain", "text/markdown", "text/csv", "application/json")):
                    title = os.path.basename(urlparse(final_url).path) or final_url
                    md = r.text[:200_000].strip()
                    html = ""
                elif "html" in ctype:
                    html = r.text
                    title, md = extract(html, deep=deep, unlimited=unlimited)
                    if len(md) < 200 and (os.getenv("USE_PLAYWRIGHT") or deep):
                        try:
                            html = await render_js(url); title, md = extract(html, deep=deep, unlimited=unlimited)
                        except Exception:
                            pass
                else:
                    continue
            except Exception:
                continue

            if _is_junk_content(title, md, final_url):
                md = ""
            h = hashlib.md5(md.encode()).hexdigest()
            if md and h not in hashes:
                hashes.add(h); pages.append((final_url, title or url, md))
                if on_progress: on_progress(len(pages))
            if html:
                links = _discover_links(html, str(r.url), allowed_hosts, bare, deep)
                for u in links:
                    (lo_queue if deep and _LOW_PRIO_RE.search(u) else hi_queue).append(u)
            await asyncio.sleep(delay)
    return pages
