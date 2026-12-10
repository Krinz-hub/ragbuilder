/* Embed: <script src="https://YOUR_HOST/static/widget.js" data-bot="BOT_ID"></script> */
(function () {
  const s = document.currentScript, bot = s.dataset.bot;
  const overrideColor = s.dataset.color || "", overrideTitle = s.dataset.title || "";
  let color = overrideColor || "#2dd4bf", title = overrideTitle || "Ask us anything", greeting = "Hi! How can I help?", starters = [];
  const api = new URL(s.src).origin, history = [];
  document.querySelectorAll("[data-rag-widget]").forEach((n) => n.remove());
  const host = document.createElement("div"); host.dataset.ragWidget = bot; document.body.appendChild(host);
  const root = host.attachShadow({ mode: "open" });
  root.innerHTML = `<style>
    *{box-sizing:border-box;font-family:system-ui,sans-serif}
    #b{position:fixed;right:20px;bottom:20px;width:56px;height:56px;border-radius:14px;border:2px solid #06070a;background:${color};color:#071412;font-size:24px;cursor:pointer;box-shadow:4px 4px 0 #06070a;z-index:2147483000}
    #p{position:fixed;right:20px;bottom:88px;width:min(370px,calc(100vw - 40px));height:510px;background:#181c25;color:#f4f5f7;border:2px solid #343b4d;border-radius:14px;box-shadow:6px 6px 0 #06070a;display:none;flex-direction:column;overflow:hidden;z-index:2147483000}
    #h{background:${color};color:#071412;padding:12px 14px;font-weight:800;border-bottom:2px solid #06070a;display:flex;justify-content:space-between;align-items:center;gap:8px}
    #hb{border:2px solid #06070a;background:#181c25;color:#f4f5f7;border-radius:7px;padding:3px 9px;font-size:12px;font-weight:700;cursor:pointer;box-shadow:2px 2px 0 #06070a}
    #m{flex:1;overflow:auto;padding:12px;display:flex;flex-direction:column;gap:10px;background:#101218}
    .u,.a{max-width:86%;padding:9px 12px;border-radius:10px;font-size:14px;line-height:1.4;white-space:pre-wrap;border:2px solid #06070a;box-shadow:3px 3px 0 #06070a}
    .u{align-self:flex-end;background:${color};color:#071412;font-weight:500}.a{align-self:flex-start;background:#212633;color:#f4f5f7;border-color:#343b4d}
    .a a,.src{color:${color};font-size:12px;display:block;margin-top:4px;text-decoration:none;font-weight:600}.a a:hover{text-decoration:underline}
    .fb{display:flex;gap:6px;margin-top:6px}.fb button{border:1.5px solid #343b4d;background:#181c25;border-radius:6px;padding:2px 8px;font-size:11px;cursor:pointer;color:#f4f5f7}
    .fb button.on{background:${color};color:#071412;border-color:#06070a}
    .chips{display:flex;flex-wrap:wrap;gap:6px}.chip{border:2px solid #343b4d;background:#212633;border-radius:99px;padding:5px 10px;font-size:12px;font-weight:600;cursor:pointer;color:#f4f5f7;box-shadow:2px 2px 0 #06070a}
    .chip:hover{border-color:${color};color:${color}}
    #lead{display:none;padding:12px;border-top:2px solid #343b4d;background:#181c25;flex-direction:column;gap:8px}
    #lead input,#lead textarea{width:100%;padding:8px;border:2px solid #343b4d;background:#212633;color:#f4f5f7;border-radius:7px;font:inherit;font-size:13px}
    #lead button{border:2px solid #06070a;background:${color};color:#071412;padding:8px;border-radius:7px;font-weight:700;cursor:pointer;box-shadow:2px 2px 0 #06070a}
    #f{display:flex;border-top:2px solid #343b4d;background:#181c25}#i{flex:1;border:0;background:transparent;color:#f4f5f7;padding:12px;font-size:14px;outline:0}
    #f button{border:0;background:none;color:${color};font-weight:800;padding:0 14px;cursor:pointer}
  </style><button id="b" aria-label="Open chat">💬</button>
  <div id="p"><div id="h"><span id="ht"></span><button id="hb" type="button">Contact</button></div><div id="m"></div>
  <form id="lead"><input id="ln" placeholder="Your name"><input id="le" type="email" required placeholder="Your email *"><textarea id="lm" rows="2" placeholder="How can we help?"></textarea><button>Send message</button></form>
  <form id="f"><input id="i" placeholder="Type your question…" autocomplete="off"><button>Send</button></form></div>`;
  const $ = (id) => root.getElementById(id), m = $("m");
  const applyTheme = () => {
    $("ht").textContent = title;
    $("b").style.background = color; $("h").style.background = color;
    root.querySelector("#f button").style.color = color;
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

  const add = (cls, text) => { const d = document.createElement("div"); d.className = cls; d.textContent = text; m.appendChild(d); m.scrollTop = m.scrollHeight; return d; };
  const ask = async (q) => {
    root.querySelectorAll(".chips").forEach((c) => c.remove());
    add("u", q);
    const w = add("a", "…");
    try {
      const r = await fetch(api + "/api/chat", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ bot_id: bot, message: q, history }) });
      if (!r.ok) throw new Error(r.status);
      const j = await r.json();
      w.textContent = j.answer;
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
    await fetch(api + "/api/leads", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ bot_id: bot, name: $("ln").value.trim(), email, message: $("lm").value.trim() }) });
    $("ln").value = ""; $("le").value = ""; $("lm").value = ""; $("lead").style.display = "none";
    add("a", "Thanks! We've received your contact info and will follow up.");
  };
  $("f").onsubmit = async (e) => {
    e.preventDefault(); const q = $("i").value.trim(); if (!q) return; $("i").value = "";
    await ask(q);
  };
})();
