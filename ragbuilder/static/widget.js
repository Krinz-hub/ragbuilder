/* Embed: <script src="https://YOUR_HOST/static/widget.js" data-bot="BOT_ID"></script> */
(function () {
  const s = document.currentScript, bot = s.dataset.bot;
  const overrideColor = s.dataset.color || "", overrideTitle = s.dataset.title || "";
  let color = overrideColor || "#ECCAB1", title = overrideTitle || "Ask us anything", greeting = "Hi! How can I help?", starters = [];
  const api = new URL(s.src).origin, history = [];
  const sid = (() => { const k = "rag_sid_" + bot; try { let v = sessionStorage.getItem(k); if (!v) { v = Math.random().toString(36).slice(2) + Date.now().toString(36); sessionStorage.setItem(k, v); } return v; } catch (e) { return Math.random().toString(36).slice(2); } })();
  document.querySelectorAll("[data-rag-widget]").forEach((n) => n.remove());
  const host = document.createElement("div"); host.dataset.ragWidget = bot; document.body.appendChild(host);
  const root = host.attachShadow({ mode: "open" });
  root.innerHTML = `<style>
    *{box-sizing:border-box;border-radius:0;font-family:ui-sans-serif,system-ui,sans-serif}
    #b{position:fixed;right:20px;bottom:20px;width:56px;height:56px;border:3px solid #090C1A;background:${color};color:#1C2242;font-size:24px;font-weight:800;cursor:pointer;box-shadow:5px 5px 0 #090C1A;z-index:2147483000}
    #p{position:fixed;right:20px;bottom:88px;width:min(370px,calc(100vw - 40px));height:510px;background:#1C2242;color:#F6ECE3;border:3px solid #090C1A;box-shadow:7px 7px 0 #090C1A;display:none;flex-direction:column;overflow:hidden;z-index:2147483000}
    #h{background:${color};color:#1C2242;padding:12px 14px;font-family:ui-monospace,monospace;font-weight:800;text-transform:uppercase;border-bottom:3px solid #090C1A;display:flex;justify-content:space-between;align-items:center;gap:8px}
    #hb{border:2px solid #090C1A;background:#507494;color:#fff;padding:4px 9px;font-size:11px;font-weight:800;text-transform:uppercase;cursor:pointer;box-shadow:2px 2px 0 #090C1A}
    #m{flex:1;overflow:auto;padding:12px;display:flex;flex-direction:column;gap:10px;background:#13172E}
    .u,.a{max-width:86%;padding:9px 12px;font-size:14px;line-height:1.4;border:3px solid #090C1A;box-shadow:4px 4px 0 #090C1A}
    .u{align-self:flex-end;background:${color};color:#1C2242;font-weight:600;white-space:pre-wrap}.a{align-self:flex-start;background:#252D54;color:#F6ECE3}
    .a p{margin:0 0 7px}.a p:last-of-type{margin-bottom:0}
    .a .md-h{display:block;font-family:ui-monospace,monospace;font-size:11px;text-transform:uppercase;color:#ECCAB1;margin:8px 0 3px}
    .a ul,.a ol{margin:4px 0 7px;padding-left:18px}.a li{margin:2px 0}
    .a code.ic{font-family:ui-monospace,monospace;font-size:12px;background:#13172E;color:#ECCAB1;padding:1px 4px;border:1px solid #090C1A}
    .a pre.code{margin:6px 0;padding:8px 10px;background:#0D1022;color:#ECCAB1;border:2px solid #090C1A;font-family:ui-monospace,monospace;font-size:12px;white-space:pre;overflow:auto}
    .a a,.src{color:#ECCAB1;font-family:ui-monospace,monospace;font-size:12px;display:block;margin-top:5px;text-decoration:none;font-weight:700}.a a:hover{text-decoration:underline}
    .fb{display:flex;gap:6px;margin-top:6px}.fb button{border:2px solid #090C1A;background:#754E3F;padding:2px 8px;font-size:11px;font-weight:700;cursor:pointer;color:#fff;box-shadow:2px 2px 0 #090C1A}
    .fb button.on{background:#667456;color:#fff}
    .chips{display:flex;flex-wrap:wrap;gap:6px}.chip{border:3px solid #090C1A;background:#754E3F;padding:5px 10px;font-size:12px;font-weight:700;cursor:pointer;color:#F6ECE3;box-shadow:3px 3px 0 #090C1A}
    .chip:hover{background:${color};color:#1C2242}
    #lead{display:none;padding:12px;border-top:3px solid #090C1A;background:#1C2242;flex-direction:column;gap:8px}
    #lead input,#lead textarea{width:100%;padding:8px;border:3px solid #090C1A;background:#13172E;color:#F6ECE3;font:inherit;font-size:13px}
    #lead button{border:3px solid #090C1A;background:${color};color:#1C2242;padding:8px;font-weight:800;text-transform:uppercase;cursor:pointer;box-shadow:3px 3px 0 #090C1A}
    #f{display:flex;border-top:3px solid #090C1A;background:#1C2242}#i{flex:1;border:0;background:transparent;color:#F6ECE3;padding:12px;font-size:14px;outline:0}
    #f button{border:0;border-left:3px solid #090C1A;background:${color};color:#1C2242;font-family:ui-monospace,monospace;font-weight:800;text-transform:uppercase;padding:0 16px;cursor:pointer}
  </style><button id="b" aria-label="Open chat">💬</button>
  <div id="p"><div id="h"><span id="ht"></span><button id="hb" type="button">Contact</button></div><div id="m"></div>
  <form id="lead"><input id="ln" placeholder="Your name"><input id="le" type="email" required placeholder="Your email *"><textarea id="lm" rows="2" placeholder="How can we help?"></textarea><button>Send message</button></form>
  <form id="f"><input id="i" placeholder="Type your question…" autocomplete="off"><button>Send</button></form></div>`;
  const $ = (id) => root.getElementById(id), m = $("m");
  const applyTheme = () => {
    $("ht").textContent = title;
    $("b").style.background = color; $("h").style.background = color;
    root.querySelector("#f button").style.background = color;
    root.querySelector("#f button").style.color = "#1C2242";
    root.querySelector("#lead button").style.background = color;
  };
  applyTheme();
  const ready = fetch(api + "/api/widget/" + bot).then((r) => r.ok ? r.json() : null).then((cfg) => {
    if (!cfg) return;
    if (!overrideColor && cfg.color) color = cfg.color;
    if (!overrideTitle && cfg.name) title = cfg.name;
    if (cfg.greeting) greeting = cfg.greeting;
    if (Array.isArray(cfg.starters)) starters = cfg.starters;
    applyTheme();
  }).catch(() => {});

  const escHtml = (t) => String(t || "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  const inlineMd = (t) => escHtml(t).replace(/`([^`]+)`/g, '<code class="ic">$1</code>').replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  const setAnswer = (node, text) => {
    const blocks = [];
    const holder = String(text || "").replace(/```(\w*)[ \t]*\n?([\s\S]*?)```/g, (_, _l, code) => {
      const idx = blocks.length;
      blocks.push(`<pre class="code"><code>${escHtml(code.replace(/\n$/, ""))}</code></pre>`);
      return `\n@@CODE${idx}@@\n`;
    });
    const out = []; let listType = null;
    const closeList = () => { if (listType) { out.push(`</${listType}>`); listType = null; } };
    for (const raw of holder.split("\n")) {
      const ln = raw.trim();
      const cm = ln.match(/^@@CODE(\d+)@@$/);
      if (cm) { closeList(); out.push(blocks[+cm[1]]); continue; }
      if (!ln) { closeList(); continue; }
      const hm = ln.match(/^#{1,4}\s+(.+)$/);
      if (hm) { closeList(); out.push(`<h4 class="md-h">${inlineMd(hm[1])}</h4>`); continue; }
      const ulm = ln.match(/^[-*•]\s+(.+)$/);
      if (ulm) { if (listType !== "ul") { closeList(); listType = "ul"; out.push("<ul>"); } out.push(`<li>${inlineMd(ulm[1])}</li>`); continue; }
      const olm = ln.match(/^\d+\.\s+(.+)$/);
      if (olm) { if (listType !== "ol") { closeList(); listType = "ol"; out.push("<ol>"); } out.push(`<li>${inlineMd(olm[1])}</li>`); continue; }
      closeList(); out.push(`<p>${inlineMd(ln)}</p>`);
    }
    closeList();
    node.innerHTML = out.join("") || `<p>${escHtml(text)}</p>`;
  };
  const add = (cls, text) => { const d = document.createElement("div"); d.className = cls; if (cls === "u") d.textContent = text; else setAnswer(d, text); m.appendChild(d); m.scrollTop = m.scrollHeight; return d; };
  const ask = async (q) => {
    root.querySelectorAll(".chips").forEach((c) => c.remove());
    add("u", q);
    const w = add("a", "…");
    try {
      const r = await fetch(api + "/api/chat", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ bot_id: bot, message: q, history, session_id: sid }) });
      if (!r.ok) throw new Error(r.status);
      const j = await r.json();
      setAnswer(w, j.answer);
      history.push({ role: "user", content: q }, { role: "assistant", content: j.answer });
      (j.sources || []).slice(0, 3).forEach((x) => {
        if (x.url) { const a = document.createElement("a"); a.href = x.url; a.target = "_blank"; a.rel = "noopener"; a.textContent = "↗ " + x.title; w.appendChild(a); }
        else { const sp = document.createElement("span"); sp.className = "src"; sp.textContent = "↗ " + x.title; w.appendChild(sp); }
      });
      if (j.question_id) {
        const fb = document.createElement("div"); fb.className = "fb";
        [1, -1].forEach((sc) => {
          const btn = document.createElement("button"); btn.type = "button"; btn.textContent = sc > 0 ? "👍" : "👎";
          btn.onclick = () => {
            fetch(api + "/api/feedback", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ bot_id: bot, question_id: j.question_id, score: sc }) }).catch(() => {});
            fb.querySelectorAll("button").forEach((b) => b.classList.remove("on")); btn.classList.add("on");
          };
          fb.appendChild(btn);
        });
        if (j.answered === false) {
          const cb = document.createElement("button"); cb.type = "button"; cb.textContent = "Leave contact";
          cb.onclick = () => { $("lm").value = q; $("lead").style.display = "flex"; };
          fb.appendChild(cb);
        }
        w.appendChild(fb);
      }
    } catch (err) { w.textContent = "Sorry, something went wrong."; }
  };

  $("b").onclick = async () => {
    const p = $("p"); p.style.display = p.style.display === "flex" ? "none" : "flex";
    if (!m.children.length) {
      await ready;
      add("a", greeting);
      if (starters.length) {
        const cw = document.createElement("div"); cw.className = "chips";
        starters.slice(0, 4).forEach((st) => {
          const ch = document.createElement("button"); ch.type = "button"; ch.className = "chip"; ch.textContent = st;
          ch.onclick = () => ask(st); cw.appendChild(ch);
        });
        m.appendChild(cw);
      }
    }
  };
  $("hb").onclick = () => { const l = $("lead"); l.style.display = l.style.display === "flex" ? "none" : "flex"; };
  $("lead").onsubmit = async (e) => {
    e.preventDefault();
    const email = $("le").value.trim(); if (!email) return;
    const r = await fetch(api + "/api/leads", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ bot_id: bot, name: $("ln").value.trim(), email, message: $("lm").value.trim(), session_id: sid, page_url: location.href }) }).catch(() => null);
    if (!r || !r.ok) { add("a", "Sorry, that didn't go through. Please check your email address and try again."); return; }
    $("ln").value = ""; $("le").value = ""; $("lm").value = ""; $("lead").style.display = "none";
    add("a", "Thanks! We've received your contact info and will follow up.");
  };
  $("f").onsubmit = async (e) => {
    e.preventDefault(); const q = $("i").value.trim(); if (!q) return; $("i").value = "";
    await ask(q);
  };
})();
