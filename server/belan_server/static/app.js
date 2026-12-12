"use strict";
// 5belan web: one small page, no framework. Everything the server sends is put in the page as text, never as raw HTML,
// except the Markdown renderer below, which escapes first and only adds its own tags.

const $ = (s, r = document) => r.querySelector(s);
const app = $("#app");
let ME = null, CHATS = [], CUR = null, STREAM = null, ATT = [], SENDING = false;

function h(tag, attrs, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === "class") e.className = v;
    else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else if (k === "html") e.innerHTML = v; // only used with md() output and server-made QR svg
    else e.setAttribute(k, v === true ? "" : v);
  }
  for (const k of kids.flat()) if (k != null && k !== false) e.append(k.nodeType ? k : document.createTextNode(String(k)));
  return e;
}

function toast(t) {
  const d = h("div", { class: "toast" }, t);
  document.body.append(d);
  setTimeout(() => d.remove(), 3000);
}

async function api(method, url, body) {
  const opt = { method, headers: {}, credentials: "same-origin" };
  if (ME && ME.csrf) opt.headers["X-CSRF"] = ME.csrf;
  if (body instanceof FormData) opt.body = body;
  else if (body !== undefined) { opt.headers["Content-Type"] = "application/json"; opt.body = JSON.stringify(body); }
  let r;
  try { r = await fetch(url, opt); } catch (e) { throw new Error("ما قدرت أوصل للسيرفر. تأكد من النت."); }
  let d = {};
  try { d = await r.json(); } catch (e) {}
  if (r.status === 401 && d.error === "auth") { ME = null; route("/login"); throw new Error(d.text); }
  if (!r.ok) throw new Error(d.text || ("خطأ " + r.status));
  return d;
}

