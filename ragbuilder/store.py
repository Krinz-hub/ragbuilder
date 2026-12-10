"""Stage C+D: chunking, per-website SQLite storage, hybrid retrieval, knowledge & analytics."""
from __future__ import annotations
import glob, hashlib, httpx, json, math, os, re, sqlite3, time
from collections import Counter
from urllib.parse import urlparse

PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))
_IS_REPO = os.path.isfile(os.path.join(os.path.dirname(PACKAGE_DIR), "pyproject.toml"))
BASE_DIR = os.path.dirname(PACKAGE_DIR) if _IS_REPO else os.getcwd()
RAGS_DIR = os.getenv("RAGS_DIR", os.path.join(BASE_DIR, "rags"))
_EMBED_HINTS = ("embed", "bge-", "minilm")
_BOT_FILES: dict[str, str] = {}
_MIGRATED: set[str] = set()

def _site_slug(url: str) -> str:
    host = urlparse(url).netloc.lower().removeprefix("www.").split(":")[0]
    return re.sub(r"[^a-z0-9._-]+", "_", host).strip("._") or "site"

def _ensure_schema(c: sqlite3.Connection):
    c.execute("pragma journal_mode=WAL")
    c.executescript("""
    create table if not exists bots(
        id text primary key, url text, status text, pages int default 0,
        max_pages int default 40, deep int default 0, error text,
        name text default '', greeting text default 'Hi! How can I help?',
        system_prompt text default '', color text default '#1b7a6e',
        starters text default '[]', allowed_origins text default '',
        contact_info text default '', aliases text default '', chat_model text default '',
        refresh_hours int default 0, last_crawled_at real default 0, created_at real default 0
    );
    create table if not exists chunks(
        id integer primary key autoincrement, bot_id text, url text,
        title text, heading text, text text, emb text, is_manual int default 0
    );
    create index if not exists ix_bot on chunks(bot_id);
    create table if not exists questions(
        id integer primary key autoincrement, bot_id text, q text,
        answered int, feedback int default 0, created_at real default 0
    );
    create table if not exists leads(
        id integer primary key autoincrement, bot_id text, name text,
        email text, message text, created_at real default 0
    );
    """)
    cols = {r[1] for r in c.execute("pragma table_info(bots)")}
    for col in ("aliases", "chat_model"):
        if col not in cols:
            c.execute(f"alter table bots add column {col} text default ''")

def _migrate_once(c: sqlite3.Connection, path: str):
    if path not in _MIGRATED:
        cols = {r[1] for r in c.execute("pragma table_info(bots)")}
        for col in ("aliases", "chat_model"):
            if col not in cols:
                c.execute(f"alter table bots add column {col} text default ''")
        _MIGRATED.add(path)

def init():
    os.makedirs(RAGS_DIR, exist_ok=True)

def db_for(bot_id: str) -> str | None:
    path = _BOT_FILES.get(bot_id)
    if path and os.path.exists(path):
        return path
    if not os.path.isdir(RAGS_DIR):
        return None
    for p in glob.glob(os.path.join(RAGS_DIR, "*.db")):
        try:
            with sqlite3.connect(p, timeout=5) as c:
                if c.execute("select 1 from bots where id=?", (bot_id,)).fetchone():
                    _BOT_FILES[bot_id] = p
                    return p
        except Exception:
            continue
    return None

def conn(bot_id: str) -> sqlite3.Connection:
    path = db_for(bot_id)
    if not path:
        raise KeyError(f"Unknown bot: {bot_id}")
    c = sqlite3.connect(path, timeout=30)
    c.row_factory = sqlite3.Row
    _migrate_once(c, path)
    return c

def create_bot(bot_id: str, url: str, max_pages: int, name: str, deep: bool = False) -> str:
    init()
    slug = _site_slug(url)
    path = os.path.join(RAGS_DIR, f"{slug}.db")
    if os.path.exists(path):
        path = os.path.join(RAGS_DIR, f"{slug}_{bot_id}.db")
    with sqlite3.connect(path, timeout=30) as c:
        c.row_factory = sqlite3.Row
        _ensure_schema(c)
        c.execute(
            "insert into bots(id,url,status,max_pages,deep,name,created_at) values(?,?,?,?,?,?,?)",
            (bot_id, url, "queued", max_pages, int(deep), name, time.time()),
        )
    _BOT_FILES[bot_id] = path
    return os.path.basename(path)

def pages_file_for(bot_id: str) -> str | None:
    p = db_for(bot_id)
    return p[:-3] + "_pages.jsonl" if p and p.endswith(".db") else None

