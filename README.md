# RAG Builder (MVP, local AI)
URL -> crawl (robots/sitemap aware) -> clean Markdown -> heading-aware chunks -> hybrid search (BM25 + local embeddings) -> grounded chat with a local LLM -> embeddable widget.
No cloud API keys needed.

## Run
    # 1. Install Ollama (https://ollama.com), then pull models:
    ollama pull qwen2.5:7b-instruct     # chat model (try llama3.1:8b, or a 3B model for weak hardware)
    ollama pull bge-m3                  # multilingual embeddings (good for Hindi/Punjabi); or nomic-embed-text

    # 2. Start the app
    pip install -r requirements.txt
    export EMBED_MODEL=bge-m3           # omit to use keyword (BM25) search only
    uvicorn app:app --reload            # open http://localhost:8000

## Config (env vars)
| Var | Default | Notes |
|---|---|---|
| LLM_BASE | http://localhost:11434/v1 | any OpenAI-compatible server (Ollama, LM Studio :1234, llama.cpp, vLLM) |
| LLM_MODEL | qwen2.5:7b-instruct | |
| EMBED_MODEL | (unset = BM25 only) | e.g. bge-m3 |
| EMBED_BASE | http://localhost:11434/v1 | |
| USE_PLAYWRIGHT | unset | 1 = render JS-heavy pages |
| ENFORCE_ORIGIN | unset | 1 = bot only answers from its own site |

## Local-model tips
- Ollama's default context window can be small (~4k tokens). Retrieval sends 5 chunks (~2k tokens), which fits; if you raise chunk size or top-k, raise num_ctx too.
- Small models (<=3B) hallucinate more. Keep temperature low (already 0.1), and prefer 7-8B+ if hardware allows.
- If the local server is down, the bot degrades to showing the closest page excerpt instead of failing.
- Re-index a site after changing EMBED_MODEL (vectors from different models are not comparable).

## Not yet built
Auth + multi-tenant, billing, domain-ownership verification, scheduled re-crawl, reranker, pgvector, eval harness, analytics.
Only crawl sites you own or have permission for.
