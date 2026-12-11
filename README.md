<p align="center">
  <img src="ragbuilder/static/logo.svg" alt="RAG Builder Logo" width="84" />
</p>

<h1 align="center">RAG Builder</h1>

<p align="center">
  <strong>100% local, zero-API-key Website-to-Chatbot RAG platform.</strong><br/>
  Crawl any website or PDF corpus → store per-site SQLite knowledge bases → hybrid retrieval → grounded local LLM chat → embeddable widget, analytics, and lead capture.
</p>

---

## Screenshots

### Chat Workspace & Build Panel
![RAG Builder Dashboard and Chat Workspace](docs/screenshots/dashboard.png)

### Per-Bot Customization, Model Selection & Aliases
![RAG Builder Customize Tab](docs/screenshots/customize.png)

### Analytics, Leads & Local Retrieval Evaluation
![RAG Builder Analytics and Evaluation Tab](docs/screenshots/analytics.png)

---

## End-to-End Workflow

```mermaid
flowchart LR
    U["Website URL"] --> A["1. Discovery & Crawl<br/>(Standard / Deep / Unlimited)"]
    A --> B["2. Hygiene & Extraction<br/>(HTML, PDF, JSON-LD, Tel/Mailto,<br/>Soft-404 & PII Filter)"]
    B --> C["3. Per-Site Storage<br/>(rags/&lt;site&gt;.db + _pages.jsonl)"]
    C --> D["4. Chunk & Index<br/>(Heading + Sentence Overlap,<br/>Dedup, Optional Local Embeddings)"]
    D --> E["5. Hybrid Retrieval<br/>(Field-Weighted Stemmed BM25 +<br/>Char 3-Gram / Dense Cosine +<br/>Per-URL Diversity Cap)"]
    E --> F["6. Grounded Local Chat<br/>(Small-Talk + Structured Markdown +<br/>Refusal Tracking)"]
    F --> G["7. Dashboard, Widget & ROI<br/>(Feedback, Leads, Analytics, Eval)"]
```

---

## Key Features

### 1. Accurate, Polite, Fast Crawling (`crawler.py`)
- **Concurrent & polite**: 4 parallel workers (`CRAWL_CONCURRENCY`) behind a shared throttle that honours `robots.txt` `Crawl-delay`, backs off on `429` (`Retry-After`), and retries timeouts / `5xx` with backoff.
- **Clean extraction**: main-content extraction with a heading-preserving fallback for landing pages and card grids, cookie-banner / menu-line removal, tables kept, page metadata (description, language, published date).
- **Knows what *not* to index**: `<meta name="robots" content="noindex">` and `X-Robots-Tag`, `rel="nofollow"`, `<link rel="canonical">`, crawler traps (`/cart`, `/wp-admin`, `?replytocom=`, session IDs, endless calendar/filter query variants), exact duplicates and near-duplicates (64-bit SimHash).
- **Structured data**: JSON-LD `FAQPage` becomes clean `Q:`/`A:` pairs; organisation address, phone, opening hours, prices are captured; `tel:`/`mailto:` footer links in every mode.
- **JavaScript sites**: single-page apps (React/Next/Vue/Angular shells) are detected and rendered automatically when Playwright is installed, using one shared browser per crawl.
- **Safe to host**: SSRF guard on every request *and redirect hop* — cloud-metadata addresses are always blocked; set `BLOCK_PRIVATE_URLS=1` on a public server to also block private/loopback networks.
- **Crawl report**: every run records pages fetched/indexed and why others were skipped (robots, noindex, junk, duplicates, HTTP errors), visible under **Pages & crawls**.
- **Standard, Deep, and Unlimited Modes**:
  - **Standard**: Respects `robots.txt` and `sitemap.xml`, strips tracking query parameters (`utm_*`, `fbclid`, `gclid`), deduplicates `http://`/`https://` copies, and crawls up to `200` pages.
  - **Deep Crawler** (`deep=True`, up to `500` pages): Parses `.pdf` documents (`pypdf`), `.docx` files, `.txt`/`.md`/`.csv`/`.json` files, nested XML sitemap indexes, RSS/Atom feeds, `<script type="application/ld+json">` structured data, `data-href`/`data-url`/`iframe`/JS links, `tel:`/`mailto:` header & footer contacts, subdomains (`*.domain`), and optional Playwright JS rendering.
  - **No Page & Depth Limit** (`max_pages=0` / `unlimited=True`): Crawls the entire reachable host with a live **Stop & index** control to finish early and index everything collected so far.
