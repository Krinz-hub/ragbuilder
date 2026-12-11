"""Stage A+B: discover pages & documents, fetch politely, extract clean Markdown (standard & deep mode).

Highlights
- Concurrent workers with a shared, adaptive politeness throttle (honours robots.txt Crawl-delay and 429 Retry-After).
- Retries with backoff for timeouts and 429/5xx.
- SSRF guard on every request and redirect hop (cloud metadata always blocked; private ranges with BLOCK_PRIVATE_URLS=1).
- Canonical URLs, meta robots / X-Robots-Tag (noindex, nofollow), crawler-trap filtering, per-path query-variant cap.
- Exact + near-duplicate (SimHash) detection.
- Main-content extraction with a heading-preserving fallback for pages trafilatura under-extracts,
  plus JSON-LD (incl. FAQPage), tel:/mailto: contacts, page metadata (description, language, published date).
- Auto JS rendering for single-page apps when Playwright is installed (one shared browser per crawl).
- Deep mode: PDF, DOCX, TXT/MD/CSV/JSON, nested & gzipped sitemaps, RSS/Atom feeds, subdomains.
"""
from __future__ import annotations
import asyncio, gzip, hashlib, html as html_lib, io, ipaddress, json, os, re, socket, time, zipfile
from collections import Counter, deque
from dataclasses import dataclass, field, asdict
from html.parser import HTMLParser
from urllib.parse import urlparse, urljoin, parse_qsl, urlencode, urlunparse
from urllib.robotparser import RobotFileParser
import httpx, trafilatura

UA = "RagBuilderBot/0.3 (+https://github.com/Krinz-hub/ragbuilder; respects robots.txt)"
SKIP_STATIC = re.compile(r"\.(png|jpe?g|gif|svg|webp|avif|bmp|tiff?|zip|rar|7z|gz|tar|exe|dmg|apk|css|js|mjs|map|ico|mp4|webm|mov|avi|mp3|wav|ogg|woff2?|ttf|otf|eot)(\?|$)", re.I)
SKIP_STD = re.compile(r"\.(png|jpe?g|gif|svg|webp|avif|bmp|tiff?|pdf|docx?|xlsx?|pptx?|zip|rar|7z|gz|tar|exe|dmg|apk|css|js|mjs|map|ico|mp4|webm|mov|avi|mp3|wav|ogg|woff2?|ttf|otf|eot|xml)(\?|$)", re.I)
DOC_EXT = re.compile(r"\.(pdf|docx|txt|md|csv|json)(\?|$)", re.I)
# URLs that never contain useful knowledge and often create infinite crawl spaces.
_TRAP_RE = re.compile(
    r"/(wp-admin|wp-login\.php|wp-json|xmlrpc\.php|cdn-cgi|cart|checkout|basket|my-account|login|logout|signin|sign-in|"
    r"feed/atom|trackback|comment-page-\d+)(/|$|\?)|[?&](replytocom|share|print|add-to-cart|add_to_cart|orderby|sort|"
    r"filter_[a-z_]+|session(id)?|sid|PHPSESSID|jsessionid)=",
    re.I,
)
_MAX_QUERY_VARIANTS_PER_PATH = 25
HTML_MAX_BYTES = 5_000_000
DOC_MAX_BYTES = 15_000_000


# ---------------------------------------------------------------------------------------------
# Data records
# ---------------------------------------------------------------------------------------------

@dataclass
class Page:
    """One crawled document. Iterates as (url, title, text) for backward compatibility."""
    url: str
    title: str
    text: str
    description: str = ""
    lang: str = ""
    published: str = ""
    content_type: str = "text/html"
    status: int = 200
    depth: int = 0
    content_hash: str = ""
    fetched_at: float = 0.0
    js_rendered: bool = False

    def __iter__(self):
        yield self.url
        yield self.title
        yield self.text

    def to_dict(self) -> dict:
        d = asdict(self)
        d["char_len"] = len(self.text)
        return d


@dataclass
class CrawlStats:
    fetched: int = 0
    indexed: int = 0
    skipped_robots: int = 0
    skipped_noindex: int = 0
    skipped_junk: int = 0
    skipped_unsafe: int = 0
    duplicates: int = 0
    near_duplicates: int = 0
    js_rendered: int = 0
    errors: dict = field(default_factory=dict)
    stopped: bool = False
    hit_limit: bool = False
    elapsed_s: float = 0.0

    def error(self, key) -> None:
        k = str(key)
        self.errors[k] = self.errors.get(k, 0) + 1

    def to_dict(self) -> dict:
        return asdict(self)


# ---------------------------------------------------------------------------------------------
# SSRF guard
# ---------------------------------------------------------------------------------------------

class UnsafeURL(Exception):
    """Raised when a URL resolves to an address the crawler must not touch."""

_METADATA_HOSTS = {"metadata", "metadata.google.internal", "metadata.goog", "instance-data", "instance-data.ec2.internal"}

def _block_private() -> bool:
    return os.getenv("BLOCK_PRIVATE_URLS", "").strip().lower() in ("1", "true", "yes", "on")

