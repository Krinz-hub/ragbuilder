import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(rags_dir, monkeypatch):
    monkeypatch.setenv("EMBED_MODEL", "")
    monkeypatch.delenv("ADMIN_KEY", raising=False)
    from ragbuilder import app as app_mod, llm
    monkeypatch.setattr(llm, "LLM_BASE", "http://127.0.0.1:9/v1")   # no local LLM in CI: exercise the fallbacks
    app_mod.hits.clear()
    with TestClient(app_mod.app) as c:
        yield c


def test_full_bot_lifecycle(client, site):
    r = client.post("/api/bots", json={"url": site.base + "/", "max_pages": 50})
    assert r.status_code == 200
    bid = r.json()["id"]
    bot = client.get(f"/api/bots/{bid}").json()          # background build ran inside TestClient
    assert bot["status"] == "ready", bot.get("error")
    assert bot["page_count"] >= 6 and bot["last_crawl"]["status"] == "done"
    assert bot["starters"]                                # fallback starters without an LLM

    pages = client.get(f"/api/bots/{bid}/pages").json()
    assert any(p["url"].endswith("/pricing.html") and p["chunks"] >= 1 for p in pages)
    detail = client.get(f"/api/bots/{bid}/pages/{pages[0]['id']}").json()
    assert detail["text"] and detail["chunks"]

    run = client.get(f"/api/bots/{bid}/crawls").json()[0]
    assert run["pages_new"] == bot["page_count"] and run["stats"]["skipped_robots"] >= 1

    r = client.post("/api/chat", json={"bot_id": bid, "message": "How much is the Langtang trek?", "session_id": "abc"}).json()
    assert "780" in r["answer"] and r["sources"]
    client.post("/api/feedback", json={"bot_id": bid, "question_id": r["question_id"], "score": 1})
    conv = client.get(f"/api/bots/{bid}/conversations").json()
    assert conv[0]["sid"] == "abc" and conv[0]["turns"][0]["answer"]
    an = client.get(f"/api/bots/{bid}/analytics").json()
    assert an["helpful_count"] == 1 and an["sessions"] == 1

    assert client.post("/api/leads", json={"bot_id": bid, "email": "not-an-email"}).status_code == 400
    assert client.post("/api/leads", json={"bot_id": bid, "email": "a@b.co", "page_url": "https://x"}).status_code == 200

    # Re-crawl: nothing changed, so nothing is re-indexed.
    client.post(f"/api/bots/{bid}/refresh")
    run2 = client.get(f"/api/bots/{bid}/crawls").json()[0]
    assert run2["id"] != run["id"] and run2["pages_unchanged"] == run["pages_indexed"] and run2["pages_changed"] == 0

    exp = client.get(f"/api/bots/{bid}/export?format=jsonl")
    assert exp.status_code == 200 and exp.text.count("\n") == bot["page_count"]


def test_rejects_unsafe_urls(client):
    r = client.post("/api/bots", json={"url": "http://169.254.169.254/latest/meta-data/"})
    assert r.status_code == 400


def test_lead_rate_limit(client, site):
    bid = client.post("/api/bots", json={"url": site.base + "/", "max_pages": 2}).json()["id"]
    codes = [client.post("/api/leads", json={"bot_id": bid, "email": f"u{i}@ex.com"}).status_code for i in range(7)]
    assert codes[:5] == [200] * 5 and codes[-1] == 429