- **Two-Tier Priority Queue**: Crawls high-signal content pages and documents before repetitive `?id=` / `/news/` / `/blog/` pagination.
- **Ingestion Hygiene**: Filters out HTTP `4xx`/`5xx` responses, soft-404 pages (`"page not found"`, `"web server is down"`), garbled low-alpha PDFs, sensitive PII filenames (`ssn`, `passport`, `payroll`, `student_records`, etc.), and timestamp-prefixed duplicate PDF uploads.

### 2. Per-Website SQLite Knowledge Base (`store.py`)
- **Incremental re-crawls**: unchanged pages are skipped, changed pages are re-chunked, removed pages are deleted, and embeddings are reused for every chunk whose text did not change — refreshing a large site costs almost nothing.
- **Fast search at any size**: SQLite FTS5 (porter stemming) replaces scoring every chunk in Python — ~180× faster on a 20,000-chunk site (3.8 s → 22 ms per question). Embeddings are stored as compact float32 BLOBs and searched with an in-memory cache (NumPy-accelerated when installed).
- **Automatic upgrade**: existing `rags/*.db` files from older versions are migrated in place on first open (schema version in `PRAGMA user_version`).
- **Per-Site SQLite Files**: Every website gets its own self-contained database under `rags/<website>.db` (e.g., `rags/hsm.edu.np.db`, with automatic suffixing if multiple bots target the same host) using SQLite `WAL` mode.
- **Reusable Raw Exports**: Every crawl saves `rags/<website>_pages.jsonl` on disk automatically, and `GET /api/bots/{bot_id}/export` lets you download crawled data anytime in **JSONL**, **Markdown**, or **JSON**.

### 3. Chunking & Hybrid Local Retrieval (`store.py`)
- **Section-aware chunks**: each chunk keeps its heading path (e.g. `Pricing › Everest Base Camp`), tiny sibling sections (pricing cards, short FAQs) are merged so a chunk always has context, and headings inside code blocks are ignored.
- **Intent hints**: stop-word questions like "how much…", "where are you…", "when are you open…" are mapped to price / location / hours terms.
- **Smart Chunking**: Splits on `#`–`######` headings with `1200`-char caps, `160`-char bounded overlap, single-line sentence splitting (for newline-free pages), short-section retention (`>= 12` chars), and cross-page boilerplate MD5 deduplication.
- **100% Local Hybrid Search**:
  - Lightweight zero-dependency English suffix stemmer + universal domain synonyms (pricing, location, contact, services, hours, signup, policies) + per-bot custom **Aliases / Synonyms** (`alias = canonical term`).
  - Field-weighted BM25 (`1.8×` boost on URL slug + title + heading), core-page & recency weighting, and a char 3-gram cosine similarity signal when running without dense embeddings.
  - Optional local vector embeddings (`EMBED_MODEL`, or auto-detected from Ollama if installed) fused via Reciprocal Rank Fusion (RRF).
  - **Per-URL Diversity Cap** (max 2 chunks per URL when other matching pages exist) and conversational follow-up query expansion from prior turns.

### 4. Grounded, Structured Local Generation & Model Controls (`llm.py`, `app.py`)
- **Zero Cloud Dependencies**: Connects to any local OpenAI-compatible server (`http://localhost:11434/v1` for Ollama, LM Studio, llama.cpp, vLLM).
- **In-UI Server & Model Management**:
  - **Start server / Stop server** buttons directly in the header (`POST /api/server/start`, `POST /api/server/stop`).
  - **Installed Model Selector** in the header (`POST /api/server/model`) and per-bot model overrides in **Customize**, detecting installed Ollama models both live and via local manifests when the server is stopped.
- **Conversational + Structured Output**:
  - Naturally handles greetings, thanks, and conversational check-ins (`chat_smalltalk`) without logging them as unanswered gaps.
  - Enforces focused, structured Markdown answers (summary, headings, lists, fenced code blocks) rendered safely in both the dashboard and embeddable widget.
  - Refusal detection (`looks_unanswered`) suppresses irrelevant source links and logs true knowledge gaps to **Unanswered questions**.
  - Auto-generates site-specific **starter question chips** after indexing finishes.