def _ip_blocked(ip_s: str, block_private: bool) -> bool:
    try:
        ip = ipaddress.ip_address(ip_s.split("%")[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    # Link-local covers 169.254.169.254 (AWS/GCP/Azure metadata) and fe80::/10.
    if ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved:
        return True
    if block_private and (ip.is_private or ip.is_loopback or getattr(ip, "is_site_local", False)):
        return True
    return False

async def check_url_allowed(url: str) -> None:
    """Raise UnsafeURL for non-http(s) schemes, cloud-metadata hosts, and (optionally) private networks."""
    p = urlparse(url)
    if p.scheme not in ("http", "https"):
        raise UnsafeURL(f"Unsupported URL scheme: {p.scheme or '(none)'}")
    host = (p.hostname or "").lower().rstrip(".")
    if not host:
        raise UnsafeURL("URL has no host")
    if host in _METADATA_HOSTS:
        raise UnsafeURL(f"Blocked host: {host}")
    block_private = _block_private()
    if block_private and (host == "localhost" or host.endswith(".localhost") or host.endswith(".local") or host.endswith(".internal")):
        raise UnsafeURL(f"Blocked private host: {host}")
    try:
        ipaddress.ip_address(host)
        addrs = [host]
    except ValueError:
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(host, p.port or (443 if p.scheme == "https" else 80), type=socket.SOCK_STREAM)
            addrs = [i[4][0] for i in infos]
        except OSError:
            return  # unresolvable: let the HTTP client fail naturally
    for a in addrs:
        if _ip_blocked(a, block_private):
            raise UnsafeURL(f"Blocked address for {host}: {a}")

async def _guard_request(request: httpx.Request) -> None:
    await check_url_allowed(str(request.url))


# ---------------------------------------------------------------------------------------------
# HTML helpers
# ---------------------------------------------------------------------------------------------

_SKIP_TAGS = {"script", "style", "svg", "noscript", "template", "iframe", "canvas", "select", "head", "title"}
_CHROME_TAGS = {"nav", "header", "footer", "aside", "form"}
_BLOCK_TAGS = {"p", "div", "li", "tr", "section", "article", "main", "br", "table", "ul", "ol", "dd", "dt", "blockquote", "pre", "figcaption", "summary", "details"}

class _TextFallback(HTMLParser):
    """Heading-aware text extractor. Used for pages that trafilatura under-extracts (landing pages, card grids,
    tabs/accordions) and for the deep-mode 'missed content' supplement."""

    def __init__(self, skip_chrome: bool = True):
        super().__init__(convert_charrefs=True)
        self._skip = 0
        self._chrome = 0
        self._skip_chrome = skip_chrome
        self._parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP_TAGS:
            self._skip += 1
            return
        if tag in _CHROME_TAGS:
            self._chrome += 1
        if re.fullmatch(r"h[1-6]", tag):
            self._parts.append("\n" + "#" * int(tag[1]) + " ")
        elif tag == "li":
            self._parts.append("\n- ")
        elif tag in ("td", "th"):
            self._parts.append(" | ")
        elif tag in _BLOCK_TAGS:
            self._parts.append("\n")
        else:
            self._parts.append(" ")   # inline tags: keep words of adjacent <span>s apart

    def handle_endtag(self, tag):
        if tag in _SKIP_TAGS and self._skip > 0:
            self._skip -= 1
        elif tag in _CHROME_TAGS and self._chrome > 0:
            self._chrome -= 1
        elif re.fullmatch(r"h[1-6]", tag) or tag in _BLOCK_TAGS:
            self._parts.append("\n")
        else:
            self._parts.append(" ")

    def handle_data(self, data):
        if self._skip or (self._skip_chrome and self._chrome):
            return
        t = re.sub(r"\s+", " ", data)
        if t.strip():
            self._parts.append(t)

    def text(self) -> str:
        lines = []
        for ln in "".join(self._parts).splitlines():
            ln = re.sub(r"\s+", " ", ln).strip().strip("|").strip()
            if ln in ("-", "#", "##", "###", "####", "#####", "######"):
                continue
            if ln:
                lines.append(ln)
        return "\n".join(lines)

def _html_text(html: str, skip_chrome: bool = True) -> str:
    p = _TextFallback(skip_chrome=skip_chrome)
    try:
        p.feed(html)
        p.close()
    except Exception:
        pass
    return p.text()

_ATTR_RE = re.compile(r"""([\w:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""")

def _tags(html: str, name: str) -> list[dict]:
    out = []
    for m in re.finditer(rf"<{name}\b([^>]*)>", html, re.I):
        out.append({a.lower(): html_lib.unescape(b or c or d or "") for a, b, c, d in _ATTR_RE.findall(m.group(1))})
    return out

def _meta_value(metas: list[dict], *names: str) -> str:
    wanted = {n.lower() for n in names}
    for m in metas:
        key = (m.get("name") or m.get("property") or m.get("itemprop") or "").lower()
        if key in wanted and m.get("content", "").strip():
            return m["content"].strip()
    return ""

def _page_signals(html: str, headers: httpx.Headers | None = None) -> dict:
    head = html[:200_000]
    metas = _tags(head, "meta")
    links = _tags(head, "link")
    x_robots = headers.get("x-robots-tag", "") if headers is not None else ""
    robots = (_meta_value(metas, "robots", "ragbuilderbot") + "," + x_robots).lower()
    canonical = next((l.get("href", "") for l in links if "canonical" in l.get("rel", "").lower().split()), "")
    lang_m = re.search(r"<html\b[^>]*\blang\s*=\s*[\"']?([a-zA-Z-]{2,10})", head, re.I)
    return {
        "noindex": "noindex" in robots or "none" in robots.split(","),
        "nofollow": "nofollow" in robots or "none" in robots.split(","),
        "canonical": canonical.strip(),
        "description": _meta_value(metas, "description", "og:description", "twitter:description")[:500],
        "lang": (lang_m.group(1) if lang_m else "").lower(),
        "og_title": _meta_value(metas, "og:title", "twitter:title"),
    }

def _extract_jsonld(html: str) -> list[str]:
    blocks = re.findall(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', html, re.I | re.S)
    lines: list[str] = []

    def txt(v) -> str:
        if isinstance(v, str):
            return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html_lib.unescape(v))).strip()
        if isinstance(v, (int, float)):
            return str(v)
        if isinstance(v, list):
            return ", ".join(t for t in (txt(x) for x in v) if t)
        if isinstance(v, dict):
            return txt(v.get("text") or v.get("name") or "")
        return ""

    def walk(obj, depth=0):
        if depth > 12:
            return
        if isinstance(obj, list):
            for x in obj:
                walk(x, depth + 1)
            return
        if not isinstance(obj, dict):
            return
        typ = obj.get("@type")
        types = {t.lower() for t in (typ if isinstance(typ, list) else [typ]) if isinstance(t, str)}
        if "question" in types and obj.get("acceptedAnswer"):
            q, a = txt(obj.get("name")), txt(obj.get("acceptedAnswer"))
            if q and a:
                lines.append(f"Q: {q}\nA: {a}")
            return
        vals = []
        for k in ("@type", "name", "headline", "description", "telephone", "email", "url", "streetAddress",
                  "addressLocality", "addressRegion", "postalCode", "addressCountry", "openingHours",
                  "price", "priceCurrency", "availability", "startDate", "endDate", "datePublished"):
            v = txt(obj.get(k)) if k in obj else ""
            if v and len(v) < 600:
                vals.append(f"{k.lstrip('@')}: {v}")
        if len(vals) > 1:
            lines.append(" | ".join(vals))
        for k, v in obj.items():
            if isinstance(v, (dict, list)) and k != "acceptedAnswer":
                walk(v, depth + 1)

    for b in blocks:
        try:
            walk(json.loads(html_lib.unescape(b.strip())))
        except Exception:
            continue
    return list(dict.fromkeys(lines))

def _extract_contact_signals(html: str) -> list[str]:
    """Capture tel:/mailto: links that boilerplate removal strips from headers/footers."""
    out: list[str] = []
    for t in re.findall(r'href=["\']tel:([^"\']+)["\']', html, re.I):
        out.append(f"Phone: {html_lib.unescape(t).strip()}")
    for m in re.findall(r'href=["\']mailto:([^"\'?]+)', html, re.I):
        out.append(f"Email: {html_lib.unescape(m).strip()}")
    return list(dict.fromkeys(out))

_BOILER_LINE_RE = re.compile(
    r"^(skip to (main )?content|toggle navigation|menu|close|search|share( this)?|back to top|read more|loading\.*|"
    r".*\b(we use cookies|accept (all )?cookies|cookie (policy|settings|preferences))\b.*|"
    r"all rights reserved\.?|powered by .{0,40})$",
    re.I,
)

def clean_markdown(md: str) -> str:
    md = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", md or "")            # images
    md = re.sub(r"\[([^\]]+)\]\((?:[^)]+)\)", r"\1", md)            # links -> text
    out, seen_short, blank = [], set(), 0
    for raw in md.splitlines():
        ln = raw.rstrip()
        s = ln.strip()
        if not s:
            blank += 1
            if blank <= 1:
                out.append("")
            continue
        blank = 0
        if len(s) < 200 and _BOILER_LINE_RE.match(s):
            continue
        if len(s) < 120 and not s.startswith("#"):
            key = s.lower()
            if key in seen_short:      # repeated short lines inside one page (menus, tag clouds)
                continue
            seen_short.add(key)
        out.append(ln)
    return "\n".join(out).strip()

def _extract_hidden_supplement(html: str, existing_md: str, unlimited: bool = False) -> str:
    """Deep mode: content in tabs/accordions/hidden panels that main-content extraction dropped."""
    norm_existing = re.sub(r"\s+", " ", existing_md).lower()
    missed = []
    for ln in _html_text(html, skip_chrome=True).splitlines():
        body = ln.lstrip("#- ").strip()
        if len(body) >= 25 and body[:35].lower() not in norm_existing:
            missed.append(body)
    if not missed:
        return ""
    items = list(dict.fromkeys(missed))
    return "### Additional Page Content\n" + "\n".join(items if unlimited else items[:120])

def extract_page(html: str, url: str = "", deep: bool = False, unlimited: bool = False, headers=None) -> dict:
    """Return {title, text, description, lang, published, noindex, nofollow, canonical}."""
    sig = _page_signals(html, headers)
    md = ""
    try:
        md = trafilatura.extract(html, url=url or None, output_format="markdown", include_tables=True,
                                 include_links=False, include_images=False, favor_recall=True,
                                 include_comments=False) or ""
    except Exception:
        md = ""
    meta = None
    try:
        meta = trafilatura.extract_metadata(html, default_url=url or None)
    except Exception:
        meta = None
    title = (getattr(meta, "title", None) or sig["og_title"] or "").strip()
    if not title:
        m = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
        if m:
            title = html_lib.unescape(re.sub(r"\s+", " ", m.group(1))).strip()
    if not title:
        m = re.search(r"<h1[^>]*>(.*?)</h1>", html, re.I | re.S)
        if m:
            title = html_lib.unescape(re.sub(r"<[^>]+>|\s+", " ", m.group(1))).strip()

    # Fallback: trafilatura is tuned for articles and can return almost nothing on landing pages / card grids.
    fallback = _html_text(html, skip_chrome=True)
    # For short extractions the heading-preserving, chrome-free fallback is usually cleaner (card grids, pricing tables).
    if len(fallback) >= 30 and ((len(md) < 600 and len(fallback) >= 0.6 * len(md)) or len(fallback) > 3 * len(md)):
        md = fallback

    extra: list[str] = []
    jsonld = _extract_jsonld(html)
    if jsonld:
        extra.append("### Structured Data\n" + "\n".join(jsonld[:60]))
    contacts = _extract_contact_signals(html)
    if contacts:
        extra.append("### Contact Links\n" + "\n".join(contacts))
    if deep:
        supp = _extract_hidden_supplement(html, md + "\n" + "\n".join(extra), unlimited=unlimited)
        if supp:
            extra.append(supp)
    if extra:
        md = md + "\n\n" + "\n\n".join(extra)
    return {
        "title": title[:300],
        "text": clean_markdown(md),
        "description": sig["description"] or (getattr(meta, "description", None) or "")[:500],
        "lang": sig["lang"] or (getattr(meta, "language", None) or ""),
        "published": str(getattr(meta, "date", None) or ""),
        "noindex": sig["noindex"],
        "nofollow": sig["nofollow"],
        "canonical": sig["canonical"],
    }

def extract(html: str, deep: bool = False, unlimited: bool = False):
    """Backward-compatible wrapper returning (title, markdown)."""
    d = extract_page(html, deep=deep, unlimited=unlimited)
    return d["title"], d["text"]

def _pretty_filename(url: str) -> str:
    name = os.path.basename(urlparse(url).path) or url
    name = re.sub(r"^\d{10,14}[-_]", "", name)
    return re.sub(r"[-_]+", " ", name.rsplit(".", 1)[0]).strip().title() or name

def extract_pdf(raw: bytes, url: str, max_pages: int = 60) -> tuple[str, str]:
    title = _pretty_filename(url)
    try:
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(raw))
        if reader.metadata and reader.metadata.title and len(str(reader.metadata.title).strip()) > 3:
            title = str(reader.metadata.title).strip()
        pages = []
        for idx, page in enumerate(reader.pages[:max_pages], 1):
            txt = (page.extract_text() or "").strip()
            if txt:
                txt = re.sub(r"(\w)-\n(\w)", r"\1\2", txt)          # de-hyphenate line breaks
                pages.append(f"## Page {idx}\n{txt}")
        return title, "\n\n".join(pages).strip()
    except Exception:
        return title, ""