// ---------------------------------------------------------------- Markdown (safe)
function esc(s) { return String(s).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])); }
function inline(s) {
  const codes = [];
  s = s.replace(/`([^`\n]+)`/g, (_, c) => { codes.push(c); return "\u0000" + (codes.length - 1) + "\u0000"; });
  s = esc(s);
  s = s.replace(/\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)/g, (_, t, u) => '<a href="' + u + '" target="_blank" rel="noopener noreferrer">' + t + "</a>");
  s = s.replace(/(^|[\s(])(https?:\/\/[^\s<)]+)/g, (_, p, u) => p + '<a href="' + u + '" target="_blank" rel="noopener noreferrer">' + u + "</a>");
  s = s.replace(/\*\*([^*\n]+?)\*\*/g, "<strong>$1</strong>");
  s = s.replace(/(^|[^\w*])\*([^*\s][^*\n]*?)\*(?!\w)/g, "$1<em>$2</em>");
  s = s.replace(/~~([^~\n]+)~~/g, "<del>$1</del>");
  return s.replace(/\u0000(\d+)\u0000/g, (_, i) => "<code>" + esc(codes[+i]) + "</code>");
}
function md(src) {
  const lines = String(src || "").replace(/\r/g, "").split("\n");
  let out = [], i = 0;
  const isTable = (a, b) => /^\s*\|.*\|\s*$/.test(a) && /^\s*\|?\s*:?-{2,}/.test(b || "");
  while (i < lines.length) {
    let l = lines[i];
    const fence = l.match(/^\s*```\s*([^\s`]*)\s*(.*)$/);
    if (fence) {
      const lang = fence[1] || "", buf = [];
      i++;
      while (i < lines.length && !/^\s*```\s*$/.test(lines[i])) buf.push(lines[i++]);
      i++;
      const label = lang.startsWith("file:") ? "ملف: " + lang.slice(5) : lang;
      out.push('<pre><div class="ph"><span>' + esc(label) + '</span><button class="link copy" data-copy="1">نسخ</button></div><code>' + esc(buf.join("\n")) + "</code></pre>");
      continue;
    }
    if (isTable(l, lines[i + 1])) {
      const row = x => x.trim().replace(/^\||\|$/g, "").split("|").map(c => inline(c.trim()));
      let html = "<table><thead><tr>" + row(l).map(c => "<th>" + c + "</th>").join("") + "</tr></thead><tbody>";
      i += 2;
      while (i < lines.length && /^\s*\|.*\|\s*$/.test(lines[i])) html += "<tr>" + row(lines[i++]).map(c => "<td>" + c + "</td>").join("") + "</tr>";
      out.push(html + "</tbody></table>");
      continue;
    }
    let m;
    if ((m = l.match(/^(#{1,6})\s+(.*)$/))) { const n = Math.min(m[1].length, 4); out.push("<h" + n + ">" + inline(m[2]) + "</h" + n + ">"); i++; continue; }
    if (/^\s*([-*_])\s*\1\s*\1[\s\-*_]*$/.test(l)) { out.push("<hr>"); i++; continue; }
    if (/^\s*>\s?/.test(l)) {
      const buf = [];
      while (i < lines.length && /^\s*>\s?/.test(lines[i])) buf.push(lines[i++].replace(/^\s*>\s?/, ""));
      out.push("<blockquote>" + md(buf.join("\n")) + "</blockquote>");
      continue;
    }
    if (/^\s*([-*+]|\d+[.)])\s+/.test(l)) {
      const ordered = /^\s*\d+[.)]/.test(l), tag = ordered ? "ol" : "ul", items = [];
      while (i < lines.length && /^\s*([-*+]|\d+[.)])\s+/.test(lines[i])) {
        let t = lines[i++].replace(/^\s*([-*+]|\d+[.)])\s+/, "");
        while (i < lines.length && /^\s{2,}\S/.test(lines[i]) && !/^\s*([-*+]|\d+[.)])\s+/.test(lines[i])) t += " " + lines[i++].trim();
        items.push("<li>" + inline(t) + "</li>");
      }
      out.push("<" + tag + ">" + items.join("") + "</" + tag + ">");
      continue;
    }
    if (!l.trim()) { i++; continue; }
    const buf = [];
    while (i < lines.length && lines[i].trim() && !/^\s*(```|#{1,6}\s|>|([-*+]|\d+[.)])\s+)/.test(lines[i]) && !isTable(lines[i], lines[i + 1])) buf.push(inline(lines[i++]));
    if (!buf.length) { buf.push(inline(lines[i++])); }
    out.push("<p>" + buf.join("<br>") + "</p>");
  }
  return out.join("");
}
document.addEventListener("click", e => {
  const b = e.target.closest("[data-copy]");
  if (!b) return;
  const code = b.closest("pre").querySelector("code").textContent;
  navigator.clipboard.writeText(code).then(() => { b.textContent = "انسخ ✓"; setTimeout(() => (b.textContent = "نسخ"), 1500); });
});

// ---------------------------------------------------------------- routing
function route(path, replace) {
  if (location.pathname !== path) (replace ? history.replaceState : history.pushState).call(history, {}, "", path);
  render();
}
window.addEventListener("popstate", render);

async function render() {
  const p = location.pathname;
  closeStream();
  if (p.startsWith("/invite/")) return invitePage(p.slice(8));
  if (p.startsWith("/reset/")) return resetPage(p.slice(7));
  if (!ME) {
    try { ME = await api("GET", "/api/me"); } catch (e) { return loginPage(); }
  }
  if (p === "/login") return route("/", true);
  if (p === "/settings") return shell(settingsPage);
  if (p === "/admin" && ME.admin) return shell(adminPage);
  if (p.startsWith("/c/")) return shell(main => chatPage(main, decodeURIComponent(p.slice(3))));
  return shell(main => chatPage(main, null));
}

// ---------------------------------------------------------------- sign in, invite, reset
function field(lbl, input) { return [h("label", {}, lbl), input]; }

function loginPage() {
  const u = h("input", { type: "text", class: "ltr", autocomplete: "username", autocapitalize: "off" });
  const p = h("input", { type: "password", class: "ltr", autocomplete: "current-password" });
  const c = h("input", { type: "text", class: "ltr", inputmode: "numeric", autocomplete: "one-time-code", maxlength: "6", placeholder: "000000" });
  const err = h("div", { class: "err" });
  const btn = h("button", { class: "btn primary wide", type: "submit" }, "دخول");
  const form = h("form", { class: "card", onsubmit: async e => {
    e.preventDefault(); err.textContent = ""; btn.disabled = true;
    try { await api("POST", "/api/login", { username: u.value.trim(), password: p.value, code: c.value }); ME = null; route("/", true); }
    catch (x) { err.textContent = x.message; btn.disabled = false; }
  } }, h("h1", {}, "خبيلان"), h("p", { class: "muted" }, "سجّل دخولك"), field("اسم المستخدم", u), field("كلمة المرور", p),
    field("الكود من تطبيق التحقق", c), btn, err);
  app.replaceChildren(h("div", { class: "center" }, form));
  u.focus();
}

function setup2fa(kind, token) {
  const box = h("div", { class: "center" }, h("div", { class: "card muted" }, "يحمّل…"));
  app.replaceChildren(box);
  api("POST", "/api/" + kind + "/info", { token }).then(info => {
    const u = h("input", { type: "text", class: "ltr", autocomplete: "username", autocapitalize: "off" });
    const p = h("input", { type: "password", class: "ltr", autocomplete: "new-password" });
    const p2 = h("input", { type: "password", class: "ltr", autocomplete: "new-password" });
    const c = h("input", { type: "text", class: "ltr", inputmode: "numeric", autocomplete: "one-time-code", maxlength: "6", placeholder: "000000" });
    const err = h("div", { class: "err" });
    const btn = h("button", { class: "btn primary wide", type: "submit" }, kind === "invite" ? "سوّ الحساب" : "احفظ");
    const form = h("form", { class: "card", onsubmit: async e => {
      e.preventDefault(); err.textContent = "";
      if (p.value !== p2.value) { err.textContent = "كلمتين المرور مو نفس بعض."; return; }
      btn.disabled = true;
      const body = { token, password: p.value, secret: info.secret, sig: info.sig, code: c.value };
      if (kind === "invite") body.username = u.value.trim();
      try { await api("POST", "/api/" + kind, body); ME = null; route("/", true); }
      catch (x) { err.textContent = x.message; btn.disabled = false; }
    } },
      h("h1", {}, kind === "invite" ? "أهلاً في خبيلان" : "كلمة مرور جديدة"),
      h("p", { class: "muted" }, kind === "invite" ? "سوّ حسابك. الدعوة تنستخدم مرة وحدة." : "للحساب: " + info.username),
      kind === "invite" ? field("اسم المستخدم (إنجليزي)", u) : null,
      field("كلمة المرور (10 حروف أو أكثر)", p), field("أعد كلمة المرور", p2),
      h("label", {}, "التحقق بخطوتين: امسح الكود بتطبيق مثل Google Authenticator أو Microsoft Authenticator"),
      h("div", { class: "qr", html: info.qr.svg }),
      h("a", { href: info.qr.uri, class: "small" }, "أو اضغط هنا إذا أنت على الجوال"),
      h("label", {}, "أو اكتب هذا الرمز في التطبيق:"), h("code", { class: "secret" }, info.secret),
      field("اكتب الكود اللي طلع في التطبيق", c), btn, err);
    box.replaceChildren(form);
  }).catch(x => box.replaceChildren(h("div", { class: "card" }, h("h1", {}, "خبيلان"), h("p", { class: "err" }, x.message))));
}
function invitePage(t) { setup2fa("invite", t); }
function resetPage(t) { setup2fa("reset", t); }

// ---------------------------------------------------------------- shell: chat list + main area
let SIDE = null;
async function loadChats() {
  try { CHATS = (await api("GET", "/api/chats")).chats; } catch (e) { return; }
  drawList();
}
function drawList() {
  if (!SIDE) return;
  const q = (SIDE.querySelector(".search input").value || "").trim().toLowerCase();
  const list = SIDE.querySelector(".list");
  const items = CHATS.filter(c => !c.archived && (!q || (c.title || "").toLowerCase().includes(q) || (c.preview || "").toLowerCase().includes(q)));
  list.replaceChildren(...items.map(c => h("div", { class: "item" + (CUR && CUR.id === c.id ? " on" : ""), onclick: () => { SIDE.classList.remove("open"); route("/c/" + c.id); } },
    c.pinned ? "📌" : null, h("span", { class: "t" }, c.title || "محادثة بدون اسم"), c.busy ? h("span", { class: "dot", title: "يكتب" }) : null)));
  if (!items.length) list.append(h("div", { class: "muted small", style: "padding:10px" }, q ? "ما فيه نتائج" : "ما فيه محادثات للحين"));
}
function shell(fill) {
  const search = h("input", { type: "text", placeholder: "بحث…", oninput: drawList });
  SIDE = h("aside", { class: "side" },
    h("div", { class: "top" }, h("button", { class: "btn primary", onclick: () => { SIDE.classList.remove("open"); route("/"); } }, "+ محادثة جديدة")),
    h("div", { class: "search" }, search), h("div", { class: "list" }),
    h("div", { class: "foot" }, h("span", { class: "who" }, ME.username),
      ME.admin ? h("button", { class: "link", onclick: () => route("/admin") }, "الأعضاء") : null,
      h("button", { class: "link", onclick: () => route("/settings") }, "الإعدادات")));
  const main = h("main", { class: "main" });
  app.replaceChildren(h("div", { class: "layout" }, SIDE, main));
  loadChats();
  fill(main);
}
function topBar(title, extra) {
  return h("div", { class: "bar" }, h("button", { class: "link menu-btn", onclick: () => SIDE.classList.toggle("open"), "aria-label": "القائمة" }, "☰"),
    h("div", { class: "title" }, title), extra || null);
}

// ---------------------------------------------------------------- chat
function closeStream() { if (STREAM) { STREAM.close(); STREAM = null; } }

async function chatPage(main, id) {
  CUR = null; ATT = [];
  let chat = null;
  if (id) {
    try { chat = await api("GET", "/api/chats/" + encodeURIComponent(id)); } catch (e) { toast(e.message); return route("/", true); }
  }
  CUR = chat || { id: null, title: "", msgs: [], settings: {} };
  drawList();
  const cs = CUR.settings || {};
  const model = h("select", { class: "model", title: "النموذج", onchange: () => saveChatSetting({ model: model.value }) },
    ...ME.models.map(m => h("option", { value: m, selected: (cs.model || ME.settings.model) === m }, m)));
  const think = h("select", { title: "التفكير", onchange: () => saveChatSetting({ thinking: think.value }) },
    ...ME.thinking_levels.map(t => h("option", { value: t, selected: (cs.thinking || ME.settings.thinking) === t }, { off: "بدون تفكير", low: "تفكير خفيف", high: "تفكير عالي", max: "تفكير أقصى" }[t])));
  const more = h("button", { class: "link", title: "خيارات", onclick: () => chatMenu() }, "⋯");
  const msgs = h("div", { class: "msgs" });
  const inner = h("div", { class: "wrapw" });
  msgs.append(inner);
  const ta = h("textarea", { rows: "1", placeholder: "اكتب لخبيلان…", dir: "auto" });
  const att = h("div", { class: "att" });
  const file = h("input", { type: "file", multiple: true, class: "hidden" });
  const sendBtn = h("button", { class: "btn primary" }, "إرسال");
  const stopBtn = h("button", { class: "btn hidden" }, "إيقاف");
  const box = h("div", { class: "box" }, att, ta, h("div", { class: "row" },
    h("button", { class: "link", title: "أرفق ملف", onclick: () => file.click() }, "📎 أرفق"), h("span", { class: "grow" }), stopBtn, sendBtn));
  main.replaceChildren(topBar(CUR.title || "محادثة جديدة", h("span", { class: "rowf", style: "flex:0" }, model, think, CUR.id ? more : null)),
    msgs, h("div", { class: "composer" }, h("div", { class: "wrapw" }, box, file)));

  async function saveChatSetting(d) {
    if (CUR.id) { try { await api("POST", "/api/chats/" + CUR.id, d); } catch (e) { toast(e.message); } }
    CUR.settings = Object.assign(CUR.settings || {}, d);
  }
  function chatMenu() {
    const name = prompt("اسم المحادثة (اتركه فاضي للإلغاء). لحذف المحادثة اكتب: حذف", CUR.title || "");
    if (name == null || !name.trim()) return;
    if (name.trim() === "حذف") {
      api("DELETE", "/api/chats/" + CUR.id).then(() => { toast("انحذفت"); route("/"); }).catch(e => toast(e.message));
      return;
    }
    api("POST", "/api/chats/" + CUR.id, { title: name.trim() }).then(() => { CUR.title = name.trim(); $(".bar .title").textContent = CUR.title; loadChats(); }).catch(e => toast(e.message));
  }

  function drawAll() {
    inner.replaceChildren();
    const marks = new Set((CUR.compacts || []).map(c => c.upto));
    if (!CUR.msgs.length) inner.append(h("div", { class: "empty" }, h("h2", {}, "وش أقدر أسوي لك؟"), h("div", {}, "محادثاتك من جهازك تطلع هنا بعد ما تربطه من الإعدادات.")));
    CUR.msgs.forEach((m, i) => { if (marks.has(i) && i > 0) inner.append(h("div", { class: "compact-mark" }, "انضغطت المحادثة هنا")); inner.append(msgEl(m)); });
  }
  function msgEl(m) {
    if (m.role === "user") {
      const chips = (m.up || []).map(f => h("a", { class: "chip", href: "/api/files/" + f.id }, "📎 " + f.name));
      const names = !m.up && m.names && m.names.length ? m.names.map(n => h("span", { class: "chip" }, "📎 " + n)) : [];
      return h("div", { class: "msg user" }, h("div", { class: "bubble", dir: "auto" }, m.shown || m.content || ""),
        chips.length || names.length ? h("div", { class: "chips" }, chips, names) : null);
    }
    const body = h("div", { class: "bubble md", dir: "auto", html: md(m.shown || m.content || "") });
    const dl = (m.dl || []).map(f => h("a", { class: "chip", href: "/api/files/" + f.id }, "⬇ " + f.name));
    const src = (m.sources || []).slice(0, 8).map(s => h("a", { class: "chip", href: s.url, target: "_blank", rel: "noopener noreferrer" }, "🔗 " + (s.title || s.url).slice(0, 50)));
    const meta = [];
    if (m.dur) meta.push(h("span", {}, m.dur + " ث"));
    if (m.via === "web") meta.push(h("span", {}, "من الويب"));
    (m.notes || []).forEach(n => meta.push(h("span", {}, n)));
    if (m.cut) meta.push(h("span", {}, "الرد انقطع لأنه طويل. اكتب «كمّل»"));
    const think = m.reasoning ? h("details", { class: "thinkbox" }, h("summary", {}, "التفكير"), h("div", { class: "think" }, m.reasoning)) : null;
    return h("div", { class: "msg assistant" }, think, body, dl.length ? h("div", { class: "chips" }, dl) : null,
      src.length ? h("div", { class: "chips" }, src) : null, meta.length ? h("div", { class: "meta" }, meta) : null);
  }
  function scrollEnd(force) {
    if (force || msgs.scrollHeight - msgs.scrollTop - msgs.clientHeight < 200) msgs.scrollTop = msgs.scrollHeight;
  }
  function busy(on) {
    SENDING = on;
    sendBtn.classList.toggle("hidden", on);
    stopBtn.classList.toggle("hidden", !on);
  }

  // live reply
  let live = null;
  function follow() {
    closeStream();
    let text = "", reasoning = "";
    const thinkEl = h("div", { class: "think hidden" });
    const now = h("div", { class: "now" }, h("span", { class: "spin" }), h("span", {}, "يفكر…"));
    const body = h("div", { class: "bubble md", dir: "auto" });
    live = h("div", { class: "msg assistant" }, thinkEl, body, now);
    inner.append(live);
    scrollEnd(true);
    busy(true);
    let pending = false;
    const paint = () => { pending = false; body.innerHTML = md(text); scrollEnd(); };
    const es = new EventSource("/api/chats/" + CUR.id + "/stream?from=0");
    STREAM = es;
    let n = 0;
    es.onmessage = ev => {
      const id = +ev.lastEventId || 0;
      if (id && id <= n) return; // replayed after a reconnect
      n = id || n + 1;
      const e = JSON.parse(ev.data);
      if (e.t === "tok") { text += e.v; now.lastChild.textContent = "يكتب…"; if (!pending) { pending = true; requestAnimationFrame(paint); } }
      else if (e.t === "think") { reasoning += e.v; thinkEl.classList.remove("hidden"); thinkEl.textContent = reasoning.slice(-1500); thinkEl.scrollTop = 1e9; }
      else if (e.t === "now") { now.lastChild.textContent = e.v || "يكتب…"; }
      else if (e.t === "done") {
        CUR.msgs.push(e.v.msg); CUR.title = e.v.title; $(".bar .title").textContent = CUR.title;
        live.replaceWith(msgEl(e.v.msg)); live = null; scrollEnd(); loadChats();
      } else if (e.t === "err") {
        now.replaceChildren(h("span", { class: "err" }, e.v));
      }
    };
    es.addEventListener("end", () => { es.close(); STREAM = null; busy(false); if (live) { const l = live; live = null; if (!text) l.querySelector(".now .spin")?.remove(); } });
    es.addEventListener("idle", () => { es.close(); STREAM = null; busy(false); if (live) { live.remove(); live = null; } });
  }

  async function send() {
    if (SENDING) return;
    const text = ta.value.trim();
    if (!text && !ATT.length) return;
    if (ATT.some(a => !a.id)) { toast("انتظر الملفات تخلص رفع."); return; }
    busy(true);
    try {
      if (!CUR.id) {
        const r = await api("POST", "/api/chats", {});
        CUR.id = r.id;
        if (CUR.settings && (CUR.settings.model || CUR.settings.thinking)) await api("POST", "/api/chats/" + CUR.id, CUR.settings);
        history.replaceState({}, "", "/c/" + CUR.id);
      }
      await api("POST", "/api/chats/" + CUR.id + "/send", { text, files: ATT.map(a => a.id) });
      CUR.msgs.push({ role: "user", shown: text, up: ATT.map(a => ({ id: a.id, name: a.name })) });
      if (CUR.msgs.length === 1) inner.replaceChildren();
      inner.append(msgEl(CUR.msgs[CUR.msgs.length - 1]));
      ta.value = ""; ATT = []; drawAtt(); grow();
      follow();
      loadChats();
    } catch (e) { toast(e.message); busy(false); }
  }
  sendBtn.onclick = send;
  stopBtn.onclick = () => CUR.id && api("POST", "/api/chats/" + CUR.id + "/stop").catch(() => {});
  ta.addEventListener("keydown", e => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing && window.innerWidth > 760) { e.preventDefault(); send(); } });
  const grow = () => { ta.style.height = "auto"; ta.style.height = Math.min(ta.scrollHeight, window.innerHeight * 0.4) + "px"; };
  ta.addEventListener("input", grow);

  // attachments
  function drawAtt() {
    att.replaceChildren(...ATT.map((a, i) => h("span", { class: "chip" }, (a.id ? "📎 " : "⏳ ") + a.name,
      h("button", { title: "شيله", onclick: () => { ATT.splice(i, 1); drawAtt(); } }, "×"))));
  }
  async function upload(files) {
    for (const f of files) {
      if (f.size > ME.max_upload) { toast("«" + f.name + "» أكبر من " + Math.round(ME.max_upload / 1048576) + " ميقا."); continue; }
      const a = { name: f.name, id: null };
      ATT.push(a); drawAtt();
      const fd = new FormData(); fd.append("file", f, f.name);
      try { const r = await api("POST", "/api/upload", fd); a.id = r.id; if (!r.readable && !/\.(png|jpe?g|gif|webp)$/i.test(f.name)) toast("وصل «" + f.name + "» بس ما أقدر أقرأ محتواه."); }
      catch (e) { toast(e.message); ATT.splice(ATT.indexOf(a), 1); }
      drawAtt();
    }
  }
  file.onchange = () => { upload([...file.files]); file.value = ""; };
  box.addEventListener("dragover", e => { e.preventDefault(); box.classList.add("drop"); });
  box.addEventListener("dragleave", () => box.classList.remove("drop"));
  box.addEventListener("drop", e => { e.preventDefault(); box.classList.remove("drop"); upload([...e.dataTransfer.files]); });
  ta.addEventListener("paste", e => { const fs = [...(e.clipboardData?.files || [])]; if (fs.length) { e.preventDefault(); upload(fs); } });

  drawAll();
  scrollEnd(true);
  if (CUR.busy) follow();
  ta.focus();
}

// ---------------------------------------------------------------- settings
async function settingsPage(main) {
  CUR = null; drawList();
  const page = h("div", { class: "page" });
  main.replaceChildren(topBar("الإعدادات"), page);
  const w = h("div", { class: "wrapw" });
  page.append(w);
  const s = ME.settings;

  const key = h("input", { type: "password", class: "ltr", placeholder: s.key ? "محفوظ " + s.key : "sk-…", autocomplete: "off" });
  const model = h("select", {}, ...ME.models.map(m => h("option", { value: m, selected: s.model === m }, m)));
  const think = h("select", {}, ...ME.thinking_levels.map(t => h("option", { value: t, selected: s.thinking === t }, t)));
  const web = h("input", { type: "checkbox", checked: s.web });
  const msg1 = h("div", { class: "err" });
  w.append(h("h2", {}, "DeepSeek"), h("div", { class: "sect" },
    field("مفتاح DeepSeek" + (s.shared_key ? " (اختياري: فيه مفتاح مشترك على السيرفر)" : ""), key),
    h("div", { class: "rowf" }, h("div", {}, field("النموذج الافتراضي", model)), h("div", {}, field("التفكير الافتراضي", think))),
    h("label", {}, web, " البحث في الويب (مع التفكير، deepseek-flash)"),
    h("div", { class: "rowf", style: "margin-top:12px" }, h("button", { class: "btn primary", style: "flex:0", onclick: async () => {
      msg1.textContent = "";
      const d = { model: model.value, thinking: think.value, web: web.checked };
      if (key.value.trim()) d.key = key.value.trim();
      try { await api("POST", "/api/settings", d); ME = await api("GET", "/api/me"); key.value = ""; key.placeholder = ME.settings.key ? "محفوظ " + ME.settings.key : "sk-…"; toast("انحفظت"); }
      catch (e) { msg1.textContent = e.message; }
    } }, "احفظ"), s.key ? h("button", { class: "btn danger", style: "flex:0", onclick: async () => {
      if (!confirm("تشيل مفتاح DeepSeek من حسابك؟")) return;
      await api("POST", "/api/settings", { key: "" }); ME = await api("GET", "/api/me"); route("/settings", true);
    } }, "شيل المفتاح") : null), msg1));

  // memory
  const mem = h("textarea", { rows: "8", dir: "auto" });
  api("GET", "/api/memory").then(d => (mem.value = d.text)).catch(() => {});
  w.append(h("h2", {}, "الذاكرة"), h("div", { class: "sect" }, h("div", { class: "muted small" }, "ملاحظات عنك يتذكرها خبيلان في كل محادثة. تتزامن مع جهازك."), mem,
    h("button", { class: "btn", style: "margin-top:10px", onclick: () => api("POST", "/api/memory", { text: mem.value }).then(() => toast("انحفظت")).catch(e => toast(e.message)) }, "احفظ الذاكرة")));

  // devices
  const devBox = h("div");
  const devName = h("input", { type: "text", placeholder: "اسم الجهاز، مثلاً: جهاز البيت" });
  const out = h("div");
  async function drawDevices() {
    const d = await api("GET", "/api/devices");
    devBox.replaceChildren(d.devices.length ? h("table", { class: "table" }, h("tr", {}, h("th", {}, "الجهاز"), h("th", {}, "آخر مزامنة"), h("th", {})),
      ...d.devices.map(x => h("tr", {}, h("td", {}, x.name), h("td", { class: "muted" }, x.last_used ? new Date(x.last_used * 1000).toLocaleString("ar-SA") : "ما تزامن للحين"),
        h("td", {}, h("button", { class: "btn danger", onclick: async () => { if (confirm("تلغي ربط «" + x.name + "»؟")) { await api("DELETE", "/api/devices/" + x.id); drawDevices(); } } }, "إلغاء الربط")))))
      : h("div", { class: "muted small" }, "ما فيه أجهزة مربوطة."));
  }
  w.append(h("h2", {}, "ربط جهازك (برنامج خبيلان)"), h("div", { class: "sect" },
    h("div", { class: "muted small" }, "عشان تطلع محادثاتك اللي في جهازك هنا، وتطلع محادثات الويب في جهازك. سوّ رمز، وانسخه في خبيلان على جهازك: الإعدادات ← سيرفر خبيلان."),
    devBox, h("div", { class: "rowf", style: "margin-top:10px" }, devName, h("button", { class: "btn primary", style: "flex:0", onclick: async () => {
      try {
        const r = await api("POST", "/api/devices", { name: devName.value || "جهاز" });
        out.replaceChildren(h("div", { class: "okmsg" }, "انسخ الرمز الحين. ما يطلع مرة ثانية:"),
          h("div", { class: "linkbox" }, "Server: " + r.url), h("div", { class: "linkbox" }, r.token),
          h("button", { class: "btn", style: "margin-top:8px", onclick: () => navigator.clipboard.writeText(r.token).then(() => toast("انسخ")) }, "انسخ الرمز"));
        devName.value = ""; drawDevices();
      } catch (e) { toast(e.message); }
    } }, "سوّ رمز")), out));
  drawDevices().catch(() => {});

  // password
  const o = h("input", { type: "password", class: "ltr", autocomplete: "current-password" });
  const n1 = h("input", { type: "password", class: "ltr", autocomplete: "new-password" });
  const pm = h("div", { class: "err" });
  w.append(h("h2", {}, "الحساب"), h("div", { class: "sect" }, h("div", { class: "rowf" }, h("div", {}, field("كلمة المرور الحالية", o)), h("div", {}, field("الجديدة (10 حروف أو أكثر)", n1))),
    h("div", { class: "rowf", style: "margin-top:12px" },
      h("button", { class: "btn", style: "flex:0", onclick: async () => { pm.textContent = ""; try { await api("POST", "/api/password", { old: o.value, new: n1.value }); o.value = n1.value = ""; toast("تغيّرت كلمة المرور"); } catch (e) { pm.textContent = e.message; } } }, "غيّر كلمة المرور"),
      h("button", { class: "btn danger", style: "flex:0", onclick: async () => { await api("POST", "/api/logout"); ME = null; route("/login"); } }, "تسجيل خروج")), pm,
    h("div", { class: "muted small", style: "margin-top:10px" }, "خبيلان على الويب، الإصدار " + ME.version)));
}

// ---------------------------------------------------------------- admin
async function adminPage(main) {
  CUR = null; drawList();
  const page = h("div", { class: "page" });
  main.replaceChildren(topBar("الأعضاء"), page);
  const w = h("div", { class: "wrapw" });
  page.append(w);
  const out = h("div");
  const note = h("input", { type: "text", placeholder: "لمين الدعوة؟ (ملاحظة لك)" });
  const isAdmin = h("input", { type: "checkbox" });
  const usersBox = h("div");
  w.append(h("h2", {}, "دعوة شخص"), h("div", { class: "sect" },
    h("div", { class: "muted small" }, "الرابط يشتغل مرة وحدة وينتهي بعد 7 أيام. أرسله للشخص بنفسك."),
    h("div", { class: "rowf", style: "margin-top:8px" }, note, h("label", { style: "flex:0;white-space:nowrap;margin:0" }, isAdmin, " مشرف"),
      h("button", { class: "btn primary", style: "flex:0", onclick: async () => {
        try { const r = await api("POST", "/api/admin/invite", { note: note.value, admin: isAdmin.checked });
          out.replaceChildren(h("div", { class: "linkbox" }, r.link), h("button", { class: "btn", style: "margin-top:8px", onclick: () => navigator.clipboard.writeText(r.link).then(() => toast("انسخ")) }, "انسخ الرابط"));
          note.value = ""; isAdmin.checked = false; draw();
        } catch (e) { toast(e.message); }
      } }, "سوّ رابط دعوة")), out),
    h("h2", {}, "الأعضاء"), usersBox);

  async function act(u, action, extra) {
    try {
      const r = await api("POST", "/api/admin/action", Object.assign({ user: u.id, action }, extra || {}));
      if (r.link) { out.replaceChildren(h("div", { class: "muted small" }, "رابط تغيير كلمة المرور والتحقق لـ " + u.username + " (يوم واحد، مرة وحدة):"), h("div", { class: "linkbox" }, r.link)); window.scrollTo(0, 0); page.scrollTop = 0; }
      else toast("تم");
      draw();
    } catch (e) { toast(e.message); }
  }
  async function draw() {
    const d = await api("GET", "/api/admin/users");
    const mb = n => (n / 1048576).toFixed(1) + " MB";
    usersBox.replaceChildren(h("div", { class: "sect" }, h("table", { class: "table" },
      h("tr", {}, h("th", {}, "المستخدم"), h("th", {}, "آخر دخول"), h("th", {}, "المساحة"), h("th", {}, "")),
      ...d.users.map(u => h("tr", {},
        h("td", {}, u.username, " ", u.is_admin ? h("span", { class: "tag" }, "مشرف") : null, " ", u.disabled ? h("span", { class: "tag off" }, "موقوف") : null),
        h("td", { class: "muted" }, u.last_login ? new Date(u.last_login * 1000).toLocaleDateString("ar-SA") : "—"),
        h("td", { class: "muted" }, mb(u.disk)),
        h("td", {}, h("span", { class: "rowf", style: "gap:4px" },
          h("button", { class: "link", onclick: () => act(u, "reset") }, "رابط كلمة مرور"),
          u.id !== d.me ? (u.disabled ? h("button", { class: "link", onclick: () => act(u, "enable") }, "تفعيل") : h("button", { class: "link", onclick: () => confirm("توقف " + u.username + "؟ يطلع من كل أجهزته.") && act(u, "disable") }, "إيقاف")) : null,
          u.id !== d.me ? h("button", { class: "link", style: "color:var(--danger)", onclick: () => { const c = prompt("حذف " + u.username + " مع كل محادثاته وملفاته نهائياً. للتأكيد اكتب اسم المستخدم:"); if (c) act(u, "delete", { confirm: c }); } }, "حذف") : null)))))),
      d.invites.length ? h("div", { class: "muted small", style: "margin-top:8px" }, "دعوات ما انستخدمت: " + d.invites.length) : null);
  }
  draw().catch(e => toast(e.message));
}

render();
