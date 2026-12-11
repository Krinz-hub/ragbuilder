"""RAG Builder API. Run: uvicorn app:app --reload"""
import asyncio, contextlib, json, os, re, shutil, subprocess, time, uuid, httpx
from collections import defaultdict
from contextlib import asynccontextmanager
from typing import List, Optional
from urllib.parse import urlparse
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from . import crawler, llm, store

store.init()

async def _scheduler():
    while True:
        await asyncio.sleep(60)
        try:
            now = time.time()
            due = [
                b for b in store.list_bots()
                if (b.get("refresh_hours") or 0) > 0
                and b["status"] == "ready"
                and ((b.get("last_crawled_at") or 0) == 0 or (now - b["last_crawled_at"]) >= b["refresh_hours"] * 3600)
            ]
            for b in due:
                with store.conn(b["id"]) as c:
                    c.execute("update bots set status='queued', pages=0, error=null where id=?", (b["id"],))
                mp = _clamp_pages(b.get("max_pages"), bool(b.get("deep")))
                asyncio.create_task(build(b["id"], b["url"], mp, bool(b.get("deep"))))
        except Exception:
            pass

@asynccontextmanager
async def lifespan(_app: FastAPI):
    task = asyncio.create_task(_scheduler())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

app = FastAPI(title="RAG Builder", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

def require_admin(x_admin_key: Optional[str] = Header(default=None)):
    key = os.getenv("ADMIN_KEY")
    if key and x_admin_key != key:
        raise HTTPException(401, "Admin key required")

_stop_flags: set[str] = set()

def _clamp_pages(val: Optional[int], deep: bool, unlimited: bool = False) -> int:
    if unlimited or (val is not None and val <= 0):
        return 0
    v = 40 if val is None else val
    return max(1, min(v, 500 if deep else 200))

class NewBot(BaseModel):
    url: str
    max_pages: int = 40
    name: str = ""
    deep: bool = False
    unlimited: bool = False

class BotPatch(BaseModel):
    name: Optional[str] = None
    greeting: Optional[str] = None
    system_prompt: Optional[str] = None
    color: Optional[str] = None
    starters: Optional[List[str]] = None
    allowed_origins: Optional[str] = None
    contact_info: Optional[str] = None
    aliases: Optional[str] = None
    chat_model: Optional[str] = None
    refresh_hours: Optional[int] = None
    max_pages: Optional[int] = None
    deep: Optional[bool] = None
    unlimited: Optional[bool] = None

class Chat(BaseModel):
    bot_id: str
    message: str
    history: list = []
    session_id: str = ""

class ManualDoc(BaseModel):
    title: str
    text: str
    url: str = ""

class Feedback(BaseModel):
    question_id: int
    score: int
    bot_id: Optional[str] = None

class LeadIn(BaseModel):
    bot_id: str
    name: str = ""
    email: str
    message: str = ""
    session_id: str = ""
    page_url: str = ""

async def build(bot_id, url, max_pages, deep=False):
    _stop_flags.discard(bot_id)
    def upd(**kw):
        with store.conn(bot_id) as c:
            c.execute(f"update bots set {','.join(k+'=?' for k in kw)} where id=?", (*kw.values(), bot_id))
    mode = ("deep" if deep else "standard") + ("+unlimited" if max_pages <= 0 else "")
    run_id = store.start_crawl_run(bot_id, mode, max_pages)
    stats = crawler.CrawlStats()
    idx_stats = None
    try:
        upd(status="crawling")
        pages = await crawler.crawl(
            url, max_pages, on_progress=lambda n: upd(pages=n),
            deep=deep, stop_check=lambda: bot_id in _stop_flags, stats=stats,
        )
        if not pages:
            hint = "; ".join(f"{k}: {v}" for k, v in stats.errors.items())
            raise RuntimeError("No readable content found" + (f" ({hint})" if hint else "") +
                               ". If the site needs JavaScript, install Playwright (WITH_JS=1 ./setup.sh).")
        upd(status="indexing")
        # A crawl stopped early must not delete pages it simply didn't get to this time.
        idx_stats = await store.index_pages(bot_id, pages, run_id=run_id, prune=not stats.stopped)
        store.save_crawled_pages(bot_id)
        bot = store.get_bot(bot_id) or {}
        if not bot.get("starters"):
            with store.conn(bot_id) as c:
                all_rows = [dict(r) for r in c.execute("select url, title, heading, text from chunks where bot_id=?", (bot_id,))]
            step = max(1, len(all_rows) // 8)
            sample_rows = all_rows[::step][:8]
            starters = await llm.generate_starters(url, sample_rows)
            if starters:
                with store.conn(bot_id) as c:
                    c.execute("update bots set starters=? where id=?", (json.dumps(starters), bot_id))
        upd(status="ready", pages=len(pages), last_crawled_at=time.time())
        store.finish_crawl_run(bot_id, run_id, "stopped" if stats.stopped else "done", stats.to_dict(), idx_stats)
    except Exception as e:
        upd(status="error", error=str(e))
        with contextlib.suppress(Exception):
            store.finish_crawl_run(bot_id, run_id, "error", stats.to_dict(), idx_stats, error=str(e))
    finally:
        _stop_flags.discard(bot_id)

def _origin_allowed(origin: Optional[str], bot: dict) -> bool:
    if not origin:
        return True
    req_host = (urlparse(origin).netloc.split(":")[0] or "").lower()
    if req_host in ("localhost", "127.0.0.1"):
        return True
    rules_raw = (bot.get("allowed_origins") or "").strip()
    if not rules_raw:
        if not os.getenv("ENFORCE_ORIGIN"):
            return True
        return req_host == urlparse(bot["url"]).netloc.split(":")[0].lower()
    for pat in re_split_hosts(rules_raw):
        if pat == "*" or req_host == pat or (pat.startswith("*.") and req_host.endswith(pat[1:])):
            return True
    return False

def re_split_hosts(raw: str) -> list[str]:
    return [p.strip().lower().split("://")[-1].split("/")[0].split(":")[0] for p in raw.replace("\n", ",").split(",") if p.strip()]

@app.post("/api/bots", dependencies=[Depends(require_admin)])
async def create_bot(b: NewBot, bg: BackgroundTasks):
    if not b.url.startswith("http"):
        raise HTTPException(400, "URL must start with http(s)")
    try:
        await crawler.check_url_allowed(b.url)
    except crawler.UnsafeURL as e:
        raise HTTPException(400, str(e))
    bot_id = uuid.uuid4().hex[:10]
    max_pages = _clamp_pages(b.max_pages, b.deep, b.unlimited)
    name = b.name.strip() or urlparse(b.url).netloc.removeprefix("www.")
    db_file = store.create_bot(bot_id, b.url, max_pages, name, deep=b.deep)
    bg.add_task(build, bot_id, b.url, max_pages, b.deep)
    return {"id": bot_id, "db_file": db_file}

@app.get("/api/bots/{bot_id}", dependencies=[Depends(require_admin)])
def get_bot(bot_id: str):
    bot = store.get_bot(bot_id)
    if not bot:
        raise HTTPException(404)
    return bot

@app.patch("/api/bots/{bot_id}", dependencies=[Depends(require_admin)])
def update_bot(bot_id: str, p: BotPatch):
    bot = get_bot(bot_id)
    updates = {}
    for k in ("name", "greeting", "system_prompt", "color", "allowed_origins", "contact_info", "aliases", "chat_model"):
        v = getattr(p, k)
        if v is not None:
            updates[k] = v.strip()
    if p.starters is not None:
        updates["starters"] = json.dumps([s.strip() for s in p.starters if s.strip()][:5])
    if p.refresh_hours is not None:
        updates["refresh_hours"] = max(0, min(p.refresh_hours, 720))
    if p.deep is not None:
        updates["deep"] = int(p.deep)
    if p.unlimited is True:
        updates["max_pages"] = 0
    elif p.max_pages is not None or p.unlimited is False:
        is_deep = p.deep if p.deep is not None else bool(bot.get("deep"))
        val = p.max_pages if p.max_pages is not None else (40 if p.unlimited is False and (bot.get("max_pages") or 0) == 0 else bot.get("max_pages"))
        updates["max_pages"] = _clamp_pages(val, is_deep)
    if updates:
        with store.conn(bot_id) as c:
            c.execute(f"update bots set {','.join(k+'=?' for k in updates)} where id=?", (*updates.values(), bot_id))
    return get_bot(bot["id"])

@app.get("/api/bots", dependencies=[Depends(require_admin)])
def list_bots():
    return store.list_bots()

@app.post("/api/bots/{bot_id}/refresh", dependencies=[Depends(require_admin)])
async def refresh(bot_id: str, bg: BackgroundTasks):
    bot = get_bot(bot_id)
    is_deep = bool(bot.get("deep"))
    max_pages = _clamp_pages(bot.get("max_pages"), is_deep)
    with store.conn(bot_id) as c:
        c.execute("update bots set status='queued', pages=0, error=null where id=?", (bot_id,))
    bg.add_task(build, bot_id, bot["url"], max_pages, is_deep)
    return {"ok": True}

@app.post("/api/bots/{bot_id}/stop", dependencies=[Depends(require_admin)])
def stop_crawl(bot_id: str):
    get_bot(bot_id)
    _stop_flags.add(bot_id)
    return {"ok": True}

@app.delete("/api/bots/{bot_id}", dependencies=[Depends(require_admin)])
def delete_bot(bot_id: str):
    store.delete_bot(bot_id)
    return {"ok": True}

@app.get("/api/bots/{bot_id}/export", dependencies=[Depends(require_admin)])
def export_bot_data(bot_id: str, format: str = "jsonl"):
    bot = get_bot(bot_id)
    pages = store.load_crawled_pages(bot_id)
    stem = (bot.get("db_file") or bot_id).removesuffix(".db")
    fmt = format.lower()
    if fmt == "md":
        body = "\n\n---\n\n".join(f"# {p.get('title') or p.get('url')}\nSource: {p.get('url')}\n\n{p.get('text','')}" for p in pages)
        return Response(body, media_type="text/markdown; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{stem}_crawled.md"'})
    if fmt == "json":
        payload = json.dumps({"bot": bot, "pages": pages}, ensure_ascii=False, indent=2)
        return Response(payload, media_type="application/json; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{stem}_crawled.json"'})
    body = "".join(json.dumps(p, ensure_ascii=False) + "\n" for p in pages)
    return Response(body, media_type="application/x-ndjson; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{stem}_crawled.jsonl"'})

@app.get("/api/bots/{bot_id}/docs", dependencies=[Depends(require_admin)])
def list_docs(bot_id: str):
    get_bot(bot_id)
    return store.list_manual_docs(bot_id)

@app.post("/api/bots/{bot_id}/docs", dependencies=[Depends(require_admin)])
async def add_doc(bot_id: str, doc: ManualDoc):
    get_bot(bot_id)
    if len(doc.text.strip()) < 5:
        raise HTTPException(400, "Content too short")
    doc_id = await store.add_manual_doc(bot_id, doc.title, doc.text, doc.url)
    return {"id": doc_id}

class BulkDocs(BaseModel):
    items: list[ManualDoc]

@app.post("/api/bots/{bot_id}/docs/bulk", dependencies=[Depends(require_admin)])
async def add_docs_bulk(bot_id: str, body: BulkDocs):
    get_bot(bot_id)
    added = await store.add_manual_docs_bulk(bot_id, [d.model_dump() for d in body.items])
    return {"added": added}

@app.delete("/api/bots/{bot_id}/docs/{doc_id}", dependencies=[Depends(require_admin)])
def delete_doc(bot_id: str, doc_id: int):
    get_bot(bot_id)
    store.delete_manual_doc(bot_id, doc_id)
    return {"ok": True}

@app.get("/api/bots/{bot_id}/analytics", dependencies=[Depends(require_admin)])
def analytics(bot_id: str):
    get_bot(bot_id)
    return store.get_analytics(bot_id)

@app.get("/api/bots/{bot_id}/unanswered", dependencies=[Depends(require_admin)])
def unanswered(bot_id: str):
    get_bot(bot_id)
    with store.conn(bot_id) as c:
        return [r["q"] for r in c.execute("select q from questions where bot_id=? and answered=0", (bot_id,))]

@app.get("/api/bots/{bot_id}/leads", dependencies=[Depends(require_admin)])
def leads(bot_id: str):
    get_bot(bot_id)
    return store.list_leads(bot_id)

@app.post("/api/bots/{bot_id}/eval", dependencies=[Depends(require_admin)])
async def run_eval(bot_id: str):
    bot = get_bot(bot_id)
    if bot["status"] != "ready":
        raise HTTPException(400, "Bot not ready")
    return await store.eval_retrieval(bot_id)

@app.get("/api/bots/{bot_id}/pages", dependencies=[Depends(require_admin)])
def list_pages(bot_id: str):
    get_bot(bot_id)
    return store.list_pages(bot_id)

@app.get("/api/bots/{bot_id}/pages/{page_id}", dependencies=[Depends(require_admin)])
def get_page(bot_id: str, page_id: int):
    get_bot(bot_id)
    p = store.get_page(bot_id, page_id)
    if not p:
        raise HTTPException(404)
    return p

@app.get("/api/bots/{bot_id}/crawls", dependencies=[Depends(require_admin)])
def list_crawls(bot_id: str):
    get_bot(bot_id)
    return store.list_crawl_runs(bot_id)

@app.get("/api/bots/{bot_id}/conversations", dependencies=[Depends(require_admin)])
def conversations(bot_id: str, limit: int = 50):
    get_bot(bot_id)
    return store.list_conversations(bot_id, max(1, min(limit, 500)))

@app.post("/api/bots/{bot_id}/reembed", dependencies=[Depends(require_admin)])
async def reembed(bot_id: str):
    get_bot(bot_id)
    return {"embedded": await store.reembed_missing(bot_id)}

@app.get("/api/widget/{bot_id}")
def widget_config(bot_id: str):
    b = store.get_bot(bot_id)
    if not b:
        raise HTTPException(404)
    return {
        "id": b["id"],
        "ready": b["status"] == "ready",
        "name": b.get("name") or "Ask us anything",
        "greeting": b.get("greeting") or "Hi! How can I help?",
        "color": b.get("color") or "#1b7a6e",
        "starters": b.get("starters") or [],
        "contact_info": b.get("contact_info") or "",
    }

def _source_label(p: dict) -> str:
    if p.get("is_manual"):
        return p.get("heading") or "Custom FAQ"
    heading = (p.get("heading") or "").strip()
    title = (p.get("title") or "").strip()
    path = urlparse(p.get("url") or "").path.strip("/")
    slug = path.split("/")[-1].rsplit(".", 1)[0].replace("-", " ").replace("_", " ").strip().title() if path else "Home"
    if heading and len(heading) <= 50 and heading.lower() != title.lower():
        return f"{heading} ({slug})" if slug and slug.lower() not in heading.lower() else heading
    return f"{title} · {slug}" if title and slug and slug.lower() not in title.lower() else (title or slug)

hits = defaultdict(list)

def _client_ip(req: Request) -> str:
    if os.getenv("TRUST_PROXY") in ("1", "true", "yes"):
        fwd = req.headers.get("x-forwarded-for", "").split(",")[0].strip()
        if fwd:
            return fwd
    return req.client.host if req.client else "unknown"

def _rate_limit(req: Request, bucket: str, limit: int, window: float = 60.0):
    key = f"{bucket}:{_client_ip(req)}"
    now = time.time()
    hits[key] = [t for t in hits[key] if now - t < window]
    if len(hits[key]) >= limit:
        raise HTTPException(429, "Too many requests")
    hits[key].append(now)
    if len(hits) > 50_000:  # bound memory under abuse
        for k in [k for k, v in hits.items() if not v or now - v[-1] > window]:
            hits.pop(k, None)

@app.post("/api/chat")
async def chat(c: Chat, req: Request):
    _rate_limit(req, "chat", int(os.getenv("CHAT_RATE_LIMIT", "20")))
    t0 = time.time()
    bot = store.get_bot(c.bot_id)
    if not bot or bot["status"] != "ready":
        raise HTTPException(404, "Bot not ready")
    if not _origin_allowed(req.headers.get("origin"), bot):
        raise HTTPException(403, "Origin not allowed")
    if llm.is_smalltalk(c.message):
        ans = await llm.chat_smalltalk(c.message, c.history, bot["url"], bot=bot)
        return {"answer": ans, "sources": [], "question_id": None, "answered": True}
    passages = await store.search(c.bot_id, c.message, history=c.history, aliases=bot.get("aliases") or "")
    ans = await llm.answer(c.message, c.history, passages, bot["url"], bot=bot)
    is_unanswered = not passages or llm.looks_unanswered(ans)
    seen, sources = set(), []
    if not is_unanswered:
        for p in passages:
            key = p["url"] or f"manual:{p['heading']}"
            if key not in seen:
                seen.add(key)
                sources.append({"title": _source_label(p), "url": p["url"]})
    qid = store.log_question(c.bot_id, c.message, not is_unanswered, answer=ans, sources=sources,
                             session_id=c.session_id, latency_ms=int((time.time() - t0) * 1000),
                             model=bot.get("chat_model") or llm._ACTIVE_MODEL or llm.LLM_MODEL)
    return {"answer": ans, "sources": sources, "question_id": qid, "answered": not is_unanswered}

@app.post("/api/feedback")
def feedback(f: Feedback, req: Request):
    _rate_limit(req, "feedback", 60)
    store.record_feedback(f.question_id, f.score, bot_id=f.bot_id)
    return {"ok": True}

_EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}$")

@app.post("/api/leads")
def create_lead(lead: LeadIn, req: Request):
    _rate_limit(req, "leads", 5)
    if not store.get_bot(lead.bot_id):
        raise HTTPException(404, "Bot not found")
    if not _EMAIL_RE.match(lead.email.strip()) or len(lead.email) > 254:
        raise HTTPException(400, "Valid email required")
    lid = store.add_lead(lead.bot_id, lead.name[:200], lead.email, lead.message[:4000],
                         session_id=lead.session_id, page_url=lead.page_url)
    return {"id": lid, "ok": True}

_ollama_proc: Optional[subprocess.Popen] = None

@app.post("/api/server/start", dependencies=[Depends(require_admin)])
async def start_server():
    global _ollama_proc
    async with httpx.AsyncClient(timeout=2) as c:
        _, _, up = await llm.resolve_model(c)
    if up:
        return await health()
    ollama_bin = shutil.which("ollama")
    if not ollama_bin:
        raise HTTPException(400, "Ollama is not installed on this machine")
    log_f = open(os.path.join(store.BASE_DIR, "ollama.log"), "ab")
    _ollama_proc = subprocess.Popen([ollama_bin, "serve"], stdout=log_f, stderr=subprocess.STDOUT, start_new_session=True)
    for _ in range(16):
        await asyncio.sleep(0.5)
        async with httpx.AsyncClient(timeout=2) as c:
            _, _, up = await llm.resolve_model(c)
        if up:
            break
    return await health()

@app.post("/api/server/stop", dependencies=[Depends(require_admin)])
async def stop_server():
    global _ollama_proc
    if _ollama_proc and _ollama_proc.poll() is None:
        _ollama_proc.terminate()
        try:
            _ollama_proc.wait(timeout=4)
        except Exception:
            _ollama_proc.kill()
    _ollama_proc = None
    subprocess.run(["pkill", "-f", "ollama serve"], check=False)
    for _ in range(8):
        await asyncio.sleep(0.3)
        async with httpx.AsyncClient(timeout=1.5) as c:
            _, _, up = await llm.resolve_model(c)
        if not up:
            break
    return await health()

class ModelChoice(BaseModel):
    model: str

@app.post("/api/server/model", dependencies=[Depends(require_admin)])
async def set_model(body: ModelChoice):
    llm.set_active_model(body.model)
    return await health()

@app.get("/api/health")
async def health():
    async with httpx.AsyncClient(timeout=3) as c:
        model, models, server_up = await llm.resolve_model(c)
    embed_model = await store.resolve_embed_model() if server_up else os.getenv("EMBED_MODEL")
    chat_models = [m for m in models if not any(h in m.lower() for h in llm._EMBED_HINTS)]
    installed = chat_models if server_up else llm.list_ollama_cli_models()
    return {
        "server": server_up,
        "models": models,
        "installed_models": installed,
        "chat_model": model,
        "embed_model": embed_model,
        "auth_required": bool(os.getenv("ADMIN_KEY")),
    }

@app.get("/")
def home():
    return FileResponse(os.path.join(store.PACKAGE_DIR, "static", "index.html"))

app.mount("/static", StaticFiles(directory=os.path.join(store.PACKAGE_DIR, "static")), name="static")
