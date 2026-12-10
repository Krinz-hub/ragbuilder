"""RAG Builder API. Run: uvicorn app:app --reload"""
import asyncio, contextlib, json, os, time, uuid, httpx
from collections import defaultdict
from contextlib import asynccontextmanager
from urllib.parse import urlparse
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import crawler, llm, store

store.init()

async def _scheduler():
    while True:
        await asyncio.sleep(60)
        try:
            now = time.time()
            with store.conn() as c:
                due = [
                    dict(r) for r in c.execute(
                        "select * from bots where refresh_hours > 0 and status = 'ready' "
                        "and (last_crawled_at = 0 or (? - last_crawled_at) >= refresh_hours * 3600)",
                        (now,),
                    )
                ]
            for b in due:
                with store.conn() as c:
                    c.execute("update bots set status='queued', pages=0, error=null where id=?", (b["id"],))
                asyncio.create_task(build(b["id"], b["url"], max(1, min(b.get("max_pages") or 40, 200))))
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

def require_admin(x_admin_key: str | None = Header(default=None)):
    key = os.getenv("ADMIN_KEY")
    if key and x_admin_key != key:
        raise HTTPException(401, "Admin key required")

class NewBot(BaseModel):
    url: str
    max_pages: int = 40
    name: str = ""

class BotPatch(BaseModel):
    name: str | None = None
    greeting: str | None = None
    system_prompt: str | None = None
    color: str | None = None
    starters: list[str] | None = None
    allowed_origins: str | None = None
    contact_info: str | None = None
    refresh_hours: int | None = None
    max_pages: int | None = None

class Chat(BaseModel):
    bot_id: str
    message: str
    history: list = []

class ManualDoc(BaseModel):
    title: str
    text: str
    url: str = ""

class Feedback(BaseModel):
    question_id: int
    score: int

class LeadIn(BaseModel):
    bot_id: str
    name: str = ""
    email: str
    message: str = ""

async def build(bot_id, url, max_pages):
    def upd(**kw):
        with store.conn() as c:
            c.execute(f"update bots set {','.join(k+'=?' for k in kw)} where id=?", (*kw.values(), bot_id))
    try:
        upd(status="crawling")
        pages = await crawler.crawl(url, max_pages, on_progress=lambda n: upd(pages=n))
        if not pages:
            raise RuntimeError("No readable content found (try USE_PLAYWRIGHT=1)")
        upd(status="indexing")
        await store.index_pages(bot_id, pages)
        upd(status="ready", pages=len(pages), last_crawled_at=time.time())
    except Exception as e:
        upd(status="error", error=str(e))

def _bot_dict(r) -> dict:
    d = dict(r)
    try:
        d["starters"] = json.loads(d.get("starters") or "[]")
    except Exception:
        d["starters"] = []
    return d

def _origin_allowed(origin: str | None, bot: dict) -> bool:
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

_BOT_SQL = (
    "select b.*, "
    "(select count(*) from chunks c where c.bot_id = b.id) as chunks, "
    "(select count(*) from chunks c where c.bot_id = b.id and coalesce(c.is_manual,0)=1) as manual_chunks "
    "from bots b"
)

@app.post("/api/bots", dependencies=[Depends(require_admin)])
async def create_bot(b: NewBot, bg: BackgroundTasks):
    if not b.url.startswith("http"):
        raise HTTPException(400, "URL must start with http(s)")
    bot_id = uuid.uuid4().hex[:10]
    max_pages = max(1, min(b.max_pages, 200))
    name = b.name.strip() or urlparse(b.url).netloc.removeprefix("www.")
    with store.conn() as c:
        c.execute(
            "insert into bots(id,url,status,max_pages,name) values(?,?,?,?,?)",
            (bot_id, b.url, "queued", max_pages, name),
        )
    bg.add_task(build, bot_id, b.url, max_pages)
    return {"id": bot_id}

@app.get("/api/bots/{bot_id}", dependencies=[Depends(require_admin)])
def get_bot(bot_id: str):
    with store.conn() as c:
        r = c.execute(_BOT_SQL + " where b.id=?", (bot_id,)).fetchone()
    if not r:
        raise HTTPException(404)
    return _bot_dict(r)

@app.patch("/api/bots/{bot_id}", dependencies=[Depends(require_admin)])
def update_bot(bot_id: str, p: BotPatch):
    bot = get_bot(bot_id)
    updates = {}
    for k in ("name", "greeting", "system_prompt", "color", "allowed_origins", "contact_info"):
        v = getattr(p, k)
        if v is not None:
            updates[k] = v.strip()
    if p.starters is not None:
        updates["starters"] = json.dumps([s.strip() for s in p.starters if s.strip()][:5])
    if p.refresh_hours is not None:
        updates["refresh_hours"] = max(0, min(p.refresh_hours, 720))
    if p.max_pages is not None:
        updates["max_pages"] = max(1, min(p.max_pages, 200))
    if updates:
        with store.conn() as c:
            c.execute(f"update bots set {','.join(k+'=?' for k in updates)} where id=?", (*updates.values(), bot_id))
    return get_bot(bot["id"])