def extract_docx(raw: bytes, url: str) -> tuple[str, str]:
    """Dependency-free .docx text extraction that keeps headings and list items."""
    title = _pretty_filename(url)
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            xml = z.read("word/document.xml").decode("utf-8", errors="replace")
            try:
                core = z.read("docProps/core.xml").decode("utf-8", errors="replace")
                m = re.search(r"<dc:title>(.*?)</dc:title>", core, re.S)
                if m and m.group(1).strip():
                    title = html_lib.unescape(m.group(1).strip())
            except KeyError:
                pass
    except Exception:
        return title, ""
    lines = []
    for p in re.findall(r"<w:p[ >].*?</w:p>", xml, re.S):
        text = html_lib.unescape("".join(re.findall(r"<w:t(?: [^>]*)?>(.*?)</w:t>", p, re.S))).strip()
        if not text:
            continue
        style = re.search(r'<w:pStyle w:val="([^"]+)"', p)
        sv = (style.group(1) if style else "").lower()
        hm = re.match(r"heading(\d)", sv)
        if hm:
            lines.append("#" * min(int(hm.group(1)), 6) + " " + text)
        elif sv == "title":
            lines.append("# " + text)
        elif "<w:numPr>" in p or sv.startswith("list"):
            lines.append("- " + text)
        else:
            lines.append(text)
    return title, "\n".join(lines)


