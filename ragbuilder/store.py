"""Stage C+D: chunking, per-website SQLite storage, hybrid retrieval, knowledge & analytics.

Database layout (one self-contained SQLite file per website, schema version in PRAGMA user_version):

  bots         bot settings & status (one row)
  pages        one row per crawled document: url, title, description, lang, published, content hash, full text
  chunks       retrieval units: page_id -> pages.id, position, section path, text hash, float32 embedding BLOB
  chunks_fts   external-content FTS5 index (porter stemming) over title/section/heading/url/text, synced by triggers
  crawl_runs   one row per crawl/refresh with new/changed/unchanged/removed counts and a crawl report
  questions    every visitor question with answer, sources, session, latency, feedback (= transcripts)
  leads        visitor contact requests

Re-crawls are incremental: unchanged pages are skipped, changed pages are re-chunked, and embeddings are reused
for any chunk whose text did not change, so refreshing a large site costs almost nothing.
"""
from __future__ import annotations
import glob, hashlib, httpx, json, math, os, re, sqlite3, time, zlib
from array import array
from collections import Counter
from urllib.parse import urlparse

try:  # optional: ~50x faster dense search on large sites
    import numpy as _np
except Exception:  # pragma: no cover
    _np = None

PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))
_IS_REPO = os.path.isfile(os.path.join(os.path.dirname(PACKAGE_DIR), "pyproject.toml"))
BASE_DIR = os.path.dirname(PACKAGE_DIR) if _IS_REPO else os.getcwd()
RAGS_DIR = os.getenv("RAGS_DIR", os.path.join(BASE_DIR, "rags"))
SCHEMA_VERSION = 2
_EMBED_HINTS = ("embed", "bge-", "minilm")
_BOT_FILES: dict = {}
_MIGRATED: set = set()
_FTS_OK: dict = {}          # db path -> bool
_VEC_CACHE: dict = {}       # bot_id -> (key, ids, matrix|list, dim)


def _site_slug(url: str) -> str:
    host = urlparse(url).netloc.lower().removeprefix("www.").split(":")[0]
    return re.sub(r"[^a-z0-9._-]+", "_", host).strip("._") or "site"


# ---------------------------------------------------------------------------------------------
# Schema & migrations
# ---------------------------------------------------------------------------------------------

_BASE_SCHEMA = """
create table if not exists bots(
    id text primary key, url text, status text, pages int default 0,
    max_pages int default 40, deep int default 0, error text,
    name text default '', greeting text default 'Hi! How can I help?',
    system_prompt text default '', color text default '#1b7a6e',
    starters text default '[]', allowed_origins text default '',
    contact_info text default '', aliases text default '', chat_model text default '',
    refresh_hours int default 0, last_crawled_at real default 0, created_at real default 0
);
create table if not exists pages(
    id integer primary key autoincrement,
    bot_id text not null,
    url text not null,
    title text default '',
    description text default '',
    lang text default '',
    published text default '',
    content_type text default 'text/html',
    status int default 200,
    depth int default 0,
    content_hash text default '',
    char_len int default 0,
    word_count int default 0,
    text text default '',
    js_rendered int default 0,
    first_seen_at real default 0,
    fetched_at real default 0,
    changed_at real default 0,
    crawl_run_id int,
    unique(bot_id, url)
);
create table if not exists chunks(
    id integer primary key autoincrement, bot_id text, url text,
    title text, heading text, text text, emb blob, is_manual int default 0
);
create table if not exists crawl_runs(
    id integer primary key autoincrement,
    bot_id text, started_at real, finished_at real, status text, mode text, max_pages int,
    pages_indexed int default 0, pages_new int default 0, pages_changed int default 0,
    pages_unchanged int default 0, pages_removed int default 0,
    chunks_total int default 0, chunks_embedded int default 0, chunks_reused int default 0,
    stats text default '{}', error text
);
create table if not exists questions(
    id integer primary key autoincrement, bot_id text, q text,
    answered int, feedback int default 0, created_at real default 0
);
create table if not exists leads(
    id integer primary key autoincrement, bot_id text, name text,
    email text, message text, created_at real default 0
);
"""

# Columns added after v1. (table, column, declaration)
_ADDED_COLUMNS = (
    ("bots", "aliases", "text default ''"),
    ("bots", "chat_model", "text default ''"),
    ("chunks", "page_id", "int"),
    ("chunks", "position", "int default 0"),
    ("chunks", "section", "text default ''"),
    ("chunks", "text_hash", "text default ''"),
    ("chunks", "char_len", "int default 0"),
    ("chunks", "emb_model", "text default ''"),
    ("chunks", "emb_dim", "int default 0"),
    ("chunks", "created_at", "real default 0"),
    ("questions", "answer", "text default ''"),
    ("questions", "sources", "text default '[]'"),
    ("questions", "session_id", "text default ''"),
    ("questions", "latency_ms", "int default 0"),
    ("questions", "model", "text default ''"),
    ("leads", "session_id", "text default ''"),
    ("leads", "page_url", "text default ''"),
)

_INDEXES = """
create index if not exists ix_bot on chunks(bot_id);
create index if not exists ix_chunks_bot_manual on chunks(bot_id, is_manual);
create index if not exists ix_chunks_page on chunks(page_id);
create index if not exists ix_chunks_hash on chunks(bot_id, text_hash);
create index if not exists ix_pages_bot on pages(bot_id);
create index if not exists ix_questions_bot on questions(bot_id, created_at);
create index if not exists ix_questions_session on questions(bot_id, session_id);
create index if not exists ix_leads_bot on leads(bot_id, created_at);
create index if not exists ix_runs_bot on crawl_runs(bot_id, started_at);
"""