### 5. Customer-Ready & Saleable Capabilities (`app.py`, `static/widget.js`, `static/index.html`)
- **Custom Branding & Persona**: Per-bot name, widget color, greeting message, custom instructions (`system_prompt`), starter questions, fallback contact info, and scheduled auto-refresh (`24h` or weekly).
- **Custom Knowledge & FAQ Overrides**: Add manual Q&As (`is_manual=1`, `1.25×` boost) via **Knowledge & FAQs** or bulk import (`POST /api/bots/{bot_id}/docs/bulk`); manual entries survive site re-crawls. One-click **+ Add FAQ answer** from any unanswered question.
- **Domain Locking & Admin Auth**: Per-bot `allowed_origins` (supports exact domains and `*.domain.com` wildcards) plus optional `ADMIN_KEY` (`X-Admin-Key`) protecting management/analytics endpoints while keeping public chat/widget endpoints open.
- **Visitor Feedback, Leads & Evaluation**: Built-in 👍/👎 ratings, visitor contact/lead capture form inside `static/widget.js`, **Analytics & Leads** metrics (`Answer rate`, `Helpful rate`, `Leads`), and a fast local retrieval evaluator (`Hit@5`, `MRR`, out-of-scope guard).

---

### Database layout (`rags/<website>.db`)

| Table | What it holds |
|---|---|
| `bots` | Bot settings, branding, status |
| `pages` | One row per crawled document: URL, title, description, language, published date, content hash, word count, compressed full text |
| `chunks` | Retrieval units linked to `pages`: position, heading path, text hash, float32 embedding + model name |
| `chunks_fts` | FTS5 keyword index, kept in sync by triggers |
| `crawl_runs` | Every crawl/refresh: new / changed / unchanged / removed pages, chunks embedded / reused, crawl report |
| `questions` | Every visitor question with answer, sources, session, latency and 👍/👎 (full transcripts) |
| `leads` | Visitor contact requests with session and page URL |

---

## Quick Start