# ---------------------------------------------------------------------------------------------
# URL helpers
# ---------------------------------------------------------------------------------------------

def _same_site(netloc: str, allowed_hosts: set, bare: str, deep: bool) -> bool:
    host = netloc.split(":")[0].lower()
    if host in {h.split(":")[0].lower() for h in allowed_hosts}:
        return True
    return deep and (host == bare or host.endswith("." + bare))

_TRACK_PARAMS = {"fbclid", "gclid", "dclid", "msclkid", "mc_cid", "mc_eid", "_ga", "_gl", "yclid", "igshid", "ref_src", "spm"}

def _clean_url(url: str, fallback: str) -> str:
    u = (url or "").split("#")[0].strip()
    if not u:
        return fallback
    p = urlparse(u)
    scheme = p.scheme.lower()
    netloc = p.netloc.lower()
    if (scheme == "http" and netloc.endswith(":80")) or (scheme == "https" and netloc.endswith(":443")):
        netloc = netloc.rsplit(":", 1)[0]
    path = re.sub(r"/{2,}", "/", p.path or "")
    query = ""
    if p.query:
        q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
             if not k.lower().startswith("utm_") and k.lower() not in _TRACK_PARAMS]
        query = urlencode(sorted(q))
    out = urlunparse((scheme, netloc, path, p.params, query, ""))
    return out.rstrip("/") if not query else out

