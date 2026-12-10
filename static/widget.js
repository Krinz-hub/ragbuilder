/* Embed: <script src="https://YOUR_HOST/static/widget.js" data-bot="BOT_ID" data-color="#4f46e5" data-title="Ask us anything"></script> */
(function () {
  const s = document.currentScript, bot = s.dataset.bot, color = s.dataset.color || "#4f46e5", title = s.dataset.title || "Ask us anything";
  const api = new URL(s.src).origin, history = [];
  document.querySelectorAll("[data-rag-widget]").forEach((n) => n.remove());
  const host = document.createElement("div"); host.dataset.ragWidget = bot; document.body.appendChild(host);
  const root = host.attachShadow({ mode: "open" });  // isolates styles from the host site
  root.innerHTML = `<style>
    *{box-sizing:border-box;font-family:system-ui,sans-serif}
    #b{position:fixed;right:20px;bottom:20px;width:56px;height:56px;border-radius:50%;border:0;background:${color};color:#fff;font-size:24px;cursor:pointer;box-shadow:0 4px 14px #0004}
    #p{position:fixed;right:20px;bottom:88px;width:min(360px,calc(100vw - 40px));height:480px;background:#fff;border-radius:14px;box-shadow:0 8px 30px #0003;display:none;flex-direction:column;overflow:hidden}
    #h{background:${color};color:#fff;padding:12px 14px;font-weight:600}
    #m{flex:1;overflow:auto;padding:12px;display:flex;flex-direction:column;gap:8px}
    .u,.a{max-width:85%;padding:8px 11px;border-radius:12px;font-size:14px;line-height:1.4;white-space:pre-wrap;color:#111}
    .u{align-self:flex-end;background:${color};color:#fff}.a{align-self:flex-start;background:#f1f1f4}
    .a a{color:${color};font-size:12px;display:block}
    #f{display:flex;border-top:1px solid #eee}#i{flex:1;border:0;padding:12px;font-size:14px;outline:0}
    #f button{border:0;background:none;color:${color};font-weight:600;padding:0 14px;cursor:pointer}
  </style><button id="b">💬</button>
  <div id="p"><div id="h">Ask us anything</div><div id="m"></div>
  <form id="f"><input id="i" placeholder="Type your question…" autocomplete="off"><button>Send</button></form></div>`;
  const $ = (id) => root.getElementById(id), m = $("m"); $("h").textContent = title;
  const add = (cls, text) => { const d = document.createElement("div"); d.className = cls; d.textContent = text; m.appendChild(d); m.scrollTop = m.scrollHeight; return d; };
  $("b").onclick = () => { const p = $("p"); p.style.display = p.style.display === "flex" ? "none" : "flex"; if (!m.children.length) add("a", "Hi! How can I help?"); };
  $("f").onsubmit = async (e) => {
    e.preventDefault(); const q = $("i").value.trim(); if (!q) return; $("i").value = ""; add("u", q);
    const w = add("a", "…");
    try {
      const r = await fetch(api + "/api/chat", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ bot_id: bot, message: q, history }) });
      if (!r.ok) throw new Error(r.status); const j = await r.json();
      w.textContent = j.answer; history.push({ role: "user", content: q }, { role: "assistant", content: j.answer });
      j.sources.slice(0, 3).forEach((x) => { const a = document.createElement("a"); a.href = x.url; a.target = "_blank"; a.textContent = "↗ " + x.title; w.appendChild(a); });
    } catch (err) { w.textContent = "Sorry, something went wrong."; }
  };
})();