def save_crawled_pages(bot_id: str, pages: list[tuple[str, str, str]]) -> str | None:
    """Persist raw crawled pages as JSONL alongside the site's .db file for reuse/fine-tuning."""
    out = pages_file_for(bot_id)
    if not out:
        return None
    with open(out, "w", encoding="utf-8") as f:
        for url, title, md in pages:
            f.write(json.dumps({"url": url, "title": title, "char_len": len(md), "text": md}, ensure_ascii=False) + "\n")
    return os.path.basename(out)

def load_crawled_pages(bot_id: str) -> list[dict]:
    """Load saved JSONL pages or reconstruct grouped pages from chunks if crawled prior to export support."""
    pf = pages_file_for(bot_id)
    if pf and os.path.exists(pf):
        with open(pf, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]
    with conn(bot_id) as c:
        rows = [dict(r) for r in c.execute("select url, title, heading, text, is_manual from chunks where bot_id=? order by id", (bot_id,))]
    grouped: dict[str, dict] = {}
    for r in rows:
        key = r["url"] or f"manual:{r['heading']}"
        g = grouped.setdefault(key, {"url": r["url"], "title": r["title"], "parts": []})
        blk = f"## {r['heading']}\n{r['text']}" if r["heading"] else r["text"]
        g["parts"].append(blk)
    out = []
    for g in grouped.values():
        txt = "\n\n".join(g["parts"])
        out.append({"url": g["url"], "title": g["title"], "char_len": len(txt), "text": txt})
    return out

def _read_bot(path: str, bot_id: str | None = None) -> dict | None:
    try:
        with sqlite3.connect(path, timeout=10) as c:
            c.row_factory = sqlite3.Row
            q = (
                "select b.*, "
                "(select count(*) from chunks ch where ch.bot_id = b.id) as chunks, "
                "(select count(*) from chunks ch where ch.bot_id = b.id and coalesce(ch.is_manual,0)=1) as manual_chunks "
                "from bots b"
            )
            r = c.execute(q + (" where b.id=?" if bot_id else " limit 1"), (bot_id,) if bot_id else ()).fetchone()
            if not r:
                return None
            d = dict(r)
            try:
                d["starters"] = json.loads(d.get("starters") or "[]")
            except Exception:
                d["starters"] = []
            d["deep"] = bool(d.get("deep"))
            d["db_file"] = os.path.basename(path)
            pf = path[:-3] + "_pages.jsonl" if path.endswith(".db") else ""
            d["pages_file"] = os.path.basename(pf) if pf and os.path.exists(pf) else None
            _BOT_FILES[d["id"]] = path
            return d
    except Exception:
        return None

def get_bot(bot_id: str) -> dict | None:
    path = db_for(bot_id)
    return _read_bot(path, bot_id) if path else None

def list_bots() -> list[dict]:
    if not os.path.isdir(RAGS_DIR):
        return []
    out = []
    for p in glob.glob(os.path.join(RAGS_DIR, "*.db")):
        b = _read_bot(p)
        if b:
            out.append(b)
    out.sort(key=lambda b: b.get("created_at") or 0, reverse=True)
    return out

def delete_bot(bot_id: str):
    path = db_for(bot_id)
    _BOT_FILES.pop(bot_id, None)
    if not path:
        return
    for ext in ("", "-wal", "-shm"):
        p = path + ext
        if os.path.exists(p):
            os.remove(p)
    if path.endswith(".db"):
        pf = path[:-3] + "_pages.jsonl"
        if os.path.exists(pf):
            os.remove(pf)

def _split_long_line(line: str, max_chars: int) -> list[str]:
    if len(line) <= max_chars:
        return [line]
    parts, cur = [], ""
    for sent in re.split(r"(?<=[.!?])\s+", line):
        if len(sent) > max_chars:
            if cur:
                parts.append(cur.strip()); cur = ""
            for i in range(0, len(sent), max_chars - 80):
                parts.append(sent[i:i + max_chars - 80].strip())
        elif len(cur) + len(sent) + 1 > max_chars:
            if cur:
                parts.append(cur.strip())
            cur = sent
        else:
            cur = f"{cur} {sent}".strip()
    if cur:
        parts.append(cur.strip())
    return [p for p in parts if p]