def _url_key(url: str) -> str:
    """Scheme- and www-insensitive identity used for de-duplication."""
    p = urlparse(url)
    host = p.netloc.lower().removeprefix("www.")
    path = p.path.rstrip("/") or "/"
    return f"{host}{path}" + (f"?{p.query}" if p.query else "")

def _doc_key(url: str) -> str | None:
    path = urlparse(url).path.lower()
    if not re.search(r"\.(pdf|docx)$", path):
        return None
    return re.sub(r"^\d{10,14}[-_]", "", os.path.basename(path))

def _discover_links(html: str, base_url: str, allowed_hosts: set, bare: str, deep: bool) -> list[str]:
    base_tag = _tags(html[:50_000], "base")
    if base_tag and base_tag[0].get("href"):
        base_url = urljoin(base_url, base_tag[0]["href"])
    out: list[str] = []
    for a in _tags(html, "a") + _tags(html, "area"):
        href = a.get("href", "").strip()
        if not href or "nofollow" in a.get("rel", "").lower().split():
            continue
        out.append(href)
    if deep:
        for pat in (
            r'(?:data-href|data-url|data-link)=["\']([^"\']+)["\']',
            r'<iframe[^>]+src=["\']([^"\']+)["\']',
            r'(?:location\.href|window\.location(?:\.href)?)\s*=\s*["\']([^"\']+)["\']',
            r'window\.open\(\s*["\']([^"\']+)["\']',
        ):
            out.extend(re.findall(pat, html, re.I))
    links: list[str] = []
    for raw in out:
        raw = html_lib.unescape(raw.strip())
        if raw.startswith(("javascript:", "mailto:", "tel:", "data:", "#")):
            continue
        link = urljoin(base_url, raw).split("#")[0]
        if link.startswith("http") and _same_site(urlparse(link).netloc, allowed_hosts, bare, deep):
            links.append(link)
    return list(dict.fromkeys(links))

_SOFT404_RE = re.compile(r"\b(404\s*(error|not\s*found)|page\s+not\s+found|page\s+(you\s+requested\s+)?(could\s+not|cannot|can't)\s+be\s+found|"
                         r"web\s+server\s+is\s+down|access\s+denied|just\s+a\s+moment|enable\s+javascript\s+and\s+cookies|attention\s+required)\b", re.I)
_PII_RE = re.compile(r"(biodata|ssn|passport|tax[_-]?id|credit[_-]?card|private[_-]?key|payroll|salary[_-]?slip|employee[_-]?records?|student[_-]?records?)", re.I)

def _is_junk_content(title: str, md: str, url: str) -> bool:
    if not md or len(md.strip()) < 30:
        return True
    if _PII_RE.search(url) or _PII_RE.search(title):
        return True
    if len(md) < 1200 and _SOFT404_RE.search(f"{title} {md[:300]}"):
        return True
    if len(md) > 100:
        alpha = sum(1 for ch in md if ch.isalpha())
        if alpha / len(md) < 0.30:
            return True
    return False

_LOW_PRIO_RE = re.compile(r"(\?|/(news|blog|gallery|tag|tags|category|author|page|archive|events?)/|/\d{4}/\d{2}/)", re.I)
_SPA_RE = re.compile(r'id=["\'](root|app|__next|__nuxt|svelte)["\']|ng-version=|data-reactroot|__NEXT_DATA__|window\.__INITIAL_STATE__', re.I)


# ---------------------------------------------------------------------------------------------
# Near-duplicate detection
# ---------------------------------------------------------------------------------------------

NEAR_DUP_BITS = 5   # 64-bit SimHash distance; a one-word edit in a 150-word page is ~4 bits

def simhash(text: str, bits: int = 64) -> int:
    words = re.findall(r"\w+", text.lower())
    shingles = Counter(" ".join(words[i:i + 3]) for i in range(max(1, len(words) - 2)))
    v = [0] * bits
    for sh, w in shingles.items():
        h = int.from_bytes(hashlib.blake2b(sh.encode(), digest_size=8).digest(), "big")
        for i in range(bits):
            v[i] += w if (h >> i) & 1 else -w
    return sum(1 << i for i in range(bits) if v[i] > 0)

def _hamming(a: int, b: int) -> int:
    return bin(a ^ b).count("1")

def content_hash(text: str) -> str:
    return hashlib.sha1(re.sub(r"\s+", " ", text).strip().lower().encode()).hexdigest()


# ---------------------------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------------------------

class _Throttle:
    """Spaces out request *starts* across all workers; backs off when the server pushes back."""

    def __init__(self, interval: float):
        self.base = interval
        self.interval = interval
        self._next = 0.0
        self._lock = asyncio.Lock()

    async def wait(self):
        async with self._lock:
            now = time.monotonic()
            if self._next > now:
                await asyncio.sleep(self._next - now)
                now = self._next
            self._next = now + self.interval

    def slow_down(self):
        self.interval = min(max(self.interval * 2, 0.5), 10.0)

    def recover(self):
        if self.interval > self.base:
            self.interval = max(self.base, self.interval * 0.9)


@dataclass
class _Resp:
    status: int
    url: str
    headers: httpx.Headers
    content: bytes
    truncated: bool = False


