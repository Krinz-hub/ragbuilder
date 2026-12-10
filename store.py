"""Stage C+D: chunking, SQLite storage, hybrid (BM25 + optional embeddings) retrieval."""
import os, re, json, math, sqlite3, httpx
from collections import Counter

DB = os.getenv("DB_PATH", "rag.db")
def conn():
    c = sqlite3.connect(DB); c.row_factory = sqlite3.Row; return c

def init():
    with conn() as c:
        c.executescript("""
        create table if not exists bots(id text primary key, url text, status text, pages int default 0, max_pages int default 40, error text);
        create table if not exists chunks(id integer primary key autoincrement, bot_id text, url text,
            title text, heading text, text text, emb text);
        create index if not exists ix_bot on chunks(bot_id);
        create table if not exists questions(id integer primary key autoincrement, bot_id text, q text, answered int);
        """)
        cols = {r[1] for r in c.execute("pragma table_info(bots)")}
        if "max_pages" not in cols:
            c.execute("alter table bots add column max_pages int default 40")

def chunk_markdown(md: str, max_chars=1400):
    """Split on headings, then size-cap. Returns [(heading, text)]."""
    out, heading, buf = [], "", []
    def flush():
        t = "\n".join(buf).strip()
        if len(t) > 40: out.append((heading, t))
        buf.clear()
    for line in md.splitlines():
        if re.match(r"#{1,4}\s", line):
            flush(); heading = line.lstrip("# ").strip(); continue
        buf.append(line)
        if sum(map(len, buf)) > max_chars: flush()
    flush(); return out

async def embed(texts):
    """Local embeddings via OpenAI-compatible /embeddings. Disabled (BM25 only) unless EMBED_MODEL is set."""
    model = os.getenv("EMBED_MODEL")
    if not model: return None
    base = os.getenv("EMBED_BASE", "http://localhost:11434/v1"); out = []
    async with httpx.AsyncClient(timeout=120, headers={"Authorization": "Bearer " + os.getenv("LLM_API_KEY", "local")}) as c:
        for i in range(0, len(texts), 32):
            r = await c.post(base + "/embeddings", json={"model": model, "input": texts[i:i+32]})
            r.raise_for_status(); out += [d["embedding"] for d in r.json()["data"]]
    return out

async def index_pages(bot_id, pages):
    rows = []
    for url, title, md in pages:
        for heading, text in chunk_markdown(md):
            rows.append((bot_id, url, title, heading, text))
    try:
        embs = await embed([f"{r[2]} > {r[3]}\n{r[4]}" for r in rows])  # contextual chunk text
    except Exception:
        embs = None  # embedding server down: fall back to keyword search
    with conn() as c:
        c.execute("delete from chunks where bot_id=?", (bot_id,))
        c.executemany("insert into chunks(bot_id,url,title,heading,text,emb) values(?,?,?,?,?,?)",
            [(*r, json.dumps(embs[i]) if embs else None) for i, r in enumerate(rows)])
    return len(rows)

STOP = set("a an the is are was were be to of in on at for and or how what when where who why do does can i you we it my your me this that with about much many".split())
tok = lambda s: [t for t in re.findall(r"\w+", s.lower()) if t not in STOP]

def _bm25(query, docs, k1=1.5, b=0.75):
    toks = [tok(d) for d in docs]; N = len(docs) or 1
    avg = sum(map(len, toks)) / N or 1
    df = Counter(t for d in toks for t in set(d)); scores = []
    for d in toks:
        tf = Counter(d); s = 0
        for q in set(tok(query)):
            if q in tf:
                idf = math.log(1 + (N - df[q] + .5) / (df[q] + .5))
                s += idf * tf[q] * (k1 + 1) / (tf[q] + k1 * (1 - b + b * len(d) / avg))
        scores.append(s)
    return scores

async def search(bot_id, query, k=5):
    with conn() as c:
        rows = [dict(r) for r in c.execute("select * from chunks where bot_id=?", (bot_id,))]
    if not rows: return []
    bm = _bm25(query, [f"{r['title']} {r['heading']} {r['text']}" for r in rows])
    ranks = {}
    for i in sorted(range(len(rows)), key=lambda i: -bm[i])[:30]:
        if bm[i] > 0: ranks[i] = ranks.get(i, 0) + 1 / (60 + len(ranks))
    if rows[0]["emb"]:
        try: q = (await embed([query]))[0]
        except Exception: q = None
    if rows[0]["emb"] and q:
        cos = lambda a, b: sum(x*y for x, y in zip(a, b)) / (math.sqrt(sum(x*x for x in a)) * math.sqrt(sum(y*y for y in b)) or 1)
        sims = [cos(q, json.loads(r["emb"])) for r in rows]
        for rank, i in enumerate(sorted(range(len(rows)), key=lambda i: -sims[i])[:30]):
            ranks[i] = ranks.get(i, 0) + 1 / (60 + rank)
    top = sorted(ranks, key=lambda i: -ranks[i])[:k]
    return [rows[i] for i in top]