def chunk_markdown(md: str, max_chars=1200, overlap_chars=160):
    """Split on headings, then size-cap with sentence fallback and line overlap. Returns [(heading, text)]."""
    out, heading, buf = [], "", []

    def flush(carry_overlap=False):
        t = "\n".join(buf).strip()
        if len(t) >= 12:
            out.append((heading, t))
        if carry_overlap and buf:
            kept, total = [], 0
            for ln in reversed(buf):
                seg = ln[-overlap_chars:].lstrip() if len(ln) > overlap_chars else ln
                kept.append(seg)
                total += len(seg) + 1
                if total >= overlap_chars:
                    break
            buf[:] = list(reversed(kept))
        else:
            buf.clear()

    for raw_line in md.splitlines():
        m = re.match(r"^(#{1,6})\s+(.+)$", raw_line)
        if m:
            flush(carry_overlap=False)
            heading = m.group(2).strip()
            continue
        for line in _split_long_line(raw_line, max_chars):
            if buf and sum(len(x) + 1 for x in buf) + len(line) + 1 > max_chars:
                flush(carry_overlap=True)
            buf.append(line)
            if sum(len(x) + 1 for x in buf) > max_chars:
                flush(carry_overlap=True)
    flush(carry_overlap=False)
    return out

async def resolve_embed_model() -> str | None:
    """Return configured EMBED_MODEL or auto-detect an installed local embedding model on EMBED_BASE."""
    explicit = os.getenv("EMBED_MODEL")
    if explicit:
        return explicit
    base = os.getenv("EMBED_BASE", "http://localhost:11434/v1")
    try:
        async with httpx.AsyncClient(timeout=2) as c:
            r = await c.get(base + "/models")
            r.raise_for_status()
            models = [m["id"] for m in r.json().get("data", [])]
        for m in models:
            if any(h in m.lower() for h in _EMBED_HINTS):
                return m
    except Exception:
        pass
    return None

async def embed(texts):
    """Local embeddings via OpenAI-compatible /embeddings. Disabled unless an embedding model is configured or locally installed."""
    if not texts:
        return []
    model = await resolve_embed_model()
    if not model:
        return None
    base = os.getenv("EMBED_BASE", "http://localhost:11434/v1"); out = []
    async with httpx.AsyncClient(timeout=120, headers={"Authorization": "Bearer " + os.getenv("LLM_API_KEY", "local")}) as c:
        for i in range(0, len(texts), 32):
            r = await c.post(base + "/embeddings", json={"model": model, "input": texts[i:i+32]})
            r.raise_for_status(); out += [d["embedding"] for d in r.json()["data"]]
    return out

async def index_pages(bot_id, pages):
    rows, seen_chunks = [], set()
    for url, title, md in pages:
        for heading, text in chunk_markdown(md):
            norm = re.sub(r"\s+", " ", text).strip().lower()
            h = hashlib.md5(norm.encode()).hexdigest()
            if h in seen_chunks:
                continue
            seen_chunks.add(h)
            rows.append((bot_id, url, title, heading, text))
    try:
        embs = await embed([f"{r[2]} > {r[3]}\n{r[4]}" for r in rows])
    except Exception:
        embs = None
    with conn(bot_id) as c:
        c.execute("delete from chunks where bot_id=? and coalesce(is_manual,0)=0", (bot_id,))
        c.executemany(
            "insert into chunks(bot_id,url,title,heading,text,emb,is_manual) values(?,?,?,?,?,?,0)",
            [(*r, json.dumps(embs[i]) if embs else None) for i, r in enumerate(rows)],
        )
    return len(rows)

async def add_manual_docs_bulk(bot_id: str, items: list[dict]) -> int:
    """Bulk-index Q&A pairs or knowledge entries (e.g. from enriched_qa_cache.jsonl)."""
    clean = [(i.get("title", "").strip() or "FAQ", i.get("text", "").strip(), i.get("url", "").strip()) for i in items if len(i.get("text", "").strip()) >= 5]
    if not clean:
        return 0
    try:
        embs = await embed([f"{t}\n{tx}" for t, tx, _ in clean])
    except Exception:
        embs = None
    with conn(bot_id) as c:
        c.executemany(
            "insert into chunks(bot_id,url,title,heading,text,emb,is_manual) values(?,?,?,?,?,?,1)",
            [(bot_id, u, "Custom FAQ", t, tx, json.dumps(embs[idx]) if embs else None) for idx, (t, tx, u) in enumerate(clean)],
        )
    return len(clean)