# External-content FTS5 index: it stores only the inverted index and reads column values from `chunks`,
# so chunk text is not duplicated on disk. unicode61 splits URLs on / - _ . so URL paths are searchable words.
_FTS_COLS = "title, section, heading, url, text"
_FTS_WEIGHTS = "1.8, 1.8, 1.8, 1.8, 1.0"
_FTS_SCHEMA = f"""
create virtual table if not exists chunks_fts using fts5({_FTS_COLS}, content='chunks', content_rowid='id',
    tokenize='porter unicode61 remove_diacritics 2');
create trigger if not exists chunks_ai after insert on chunks begin
    insert into chunks_fts(rowid, {_FTS_COLS}) values (new.id, new.title, new.section, new.heading, new.url, new.text);
end;
create trigger if not exists chunks_ad after delete on chunks begin
    insert into chunks_fts(chunks_fts, rowid, {_FTS_COLS}) values ('delete', old.id, old.title, old.section, old.heading, old.url, old.text);
end;
create trigger if not exists chunks_au after update of url, title, heading, section, text on chunks begin
    insert into chunks_fts(chunks_fts, rowid, {_FTS_COLS}) values ('delete', old.id, old.title, old.section, old.heading, old.url, old.text);
    insert into chunks_fts(rowid, {_FTS_COLS}) values (new.id, new.title, new.section, new.heading, new.url, new.text);
end;
"""


def _pack(text: str):
    """Page text is stored zlib-compressed (BLOB); chunks keep plain text for search."""
    return zlib.compress((text or "").encode("utf-8"), 6)


def _unpack(val) -> str:
    if isinstance(val, (bytes, bytearray, memoryview)):
        try:
            return zlib.decompress(bytes(val)).decode("utf-8")
        except Exception:
            return ""
    return val or ""


def _text_hash(text: str) -> str:
    return hashlib.md5(re.sub(r"\s+", " ", text or "").strip().lower().encode()).hexdigest()


def _content_hash(text: str) -> str:
    return hashlib.sha1(re.sub(r"\s+", " ", text or "").strip().lower().encode()).hexdigest()


def _ensure_schema(c: sqlite3.Connection, path: str = ""):
    """Create or upgrade a site database to SCHEMA_VERSION. Idempotent and safe on old v1 files."""
    c.execute("pragma journal_mode=WAL")
    c.execute("pragma synchronous=NORMAL")
    version = c.execute("pragma user_version").fetchone()[0]
    c.executescript(_BASE_SCHEMA)
    for table, col, decl in _ADDED_COLUMNS:
        cols = {r[1] for r in c.execute(f"pragma table_info({table})")}
        if col not in cols:
            c.execute(f"alter table {table} add column {col} {decl}")
    c.executescript(_INDEXES)
    fts_ok = True
    try:
        had_fts = c.execute("select 1 from sqlite_master where name='chunks_fts'").fetchone() is not None
        c.executescript(_FTS_SCHEMA)
        if not had_fts:
            c.execute("insert into chunks_fts(chunks_fts) values('rebuild')")
    except sqlite3.OperationalError:
        fts_ok = False  # SQLite built without FTS5: fall back to in-Python BM25
    if path:
        _FTS_OK[path] = fts_ok
    if version < 2:
        _migrate_v1_data(c, path)
    if version < SCHEMA_VERSION:
        c.execute(f"pragma user_version={SCHEMA_VERSION}")
    c.commit()


def _migrate_v1_data(c: sqlite3.Connection, path: str):
    """v1 stored chunks only (+ an optional _pages.jsonl). Rebuild page rows and link chunks to them."""
    c.row_factory = sqlite3.Row
    for r in c.execute("select id, text from chunks where coalesce(text_hash,'')=''").fetchall():
        c.execute("update chunks set text_hash=?, char_len=? where id=?", (_text_hash(r["text"]), len(r["text"] or ""), r["id"]))
    bot = c.execute("select id from bots limit 1").fetchone()
    if not bot:
        return
    bot_id = bot["id"]
    if c.execute("select count(*) from pages where bot_id=?", (bot_id,)).fetchone()[0]:
        return
    pages: dict = {}
    pf = path[:-3] + "_pages.jsonl" if path.endswith(".db") else ""
    if pf and os.path.exists(pf):
        try:
            with open(pf, encoding="utf-8") as f:
                for line in f:
                    if line.strip():
                        d = json.loads(line)
                        pages[d.get("url", "")] = (d.get("title", ""), d.get("text", ""))
        except Exception:
            pages = {}
    for r in c.execute("select url, title, heading, text from chunks where bot_id=? and coalesce(is_manual,0)=0 order by id", (bot_id,)):
        if r["url"] and r["url"] not in pages:
            pages[r["url"]] = (r["title"], "")
    now = time.time()
    for url, (title, text) in pages.items():
        if not url:
            continue
        if not text:
            parts = [f"## {r['heading']}\n{r['text']}" if r["heading"] else r["text"]
                     for r in c.execute("select heading, text from chunks where bot_id=? and url=? and coalesce(is_manual,0)=0 order by id", (bot_id, url))]
            text = "\n\n".join(parts)
        # content_hash left empty on purpose: the next crawl treats every page as changed, re-chunks it with the
        # improved chunker, and reuses all existing embeddings via text_hash.
        cur = c.execute(
            "insert or ignore into pages(bot_id,url,title,text,char_len,word_count,content_hash,first_seen_at,fetched_at,changed_at) "
            "values(?,?,?,?,?,?,'',?,?,?)",
            (bot_id, url, title or "", _pack(text), len(text), len(text.split()), now, now, now),
        )
        pid = cur.lastrowid or c.execute("select id from pages where bot_id=? and url=?", (bot_id, url)).fetchone()[0]
        c.execute("update chunks set page_id=? where bot_id=? and url=? and coalesce(is_manual,0)=0 and page_id is null", (pid, bot_id, url))


def init():
    os.makedirs(RAGS_DIR, exist_ok=True)


def _open(path: str) -> sqlite3.Connection:
    c = sqlite3.connect(path, timeout=30)
    c.row_factory = sqlite3.Row
    if path not in _MIGRATED:
        _ensure_schema(c, path)
        _MIGRATED.add(path)
    return c


def db_for(bot_id: str):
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
    return _open(path)


def _fts(bot_id: str) -> bool:
    path = db_for(bot_id)
    return bool(path and _FTS_OK.get(path, False))


def create_bot(bot_id: str, url: str, max_pages: int, name: str, deep: bool = False) -> str:
    init()
    slug = _site_slug(url)
    path = os.path.join(RAGS_DIR, f"{slug}.db")
    if os.path.exists(path):
        path = os.path.join(RAGS_DIR, f"{slug}_{bot_id}.db")
    c = _open(path)
    with c:
        c.execute(
            "insert into bots(id,url,status,max_pages,deep,name,created_at) values(?,?,?,?,?,?,?)",
            (bot_id, url, "queued", max_pages, int(deep), name, time.time()),
        )
    c.close()
    _BOT_FILES[bot_id] = path
    return os.path.basename(path)


