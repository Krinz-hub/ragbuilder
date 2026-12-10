"""RAG Builder API. Run: uvicorn app:app --reload"""
import uuid, time, os, httpx
from urllib.parse import urlparse
from collections import defaultdict
from fastapi import FastAPI, BackgroundTasks, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from pydantic import BaseModel
import store, crawler, llm

store.init()
app = FastAPI(title="RAG Builder")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

class NewBot(BaseModel):
    url: str
    max_pages: int = 40
class Chat(BaseModel):
    bot_id: str
    message: str
    history: list = []

async def build(bot_id, url, max_pages):
    def upd(**kw):
        with store.conn() as c:
            c.execute(f"update bots set {','.join(k+'=?' for k in kw)} where id=?", (*kw.values(), bot_id))
    try:
        upd(status="crawling")
        pages = await crawler.crawl(url, max_pages, on_progress=lambda n: upd(pages=n))
        if not pages: raise RuntimeError("No readable content found (try USE_PLAYWRIGHT=1)")
        upd(status="indexing")
        await store.index_pages(bot_id, pages)
        upd(status="ready", pages=len(pages))
    except Exception as e:
        upd(status="error", error=str(e))

@app.post("/api/bots")
async def create_bot(b: NewBot, bg: BackgroundTasks):
    if not b.url.startswith("http"): raise HTTPException(400, "URL must start with http(s)")
    bot_id = uuid.uuid4().hex[:10]
    max_pages = max(1, min(b.max_pages, 200))
    with store.conn() as c:
        c.execute("insert into bots(id,url,status,max_pages) values(?,?,?,?)", (bot_id, b.url, "queued", max_pages))
    bg.add_task(build, bot_id, b.url, max_pages)
    return {"id": bot_id}

_BOT_SQL = "select b.*, (select count(*) from chunks c where c.bot_id = b.id) as chunks from bots b"

@app.get("/api/bots/{bot_id}")
def get_bot(bot_id: str):
    with store.conn() as c:
        r = c.execute(_BOT_SQL + " where b.id=?", (bot_id,)).fetchone()
    if not r: raise HTTPException(404)
    return dict(r)

hits = defaultdict(list)
@app.post("/api/chat")
async def chat(c: Chat, req: Request):
    ip = req.client.host if req.client else "unknown"; now = time.time()
    hits[ip] = [t for t in hits[ip] if now - t < 60]
    if len(hits[ip]) >= 20: raise HTTPException(429, "Too many requests")
    hits[ip].append(now)
    with store.conn() as db:
        bot = db.execute("select * from bots where id=?", (c.bot_id,)).fetchone()
    if not bot or bot["status"] != "ready": raise HTTPException(404, "Bot not ready")
    origin = req.headers.get("origin")  # set ENFORCE_ORIGIN=1 to lock bot to its own site
    if os.getenv("ENFORCE_ORIGIN") and origin and urlparse(origin).netloc.split(":")[0] not in (
            urlparse(bot["url"]).netloc.split(":")[0], "localhost", "127.0.0.1"):
        raise HTTPException(403, "Origin not allowed")
    passages = await store.search(c.bot_id, c.message, history=c.history)
    ans = await llm.answer(c.message, c.history, passages, bot["url"])
    unanswered = not passages or llm.looks_unanswered(ans)
    with store.conn() as db:
        db.execute("insert into questions(bot_id,q,answered) values(?,?,?)", (c.bot_id, c.message, int(not unanswered)))
    seen, sources = set(), []
    if not unanswered:
        for p in passages:
            if p["url"] not in seen: seen.add(p["url"]); sources.append({"title": p["title"], "url": p["url"]})
    return {"answer": ans, "sources": sources}

@app.get("/api/bots/{bot_id}/unanswered")
def unanswered(bot_id: str):
    with store.conn() as c:
        return [r["q"] for r in c.execute("select q from questions where bot_id=? and answered=0", (bot_id,))]

@app.get("/api/bots")
def list_bots():
    with store.conn() as c:
        return [dict(r) for r in c.execute(_BOT_SQL + " order by b.rowid desc")]

@app.post("/api/bots/{bot_id}/refresh")
async def refresh(bot_id: str, bg: BackgroundTasks):
    bot = get_bot(bot_id)
    max_pages = max(1, min(bot.get("max_pages") or 40, 200))
    with store.conn() as c: c.execute("update bots set status='queued', pages=0, error=null where id=?", (bot_id,))
    bg.add_task(build, bot_id, bot["url"], max_pages)
    return {"ok": True}

@app.delete("/api/bots/{bot_id}")
def delete_bot(bot_id: str):
    with store.conn() as c:
        for t in ("chunks", "questions"): c.execute(f"delete from {t} where bot_id=?", (bot_id,))
        c.execute("delete from bots where id=?", (bot_id,))
    return {"ok": True}

@app.get("/api/health")
async def health():
    async with httpx.AsyncClient(timeout=3) as c:
        model, models, server_up = await llm.resolve_model(c)
    embed_model = await store.resolve_embed_model() if server_up else os.getenv("EMBED_MODEL")
    return {"server": server_up, "models": models, "chat_model": model, "embed_model": embed_model}

@app.get("/")
def home(): return FileResponse("static/index.html")
app.mount("/static", StaticFiles(directory="static"), name="static")