async def add_manual_doc(bot_id: str, title: str, text: str, url: str = ""):
    """Index a customer-authored FAQ or knowledge override that survives site re-crawls."""
    title = title.strip() or "FAQ"
    text = text.strip()
    try:
        embs = await embed([f"{title}\n{text}"])
    except Exception:
        embs = None
    emb_json = json.dumps(embs[0]) if embs else None
    with conn(bot_id) as c:
        cur = c.execute(
            "insert into chunks(bot_id,url,title,heading,text,emb,is_manual) values(?,?,?,?,?,?,1)",
            (bot_id, url.strip(), "Custom FAQ", title, text, emb_json),
        )
        return cur.lastrowid

def list_manual_docs(bot_id: str):
    with conn(bot_id) as c:
        return [
            dict(r) for r in c.execute(
                "select id, url, title, heading, text from chunks where bot_id=? and coalesce(is_manual,0)=1 order by id desc",
                (bot_id,),
            )
        ]

def delete_manual_doc(bot_id: str, doc_id: int):
    with conn(bot_id) as c:
        c.execute("delete from chunks where bot_id=? and id=? and coalesce(is_manual,0)=1", (bot_id, doc_id))

STOP = set("a an the is are was were be been being to of in on at for and or how what when where who why do does did can could would should may might i you we they he she it my your our their its me us them this that these those with about much many".split())
FOLLOWUP_RE = re.compile(r"\b(it|its|they|their|them|this|that|these|those)\b", re.I)

def _stem(w: str) -> str:
    if len(w) <= 3:
        return w
    if w.endswith("ies") and len(w) > 4:
        w = w[:-3] + "y"
    elif w.endswith(("sses", "xes", "zes", "ches", "shes")) and len(w) > 5:
        w = w[:-2]
    elif w.endswith("s") and not w.endswith("ss") and len(w) > 3:
        w = w[:-1]
    for suf, rep, min_len in (("ation", "at", 6), ("ion", "", 5), ("ing", "", 5), ("ied", "y", 4), ("ed", "", 4), ("ment", "", 6), ("ness", "", 6)):
        if w.endswith(suf) and len(w) > min_len:
            w = w[:-len(suf)] + rep
            break
    return w

def tok(s: str) -> list[str]:
    return [_stem(t) for t in re.findall(r"\w+", s.lower()) if t not in STOP]

def _bm25(q_toks: list[str], docs_toks: list[list[str]], k1=1.5, b=0.75) -> list[float]:
    if not q_toks:
        return [0.0] * len(docs_toks)
    N = len(docs_toks) or 1
    avg = sum(map(len, docs_toks)) / N or 1
    df = Counter(t for d in docs_toks for t in set(d)); scores = []
    q_set = set(q_toks)
    for d in docs_toks:
        tf = Counter(d); s = 0.0
        for q in q_set:
            if q in tf:
                idf = math.log(1 + (N - df[q] + .5) / (df[q] + .5))
                s += idf * tf[q] * (k1 + 1) / (tf[q] + k1 * (1 - b + b * len(d) / avg))
        scores.append(s)
    return scores

def _char3_sim(query: str, docs: list[str]) -> list[float]:
    def grams(s: str) -> Counter:
        s = " " + re.sub(r"\s+", " ", s.lower()).strip() + " "
        return Counter(s[i:i+3] for i in range(max(0, len(s) - 2)))
    qg = grams(query)
    qnorm = math.sqrt(sum(v * v for v in qg.values())) or 1.0
    out = []
    for d in docs:
        dg = grams(d)
        dnorm = math.sqrt(sum(v * v for v in dg.values())) or 1.0
        dot = sum(v * dg[g] for g, v in qg.items() if g in dg)
        out.append(dot / (qnorm * dnorm))
    return out

def _expand_query(query: str, history: list | None) -> str:
    if not history:
        return query
    q_toks = tok(query)
    if len(q_toks) <= 4 or FOLLOWUP_RE.search(query):
        prev_users = [m.get("content", "") for m in history if m.get("role") == "user"]
        if prev_users:
            return f"{query} {prev_users[-1]}"
    return query