# ---------------------------------------------------------------------------------------------
# Bots
# ---------------------------------------------------------------------------------------------

def _read_bot(path: str, bot_id=None):
    try:
        c = _open(path)
        with c:
            q = (
                "select b.*, "
                "(select count(*) from chunks ch where ch.bot_id = b.id) as chunks, "
                "(select count(*) from chunks ch where ch.bot_id = b.id and coalesce(ch.is_manual,0)=1) as manual_chunks, "
                "(select count(*) from pages p where p.bot_id = b.id) as page_count "
                "from bots b"
            )
            r = c.execute(q + (" where b.id=?" if bot_id else " limit 1"), (bot_id,) if bot_id else ()).fetchone()
            if not r:
                return None
            d = dict(r)
            last = c.execute("select * from crawl_runs where bot_id=? order by id desc limit 1", (d["id"],)).fetchone()
        c.close()
        try:
            d["starters"] = json.loads(d.get("starters") or "[]")
        except Exception:
            d["starters"] = []
        d["deep"] = bool(d.get("deep"))
        d["db_file"] = os.path.basename(path)
        pf = path[:-3] + "_pages.jsonl" if path.endswith(".db") else ""
        d["pages_file"] = os.path.basename(pf) if pf and os.path.exists(pf) else None
        d["last_crawl"] = _run_dict(last) if last else None
        _BOT_FILES[d["id"]] = path
        return d
    except Exception:
        return None


def get_bot(bot_id: str):
    path = db_for(bot_id)
    return _read_bot(path, bot_id) if path else None


def list_bots() -> list:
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
    _VEC_CACHE.pop(bot_id, None)
    if not path:
        return
    _MIGRATED.discard(path)
    for ext in ("", "-wal", "-shm"):
        p = path + ext
        if os.path.exists(p):
            os.remove(p)
    if path.endswith(".db"):
        pf = path[:-3] + "_pages.jsonl"
        if os.path.exists(pf):
            os.remove(pf)


# ---------------------------------------------------------------------------------------------
# Crawl runs
# ---------------------------------------------------------------------------------------------

def _run_dict(r) -> dict:
    d = dict(r)
    try:
        d["stats"] = json.loads(d.get("stats") or "{}")
    except Exception:
        d["stats"] = {}
    return d


def start_crawl_run(bot_id: str, mode: str, max_pages: int) -> int:
    with conn(bot_id) as c:
        return c.execute(
            "insert into crawl_runs(bot_id,started_at,status,mode,max_pages) values(?,?,?,?,?)",
            (bot_id, time.time(), "running", mode, max_pages),
        ).lastrowid


def finish_crawl_run(bot_id: str, run_id: int, status: str, crawl_stats=None, index_stats=None, error=None):
    idx = index_stats or {}
    with conn(bot_id) as c:
        c.execute(
            "update crawl_runs set finished_at=?, status=?, pages_indexed=?, pages_new=?, pages_changed=?, pages_unchanged=?, "
            "pages_removed=?, chunks_total=?, chunks_embedded=?, chunks_reused=?, stats=?, error=? where id=?",
            (time.time(), status, idx.get("pages_indexed", 0), idx.get("pages_new", 0), idx.get("pages_changed", 0),
             idx.get("pages_unchanged", 0), idx.get("pages_removed", 0), idx.get("chunks_total", 0),
             idx.get("chunks_embedded", 0), idx.get("chunks_reused", 0), json.dumps(crawl_stats or {}), error, run_id),
        )


def list_crawl_runs(bot_id: str, limit: int = 20) -> list:
    with conn(bot_id) as c:
        return [_run_dict(r) for r in c.execute("select * from crawl_runs where bot_id=? order by id desc limit ?", (bot_id, limit))]


# ---------------------------------------------------------------------------------------------
# Pages & exports
# ---------------------------------------------------------------------------------------------

def pages_file_for(bot_id: str):
    p = db_for(bot_id)
    return p[:-3] + "_pages.jsonl" if p and p.endswith(".db") else None


def _page_dict(p) -> dict:
    """Accept crawler.Page, dict, or legacy (url, title, text) tuple."""
    if isinstance(p, dict):
        d = dict(p)
    elif hasattr(p, "to_dict"):
        d = p.to_dict()
    else:
        url, title, text = p
        d = {"url": url, "title": title, "text": text}
    d.setdefault("title", "")
    d["text"] = d.get("text") or ""
    d["content_hash"] = d.get("content_hash") or _content_hash(d["text"])
    return d


def save_crawled_pages(bot_id: str, pages=None):
    """Write <site>_pages.jsonl next to the .db (a portable export of everything indexed)."""
    out = pages_file_for(bot_id)
    if not out:
        return None
    rows = [_page_dict(p) for p in pages] if pages is not None else load_crawled_pages(bot_id)
    with open(out, "w", encoding="utf-8") as f:
        for d in rows:
            rec = {k: d.get(k) for k in ("url", "title", "description", "lang", "published", "content_type", "fetched_at") if d.get(k) not in (None, "")}
            rec["char_len"] = len(d["text"])
            rec["text"] = d["text"]
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return os.path.basename(out)


def load_crawled_pages(bot_id: str) -> list:
    with conn(bot_id) as c:
        rows = [dict(r) for r in c.execute(
            "select url, title, description, lang, published, content_type, fetched_at, text from pages where bot_id=? order by id", (bot_id,))]
    if rows:
        for r in rows:
            r["text"] = _unpack(r["text"])
            r["char_len"] = len(r["text"])
        return rows
    pf = pages_file_for(bot_id)
    if pf and os.path.exists(pf):
        with open(pf, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]
    return []


def list_pages(bot_id: str) -> list:
    with conn(bot_id) as c:
        return [dict(r) for r in c.execute(
            "select p.id, p.url, p.title, p.description, p.lang, p.content_type, p.char_len, p.word_count, p.depth, "
            "p.js_rendered, p.fetched_at, p.changed_at, p.first_seen_at, "
            "(select count(*) from chunks ch where ch.page_id = p.id) as chunks "
            "from pages p where p.bot_id=? order by p.url", (bot_id,))]


