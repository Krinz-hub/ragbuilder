import asyncio, hashlib, json, math, os, re, sqlite3
import pytest
from ragbuilder import crawler, store


@pytest.fixture(autouse=True)
def no_embeddings(monkeypatch):
    monkeypatch.setenv("EMBED_MODEL", "")


class FakeEmbedder:
    """Deterministic bag-of-words embeddings; counts how many texts were embedded."""
    def __init__(self):
        self.calls = 0

    async def __call__(self, texts, model=None):
        self.calls += len(texts)
        out = []
        for t in texts:
            v = [0.0] * 64
            for w in re.findall(r"\w+", t.lower()):
                v[int(hashlib.md5(w.encode()).hexdigest(), 16) % 64] += 1.0
            out.append(v)
        return out


def run(coro):
    return asyncio.run(coro)


def make_bot(url="https://acme.test/", bot_id="b1"):
    store.create_bot(bot_id, url, 40, "Acme")
    return bot_id


PAGES = [
    crawler.Page(url="https://acme.test/", title="Home", text="# Welcome\nAcme Tours runs guided treks in Nepal with licensed guides."),
    crawler.Page(url="https://acme.test/pricing", title="Pricing",
                 text="# Pricing\n### Everest Base Camp\n14 days USD 1,450 per person\n### Langtang Valley\n9 days USD 780 per person\n"
                      "Prices include permits, guide and porter."),
    crawler.Page(url="https://acme.test/contact", title="Contact",
                 text="# Contact us\nOur office is on Thamel Marg 12 in Kathmandu. Call +977-1-5550123 or email hello@acme.test."),
]


def test_schema_and_fts(rags_dir):
    bid = make_bot()
    with store.conn(bid) as c:
        tables = {r[0] for r in c.execute("select name from sqlite_master")}
        assert {"bots", "pages", "chunks", "chunks_fts", "crawl_runs", "questions", "leads"} <= tables
        assert c.execute("pragma user_version").fetchone()[0] == store.SCHEMA_VERSION
    assert store._fts(bid)


def test_index_and_search(rags_dir):
    bid = make_bot()
    st = run(store.index_pages(bid, PAGES))
    assert st["pages_new"] == 3 and st["chunks_total"] >= 3
    res = run(store.search(bid, "how much does the Langtang trek cost?"))
    assert res and res[0]["url"] == "https://acme.test/pricing" and "780" in res[0]["text"]
    res = run(store.search(bid, "where is your office"))
    assert res[0]["url"] == "https://acme.test/contact"
    assert run(store.search(bid, "zxqvbnm987654impossibletoken")) == []
    # tiny sibling sections were merged into one chunk with headings kept inline
    with store.conn(bid) as c:
        pricing_chunks = [r["text"] for r in c.execute("select text from chunks where url='https://acme.test/pricing'")]
    assert len(pricing_chunks) == 1 and "**Langtang Valley**" in pricing_chunks[0]


def test_incremental_reindex_reuses_embeddings(rags_dir, monkeypatch):
    fake = FakeEmbedder()
    monkeypatch.setattr(store, "embed", fake)
    async def model():
        return "fake-embed"
    monkeypatch.setattr(store, "resolve_embed_model", model)
    bid = make_bot()
    st1 = run(store.index_pages(bid, PAGES))
    first = fake.calls
    assert st1["chunks_embedded"] == first > 0

    # Same content again: nothing re-chunked, nothing embedded.
    st2 = run(store.index_pages(bid, PAGES))
    assert st2["pages_unchanged"] == 3 and st2["pages_changed"] == 0 and fake.calls == first

    # Change one page, drop another.
    changed = [PAGES[0], crawler.Page(url=PAGES[1].url, title="Pricing", text=PAGES[1].text + "\nGroup discounts available for six or more.")]
    st3 = run(store.index_pages(bid, changed))
    assert st3["pages_changed"] == 1 and st3["pages_unchanged"] == 1 and st3["pages_removed"] == 1
    assert fake.calls - first == st3["chunks_embedded"] <= 2
    with store.conn(bid) as c:
        assert c.execute("select count(*) from pages").fetchone()[0] == 2
        assert c.execute("select count(*) from chunks where url like '%contact%'").fetchone()[0] == 0
        n_chunks = c.execute("select count(*) from chunks").fetchone()[0]
        assert n_chunks > 0
        c.execute("insert into chunks_fts(chunks_fts, rank) values('integrity-check', 1)")   # raises if triggers let FTS drift
        emb = c.execute("select emb, emb_dim, emb_model from chunks limit 1").fetchone()
        assert isinstance(emb[0], bytes) and emb[1] == 64 and emb[2] == "fake-embed"

    # Dense retrieval works through the vector cache.
    res = run(store.search(bid, "group discounts"))
    assert res and "Group discounts" in res[0]["text"]


def test_stopped_crawl_does_not_prune(rags_dir):
    bid = make_bot()
    run(store.index_pages(bid, PAGES))
    st = run(store.index_pages(bid, PAGES[:1], prune=False))
    assert st["pages_removed"] == 0
    assert len(store.list_pages(bid)) == 3


def test_manual_docs_survive_recrawl(rags_dir):
    bid = make_bot()
    run(store.index_pages(bid, PAGES))
    run(store.add_manual_doc(bid, "Do you offer helicopter returns?", "Yes, from Lukla for USD 600 per seat."))
    run(store.index_pages(bid, PAGES[:2]))
    res = run(store.search(bid, "helicopter return"))
    assert res[0]["is_manual"] == 1
    assert len(store.list_manual_docs(bid)) == 1