async def _get(c: httpx.AsyncClient, url: str, throttle: _Throttle, max_bytes: int, retries: int = 2) -> _Resp:
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        await throttle.wait()
        try:
            async with c.stream("GET", url) as r:
                buf, trunc = bytearray(), False
                if r.status_code < 400:
                    async for chunk in r.aiter_bytes():
                        buf += chunk
                        if len(buf) > max_bytes:
                            trunc = True
                            break
                resp = _Resp(r.status_code, str(r.url), r.headers, bytes(buf), trunc)
        except UnsafeURL:
            raise
        except (httpx.TimeoutException, httpx.TransportError) as e:
            last_exc = e
            if attempt < retries:
                await asyncio.sleep(1.5 * (attempt + 1))
                continue
            raise
        if resp.status in (429, 500, 502, 503, 504) and attempt < retries:
            if resp.status == 429:
                throttle.slow_down()
            ra = resp.headers.get("retry-after", "")
            wait = float(ra) if ra.strip().isdigit() else 2.0 * (attempt + 1)
            await asyncio.sleep(min(wait, 30.0))
            continue
        throttle.recover()
        return resp
    raise last_exc or RuntimeError("fetch failed")

_META_CHARSET = re.compile(rb"""<meta[^>]+charset=["']?([\w-]+)""", re.I)

def _decode(resp: _Resp) -> str:
    ct = resp.headers.get("content-type", "")
    m = re.search(r"charset=([\w-]+)", ct, re.I)
    enc = m.group(1) if m else None
    if not enc:
        mm = _META_CHARSET.search(resp.content[:4096])
        enc = mm.group(1).decode("ascii", "ignore") if mm else "utf-8"
    try:
        return resp.content.decode(enc, errors="replace")
    except LookupError:
        return resp.content.decode("utf-8", errors="replace")


class _JSRenderer:
    """One headless Chromium per crawl, reused for every page that needs JavaScript."""

    def __init__(self):
        self._pw = None
        self._browser = None
        self._ctx = None
        self.failed = False
        self._lock = asyncio.Lock()

    @staticmethod
    def available() -> bool:
        try:
            import playwright.async_api  # noqa: F401
            return True
        except Exception:
            return False

    async def render(self, url: str) -> str:
        async with self._lock:
            if self._ctx is None:
                from playwright.async_api import async_playwright
                self._pw = await async_playwright().start()
                self._browser = await self._pw.chromium.launch()
                self._ctx = await self._browser.new_context(user_agent=UA)

                async def _route(route):
                    req = route.request
                    if req.resource_type in ("image", "media", "font"):
                        return await route.abort()
                    try:
                        await check_url_allowed(req.url)
                    except UnsafeURL:
                        return await route.abort()
                    return await route.continue_()

                await self._ctx.route("**/*", _route)
        page = await self._ctx.new_page()
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            try:
                await page.wait_for_load_state("networkidle", timeout=8000)
            except Exception:
                pass
            return await page.content()
        finally:
            await page.close()

    async def close(self):
        for obj, meth in ((self._ctx, "close"), (self._browser, "close"), (self._pw, "stop")):
            if obj is not None:
                try:
                    await getattr(obj, meth)()
                except Exception:
                    pass


async def render_js(url: str) -> str:
    """Backward-compatible single-shot renderer."""
    r = _JSRenderer()
    try:
        return await r.render(url)
    finally:
        await r.close()


# ---------------------------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------------------------

async def _seed_discovery(c: httpx.AsyncClient, origin: str, allowed_hosts: set, bare: str, robots_text: str,
                          deep: bool, unlimited: bool = False) -> list[str]:
    seeds: list[str] = []
    sitemaps = [origin + "/sitemap.xml", origin + "/sitemap_index.xml"]
    if deep:
        sitemaps += [origin + "/wp-sitemap.xml", origin + "/sitemap.xml.gz"]
    for line in robots_text.splitlines():
        if line.lower().startswith("sitemap:"):
            sm = line.split(":", 1)[1].strip()
            if _same_site(urlparse(sm).netloc, allowed_hosts, bare, True):
                sitemaps.insert(0, sm)
    seen_sm, sm_queue = set(), deque(dict.fromkeys(sitemaps))
    sm_cap = None if (deep and unlimited) else (25 if deep else 6)
    while sm_queue and (sm_cap is None or len(seen_sm) < sm_cap):
        sm_url = sm_queue.popleft()
        if sm_url in seen_sm:
            continue
        seen_sm.add(sm_url)
        try:
            r = await c.get(sm_url)
            if r.status_code != 200:
                continue
            body = r.content
            if sm_url.endswith(".gz") or body[:2] == b"\x1f\x8b":
                try:
                    body = gzip.decompress(body)
                except Exception:
                    continue
            text = body.decode("utf-8", errors="replace")
            is_index = "<sitemapindex" in text[:2000].lower()
            entries = re.findall(r"<(?:\w+:)?url>(.*?)</(?:\w+:)?url>", text, re.I | re.S) if not is_index else []
            if entries:
                dated = []
                for e in entries:
                    lm = re.search(r"<(?:\w+:)?loc>\s*(.*?)\s*</(?:\w+:)?loc>", e, re.I | re.S)
                    if not lm:
                        continue
                    mod = re.search(r"<(?:\w+:)?lastmod>\s*(.*?)\s*</", e, re.I | re.S)
                    pr = re.search(r"<(?:\w+:)?priority>\s*([\d.]+)\s*</", e, re.I | re.S)
                    dated.append((html_lib.unescape(lm.group(1).strip()), float(pr.group(1)) if pr else 0.5, mod.group(1) if mod else ""))
                # Highest priority, then most recently modified first.
                dated.sort(key=lambda x: (x[1], x[2]), reverse=True)
                for loc, _, _ in dated:
                    if _same_site(urlparse(loc).netloc, allowed_hosts, bare, deep):
                        seeds.append(loc)
            else:
                for loc in re.findall(r"<(?:\w+:)?loc>\s*(.*?)\s*</(?:\w+:)?loc>", text, re.I | re.S):
                    loc = html_lib.unescape(loc.strip())
                    if not _same_site(urlparse(loc).netloc, allowed_hosts, bare, True):
                        continue
                    if is_index or re.search(r"\.xml(\.gz)?$", loc, re.I):
                        sm_queue.append(loc)
                    else:
                        seeds.append(loc)
        except UnsafeURL:
            continue
        except Exception:
            continue
    if deep:
        for feed in ("/feed", "/rss.xml", "/atom.xml", "/feed.xml", "/index.xml"):
            try:
                r = await c.get(origin + feed)
                if r.status_code == 200 and ("<rss" in r.text.lower() or "<feed" in r.text.lower()):
                    for loc in re.findall(r"<link[^>]*>([^<]+)</link>|<link[^>]+href=[\"']([^\"']+)[\"']", r.text, re.I):
                        u = html_lib.unescape((loc[0] or loc[1]).strip())
                        if u.startswith("http") and _same_site(urlparse(u).netloc, allowed_hosts, bare, deep):
                            seeds.append(u)
            except Exception:
                continue
    return list(dict.fromkeys(seeds))