def get_page(bot_id: str, page_id: int):
    with conn(bot_id) as c:
        r = c.execute("select * from pages where bot_id=? and id=?", (bot_id, page_id)).fetchone()
        if not r:
            return None
        d = dict(r)
        d["text"] = _unpack(d.get("text"))
        d["chunks"] = [dict(x) for x in c.execute(
            "select id, position, section, heading, char_len, (emb is not null) as has_embedding from chunks where page_id=? order by position", (page_id,))]
        return d


# ---------------------------------------------------------------------------------------------
# Chunking
# ---------------------------------------------------------------------------------------------

def _split_long_line(line: str, max_chars: int) -> list:
    if len(line) <= max_chars:
        return [line]
    parts, cur = [], ""
    for sent in re.split(r"(?<=[.!?।])\s+", line):
        if len(sent) > max_chars:
            if cur:
                parts.append(cur.strip())
                cur = ""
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


def chunk_sections(md: str, max_chars: int = 1200, overlap_chars: int = 160, min_merge: int = 300) -> list:
    """Heading-aware chunking. Returns [{heading, section, text}] where `section` is the heading path
    (e.g. "Pricing › Everest Base Camp"). Tiny sibling sections are merged so each chunk has enough context."""
    raw, stack, buf = [], [], []
    heading = ""

    def path() -> str:
        return " › ".join(h for _, h in stack)

    def flush(carry_overlap=False):
        t = "\n".join(buf).strip()
        if len(t) >= 12:
            raw.append({"heading": heading, "section": path(), "text": t, "level": stack[-1][0] if stack else 0})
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

    in_code = False
    for raw_line in (md or "").splitlines():
        if raw_line.strip().startswith("```"):
            in_code = not in_code
        m = None if in_code else re.match(r"^(#{1,6})\s+(.+?)\s*#*\s*$", raw_line)
        if m:
            flush(carry_overlap=False)
            level = len(m.group(1))
            heading = m.group(2).strip()
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, heading))
            continue
        for line in _split_long_line(raw_line, max_chars):
            if buf and sum(len(x) + 1 for x in buf) + len(line) + 1 > max_chars:
                flush(carry_overlap=True)
            buf.append(line)
            if sum(len(x) + 1 for x in buf) > max_chars:
                flush(carry_overlap=True)
    flush(carry_overlap=False)

    # Merge tiny consecutive sections (cards, short FAQ entries) so a chunk is never just "9 days USD 780".
    merged: list = []
    for ch in raw:
        prev = merged[-1] if merged else None
        if (prev and len(prev["text"]) < min_merge and len(prev["text"]) + len(ch["text"]) + len(ch["heading"]) + 8 <= max_chars
                and not prev["heading"].lower().startswith(("contact links", "structured data"))
                and not ch["heading"].lower().startswith(("contact links", "structured data", "additional page content"))):
            label = f"**{ch['heading']}**\n" if ch["heading"] and ch["heading"] != prev["heading"] else ""
            if prev.get("_merged") is None and prev["heading"]:
                prev["text"] = f"**{prev['heading']}**\n{prev['text']}"
            prev["_merged"] = True
            prev["text"] = f"{prev['text']}\n{label}{ch['text']}"
            # keep the common parent as the section path
            a, b = prev["section"].split(" › "), ch["section"].split(" › ")
            common = []
            for x, y in zip(a, b):
                if x != y:
                    break
                common.append(x)
            if common != a:
                # siblings with different headings: label the chunk by their common parent (or the page itself)
                prev["section"] = " › ".join(common)
                prev["heading"] = common[-1] if common else ""
            continue
        merged.append(dict(ch))
    return [{"heading": c["heading"], "section": c["section"], "text": c["text"]} for c in merged]


def chunk_markdown(md: str, max_chars=1200, overlap_chars=160):
    """Backward-compatible: [(heading, text)]."""
    return [(c["heading"], c["text"]) for c in chunk_sections(md, max_chars, overlap_chars)]


# ---------------------------------------------------------------------------------------------
# Embeddings
# ---------------------------------------------------------------------------------------------

async def resolve_embed_model():
    """Return configured EMBED_MODEL or auto-detect an installed local embedding model on EMBED_BASE."""
    explicit = os.getenv("EMBED_MODEL")
    if explicit is not None:
        return explicit.strip() or None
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


async def embed(texts, model=None):
    """Local embeddings via an OpenAI-compatible /embeddings endpoint. Returns None when no model is available."""
    if not texts:
        return []
    model = model or await resolve_embed_model()
    if not model:
        return None
    base = os.getenv("EMBED_BASE", "http://localhost:11434/v1")
    out = []
    async with httpx.AsyncClient(timeout=120, headers={"Authorization": "Bearer " + os.getenv("LLM_API_KEY", "local")}) as c:
        for i in range(0, len(texts), 32):
            r = await c.post(base + "/embeddings", json={"model": model, "input": texts[i:i + 32]})
            r.raise_for_status()
            out += [d["embedding"] for d in r.json()["data"]]
    return out


def _normalize(vec) -> list:
    n = math.sqrt(sum(x * x for x in vec)) or 1.0
    return [x / n for x in vec]


def encode_vec(vec) -> bytes:
    """Unit-normalised float32 BLOB (4 bytes/dim instead of ~20 for JSON text)."""
    return array("f", _normalize(vec)).tobytes()


def decode_vec(blob):
    if blob is None:
        return None
    if isinstance(blob, (bytes, bytearray, memoryview)):
        a = array("f")
        a.frombytes(bytes(blob))
        return list(a)
    if isinstance(blob, str) and blob:
        try:
            return _normalize(json.loads(blob))   # legacy v1 JSON text
        except Exception:
            return None
    return None


def _embed_input(title: str, section: str, text: str) -> str:
    return f"{title} > {section}\n{text}" if section else f"{title}\n{text}"


# ---------------------------------------------------------------------------------------------
# Indexing (incremental)
# ---------------------------------------------------------------------------------------------

