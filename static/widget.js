/* JBN Media chat widget. Embed:
 *   <script src="https://ASSISTANT-HOST/static/widget.js" data-shop="SHOP_ID" defer></script>
 * Optional: data-open="true" opens the panel on load; data-bottom="96" lifts the bubble (px from the
 * bottom, e.g. above the site's own WhatsApp button); data-name="Shop" data-color="#7a1d3f" show the bubble
 * at once, before the server answers (it may be waking up). Page API: window.JBNChat.open() / close() / ask(text).
 * Vanilla JS in a Shadow DOM (no styles leak in or out). Every message is shown with textContent. */
(function () {
  "use strict";
  var script = document.currentScript || document.querySelector('script[src*="widget.js"][data-shop]');
  if (!script || window.JBNChat) return;
  var shop = script.getAttribute("data-shop");
  if (!shop) return;
  var base = new URL(script.src, location.href).origin;
  var startOpen = script.getAttribute("data-open") === "true";
  var lift = Math.min(400, Math.max(0, parseInt(script.getAttribute("data-bottom"), 10) || 20));
  var HEX = /^#[0-9a-fA-F]{6}$/, preName = script.getAttribute("data-name"), preColor = script.getAttribute("data-color");
  var eager = !!(preName || preColor);

  function store(key, value) {
    try {
      if (value === undefined) return JSON.parse(localStorage.getItem(key));
      localStorage.setItem(key, JSON.stringify(value));
    } catch (e) { return null; }
  }
  function newId() {
    if (window.crypto && crypto.randomUUID) return crypto.randomUUID().replace(/-/g, "");
    var s = ""; for (var i = 0; i < 32; i++) s += Math.floor(Math.random() * 16).toString(16);
    return s;
  }
  var sidKey = "jbnchat:sid:" + shop, logKey = "jbnchat:log:" + shop;
  var sid = store(sidKey);
  if (typeof sid !== "string" || !/^[A-Za-z0-9_-]{8,64}$/.test(sid)) { sid = newId(); store(sidKey, sid); }
  var history = store(logKey);
  if (!Array.isArray(history)) history = [];

  var CSS = [
    ":host{all:initial}",
    "*{box-sizing:border-box;font-family:system-ui,-apple-system,'Segoe UI',Roboto,sans-serif}",
    ".bub{position:fixed;right:20px;bottom:var(--b);width:60px;height:60px;border-radius:50%;border:0;cursor:pointer;",
    "background:var(--c);color:#fff;box-shadow:0 6px 20px rgba(0,0,0,.25);display:flex;align-items:center;",
    "justify-content:center;z-index:2147483000}",
    ".bub svg{width:28px;height:28px;fill:currentColor}",
    ".pan{position:fixed;right:20px;bottom:calc(var(--b) + 72px);width:370px;height:560px;max-height:calc(100vh - var(--b) - 92px);",
    "background:#fff;color:#1c1c1c;border-radius:16px;box-shadow:0 12px 40px rgba(0,0,0,.25);display:none;",
    "flex-direction:column;overflow:hidden;z-index:2147483001;font-size:15px;line-height:1.45}",
    ".pan.on{display:flex}",
    ".hd{background:var(--c);color:#fff;padding:14px 16px;display:flex;align-items:center;gap:10px}",
    ".hd b{display:block;font-size:16px}.hd small{opacity:.85;font-size:12px}",
    ".hd.br{border-bottom:3px solid var(--g);padding:10px 12px}",
    ".lg{display:inline-block;background:#fff;border-radius:10px;padding:4px 6px;line-height:0}",
    ".lg img{height:46px;width:auto;display:block}",
    ".hd .tg{display:block;margin-top:5px;color:var(--g);opacity:1;font-size:12.5px;font-weight:600;font-style:italic}",
    ".m .pic{display:block;line-height:0;margin:0 0 8px}",
    ".m .pic img{display:block;width:100%;max-width:300px;height:auto;border-radius:8px;border:1px solid #e6e3dc}",
    ".x{margin-left:auto;background:none;border:0;color:#fff;font-size:26px;line-height:1;cursor:pointer;padding:4px 8px}",
    ".msgs{flex:1;overflow-y:auto;padding:14px;display:flex;flex-direction:column;gap:8px;background:#f6f6f4}",
    ".m{max-width:85%;padding:9px 12px;border-radius:14px;white-space:pre-wrap;word-wrap:break-word}",
    ".a{background:#fff;border:1px solid #e6e3dc;align-self:flex-start;border-bottom-left-radius:4px}",
    ".u{background:var(--c);color:#fff;align-self:flex-end;border-bottom-right-radius:4px}",
    ".a a{color:var(--c);word-break:break-all}",
    ".wa{display:inline-block;margin-top:8px;background:#25d366;color:#0b2e1a!important;font-weight:600;",
    "text-decoration:none;padding:8px 12px;border-radius:999px;word-break:normal!important}",
    ".typ{align-self:flex-start;background:#fff;border:1px solid #e6e3dc;border-radius:14px;padding:12px 14px;display:none}",
    ".typ.on{display:flex;gap:4px}",
    ".typ i{width:7px;height:7px;border-radius:50%;background:#999;animation:b 1.2s infinite}",
    ".typ i:nth-child(2){animation-delay:.2s}.typ i:nth-child(3){animation-delay:.4s}",
    "@keyframes b{0%,60%,100%{opacity:.3;transform:none}30%{opacity:1;transform:translateY(-3px)}}",
    "form{display:flex;gap:8px;padding:10px;border-top:1px solid #e6e3dc;background:#fff}",
    "textarea{flex:1;resize:none;border:1px solid #d9d5cc;border-radius:12px;padding:9px 11px;font-size:16px;",
    "max-height:110px;outline:none;color:#1c1c1c;background:#fff}",
    "textarea:focus{border-color:var(--c)}",
    ".s{border:0;border-radius:12px;background:var(--c);color:#fff;padding:0 16px;font-size:15px;cursor:pointer}",
    ".s:disabled{opacity:.5;cursor:default}",
    ".st{display:none;font-size:12px;color:#777;text-align:center;padding:2px 8px}.st.on{display:block}",
    ".ft{font-size:11px;color:#888;text-align:center;padding:0 0 8px;background:#fff}",
    ".ft a{color:inherit}",
    "@media (max-width:480px){.pan{right:0;bottom:0;width:100%;height:100%;max-height:none;border-radius:0}",
    ".pan.on~.bub{display:none}}"
  ].join("");

  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text) e.textContent = text;
    return e;
  }

  var host = el("div");
  host.setAttribute("data-jbnchat", shop);
  host.style.setProperty("--b", lift + "px");
  var root = host.attachShadow ? host.attachShadow({ mode: "open" }) : host;
  var style = el("style"); style.textContent = CSS; root.appendChild(style);

  var pan = el("div", "pan");
  pan.setAttribute("role", "dialog");
  var hd = el("div", "hd"), title = el("div"), nameEl = el("b", "", "Shop assistant"), subEl = el("small", "", "Assistant");
  title.appendChild(nameEl); title.appendChild(subEl);
  var x = el("button", "x", "×"); x.type = "button"; x.setAttribute("aria-label", "Close chat");
  hd.appendChild(title); hd.appendChild(x);
  var msgs = el("div", "msgs"); msgs.setAttribute("aria-live", "polite");
  var typ = el("div", "typ"); typ.appendChild(el("i")); typ.appendChild(el("i")); typ.appendChild(el("i"));
  typ.setAttribute("aria-label", "Assistant is typing");
  var form = el("form"), input = el("textarea"), send = el("button", "s", "Send");
  input.rows = 1; input.maxLength = 1000; input.placeholder = "Type a message";
  input.setAttribute("aria-label", "Message");
  send.type = "submit";
  form.appendChild(input); form.appendChild(send);
  var ft = el("div", "ft"), credit = el("a", "", "Built by JBN Media");
  credit.href = "https://www.jbnmedia.org"; credit.target = "_blank"; credit.rel = "noopener";
  ft.appendChild(credit);
  pan.appendChild(hd); pan.appendChild(msgs); pan.appendChild(form); pan.appendChild(ft);

  var bub = el("button", "bub"); bub.type = "button"; bub.setAttribute("aria-label", "Open chat");
  var svgNS = "http://www.w3.org/2000/svg", svg = document.createElementNS(svgNS, "svg"),
      path = document.createElementNS(svgNS, "path");
  svg.setAttribute("viewBox", "0 0 24 24");
  path.setAttribute("d", "M4 3h16a2 2 0 0 1 2 2v11a2 2 0 0 1-2 2H8l-4 4V5a2 2 0 0 1 0-2zm3 6v2h2V9H7zm4 0v2h2V9h-2zm4 0v2h2V9h-2z");
  svg.appendChild(path); bub.appendChild(svg);
  root.appendChild(pan); root.appendChild(bub);

  // Plain text, with https:// links made clickable (built as <a> elements, never parsed as HTML).
  function addText(node, text) {
    var parts = String(text).split(/(https:\/\/[^\s<>"']+)/);
    for (var i = 0; i < parts.length; i++) {
      if (!parts[i]) continue;
      if (i % 2) {
        var url = parts[i].replace(/[.,;:!?)]+$/, ""), rest = parts[i].slice(url.length);
        var a = el("a", "", url); a.href = url; a.target = "_blank"; a.rel = "noopener nofollow";
        node.appendChild(a);
        if (rest) node.appendChild(document.createTextNode(rest));
      } else node.appendChild(document.createTextNode(parts[i]));
    }
  }
  // A wa.me link is never shown as text (it spells out the phone number): it becomes the button instead.
  var WA = /[ \t]*:?[ \t]*\b(?:https?:\/\/)?wa\.me\/[^\s<>"')]+/gi;
  // Pictures only from this server's /static/<folder>/<file> (a logo, a business card): never another site.
  var PIC = /^\/static\/[a-z0-9_-]+\/[a-z0-9_-]+\.(png|jpe?g|webp)$/;
  function picture(src, alt) {
    var img = el("img"); img.src = base + src; img.alt = String(alt || ""); img.loading = "lazy";
    return img;
  }
  function show(m) {
    var b = el("div", "m " + (m.r === "u" ? "u" : "a")), link = m.w, t = String(m.t);
    if (m.r !== "u" && typeof m.i === "string" && PIC.test(m.i)) {
      var pic = el("a", "pic"); pic.href = base + m.i; pic.target = "_blank"; pic.rel = "noopener";
      pic.appendChild(picture(m.i, m.ia));
      b.appendChild(pic);
    }
    if (m.r === "u") b.textContent = t;
    else {
      var found = t.match(WA);
      if (found && !link) link = "https://" + found[0].replace(/^[\s:]+/, "").replace(/^https?:\/\//i, "");
      addText(b, t.replace(WA, "").replace(/[ \t]+\n/g, "\n").replace(/\n{3,}/g, "\n\n").trim());
    }
    if (m.r !== "u" && link && /^https:\/\/wa\.me\//.test(link)) {
      b.appendChild(document.createElement("br"));
      var w = el("a", "wa", "Continue on WhatsApp"); w.href = link; w.target = "_blank"; w.rel = "noopener";
      b.appendChild(w);
    }
    msgs.insertBefore(b, typ);
    msgs.scrollTop = msgs.scrollHeight;
  }
  var keep = true;  // false for demo shops: nothing is saved, each visit starts fresh
  function remember(m) {
    history.push(m);
    history = history.slice(-40);
    if (keep) store(logKey, history);
    show(m);
  }

  var busy = false, ready = false, pending = null;
  function setBusy(on) { busy = on; send.disabled = on; typ.className = on ? "typ on" : "typ"; msgs.scrollTop = msgs.scrollHeight; }

  function ask(text) {
    text = String(text || "").trim().slice(0, 1000);
    if (!text) return;
    open();
    if (busy) return;
    remember({ r: "u", t: text });
    setBusy(true);
    if (ready) post(text); else pending = text;  // sent as soon as the server answers
  }

  function post(text) {
    fetch(base + "/web/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ shop_id: shop, session_id: sid, message: text })
    }).then(function (r) {
      return r.json().catch(function () { return {}; });
    }).then(function (d) {
      var reply = d && typeof d.reply === "string" ? d.reply : "Sorry, something went wrong. Please try again.";
      remember({ r: "a", t: reply, w: d && d.whatsapp_url, l: d && d.whatsapp_label, i: d && d.image, ia: d && d.image_alt });
    }).catch(function () {
      show({ r: "a", t: "Sorry, I couldn't connect. Please check your internet and try again." });
    }).then(function () { setBusy(false); input.focus(); });
  }

  // Phones: keep the panel above the on-screen keyboard (iOS doesn't shrink fixed elements for it).
  var vv = window.visualViewport;
  function fit() {
    if (!vv || window.innerWidth > 480 || pan.className.indexOf("on") < 0) { pan.style.top = pan.style.height = pan.style.bottom = ""; return; }
    pan.style.top = vv.offsetTop + "px"; pan.style.bottom = "auto"; pan.style.height = vv.height + "px";
    msgs.scrollTop = msgs.scrollHeight;
  }
  if (vv) { vv.addEventListener("resize", fit); vv.addEventListener("scroll", fit); }
  function open() { pan.className = "pan on"; fit(); if (!ready) st.className = "st on"; bub.setAttribute("aria-expanded", "true"); if (window.innerWidth > 480) input.focus(); }
  function close() { pan.className = "pan"; bub.setAttribute("aria-expanded", "false"); bub.focus(); }

  bub.addEventListener("click", function () { pan.className.indexOf("on") > -1 ? close() : open(); });
  x.addEventListener("click", close);
  pan.addEventListener("keydown", function (e) { if (e.key === "Escape") close(); });
  form.addEventListener("submit", function (e) { e.preventDefault(); var v = input.value; input.value = ""; ask(v); });
  input.addEventListener("keydown", function (e) {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); form.requestSubmit ? form.requestSubmit() : form.dispatchEvent(new Event("submit", { cancelable: true })); }
  });
  var st = el("div", "st", "Waking up the assistant. The first reply can take up to a minute.");
  msgs.appendChild(st);
  msgs.appendChild(typ);

  window.JBNChat = { open: open, close: close, ask: ask };

  function paint(name, color) {
    host.style.setProperty("--c", HEX.test(color || "") ? color : "#1f7a4d");
    nameEl.textContent = name || "Shop assistant";
    pan.setAttribute("aria-label", "Chat with " + nameEl.textContent);
  }
  // A shop with its own logo: the logo (on white, since logos come on white) replaces the name, tagline below.
  function brand(cfg) {
    if (typeof cfg.logo !== "string" || !PIC.test(cfg.logo)) return;
    host.style.setProperty("--g", HEX.test(cfg.accent || "") ? cfg.accent : "#fff");
    var lg = el("span", "lg");
    lg.appendChild(picture(cfg.logo, cfg.logo_alt || cfg.name));
    title.replaceChild(lg, nameEl);
    if (cfg.tagline) { subEl.className = "tg"; subEl.textContent = cfg.tagline; } else title.removeChild(subEl);
    hd.className = "hd br";
  }
  var greetSlot = !history.length;  // greeting goes first, even if it arrives after a queued question
  function mount() {
    for (var i = 0; keep && i < history.length; i++) show(history[i]);
    document.body.appendChild(host);
  }
  if (eager) { paint(preName, preColor); mount(); if (startOpen) open(); }

  function giveUp() {
    st.className = "st";
    if (pending) { pending = null; show({ r: "a", t: "Sorry, I couldn't connect. Please try again in a minute." }); setBusy(false); }
  }
  function load(tries) {
    fetch(base + "/web/config/" + encodeURIComponent(shop)).then(function (r) {
      if (r.status === 404) throw "gone";
      if (!r.ok) throw "retry";
      return r.json();
    }).then(function (cfg) {
      if (cfg.demo) {
        keep = false; sid = newId(); history = []; store(logKey, []);
        msgs.insertBefore(el("div", "st on", cfg.demo_note || "This is a demo. Chats aren't saved: they're deleted when you leave or reload the page."), msgs.firstChild);
      }
      paint(cfg.name || preName, cfg.color || preColor);
      brand(cfg);
      if (!eager) mount();
      if (greetSlot && cfg.greeting) {
        var g = el("div", "m a", cfg.greeting);
        msgs.insertBefore(g, msgs.firstChild);
      }
      ready = true;
      st.className = "st";
      if (startOpen && !eager) open();
      if (pending) { var q = pending; pending = null; post(q); }
    }).catch(function (e) {
      if (e === "gone") { if (host.parentNode) host.parentNode.removeChild(host); return; }  // unknown shop
      if (tries < 6) setTimeout(function () { load(tries + 1); }, 5000); else giveUp();
    });
  }
  load(0);
})();
