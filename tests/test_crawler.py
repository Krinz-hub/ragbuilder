import asyncio
import pytest
from ragbuilder import crawler


def crawl(base, **kw):
    stats = crawler.CrawlStats()
    pages = asyncio.run(crawler.crawl(base + "/", kw.pop("max_pages", 50), stats=stats, **kw))
    return {p.url.replace(base, "") or "/": p for p in pages}, stats


def test_standard_crawl_quality(site):
    pages, st = crawl(site.base)
    urls = set(pages)
    assert {"/", "/about.html", "/pricing.html", "/docs.html", "/hidden-gem.html"} <= urls
    # robots.txt, noindex, soft-404, 404, duplicates, near-duplicates, trap URLs
    assert "/private/secret.html" not in urls and site.private_hits == 0
    assert "/noindex.html" not in urls and st.skipped_noindex == 1
    assert "/soft404.html" not in urls and st.skipped_junk >= 1
    assert st.errors.get("404") == 1
    assert "/about-copy.html" not in urls and "/near-dup.html" not in urls
    assert st.duplicates >= 1 and st.near_duplicates == 1
    assert not any(u.startswith(("/cart", "/wp-admin")) for u in urls)
    # tracking params stripped / canonical used: only one About page
    assert sum(1 for u in urls if u.startswith("/about")) == 1
    # standard mode does not parse documents
    assert "/brochure.docx" not in urls


def test_extraction_details(site):
    pages, _ = crawl(site.base)
    home = pages["/"]
    assert home.lang == "en"
    assert "guided treks" in home.description.lower()
    assert "Q: Do I need a permit for Everest Base Camp?" in home.text       # FAQPage JSON-LD
    assert "Thamel Marg 12" in home.text                                       # address JSON-LD
    assert "Phone: +977-1-5550123" in home.text                                # tel: link from footer
    assert "cookies" not in home.text.lower()                                  # cookie banner removed
    pricing = pages["/pricing.html"].text
    assert "### Everest Base Camp" in pricing and "USD 1,450 per person" in pricing
    assert "Home About Pricing" not in pricing                                 # nav stripped
    docs = pages["/docs.html"].text
    assert "Sleeping bag rated to -10C" in docs                                # table kept
    assert pages["/"].content_hash and pages["/"].fetched_at > 0


def test_deep_crawl_reads_docx(site):
    pages, _ = crawl(site.base, deep=True)
    doc = pages["/brochure.docx"]
    assert doc.title == "Acme Brochure"
    assert "# Brochure 2027" in doc.text and "- Deposit of 20 percent" in doc.text


def test_page_cap_and_stop(site):
    pages, st = crawl(site.base, max_pages=2)
    assert len(pages) == 2 and st.hit_limit
    pages, st = crawl(site.base, stop_check=lambda: True)
    assert pages == {} and st.stopped


def test_backward_compatible_tuple_unpacking(site):
    pages, _ = crawl(site.base, max_pages=1)
    url, title, text = next(iter(pages.values()))
    assert url.startswith("http") and title and text


@pytest.mark.parametrize("url", [
    "http://169.254.169.254/latest/meta-data/",
    "http://metadata.google.internal/computeMetadata/v1/",
    "http://[fe80::1]/",
    "file:///etc/passwd",
    "ftp://example.com/",
])
def test_ssrf_guard_always_blocks(url):
    with pytest.raises(crawler.UnsafeURL):
        asyncio.run(crawler.check_url_allowed(url))


def test_ssrf_guard_private_opt_in(monkeypatch):
    asyncio.run(crawler.check_url_allowed("http://127.0.0.1:8000/"))   # local tool: allowed by default
    monkeypatch.setenv("BLOCK_PRIVATE_URLS", "1")
    for u in ("http://127.0.0.1/", "http://10.0.0.5/", "http://192.168.1.1/", "http://localhost/"):
        with pytest.raises(crawler.UnsafeURL):
            asyncio.run(crawler.check_url_allowed(u))


def test_url_normalisation():
    c = crawler._clean_url
    assert c("HTTPS://Example.com:443/a//b/?utm_source=x&b=2&a=1#frag", "") == "https://example.com/a/b/?a=1&b=2"
    assert c("http://example.com/x/", "") == "http://example.com/x"
    assert crawler._url_key("https://www.example.com/x/") == crawler._url_key("http://example.com/x")


def test_simhash_near_duplicate():
    a = " ".join(f"word{i}" for i in range(200))
    b = a.replace("word100", "changed")
    c = " ".join(f"other{i}" for i in range(200))
    assert crawler._hamming(crawler.simhash(a), crawler.simhash(b)) <= crawler.NEAR_DUP_BITS
    assert crawler._hamming(crawler.simhash(a), crawler.simhash(c)) > 20


def test_noindex_header_and_meta():
    sig = crawler._page_signals('<html><head><meta content="noindex,nofollow" name="robots"></head></html>')
    assert sig["noindex"] and sig["nofollow"]
    import httpx
    sig = crawler._page_signals("<html></html>", httpx.Headers({"X-Robots-Tag": "noindex"}))
    assert sig["noindex"] and not sig["nofollow"]


def test_js_rendering_for_single_page_apps(site, monkeypatch):
    if not crawler._JSRenderer.available():
        pytest.skip("playwright not installed")

    def spa_page(mode):
        monkeypatch.setenv("USE_PLAYWRIGHT", mode)
        stats = crawler.CrawlStats()
        got = asyncio.run(crawler.crawl(site.base + "/spa.html", 20, stats=stats))
        return next((p for p in got if p.url.endswith("/spa.html")), None), stats

    page, stats = spa_page("0")
    assert page is None and stats.js_rendered == 0         # disabled: the empty app shell is rejected
    page, stats = spa_page("auto")
    if stats.js_rendered == 0:
        pytest.skip("chromium could not launch in this environment")
    assert page and page.js_rendered and "USD 50" in page.text