_SYNONYM_GROUPS = (
    {"price", "pricing", "cost", "fee", "fees", "plan", "plans", "billing", "subscription"},
    {"location", "locations", "located", "address", "office", "headquarters", "directions", "where"},
    {"contact", "phone", "call", "email", "support", "helpdesk", "reach"},
    {"service", "services", "product", "products", "feature", "features", "solution", "solutions", "program", "programs", "course", "courses"},
    {"hours", "schedule", "timing", "timings", "open", "opening", "availability"},
    {"signup", "register", "registration", "apply", "onboarding", "enroll", "join", "eligibility"},
    {"refund", "refunds", "return", "returns", "policy", "policies", "terms", "privacy", "warranty"},
)
_CORE_URL_RE = re.compile(r"\b(about|location|contact|faq|pricing|plans|features|services|products|docs|guide|support|policy|terms|overview|team|careers)\b", re.I)
_ARCHIVE_URL_RE = re.compile(r"\b(news|event|blog|gallery|magazine|newsletter|archive)\b", re.I)
_YEAR_RE = re.compile(r"\b(20[12]\d)\b")

def _expand_aliases(query: str, aliases_raw: str) -> str:
    low = query.lower()
    extra: list[str] = []
    for line in (aliases_raw or "").splitlines():
        if "=" not in line:
            continue
        lhs, rhs = [x.strip() for x in line.split("=", 1)]
        if not lhs or not rhs:
            continue
        if re.search(rf"\b{re.escape(lhs.lower())}\b", low):
            extra.append(rhs)
        elif re.search(rf"\b{re.escape(rhs.lower())}\b", low):
            extra.append(lhs)
    q_words = set(re.findall(r"\w+", low))
    for grp in _SYNONYM_GROUPS:
        if q_words & grp:
            extra.extend(sorted(grp - q_words))
    return f"{query} {' '.join(extra)}" if extra else query

def _doc_boost(row: dict, query: str) -> float:
    w = 1.25 if row.get("is_manual") else 1.0
    url_head = f"{row.get('url', '')} {row.get('heading', '')}"
    if _CORE_URL_RE.search(url_head):
        w *= 1.18
    elif _ARCHIVE_URL_RE.search(url_head) and not _ARCHIVE_URL_RE.search(query):
        w *= 0.85
    yrs = [int(y) for y in _YEAR_RE.findall(f"{row.get('url','')} {row.get('title','')}")]
    if yrs:
        max_y = max(yrs)
        if max_y >= 2025:
            w *= 1.05
        elif max_y <= 2022:
            w *= 0.92
    return w

async def search(bot_id, query, k=5, history=None, aliases: str = ""):
    with conn(bot_id) as c:
        rows = [dict(r) for r in c.execute("select * from chunks where bot_id=?", (bot_id,))]
    if not rows:
        return []
    eff_query = _expand_aliases(_expand_query(query, history), aliases)
    q_toks = tok(eff_query)

    meta_strs = []
    for r in rows:
        slug = re.sub(r"\.[a-z0-9]+$", "", urlparse(r["url"]).path).replace("/", " ").replace("-", " ").replace("_", " ")
        meta_strs.append(f"{slug} {r['title']} {r['heading']}")

    bm_body = _bm25(q_toks, [tok(r["text"]) for r in rows])
    bm_meta = _bm25(q_toks, [tok(m) for m in meta_strs])
    bm = [
        (bm_body[i] + 1.8 * bm_meta[i]) * _doc_boost(r, query)
        for i, r in enumerate(rows)
    ]

    ranks = {}
    for rank, i in enumerate(sorted(range(len(rows)), key=lambda i: -bm[i])[:30]):
        if bm[i] > 0:
            ranks[i] = ranks.get(i, 0.0) + 1.0 / (60 + rank)

    q_emb = None
    if any(r["emb"] for r in rows):
        try:
            q_emb = (await embed([eff_query]))[0]
        except Exception:
            q_emb = None

    if q_emb:
        cos = lambda a, b: sum(x*y for x, y in zip(a, b)) / (math.sqrt(sum(x*x for x in a)) * math.sqrt(sum(y*y for y in b)) or 1)
        sims = []
        for r in rows:
            vec = json.loads(r["emb"]) if r["emb"] else None
            sims.append(cos(q_emb, vec) if vec and len(vec) == len(q_emb) else 0.0)
        for rank, i in enumerate(sorted(range(len(rows)), key=lambda i: -sims[i])[:30]):
            if sims[i] > 0.30:
                ranks[i] = ranks.get(i, 0.0) + 1.0 / (60 + rank)
    elif ranks:
        c3 = _char3_sim(eff_query, [f"{meta_strs[i]} {rows[i]['text'][:600]}" for i in range(len(rows))])
        for rank, i in enumerate(sorted(range(len(rows)), key=lambda i: -c3[i])[:20]):
            if c3[i] > 0.12:
                ranks[i] = ranks.get(i, 0.0) + 0.35 / (60 + rank)

    ranked = sorted(ranks, key=lambda i: -ranks[i])
    picked, per_url, overflow = [], {}, []
    for i in ranked:
        u = rows[i].get("url") or f"idx:{i}"
        cnt = per_url.get(u, 0)
        if cnt < 2:
            picked.append(rows[i])
            per_url[u] = cnt + 1
            if len(picked) >= k:
                break
        else:
            overflow.append(rows[i])
    if len(picked) < k:
        picked.extend(overflow[:k - len(picked)])
    return picked