async def index_pages(bot_id, pages, run_id=None, prune: bool = True) -> dict:
    """Upsert crawled pages. Unchanged pages are untouched; changed/new pages are re-chunked; embeddings are reused
    for chunks whose text did not change. With prune=True, pages missing from this crawl are removed."""
    docs = []
    seen_urls = set()
    for p in pages:
        d = _page_dict(p)
        if d.get("url") and d["url"] not in seen_urls and d["text"].strip():
            seen_urls.add(d["url"])
            docs.append(d)
    now = time.time()
    stats = {"pages_indexed": len(docs), "pages_new": 0, "pages_changed": 0, "pages_unchanged": 0, "pages_removed": 0,
             "chunks_total": 0, "chunks_embedded": 0, "chunks_reused": 0}

    with conn(bot_id) as c:
        existing = {r["url"]: dict(r) for r in c.execute("select id, url, content_hash from pages where bot_id=?", (bot_id,))}
    changed, unchanged = [], []
    for d in docs:
        ex = existing.get(d["url"])
        if ex and ex["content_hash"] and ex["content_hash"] == d["content_hash"]:
            unchanged.append((ex["id"], d))
        else:
            changed.append((ex["id"] if ex else None, d))
    removed_ids = [ex["id"] for u, ex in existing.items() if u not in seen_urls] if prune else []

    # Text hashes of chunks that stay in the index -> cross-page boilerplate de-duplication.
    replaced_ids = {pid for pid, _ in changed if pid} | set(removed_ids)
    with conn(bot_id) as c:
        keep_hashes = {r[1] for r in c.execute(
            "select page_id, text_hash from chunks where bot_id=? and coalesce(is_manual,0)=0 and page_id is not null", (bot_id,))
            if r[0] not in replaced_ids}

    new_chunks = []   # (page_key, position, heading, section, text, text_hash)
    for idx, (_, d) in enumerate(changed):
        pos = 0
        for ch in chunk_sections(d["text"]):
            th = _text_hash(ch["text"])
            if th in keep_hashes:
                continue
            keep_hashes.add(th)
            new_chunks.append((idx, pos, ch["heading"], ch["section"], ch["text"], th))
            pos += 1

    # Reuse embeddings for unchanged chunk texts.
    model = None
    try:
        model = await resolve_embed_model()
    except Exception:
        model = None
    reuse: dict = {}
    if model and new_chunks:
        hashes = list({nc[5] for nc in new_chunks})
        with conn(bot_id) as c:
            for i in range(0, len(hashes), 500):
                part = hashes[i:i + 500]
                for r in c.execute(
                        f"select text_hash, emb, emb_model, emb_dim from chunks where bot_id=? and emb is not null and text_hash in ({','.join('?' * len(part))})",
                        (bot_id, *part)):
                    if r["emb_model"] in ("", model) and r["text_hash"] not in reuse:
                        vec = decode_vec(r["emb"])
                        if vec:
                            reuse[r["text_hash"]] = vec
    embs: dict = {}
    if model and new_chunks:
        todo = [nc for nc in new_chunks if nc[5] not in reuse]
        try:
            vecs = await embed([_embed_input(changed[nc[0]][1]["title"], nc[3], nc[4]) for nc in todo], model=model) if todo else []
            if vecs:
                for nc, v in zip(todo, vecs):
                    embs[nc[5]] = v
                stats["chunks_embedded"] = len(vecs)
        except Exception:
            pass
        for nc in new_chunks:
            if nc[5] in reuse and nc[5] not in embs:
                embs[nc[5]] = reuse[nc[5]]
                stats["chunks_reused"] += 1

    with conn(bot_id) as c:
        for pid in removed_ids:
            c.execute("delete from chunks where page_id=?", (pid,))
            c.execute("delete from pages where id=?", (pid,))
        if prune:
            # v1 leftovers that were never linked to a page
            c.execute("delete from chunks where bot_id=? and coalesce(is_manual,0)=0 and page_id is null", (bot_id,))
        stats["pages_removed"] = len(removed_ids)
        page_ids = {}
        for idx, (pid, d) in enumerate(changed):
            vals = (d.get("title") or "", d.get("description") or "", d.get("lang") or "", d.get("published") or "",
                    d.get("content_type") or "text/html", int(d.get("status") or 200), int(d.get("depth") or 0),
                    d["content_hash"], len(d["text"]), len(d["text"].split()), _pack(d["text"]), int(bool(d.get("js_rendered"))),
                    d.get("fetched_at") or now, now, run_id)
            if pid:
                c.execute("update pages set title=?, description=?, lang=?, published=?, content_type=?, status=?, depth=?, content_hash=?, "
                          "char_len=?, word_count=?, text=?, js_rendered=?, fetched_at=?, changed_at=?, crawl_run_id=? where id=?", (*vals, pid))
                c.execute("delete from chunks where page_id=?", (pid,))
                stats["pages_changed"] += 1
            else:
                pid = c.execute(
                    "insert into pages(title, description, lang, published, content_type, status, depth, content_hash, char_len, word_count, "
                    "text, js_rendered, fetched_at, changed_at, crawl_run_id, bot_id, url, first_seen_at) values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (*vals, bot_id, d["url"], now)).lastrowid
                stats["pages_new"] += 1
            page_ids[idx] = pid
        for pid, d in unchanged:
            c.execute("update pages set fetched_at=?, crawl_run_id=?, title=?, description=? where id=?",
                      (d.get("fetched_at") or now, run_id, d.get("title") or "", d.get("description") or "", pid))
            stats["pages_unchanged"] += 1
        rows = []
        for idx, pos, heading, section, text, th in new_chunks:
            d = changed[idx][1]
            v = embs.get(th)
            rows.append((bot_id, page_ids[idx], d["url"], d.get("title") or "", heading, section, text, th, len(text), pos,
                         encode_vec(v) if v else None, model if v else "", len(v) if v else 0, now))
        c.executemany(
            "insert into chunks(bot_id, page_id, url, title, heading, section, text, text_hash, char_len, position, emb, emb_model, emb_dim, created_at, is_manual) "
            "values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)", rows)
        stats["chunks_total"] = c.execute("select count(*) from chunks where bot_id=?", (bot_id,)).fetchone()[0]
        if _fts(bot_id) and (changed or removed_ids):
            c.execute("insert into chunks_fts(chunks_fts) values('optimize')")   # merge FTS segments -> smaller & faster
        c.execute("pragma optimize")
    _VEC_CACHE.pop(bot_id, None)
    return stats


async def reembed_missing(bot_id: str, batch: int = 256) -> int:
    """Embed chunks that have no (or a different model's) embedding, e.g. after installing an embedding model."""
    model = await resolve_embed_model()
    if not model:
        return 0
    done = 0
    while True:
        with conn(bot_id) as c:
            rows = [dict(r) for r in c.execute(
                "select id, title, section, heading, text from chunks where bot_id=? and (emb is null or emb_model not in ('', ?)) limit ?",
                (bot_id, model, batch))]
        if not rows:
            break
        vecs = await embed([_embed_input(r["title"], r["section"] or r["heading"], r["text"]) for r in rows], model=model)
        if not vecs:
            break
        with conn(bot_id) as c:
            c.executemany("update chunks set emb=?, emb_model=?, emb_dim=? where id=?",
                          [(encode_vec(v), model, len(v), r["id"]) for r, v in zip(rows, vecs)])
        done += len(rows)
    _VEC_CACHE.pop(bot_id, None)
    return done


async def _insert_manual(bot_id: str, items: list) -> list:
    model = await resolve_embed_model()
    try:
        embs = await embed([f"{t}\n{tx}" for t, tx, _ in items], model=model) if model else None
    except Exception:
        embs = None
    now = time.time()
    ids = []
    with conn(bot_id) as c:
        for i, (title, text, url) in enumerate(items):
            v = embs[i] if embs else None
            ids.append(c.execute(
                "insert into chunks(bot_id,url,title,heading,section,text,text_hash,char_len,emb,emb_model,emb_dim,created_at,is_manual) "
                "values(?,?,?,?,?,?,?,?,?,?,?,?,1)",
                (bot_id, url, "Custom FAQ", title, title, text, _text_hash(text), len(text),
                 encode_vec(v) if v else None, model if v else "", len(v) if v else 0, now)).lastrowid)
    _VEC_CACHE.pop(bot_id, None)
    return ids


async def add_manual_docs_bulk(bot_id: str, items: list) -> int:
    """Bulk-index Q&A pairs or knowledge entries."""
    clean = [((i.get("title") or "").strip() or "FAQ", (i.get("text") or "").strip(), (i.get("url") or "").strip())
             for i in items if len((i.get("text") or "").strip()) >= 5]
    if not clean:
        return 0
    return len(await _insert_manual(bot_id, clean))


async def add_manual_doc(bot_id: str, title: str, text: str, url: str = ""):
    """Index a customer-authored FAQ or knowledge override that survives site re-crawls."""
    return (await _insert_manual(bot_id, [(title.strip() or "FAQ", text.strip(), url.strip())]))[0]


def list_manual_docs(bot_id: str):
    with conn(bot_id) as c:
        return [dict(r) for r in c.execute(
            "select id, url, title, heading, text from chunks where bot_id=? and coalesce(is_manual,0)=1 order by id desc", (bot_id,))]


def delete_manual_doc(bot_id: str, doc_id: int):
    with conn(bot_id) as c:
        c.execute("delete from chunks where bot_id=? and id=? and coalesce(is_manual,0)=1", (bot_id, doc_id))
    _VEC_CACHE.pop(bot_id, None)


# ---------------------------------------------------------------------------------------------
# Retrieval
# ---------------------------------------------------------------------------------------------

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


def tok(s: str) -> list:
    return [_stem(t) for t in re.findall(r"\w+", s.lower()) if t not in STOP]


def _bm25(q_toks: list, docs_toks: list, k1=1.5, b=0.75) -> list:
    if not q_toks:
        return [0.0] * len(docs_toks)
    N = len(docs_toks) or 1
    avg = sum(map(len, docs_toks)) / N or 1
    df = Counter(t for d in docs_toks for t in set(d))
    scores = []
    q_set = set(q_toks)
    for d in docs_toks:
        tf = Counter(d)
        s = 0.0
        for q in q_set:
            if q in tf:
                idf = math.log(1 + (N - df[q] + .5) / (df[q] + .5))
                s += idf * tf[q] * (k1 + 1) / (tf[q] + k1 * (1 - b + b * len(d) / avg))
        scores.append(s)
    return scores


def _char3_sim(query: str, docs: list) -> list:
    def grams(s: str) -> Counter:
        s = " " + re.sub(r"\s+", " ", s.lower()).strip() + " "
        return Counter(s[i:i + 3] for i in range(max(0, len(s) - 2)))
    qg = grams(query)
    qnorm = math.sqrt(sum(v * v for v in qg.values())) or 1.0
    out = []
    for d in docs:
        dg = grams(d)
        dnorm = math.sqrt(sum(v * v for v in dg.values())) or 1.0
        dot = sum(v * dg[g] for g, v in qg.items() if g in dg)
        out.append(dot / (qnorm * dnorm))
    return out


def _expand_query(query: str, history) -> str:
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
# Question phrasings made of stop-words that still carry a clear intent.
_PHRASE_HINTS = (
    (re.compile(r"\bhow much\b|\bhow expensive\b|\bafford", re.I), "price cost"),
    (re.compile(r"\bwhere (are|is) (you|your|the office)\b|\bhow (do i|to) (get|find) (to|you)\b", re.I), "location address"),
    (re.compile(r"\bwhen (are|do) you (open|close)\b|\bwhat time\b", re.I), "hours opening"),
    (re.compile(r"\bhow (can|do) i (reach|contact|call|email)\b|\btalk to (a|someone|human)\b", re.I), "contact phone email"),
    (re.compile(r"\bhow (long|many days)\b", re.I), "duration days"),
)
_CORE_URL_RE = re.compile(r"\b(about|location|contact|faq|pricing|plans|features|services|products|docs|guide|support|policy|terms|overview|team|careers)\b", re.I)
_ARCHIVE_URL_RE = re.compile(r"\b(news|event|blog|gallery|magazine|newsletter|archive)\b", re.I)
_YEAR_RE = re.compile(r"\b(20[12]\d)\b")


def _expand_aliases(query: str, aliases_raw: str) -> str:
    low = query.lower()
    extra = []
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
    for rx, hint in _PHRASE_HINTS:
        if rx.search(low):
            extra.append(hint)
    q_words = set(re.findall(r"\w+", " ".join([low] + extra)))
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
    yrs = [int(y) for y in _YEAR_RE.findall(f"{row.get('url', '')} {row.get('title', '')}")]
    if yrs:
        max_y = max(yrs)
        if max_y >= 2025:
            w *= 1.05
        elif max_y <= 2022:
            w *= 0.92
    return w


_ROW_COLS = "c.id, c.url, c.title, c.heading, c.section, c.text, c.is_manual, c.page_id"


def _fts_query(q: str) -> str:
    words = [w for w in re.findall(r"\w+", q.lower()) if w not in STOP and (len(w) > 1 or w.isdigit())]
    words = list(dict.fromkeys(words))[:40]
    return " OR ".join(f'"{w}"' for w in words)


def _vectors(bot_id: str):
    """Cached (ids, matrix, dim) of all chunk embeddings for a bot."""
    with conn(bot_id) as c:
        key = tuple(c.execute("select count(*), coalesce(max(id),0), coalesce(sum(emb_dim),0) from chunks where bot_id=? and emb is not null", (bot_id,)).fetchone())
        hit = _VEC_CACHE.get(bot_id)
        if hit and hit[0] == key:
            return hit[1:]
        if key[0] == 0:
            _VEC_CACHE[bot_id] = (key, [], None, 0)
            return [], None, 0
        ids, vecs = [], []
        for r in c.execute("select id, emb from chunks where bot_id=? and emb is not null", (bot_id,)):
            v = decode_vec(r["emb"])
            if v:
                ids.append(r["id"])
                vecs.append(v)
    dims = Counter(len(v) for v in vecs)
    dim = dims.most_common(1)[0][0] if dims else 0
    keep = [(i, v) for i, v in zip(ids, vecs) if len(v) == dim]
    ids = [i for i, _ in keep]
    mat = _np.asarray([v for _, v in keep], dtype="float32") if (_np is not None and keep) else [v for _, v in keep]
    _VEC_CACHE[bot_id] = (key, ids, mat, dim)
    return ids, mat, dim


def _dense_top(bot_id: str, q_vec, top: int = 30):
    ids, mat, dim = _vectors(bot_id)
    if not ids or len(q_vec) != dim:
        return []
    q = _normalize(q_vec)
    if _np is not None and not isinstance(mat, list):
        sims = mat @ _np.asarray(q, dtype="float32")
        order = _np.argsort(-sims)[:top]
        return [(ids[i], float(sims[i])) for i in order]
    sims = [sum(a * b for a, b in zip(v, q)) for v in mat]
    order = sorted(range(len(ids)), key=lambda i: -sims[i])[:top]
    return [(ids[i], sims[i]) for i in order]


def _diversify(ranked_rows: list, k: int) -> list:
    picked, per_url, overflow = [], {}, []
    for r in ranked_rows:
        u = r.get("url") or f"id:{r.get('id')}"
        cnt = per_url.get(u, 0)
        if cnt < 2:
            picked.append(r)
            per_url[u] = cnt + 1
            if len(picked) >= k:
                break
        else:
            overflow.append(r)
    if len(picked) < k:
        picked.extend(overflow[:k - len(picked)])
    return picked


async def search(bot_id, query, k=5, history=None, aliases: str = ""):
    eff_query = _expand_aliases(_expand_query(query, history), aliases)
    if not _fts(bot_id):
        return await _search_python(bot_id, eff_query, query, k)

    fq = _fts_query(eff_query)
    with conn(bot_id) as c:
        cands = [dict(r) for r in c.execute(
            f"select {_ROW_COLS}, -bm25(chunks_fts, {_FTS_WEIGHTS}) as kw from chunks_fts join chunks c on c.id = chunks_fts.rowid "
            f"where chunks_fts match ? and c.bot_id = ? order by bm25(chunks_fts, {_FTS_WEIGHTS}) limit 80", (fq, bot_id))] if fq else []
    by_id = {r["id"]: r for r in cands}
    ranks: dict = {}
    for r in cands:
        r["kw"] = r["kw"] * _doc_boost(r, query)
    for rank, r in enumerate(sorted(cands, key=lambda r: -r["kw"])[:30]):
        if r["kw"] > 0:
            ranks[r["id"]] = ranks.get(r["id"], 0.0) + 1.0 / (60 + rank)

    dense = []
    ids, _, _ = _vectors(bot_id)
    if ids:
        try:
            q_emb = (await embed([eff_query]) or [None])[0]
        except Exception:
            q_emb = None
        if q_emb:
            dense = [(i, s) for i, s in _dense_top(bot_id, q_emb, 30) if s > 0.30]
    if dense:
        for rank, (i, _) in enumerate(dense):
            ranks[i] = ranks.get(i, 0.0) + 1.0 / (60 + rank)
        missing = [i for i, _ in dense if i not in by_id]
        if missing:
            with conn(bot_id) as c:
                for r in c.execute(f"select {_ROW_COLS} from chunks c where c.id in ({','.join('?' * len(missing))})", missing):
                    by_id[r["id"]] = dict(r)
    elif cands:
        c3 = _char3_sim(eff_query, [f"{r['title']} {r['section'] or r['heading']} {r['text'][:600]}" for r in cands])
        for rank, i in enumerate(sorted(range(len(cands)), key=lambda i: -c3[i])[:20]):
            if c3[i] > 0.12:
                ranks[cands[i]["id"]] = ranks.get(cands[i]["id"], 0.0) + 0.35 / (60 + rank)

    ranked = [by_id[i] for i in sorted(ranks, key=lambda i: -ranks[i]) if i in by_id]
    out = _diversify(ranked, k)
    for r in out:
        r.pop("kw", None)
    return out


async def _search_python(bot_id, eff_query, query, k):
    """Fallback for SQLite builds without FTS5 (scores every chunk in Python)."""
    with conn(bot_id) as c:
        rows = [dict(r) for r in c.execute(f"select {_ROW_COLS} from chunks c where c.bot_id=?", (bot_id,))]
    if not rows:
        return []
    q_toks = tok(eff_query)
    meta = []
    for r in rows:
        slug = re.sub(r"\.[a-z0-9]+$", "", urlparse(r["url"] or "").path).replace("/", " ").replace("-", " ").replace("_", " ")
        meta.append(f"{slug} {r['title']} {r['section'] or ''} {r['heading']}")
    bm_body = _bm25(q_toks, [tok(r["text"]) for r in rows])
    bm_meta = _bm25(q_toks, [tok(m) for m in meta])
    bm = [(bm_body[i] + 1.8 * bm_meta[i]) * _doc_boost(r, query) for i, r in enumerate(rows)]
    ranks: dict = {}
    for rank, i in enumerate(sorted(range(len(rows)), key=lambda i: -bm[i])[:30]):
        if bm[i] > 0:
            ranks[i] = ranks.get(i, 0.0) + 1.0 / (60 + rank)
    dense = []
    if _vectors(bot_id)[0]:
        try:
            q_emb = (await embed([eff_query]) or [None])[0]
        except Exception:
            q_emb = None
        if q_emb:
            pos = {r["id"]: i for i, r in enumerate(rows)}
            dense = [(pos[i], s) for i, s in _dense_top(bot_id, q_emb, 30) if s > 0.30 and i in pos]
    if dense:
        for rank, (i, _) in enumerate(dense):
            ranks[i] = ranks.get(i, 0.0) + 1.0 / (60 + rank)
    elif ranks:
        c3 = _char3_sim(eff_query, [f"{meta[i]} {rows[i]['text'][:600]}" for i in range(len(rows))])
        for rank, i in enumerate(sorted(range(len(rows)), key=lambda i: -c3[i])[:20]):
            if c3[i] > 0.12:
                ranks[i] = ranks.get(i, 0.0) + 0.35 / (60 + rank)
    return _diversify([rows[i] for i in sorted(ranks, key=lambda i: -ranks[i])], k)


# ---------------------------------------------------------------------------------------------
# Conversations, feedback, leads, analytics
# ---------------------------------------------------------------------------------------------

def log_question(bot_id: str, q: str, answered: bool, answer: str = "", sources=None, session_id: str = "",
                 latency_ms: int = 0, model: str = "") -> int:
    with conn(bot_id) as c:
        return c.execute(
            "insert into questions(bot_id,q,answered,feedback,created_at,answer,sources,session_id,latency_ms,model) values(?,?,?,0,?,?,?,?,?,?)",
            (bot_id, q, int(answered), time.time(), answer or "", json.dumps(sources or [], ensure_ascii=False),
             (session_id or "")[:64], int(latency_ms or 0), model or ""),
        ).lastrowid


def record_feedback(question_id: int, score: int, bot_id=None):
    val = 1 if score > 0 else -1
    if bot_id:
        with conn(bot_id) as c:
            c.execute("update questions set feedback=? where id=? and bot_id=?", (val, question_id, bot_id))
        return
    for p in glob.glob(os.path.join(RAGS_DIR, "*.db")):
        with sqlite3.connect(p, timeout=10) as c:
            if c.execute("update questions set feedback=? where id=?", (val, question_id)).rowcount:
                return


def list_conversations(bot_id: str, limit: int = 50) -> list:
    """Recent visitor sessions with their full Q&A transcript."""
    with conn(bot_id) as c:
        sessions = [dict(r) for r in c.execute(
            "select coalesce(nullif(session_id,''), 'q' || id) as sid, min(created_at) as started_at, max(created_at) as last_at, "
            "count(*) as messages, sum(case when answered=0 then 1 else 0 end) as unanswered "
            "from questions where bot_id=? group by sid order by last_at desc limit ?", (bot_id, limit))]
        for s in sessions:
            if s["sid"].startswith("q") and s["sid"][1:].isdigit():
                rows = c.execute("select * from questions where id=?", (int(s["sid"][1:]),))
            else:
                rows = c.execute("select * from questions where bot_id=? and session_id=? order by id", (bot_id, s["sid"]))
            s["turns"] = []
            for r in rows:
                d = dict(r)
                try:
                    d["sources"] = json.loads(d.get("sources") or "[]")
                except Exception:
                    d["sources"] = []
                s["turns"].append({k: d.get(k) for k in ("id", "q", "answer", "answered", "feedback", "sources", "latency_ms", "created_at")})
    return sessions


def add_lead(bot_id: str, name: str, email: str, message: str, session_id: str = "", page_url: str = "") -> int:
    with conn(bot_id) as c:
        return c.execute(
            "insert into leads(bot_id,name,email,message,created_at,session_id,page_url) values(?,?,?,?,?,?,?)",
            (bot_id, name.strip(), email.strip(), message.strip(), time.time(), (session_id or "")[:64], (page_url or "")[:500]),
        ).lastrowid


def list_leads(bot_id: str):
    with conn(bot_id) as c:
        return [dict(r) for r in c.execute(
            "select id,name,email,message,created_at,session_id,page_url from leads where bot_id=? order by id desc", (bot_id,))]


def get_analytics(bot_id: str):
    week_ago = time.time() - 7 * 86400
    with conn(bot_id) as c:
        q_row = c.execute(
            "select count(*) as total, coalesce(sum(answered),0) as answered, "
            "coalesce(sum(case when feedback=1 then 1 else 0 end),0) as helpful, "
            "coalesce(sum(case when feedback=-1 then 1 else 0 end),0) as unhelpful, "
            "coalesce(avg(nullif(latency_ms,0)),0) as avg_latency, "
            "count(distinct nullif(session_id,'')) as sessions, "
            "coalesce(sum(case when created_at>=? then 1 else 0 end),0) as last_7d "
            "from questions where bot_id=?",
            (week_ago, bot_id),
        ).fetchone()
        leads_cnt = c.execute("select count(*) from leads where bot_id=?", (bot_id,)).fetchone()[0]
        unanswered = [r["q"] for r in c.execute("select q from questions where bot_id=? and answered=0 order by id desc", (bot_id,))]
        top = [dict(r) for r in c.execute(
            "select lower(trim(q)) as question, count(*) as count from questions where bot_id=? group by lower(trim(q)) "
            "order by count desc, max(id) desc limit 10", (bot_id,))]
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
        "sessions": q_row["sessions"],
        "questions_last_7d": q_row["last_7d"],
        "avg_latency_ms": int(q_row["avg_latency"] or 0),
        "top_questions": top,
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