### Prerequisites
- **Python 3.9+**
- **[Ollama](https://ollama.com/)** (or any local OpenAI-compatible server such as LM Studio, llama.cpp, or vLLM)

### Option A: Install as a Python Package (Recommended)
```bash
pip install git+https://github.com/Krinz-hub/ragbuilder.git
ragbuilder --open
```

Or install locally in editable mode from a clone:
```bash
git clone https://github.com/Krinz-hub/ragbuilder.git
cd ragbuilder
pip install -e .
ragbuilder --open
```

### Option B: One-Time Script Setup
```bash
./setup.sh
```
This creates `.venv`, installs the `ragbuilder` package (`pyproject.toml`), creates `rags/`, reuses an existing local Ollama chat model (or pulls `qwen2.5:7b-instruct` if none is installed), and writes `.env`.

Optional setup flags:
- `WITH_JS=1 ./setup.sh` — install Playwright + Chromium for JS-heavy single-page apps
- `CHAT_MODEL=llama3.1:8b ./setup.sh` — pull a specific chat model
- `EMBED_MODEL=bge-m3 ./setup.sh` — pull a local embedding model (set `EMBED_MODEL=""` to skip)
- `SKIP_OLLAMA=1 ./setup.sh` — skip Ollama setup

### Start RAG Builder
```bash
./start.sh
```
Opens `http://127.0.0.1:8000` (auto-starts Ollama unless `SKIP_OLLAMA=1`).

Or run directly via CLI / Docker:
```bash
ragbuilder --host 127.0.0.1 --port 8000 --rags-dir ./rags
# or with Docker:
docker build -t ragbuilder .
docker run -p 8000:8000 -v $(pwd)/rags:/data/rags ragbuilder
```

---

## Configuration (Environment Variables)

| Variable | Default | Description |
|---|---|---|
| `LLM_BASE` | `http://localhost:11434/v1` | OpenAI-compatible local LLM endpoint |
| `LLM_MODEL` | `qwen2.5:7b-instruct` (auto-detects installed model if unset) | Default local chat model |
| `LLM_API_KEY` | `local` | Optional bearer token for local server |
| `EMBED_BASE` | `http://localhost:11434/v1` | OpenAI-compatible local embeddings endpoint |
| `EMBED_MODEL` | unset (auto-detects or falls back to BM25 + char-3gram) | Local embedding model (e.g. `bge-m3`, `nomic-embed-text`) |
| `RAGS_DIR` | `rags` | Directory where `<website>.db` and `<website>_pages.jsonl` are stored |
| `ADMIN_KEY` | unset (open local mode) | Protects `/api/bots*` and `/api/server/*` via `X-Admin-Key` header |
| `USE_PLAYWRIGHT` | `auto` | `auto`: render JS-only pages when Playwright is installed · `1`: also render any thin page · `0`: never |
| `ENFORCE_ORIGIN` | unset | Set `1` to lock bots with blank `allowed_origins` to their own domain |
| `CRAWL_CONCURRENCY` | `4` | Parallel crawl workers (1–16); request starts are still rate-limited |
| `BLOCK_PRIVATE_URLS` | unset | Set `1` on public servers to refuse crawling private / loopback addresses |
| `TRUST_PROXY` | unset | Set `1` behind a reverse proxy so rate limits use `X-Forwarded-For` |
| `CHAT_RATE_LIMIT` | `20` | Chat requests per minute per visitor IP |

---

## API Reference

| Area | Method & Path | Description |
|---|---|---|
| **Bots** | `POST /api/bots` | Create & start crawling a bot (`url`, `max_pages`, `name`, `deep`, `unlimited`) |
| | `GET /api/bots`, `GET /api/bots/{id}` | List bots or inspect status, chunk counts, and files |
| | `PATCH /api/bots/{id}` | Update branding, `chat_model`, `aliases`, `starters`, `allowed_origins`, schedule |
| | `POST /api/bots/{id}/refresh`, `/stop` | Re-read site or stop an active crawl & index collected pages |
| | `GET /api/bots/{id}/export?format=jsonl\|md\|json` | Download crawled pages |
| | `DELETE /api/bots/{id}` | Delete bot and its `rags/<website>.db` + `_pages.jsonl` files |
| **Knowledge** | `GET/POST/DELETE /api/bots/{id}/docs` | Manage persistent custom FAQs / overrides |
| | `POST /api/bots/{id}/docs/bulk` | Bulk-import Q&A or knowledge entries |
| **Chat & Widget** | `GET /api/widget/{id}` | Public live widget config |
| | `POST /api/chat` | Grounded RAG + small-talk chat endpoint (rate-limited, origin-checked) |
| | `POST /api/feedback`, `POST /api/leads` | Record 👍/👎 feedback and visitor leads |
| **Pages & Crawls** | `GET /api/bots/{id}/pages`, `/pages/{page_id}` | Indexed pages, and one page's text + chunks |
| | `GET /api/bots/{id}/crawls` | Crawl history with per-run report |
| | `POST /api/bots/{id}/reembed` | Embed chunks missing vectors (e.g. after installing an embedding model) |
| **Analytics & Eval** | `GET /api/bots/{id}/analytics`, `/leads`, `/unanswered` | Metrics, top questions, leads, and unanswered gaps |
| | `GET /api/bots/{id}/conversations` | Visitor sessions with full Q&A transcripts |
| | `POST /api/bots/{id}/eval` | Local retrieval readiness benchmark (`Hit@5`, `MRR`, out-of-scope guard) |
| **Server & Health** | `GET /api/health`, `POST /api/server/start\|stop\|model` | Check status, manage Ollama, and switch installed local models |

---

## Embed on Any Website

Paste the snippet from **Add to your site** before `</body>`:

```html
<script src="https://YOUR_HOST/static/widget.js" data-bot="BOT_ID"></script>
```

Branding, greeting, color, and starter chips sync automatically from `/api/widget/{bot_id}`.

---

## Project Structure

```text
ragbuilder/
├── pyproject.toml          # PEP 621 package metadata & `ragbuilder` CLI entrypoint
├── Dockerfile              # Container build for self-hosted deployments
├── ragbuilder/
│   ├── app.py              # FastAPI API, origin lock, scheduler, server/model endpoints
│   ├── cli.py              # `ragbuilder` CLI launcher
│   ├── crawler.py          # Standard, deep (PDF/JSON-LD/feeds/contacts), and unlimited crawler
│   ├── store.py            # Per-site SQLite storage, chunking, hybrid BM25 + embeddings, eval
│   ├── llm.py              # Local OpenAI-compatible generation, small-talk, starter generation
│   └── static/
│       ├── index.html      # Brutalist dark-theme dashboard & chat workspace
│       ├── widget.js       # Shadow-DOM embeddable chat widget with feedback & lead capture
│       └── logo.svg        # Transparent brutalist SVG logo
├── app.py / store.py / ... # Thin compatibility shims for `uvicorn app:app`
├── tests/                  # pytest suite + a fixture website (run: pip install -e ".[dev]" && pytest)
├── docs/screenshots/       # UI screenshots used in README
├── setup.sh                # One-time setup script
└── start.sh                # Startup launcher
```

---

## Development

```bash
pip install -e ".[dev]"
pytest -q
```

The suite crawls a local fixture website (`tests/fixtures/site`) that contains duplicates, near-duplicates, `noindex` pages, a soft 404, `robots.txt` exclusions, crawler traps, JSON-LD FAQs, a pricing card grid, a `.docx` file and a JavaScript-only page, then checks extraction, indexing, incremental re-crawls, migration from old databases, and the HTTP API. CI runs it on Python 3.9–3.13.

## License

[MIT](LICENSE)