def log_question(bot_id: str, q: str, answered: bool) -> int:
    with conn(bot_id) as c:
        cur = c.execute(
            "insert into questions(bot_id,q,answered,feedback,created_at) values(?,?,?,0,?)",
            (bot_id, q, int(answered), time.time()),
        )
        return cur.lastrowid

def record_feedback(question_id: int, score: int, bot_id: str | None = None):
    val = 1 if score > 0 else -1
    if bot_id:
        with conn(bot_id) as c:
            c.execute("update questions set feedback=? where id=? and bot_id=?", (val, question_id, bot_id))
        return
    for p in glob.glob(os.path.join(RAGS_DIR, "*.db")):
        with sqlite3.connect(p, timeout=10) as c:
            if c.execute("update questions set feedback=? where id=?", (val, question_id)).rowcount:
                return

def add_lead(bot_id: str, name: str, email: str, message: str) -> int:
    with conn(bot_id) as c:
        cur = c.execute(
            "insert into leads(bot_id,name,email,message,created_at) values(?,?,?,?,?)",
            (bot_id, name.strip(), email.strip(), message.strip(), time.time()),
        )
        return cur.lastrowid

def list_leads(bot_id: str):
    with conn(bot_id) as c:
        return [dict(r) for r in c.execute("select id,name,email,message,created_at from leads where bot_id=? order by id desc", (bot_id,))]

def get_analytics(bot_id: str):
    with conn(bot_id) as c:
        q_row = c.execute(
            "select count(*) as total, coalesce(sum(answered),0) as answered, "
            "coalesce(sum(case when feedback=1 then 1 else 0 end),0) as helpful, "
            "coalesce(sum(case when feedback=-1 then 1 else 0 end),0) as unhelpful "
            "from questions where bot_id=?",
            (bot_id,),
        ).fetchone()
        leads_cnt = c.execute("select count(*) from leads where bot_id=?", (bot_id,)).fetchone()[0]
        unanswered = [r["q"] for r in c.execute("select q from questions where bot_id=? and answered=0 order by id desc", (bot_id,))]
    total = q_row["total"]
    answered = q_row["answered"]
    rated = q_row["helpful"] + q_row["unhelpful"]
    return {
        "total_questions": total,
        "answered_count": answered,
        "unanswered_count": total - answered,
        "answer_rate": round(100 * answered / total, 1) if total else 100.0,
        "helpful_count": q_row["helpful"],
        "unhelpful_count": q_row["unhelpful"],
        "helpful_rate": round(100 * q_row["helpful"] / rated, 1) if rated else None,
        "leads_count": leads_cnt,
        "unanswered_questions": unanswered,
    }

async def eval_retrieval(bot_id: str, sample_limit: int = 12):
    """Fast 100% local retrieval readiness eval (Hit@5, MRR, and out-of-scope refusal check)."""
    with conn(bot_id) as c:
        rows = [dict(r) for r in c.execute("select id, url, title, heading, text from chunks where bot_id=?", (bot_id,))]
    if not rows:
        return {"tested": 0, "hit_at_5": 0.0, "mrr": 0.0, "out_of_scope_pass": True}
    step = max(1, len(rows) // sample_limit)
    samples = rows[::step][:sample_limit]
    hits, rr_sum = 0, 0.0
    for s in samples:
        words = [w for w in re.findall(r"\w+", f"{s['heading']} {s['text'][:180]}") if len(w) > 3 and w.lower() not in STOP]
        probe = " ".join(words[:6])
        if not probe:
            continue
        res = await search(bot_id, probe, k=5)
        ids = [r["id"] for r in res]
        if s["id"] in ids:
            hits += 1
            rr_sum += 1.0 / (ids.index(s["id"]) + 1)
    oos = await search(bot_id, "zxqvbnm987654impossibletoken", k=3)
    n = len(samples) or 1
    return {
        "tested": len(samples),
        "hit_at_5": round(100 * hits / n, 1),
        "mrr": round(rr_sum / n, 3),
        "out_of_scope_pass": len(oos) == 0,
    }