@app.get("/api/bots", dependencies=[Depends(require_admin)])
def list_bots():
    with store.conn() as c:
        return [_bot_dict(r) for r in c.execute(_BOT_SQL + " order by b.rowid desc")]

@app.post("/api/bots/{bot_id}/refresh", dependencies=[Depends(require_admin)])
async def refresh(bot_id: str, bg: BackgroundTasks):
    bot = get_bot(bot_id)
    max_pages = max(1, min(bot.get("max_pages") or 40, 200))
    with store.conn() as c:
        c.execute("update bots set status='queued', pages=0, error=null where id=?", (bot_id,))
    bg.add_task(build, bot_id, bot["url"], max_pages)
    return {"ok": True}

@app.delete("/api/bots/{bot_id}", dependencies=[Depends(require_admin)])
def delete_bot(bot_id: str):
    with store.conn() as c:
        for t in ("chunks", "questions", "leads"):
            c.execute(f"delete from {t} where bot_id=?", (bot_id,))
        c.execute("delete from bots where id=?", (bot_id,))
    return {"ok": True}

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
    with store.conn() as c:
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

@app.get("/api/widget/{bot_id}")
def widget_config(bot_id: str):
    with store.conn() as c:
        r = c.execute("select * from bots where id=?", (bot_id,)).fetchone()
    if not r:
        raise HTTPException(404)
    b = _bot_dict(r)
    return {
        "id": b["id"],
        "ready": b["status"] == "ready",
        "name": b.get("name") or "Ask us anything",
        "greeting": b.get("greeting") or "Hi! How can I help?",
        "color": b.get("color") or "#1b7a6e",
        "starters": b.get("starters") or [],
        "contact_info": b.get("contact_info") or "",
    }

hits = defaultdict(list)
@app.post("/api/chat")
async def chat(c: Chat, req: Request):
    ip = req.client.host if req.client else "unknown"; now = time.time()
    hits[ip] = [t for t in hits[ip] if now - t < 60]
    if len(hits[ip]) >= 20:
        raise HTTPException(429, "Too many requests")
    hits[ip].append(now)
    with store.conn() as db:
        r = db.execute("select * from bots where id=?", (c.bot_id,)).fetchone()
    if not r or r["status"] != "ready":
        raise HTTPException(404, "Bot not ready")
    bot = _bot_dict(r)
    if not _origin_allowed(req.headers.get("origin"), bot):
        raise HTTPException(403, "Origin not allowed")
    passages = await store.search(c.bot_id, c.message, history=c.history)
    ans = await llm.answer(c.message, c.history, passages, bot["url"], bot=bot)
    is_unanswered = not passages or llm.looks_unanswered(ans)
    qid = store.log_question(c.bot_id, c.message, not is_unanswered)
    seen, sources = set(), []
    if not is_unanswered:
        for p in passages:
            key = p["url"] or f"manual:{p['heading']}"
            if key not in seen:
                seen.add(key)
                sources.append({"title": p["heading"] if p.get("is_manual") else p["title"], "url": p["url"]})
    return {"answer": ans, "sources": sources, "question_id": qid, "answered": not is_unanswered}

@app.post("/api/feedback")
def feedback(f: Feedback):
    store.record_feedback(f.question_id, f.score)
    return {"ok": True}

@app.post("/api/leads")
def create_lead(lead: LeadIn):
    with store.conn() as db:
        r = db.execute("select id from bots where id=?", (lead.bot_id,)).fetchone()
    if not r:
        raise HTTPException(404, "Bot not found")
    if "@" not in lead.email:
        raise HTTPException(400, "Valid email required")
    lid = store.add_lead(lead.bot_id, lead.name, lead.email, lead.message)
    return {"id": lid, "ok": True}

@app.get("/api/health")
async def health():
    async with httpx.AsyncClient(timeout=3) as c:
        model, models, server_up = await llm.resolve_model(c)
    embed_model = await store.resolve_embed_model() if server_up else os.getenv("EMBED_MODEL")
    return {
        "server": server_up,
        "models": models,
        "chat_model": model,
        "embed_model": embed_model,
        "auth_required": bool(os.getenv("ADMIN_KEY")),
    }

@app.get("/")
def home():
    return FileResponse("static/index.html")

app.mount("/static", StaticFiles(directory="static"), name="static")