# ---------------------------------------------------------------------------------------------
# Crawl
# ---------------------------------------------------------------------------------------------

async def crawl(start: str, max_pages: int = 40, on_progress=None, deep: bool = False, stop_check=None,
                stats: CrawlStats | None = None, concurrency: int | None = None) -> list[Page]:
    """Crawl the site at `start`. `max_pages <= 0` disables the page cap. Returns Page records
    (each also unpacks as (url, title, text)). Pass a CrawlStats to receive a crawl report."""
    t0 = time.monotonic()
    stats = stats if stats is not None else CrawlStats()
    await check_url_allowed(start)
    u0 = urlparse(start)
    host = u0.netloc
    bare = host.lower().removeprefix("www.")
    allowed_hosts = {host, bare, "www." + bare}
    origin = f"{u0.scheme}://{host}"
    unlimited = max_pages <= 0
    skip_re = SKIP_STATIC if deep else SKIP_STD
    workers_n = concurrency or int(os.getenv("CRAWL_CONCURRENCY", "4"))
    workers_n = max(1, min(workers_n, 16))

    pages: list[Page] = []
    seen: set[str] = set()          # URL keys already queued/fetched
    indexed_keys: set[str] = set()  # URL keys we stored a page for
    seen_docs: set[str] = set()
    hashes: set[str] = set()
    sims: list[int] = []
    query_variants: Counter = Counter()
    hi_q: deque = deque()
    lo_q: deque = deque()
    in_flight = 0
    renderer = _JSRenderer()
    js_ok = _JSRenderer.available() and os.getenv("USE_PLAYWRIGHT", "auto").lower() not in ("0", "false", "no", "off")
    js_forced = os.getenv("USE_PLAYWRIGHT", "").lower() in ("1", "true", "yes", "on")

    limits = httpx.Limits(max_connections=workers_n * 2, max_keepalive_connections=workers_n)
    async with httpx.AsyncClient(follow_redirects=True, max_redirects=8, timeout=httpx.Timeout(25 if deep else 20, connect=10),
                                 headers={"User-Agent": UA, "Accept": "text/html,application/xhtml+xml,application/pdf;q=0.9,*/*;q=0.8",
                                          "Accept-Language": "en;q=0.9,*;q=0.5"},
                                 limits=limits, event_hooks={"request": [_guard_request]}) as c:
        rp = RobotFileParser()
        robots_text = ""
        try:
            r = await c.get(origin + "/robots.txt")
            if r.status_code == 200 and "html" not in r.headers.get("content-type", ""):
                robots_text = r.text
            rp.parse(robots_text.splitlines())
        except Exception:
            rp.parse([])
        crawl_delay = 0.0
        try:
            crawl_delay = float(rp.crawl_delay(UA) or 0)
        except Exception:
            crawl_delay = 0.0
        throttle = _Throttle(min(max(crawl_delay, 0.05 if deep else 0.15), 10.0))

        def enqueue(url: str, depth: int, priority_hint: bool = False):
            url = _clean_url(url, start)
            if not url.startswith("http") or skip_re.search(url) or _TRAP_RE.search(url):
                return
            key = _url_key(url)
            if key in seen:
                return
            p = urlparse(url)
            if p.query:
                pk = _url_key(urlunparse((p.scheme, p.netloc, p.path, "", "", "")))
                if query_variants[pk] >= _MAX_QUERY_VARIANTS_PER_PATH:
                    return
                query_variants[pk] += 1
            seen.add(key)
            low = deep and not priority_hint and _LOW_PRIO_RE.search(url)
            (lo_q if low else hi_q).append((url, depth))

        enqueue(start, 0, priority_hint=True)
        try:
            seeds = await _seed_discovery(c, origin, allowed_hosts, bare, robots_text, deep, unlimited=unlimited)
        except Exception:
            seeds = []
        for s_url in seeds:
            enqueue(s_url, 1)

        def done() -> bool:
            if stop_check and stop_check():
                stats.stopped = True
                return True
            if not unlimited and len(pages) >= max_pages:
                stats.hit_limit = True
                return True
            return False

        async def process(url: str, depth: int):
            if not rp.can_fetch(UA, url):
                stats.skipped_robots += 1
                return
            dkey = _doc_key(url)
            if dkey:
                if dkey in seen_docs:
                    stats.duplicates += 1
                    return
                seen_docs.add(dkey)
            is_doc_url = bool(DOC_EXT.search(url))
            try:
                resp = await _get(c, url, throttle, DOC_MAX_BYTES if is_doc_url else HTML_MAX_BYTES)
            except UnsafeURL:
                stats.skipped_unsafe += 1
                return
            except Exception as e:
                stats.error(type(e).__name__)
                return
            stats.fetched += 1
            if resp.status >= 400:
                stats.error(resp.status)
                return
            final_url = _clean_url(resp.url, url)
            final_key = _url_key(final_url)
            if final_key != _url_key(url):
                if final_key in indexed_keys:
                    stats.duplicates += 1
                    return
                seen.add(final_key)
                if not _same_site(urlparse(final_url).netloc, allowed_hosts, bare, deep):
                    return
            ctype = resp.headers.get("content-type", "").lower()
            html, rendered = "", False
            info = {"description": "", "lang": "", "published": "", "noindex": False, "nofollow": False, "canonical": ""}
            if "pdf" in ctype or final_url.lower().endswith(".pdf"):
                if not deep or resp.truncated:
                    return
                title, md = extract_pdf(resp.content, final_url, max_pages=300 if unlimited else 60)
                ctype = "application/pdf"
            elif "officedocument.wordprocessingml" in ctype or final_url.lower().endswith(".docx"):
                if not deep or resp.truncated:
                    return
                title, md = extract_docx(resp.content, final_url)
                ctype = "application/docx"
            elif any(t in ctype for t in ("text/plain", "text/markdown", "text/csv", "application/json")) and "html" not in ctype:
                if not deep:
                    return
                title = _pretty_filename(final_url)
                md = _decode(resp)[:200_000].strip()
            elif "html" in ctype or not ctype:
                html = _decode(resp)
                info = extract_page(html, final_url, deep=deep, unlimited=unlimited, headers=resp.headers)
                title, md = info["title"], info["text"]
                visible = len(md)
                if js_ok and not renderer.failed and visible < 200 and (js_forced or deep or _SPA_RE.search(html[:300_000])):
                    try:
                        html = await renderer.render(final_url)
                        info = extract_page(html, final_url, deep=deep, unlimited=unlimited, headers=resp.headers)
                        title, md = info["title"], info["text"]
                        rendered = True
                        stats.js_rendered += 1
                    except Exception:
                        renderer.failed = True   # browser not installed / crashed: stop trying for this crawl
                ctype = "text/html"
            else:
                return

            # Follow links first: a noindex or duplicate page can still lead to good pages.
            if html and not info["nofollow"]:
                for link in _discover_links(html, final_url, allowed_hosts, bare, deep):
                    enqueue(link, depth + 1)

            if info["noindex"]:
                stats.skipped_noindex += 1
                return
            page_url = final_url
            canon = info.get("canonical")
            if canon:
                canon_abs = _clean_url(urljoin(final_url, canon), final_url)
                cp, fp = urlparse(canon_abs), urlparse(final_url)
                if _same_site(cp.netloc, allowed_hosts, bare, deep):
                    if cp.path.rstrip("/").lower() == fp.path.rstrip("/").lower():
                        page_url = canon_abs          # canonical strips query noise -> use it as identity
                    else:
                        enqueue(canon_abs, depth)
            pkey = _url_key(page_url)
            if pkey in indexed_keys:
                stats.duplicates += 1
                return
            if _is_junk_content(title, md, page_url):
                stats.skipped_junk += 1
                return
            h = content_hash(md)
            if h in hashes:
                stats.duplicates += 1
                return
            if len(md) >= 500:
                sh = simhash(md)
                if any(_hamming(sh, o) <= NEAR_DUP_BITS for o in sims):
                    stats.near_duplicates += 1
                    return
                sims.append(sh)
            if not unlimited and len(pages) >= max_pages:
                return
            hashes.add(h)
            indexed_keys.add(pkey)
            pages.append(Page(
                url=page_url, title=(title or page_url)[:300], text=md, description=info.get("description", ""),
                lang=info.get("lang", ""), published=info.get("published", ""), content_type=ctype,
                status=resp.status, depth=depth, content_hash=h, fetched_at=time.time(), js_rendered=rendered,
            ))
            stats.indexed = len(pages)
            if on_progress:
                try:
                    on_progress(len(pages))
                except Exception:
                    pass

        async def worker():
            nonlocal in_flight
            while True:
                if done():
                    return
                if not hi_q and not lo_q:
                    if in_flight == 0:
                        return
                    await asyncio.sleep(0.05)
                    continue
                # Don't over-fetch near the page cap: in-flight pages will most likely fill it.
                if not unlimited and in_flight and len(pages) + in_flight >= max_pages:
                    await asyncio.sleep(0.05)
                    continue
                url, depth = hi_q.popleft() if hi_q else lo_q.popleft()
                in_flight += 1
                try:
                    await process(url, depth)
                except Exception as e:  # never let one page kill the crawl
                    stats.error(type(e).__name__)
                finally:
                    in_flight -= 1

        try:
            await asyncio.gather(*(worker() for _ in range(workers_n)))
        finally:
            await renderer.close()
    stats.indexed = len(pages)
    stats.elapsed_s = round(time.monotonic() - t0, 2)
    return pages