def test_conversations_and_analytics(rags_dir):
    bid = make_bot()
    q1 = store.log_question(bid, "Price?", True, answer="USD 780", sources=[{"title": "Pricing", "url": "u"}], session_id="s1", latency_ms=900)
    store.log_question(bid, "Office?", False, answer="Not sure", session_id="s1", latency_ms=1100)
    store.log_question(bid, "Price?", True, answer="USD 780", session_id="s2")
    store.record_feedback(q1, 1, bot_id=bid)
    store.add_lead(bid, "Ana", "ana@example.com", "Call me", session_id="s1", page_url="https://acme.test/")
    conv = store.list_conversations(bid)
    s1 = next(c for c in conv if c["sid"] == "s1")
    assert s1["messages"] == 2 and s1["unanswered"] == 1 and s1["turns"][0]["sources"][0]["title"] == "Pricing"
    an = store.get_analytics(bid)
    assert an["sessions"] == 2 and an["helpful_count"] == 1 and an["avg_latency_ms"] == 1000
    assert an["top_questions"][0] == {"question": "price?", "count": 2}
    assert store.list_leads(bid)[0]["page_url"] == "https://acme.test/"


def test_crawl_runs(rags_dir):
    bid = make_bot()
    rid = store.start_crawl_run(bid, "standard", 40)
    store.finish_crawl_run(bid, rid, "done", {"fetched": 5}, {"pages_indexed": 3, "pages_new": 3})
    runs = store.list_crawl_runs(bid)
    assert runs[0]["status"] == "done" and runs[0]["stats"]["fetched"] == 5
    assert store.get_bot(bid)["last_crawl"]["pages_new"] == 3


V1_SCHEMA = """
create table bots(id text primary key, url text, status text, pages int default 0, max_pages int default 40, deep int default 0,
  error text, name text default '', greeting text default 'Hi! How can I help?', system_prompt text default '', color text default '#1b7a6e',
  starters text default '[]', allowed_origins text default '', contact_info text default '', refresh_hours int default 0,
  last_crawled_at real default 0, created_at real default 0);
create table chunks(id integer primary key autoincrement, bot_id text, url text, title text, heading text, text text, emb text, is_manual int default 0);
create index ix_bot on chunks(bot_id);
create table questions(id integer primary key autoincrement, bot_id text, q text, answered int, feedback int default 0, created_at real default 0);
create table leads(id integer primary key autoincrement, bot_id text, name text, email text, message text, created_at real default 0);
"""


def test_migrates_v1_database(rags_dir):
    path = os.path.join(str(rags_dir), "old.test.db")
    with sqlite3.connect(path) as c:
        c.executescript(V1_SCHEMA)
        c.execute("insert into bots(id,url,status,name) values('old1','https://old.test/','ready','Old')")
        c.execute("insert into chunks(bot_id,url,title,heading,text,emb) values('old1','https://old.test/a','A','Intro','Yak cheese is made in Langtang.', ?)",
                  (json.dumps([0.1, 0.2, 0.3]),))
        c.execute("insert into chunks(bot_id,url,title,heading,text,is_manual) values('old1','','Custom FAQ','Hours?','Open 9 to 5.',1)")
        c.execute("insert into questions(bot_id,q,answered) values('old1','hi',1)")
    bot = store.get_bot("old1")
    assert bot and bot["page_count"] == 1 and bot["chunks"] == 2
    res = run(store.search("old1", "yak cheese"))
    assert res and res[0]["text"].startswith("Yak cheese")
    assert store.decode_vec(json.dumps([3, 4]))[0] == pytest.approx(0.6)        # legacy JSON embeddings still readable
    # first v2 crawl replaces legacy chunks but keeps manual FAQs
    run(store.index_pages("old1", [crawler.Page(url="https://old.test/a", title="A", text="# Intro\nYak cheese is made in Langtang.")]))
    with sqlite3.connect(path) as c:
        assert c.execute("select count(*) from chunks where is_manual=1").fetchone()[0] == 1
        assert c.execute("select count(*) from chunks where page_id is null and is_manual=0").fetchone()[0] == 0
    assert store.get_analytics("old1")["total_questions"] == 1


def test_chunk_sections_heading_path():
    md = "# Guide\nIntro text that is long enough to stand alone as a chunk of content here.\n" + "x " * 200 + \
         "\n## Fitness\n" + "Train for eight weeks with hikes and stairs. " * 10 + "\n```\n# not a heading\n```"
    chunks = store.chunk_sections(md)
    assert chunks[0]["section"] == "Guide"
    assert any(c["section"] == "Guide › Fitness" for c in chunks)
    assert all(c["heading"] != "not a heading" for c in chunks)
    assert store.chunk_markdown(md)[0][0] == "Guide"


def test_end_to_end_crawl_into_db(rags_dir, site):
    bid = make_bot(site.base + "/")
    stats = crawler.CrawlStats()
    pages = run(crawler.crawl(site.base + "/", 50, stats=stats))
    st = run(store.index_pages(bid, pages))
    assert st["pages_new"] == len(pages) >= 6
    res = run(store.search(bid, "Do I need a permit for Everest?"))
    assert any("Sagarmatha" in r["text"] for r in res)
    res = run(store.search(bid, "what should I pack, sleeping bag?"))
    assert res[0]["url"].endswith("/docs.html")
    # Boilerplate (footer contact block) is stored once, not once per page.
    with store.conn(bid) as c:
        n = c.execute("select count(*) from chunks where text like '%Phone: +977-1-5550123%' and heading='Contact Links'").fetchone()[0]
    assert n == 1
    store.save_crawled_pages(bid)
    lines = open(store.pages_file_for(bid), encoding="utf-8").read().splitlines()
    assert len(lines) == len(pages) and json.loads(lines[0])["text"]
