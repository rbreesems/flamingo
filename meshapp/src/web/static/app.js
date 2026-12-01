"use strict";
const $ = s => document.querySelector(s);
function h(tag, attrs, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (k === "class") e.className = v;
    else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else if (v === true) e.setAttribute(k, "");
    else if (v !== false && v != null) e.setAttribute(k, v);
  }
  for (const c of kids.flat(Infinity)) { if (c == null || c === false) continue; e.append(c.nodeType ? c : document.createTextNode(c)); }
  return e;
}
const S = {conn: {ports: []}, traces: [], pages: new Map(), nodes: [], config: {}, logs: {sys: [], dev: []}, status: {text: "", error: false}, build: ""};
const ui = {tab: "home", logTab: "sys", page: "ch0", sel: {}, unread: {}, port: null, openKeys: new Set(), pickerMode: null, emojis: null, unreadTraces: 0, awaitingTrace: false};
let ws = null, retry = 500, sawSnapshot = false;
const MAX = 200;

/* ---------- websocket ---------- */
function connectWs() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  ws = new WebSocket(`${proto}://${location.host}/ws${location.search}`);
  ws.onopen = () => { retry = 500; $("#banner").style.display = "none"; };
  ws.onclose = () => { $("#banner").style.display = "block"; setTimeout(connectWs, retry); retry = Math.min(retry * 2, 8000); };
  ws.onmessage = ev => handle(JSON.parse(ev.data));
}
function send(o) { if (ws && ws.readyState === 1) ws.send(JSON.stringify(o)); }

function handle(m) {
  switch (m.t) {
    case "snapshot":
      S.build = m.build; setConn(m.conn); S.nodes = m.nodes; S.config = m.config; S.status = m.status;
      S.logs = m.logs; S.traces = m.traces || []; S.pages = new Map(m.pages.map(p => [p.key, p]));
      if (!S.pages.has(ui.page)) ui.page = "ch0";
      sawSnapshot = true; renderAll(); break;
    case "conn": setConn(m); renderConn(); renderSidebar(); renderNodes(); renderTraces(); break;
    case "trace": S.traces.unshift(m.result); S.traces.length = Math.min(S.traces.length, 100);
      if (ui.awaitingTrace) { ui.awaitingTrace = false; showTab("traces"); } else if (ui.tab !== "traces") { ui.unreadTraces++; renderNav(); } else renderTraces(); break;
    case "traces": S.traces = m.traces; renderTraces(); break;
    case "config": S.config = m.config; applyTheme(); applyLogo(); renderSettings(); renderConn(); break;
    case "status": S.status = m; renderStatus(); break;
    case "log": addLog(m); break;
    case "logclear": S.logs[m.which] = []; renderLog(); break;
    case "nodes": S.nodes = m.nodes; renderNodes(); renderSidebar(); renderTraces(); break;
    case "page": S.pages.set(m.page.key, m.page); if (m.page.key === ui.page) renderMessages(); renderSidebar(); break;
    case "pagename": { const p = S.pages.get(m.key); if (p) { p.name = m.name; renderSidebar(); renderChatTitle(); } break; }
    case "msg": addMsg(m.page, m.msg); break;
    case "msgstatus": { const p = S.pages.get(m.page); const x = p && p.messages.find(q => q.id === m.id);
      if (x) { x.status = m.status; x.statusColor = m.color; if (m.page === ui.page) renderMessages(); } break; }
    case "openpage": S.pages.has(m.key) ? openPage(m.key, true) : setTimeout(() => openPage(m.key, true), 150); break;
    case "sent": if (m.ok) { ui.sel[m.page] = null; renderReplyBar(); } break;
    case "sound": beep(m.kind); break;
  }
}

/* ---------- helpers ---------- */
function setConn(c) { S.conn = c; ui.traceT0 = c.trace ? Date.now() - c.trace.elapsed * 1000 : null; }
function traceWaitText() {
  const c = S.conn; if (!c.activeTraceRoute) return "";
  const an = S.nodes.find(n => n.id === c.activeTraceRoute), name = an ? an.displayName : c.activeTraceRoute;
  const secs = c.trace && ui.traceT0 ? Math.min(Math.round((Date.now() - ui.traceT0) / 1000), c.trace.timeout) : 0;
  return `Waiting for trace route reply from ${name} ... ${secs}s of ${c.trace ? c.trace.timeout : "?"}s`;
}
setInterval(() => { if (ui.tab === "traces" && S.conn.activeTraceRoute) $("#traceWait").textContent = traceWaitText(); }, 1000);
function fmtTime(ts) { const d = new Date(ts * 1000); return d.toTimeString().slice(0, 5); }
function colorFor(m) {
  if (m.type === "out") return "var(--out)";
  let x = 0; const s = String(m.nodeId); for (let i = 0; i < s.length; i++) x = (x * 31 + s.charCodeAt(i)) >>> 0;
  const dark = document.documentElement.dataset.theme === "dark";
  return `hsl(${(x * 47) % 360} 55% ${dark ? 70 : 34}%)`;
}
let actx = null;
function beep(kind) {
  if (!S.config.EnableSounds) return;
  const seq = {message: [880], connect: [660, 880], disconnect: [880, 660]}[kind] || [880];
  try { actx = actx || new AudioContext(); let t = actx.currentTime;
    for (const f of seq) { const o = actx.createOscillator(), g = actx.createGain(); o.frequency.value = f; g.gain.value = 0.05;
      o.connect(g); g.connect(actx.destination); o.start(t); o.stop(t + 0.12); t += 0.14; } } catch (e) {}
}
function applyTheme() {
  const dark = S.config.UseDarkStyle !== undefined ? S.config.UseDarkStyle : matchMedia("(prefers-color-scheme: dark)").matches;
  document.documentElement.dataset.theme = dark ? "dark" : "light";
}
function applyLogo() {
  const img = $("#logo"), url = (S.config.LogoUrl || "").trim();
  if (img.dataset.url !== url) {
    img.dataset.url = url;
    img.dataset.failed = "";
    const attempted = url;
    img.onerror = () => { img.dataset.failed = attempted; if (img.dataset.url === attempted) img.hidden = true; };
    if (url) { img.hidden = false; img.src = url; }
    else { img.hidden = true; img.removeAttribute("src"); }
  }
  img.hidden = !url || img.dataset.failed === url;
}
function byteLen(s) { return new TextEncoder().encode(s).length; }

/* ---------- rendering ---------- */
function renderAll() { applyTheme(); applyLogo(); renderNav(); renderConn(); renderLog(); renderSidebar(); renderChatTitle(); renderMessages();
  renderNodes(); renderTraces(); renderSettings(); renderStatus(); showTab(ui.tab); }

function renderNav() {
  const nav = $("#nav"); nav.replaceChildren();
  for (const [id, label] of [["home", "Home"], ["messages", "Messages"], ["nodes", "Nodes"], ["traces", "Trace Routes"], ["settings", "Settings"]]) {
    const unread = id === "messages" ? Object.values(ui.unread).reduce((a, b) => a + b, 0) : id === "traces" ? ui.unreadTraces : 0;
    nav.append(h("button", {class: ui.tab === id ? "active" : "", onclick: () => showTab(id)}, label,
      unread ? h("span", {class: "badge"}, unread) : null));
  }
  const total = Object.values(ui.unread).reduce((a, b) => a + b, 0);
  document.title = (total ? `(${total}) ` : "") + "Flamingo MeshApp";
}
function showTab(id) {
  ui.tab = id;
  document.querySelectorAll("main > section").forEach(s => s.classList.toggle("active", s.id === "tab-" + id));
  if (id === "messages") { ui.unread[ui.page] = 0; renderSidebar(); renderMessages(true); $("#msgInput").focus(); }
  if (id === "nodes") renderNodes();
  if (id === "traces") { ui.unreadTraces = 0; renderTraces(); }
  renderNav();
}

function renderConn() {
  const c = S.conn;
  $("#dot").className = "dot" + (c.connected ? " on" : c.connecting ? " busy" : "");
  $("#pillText").textContent = c.connected ? `Connected: ${c.localName || ""}` : c.connecting ? "Connecting..." : "Not connected";
  const sel = $("#portSel"), ports = c.ports || [];
  if (JSON.stringify([...sel.options].map(o => o.value)) !== JSON.stringify(ports)) {
    sel.replaceChildren(...ports.map(p => h("option", {value: p}, p)));
    if (ui.port && ports.includes(ui.port)) sel.value = ui.port; else ui.port = sel.value || null;
  }
  sel.disabled = c.connected || c.connecting;
  $("#btnConnect").disabled = c.connected || c.connecting || c.hasInterface || !!S.config.AutoConnect || !ports.length;
  $("#btnClose").disabled = !(c.connected || c.hasInterface);
  $("#btnSend").disabled = !c.connected;
}

function renderStatus() { const s = $("#status"); s.textContent = S.status.text || ""; s.className = S.status.error ? "error" : ""; }

function addLog(m) { const arr = S.logs[m.which]; arr.push({text: m.text, level: m.level}); if (arr.length > 1000) arr.shift();
  if (m.which === ui.logTab) { const v = $("#logView"); const stick = v.scrollHeight - v.scrollTop - v.clientHeight < 40;
    v.append(h("div", {class: m.level}, m.text)); if (stick) v.scrollTop = v.scrollHeight; } }
function renderLog() {
  const tabs = $("#logTabs"); tabs.replaceChildren(
    ...[["sys", "System Log"], ["dev", "Device Log"]].map(([k, l]) =>
      h("button", {class: ui.logTab === k ? "active" : "", onclick: () => { ui.logTab = k; renderLog(); }}, l)));
  const v = $("#logView"); v.replaceChildren(...S.logs[ui.logTab].map(e => h("div", {class: e.level}, e.text))); v.scrollTop = v.scrollHeight;
}

function renderSidebar() {
  const mk = p => h("div", {class: "conv" + (p.key === ui.page ? " active" : ""), onclick: () => openPage(p.key)},
    h("span", {class: "n"}, p.name), ui.unread[p.key] ? h("span", {class: "badge"}, ui.unread[p.key]) : null);
  const pages = [...S.pages.values()];
  $("#chList").replaceChildren(...pages.filter(p => p.kind === "channel").map(mk));
  $("#dmList").replaceChildren(...pages.filter(p => p.kind === "dm").map(mk));
  const have = new Set(pages.filter(p => p.kind === "dm").map(p => p.nodeId));
  const cands = S.nodes.filter(n => !n.isLocal && n.longName && !have.has(n.id)).sort((a, b) => a.longName < b.longName ? -1 : 1);
  const sel = $("#dmSel"), prev = sel.value;
  const sig = JSON.stringify(cands.map(n => n.id));
  if (sel.dataset.sig !== sig) { sel.dataset.sig = sig;
    sel.replaceChildren(h("option", {value: ""}, cands.length ? "Select node..." : "No nodes"), ...cands.map(n => h("option", {value: n.id}, n.longName)));
    sel.value = cands.some(n => String(n.id) === prev) ? prev : ""; }
  renderNav();
}
function openPage(key, switchTab) {
  if (!S.pages.has(key)) return;
  ui.page = key; ui.unread[key] = 0;
  if (switchTab) showTab("messages");
  renderSidebar(); renderChatTitle(); renderMessages(true); renderReplyBar();
}
function renderChatTitle() { const p = S.pages.get(ui.page); $("#chatTitle").textContent = p ? (p.kind === "dm" ? "Direct message: " : "Channel: ") + p.name : ""; }

function addMsg(key, msg) {
  const p = S.pages.get(key); if (!p) return;
  p.messages.push(msg);
  const watching = key === ui.page && ui.tab === "messages" && !document.hidden;
  if (key === ui.page) renderMessages();
  if (msg.type === "in" && !watching) { ui.unread[key] = (ui.unread[key] || 0) + 1; renderSidebar(); }
}
function renderMessages(forceBottom) {
  const box = $("#msgs"), page = S.pages.get(ui.page);
  const stick = forceBottom || box.scrollHeight - box.scrollTop - box.clientHeight < 60;
  box.replaceChildren(); if (!page) return;
  const ids = new Set(page.messages.map(m => m.id)), kids = new Map(), roots = [];
  for (const m of page.messages) { if (m.parent != null && ids.has(m.parent)) { if (!kids.has(m.parent)) kids.set(m.parent, []); kids.get(m.parent).push(m); } else roots.push(m); }
  const walk = (m, d) => { box.append(msgRow(m, d)); (kids.get(m.id) || []).forEach(c => walk(c, d + 1)); };
  roots.forEach(m => walk(m, 0));
  if (stick) box.scrollTop = box.scrollHeight;
}
function msgRow(m, depth) {
  return h("div", {class: "msg" + (ui.sel[ui.page] === m.id ? " sel" : "") + (depth ? " reply" : ""), style: `margin-left:${depth * 24}px`, onclick: () => toggleSel(m.id)},
    h("span", {class: "st " + (m.statusColor || "")}, m.status || ""), h("span", {class: "time"}, fmtTime(m.ts)),
    h("span", {class: "who", style: `color:${colorFor(m)}`}, `${m.short}/${m.long}:`), h("span", {class: "txt"}, m.text));
}
function toggleSel(id) { ui.sel[ui.page] = ui.sel[ui.page] === id ? null : id; renderMessages(); renderReplyBar(); }
function renderReplyBar() {
  const p = S.pages.get(ui.page), id = ui.sel[ui.page], m = p && p.messages.find(x => x.id === id);
  $("#replybar").style.display = m ? "flex" : "none";
  if (m) $("#replyText").textContent = `Replying to ${m.short}/${m.long}: ${m.text}`;
}

/* ---------- composer ---------- */
function sendCurrent(text, keep) {
  text = text === undefined ? $("#msgInput").value : text;
  if (!text.trim()) return;
  send({cmd: "send", page: ui.page, text, replyTo: ui.sel[ui.page] ?? null});
  if (!keep) { $("#msgInput").value = ""; updateCount(); }
}
function updateCount() { const n = byteLen($("#msgInput").value), c = $("#count"); c.textContent = `${n}/${MAX}`; c.className = n > MAX ? "over" : "";
  if (n > MAX) { S.status = {text: `Send text byte count exceeded. The message will be clipped to ${MAX} bytes.`, error: true}; renderStatus(); } }
async function openPicker(mode) {
  const pk = $("#picker");
  if (ui.pickerMode === mode && pk.style.display === "block") return closePicker();
  ui.pickerMode = mode; pk.style.display = "block";
  $("#pickerTitle").textContent = mode === "tapback" ? "Tapback (sent immediately; a reply if a message is selected)" : "Insert emoji";
  $("#pickerSearch").value = ""; $("#pickerSearch").focus();
  if (!ui.emojis) { try { ui.emojis = await (await fetch("/api/emojis" + location.search)).json(); } catch (e) { ui.emojis = []; } }
  fillPicker("");
}
function closePicker() { $("#picker").style.display = "none"; ui.pickerMode = null; $("#msgInput").focus(); }
function fillPicker(q) {
  const quick = ["thumbs up", "thumbs down", "red heart", "face with tears of joy", "face with open mouth", "crying face", "folded hands",
    "party popper", "waving hand", "check mark button", "cross mark", "double exclamation mark", "red question mark", "fire"];
  const words = q.toLowerCase().split(/\s+/).filter(Boolean);
  let list;
  if (words.length) list = ui.emojis.filter(e => words.every(w => e[1].includes(w)));
  else { const first = quick.map(n => ui.emojis.find(e => e[1].startsWith(n + " ") || e[1] === n)).filter(Boolean);
    list = first.concat(ui.emojis.filter(e => !first.includes(e))); }
  $("#pickerGrid").replaceChildren(...list.slice(0, 240).map(e => h("button", {title: e[1].split(" ").slice(0, 4).join(" "), onclick: () => pickEmoji(e[0])}, e[0])));
}
function pickEmoji(ch) {
  const mode = ui.pickerMode; closePicker();
  if (mode === "tapback") sendCurrent(ch, true);
  else { const t = $("#msgInput"), a = t.selectionStart, b = t.selectionEnd; t.setRangeText(ch, a, b, "end"); t.focus(); updateCount(); }
}

/* ---------- nodes ---------- */
function nodeHeader(n) { return n.displayName === String(n.id) ? n.displayName : `${n.shortName} ${n.id} ${n.displayName}`; }
function labelOf(x) { while (Array.isArray(x) && x.length) x = x[0]; return String(x); }
function descTree(items, path) {
  const out = [];
  for (const d of items) {
    if (!Array.isArray(d)) out.push(h("div", {class: "leaf"}, String(d)));
    else if (d.length <= 1) out.push(h("div", {class: "leaf"}, labelOf(d)));
    else { const key = path + "/" + labelOf(d[0]);
      out.push(h("details", {"data-key": key, open: ui.openKeys.has(key), ontoggle: e => toggleKey(e, key)}, h("summary", {}, labelOf(d[0])), descTree(d.slice(1), key))); }
  }
  return out;
}
function toggleKey(e, key) { e.stopPropagation(); e.target.open ? ui.openKeys.add(key) : ui.openKeys.delete(key); }
function renderNodes() {
  if (ui.tab !== "nodes") return;
  const box = $("#nodeList"), top = box.scrollTop;
  let list = S.nodes.slice(); const f = $("#nodeFilter").value;
  if (f) { try { const re = new RegExp("^(?:" + f + ")"); list = list.filter(n => re.test(n.longName)); } catch (e) {} }
  if ($("#hideOld").checked) { const cut = Date.now() / 1000 - 86400; list = list.filter(n => n.lastUpdate >= cut); }
  const k = $("#nodeSort").value; list.sort((a, b) => a[k] < b[k] ? -1 : a[k] > b[k] ? 1 : 0);
  box.replaceChildren(...list.map(n => {
    const key = "node" + n.id, c = S.conn;
    const acts = n.isLocal ? [h("span", {class: "local"}, "connected node")] : [
      c.activeTraceRoute ? h("button", {class: "btn", title: "Stop waiting for the active trace route", onclick: ev => nodeAct(ev, "cancel", n)}, "Cancel trace")
        : h("button", {class: "btn", onclick: ev => nodeAct(ev, "trace", n)}, "Trace Route"),
      h("button", {class: "btn", onclick: ev => nodeAct(ev, "telemetry", n)}, "Request telemetry"),
      h("button", {class: "btn", onclick: ev => nodeAct(ev, "dm", n)}, "DM")];
    return h("details", {"data-key": key, open: ui.openKeys.has(key), ontoggle: e => toggleKey(e, key)},
      h("summary", {}, nodeHeader(n), h("span", {class: "acts"}, acts)), descTree(n.desc, key));
  }));
  box.scrollTop = top;
}
function nodeAct(ev, action, n) { ev.preventDefault(); ev.stopPropagation(); if (action === "trace") ui.awaitingTrace = true; send({cmd: "nodeAction", action, nodeId: n.id}); }
function expandOne(det) {
  if (!det.open) { if (det.children.length > 1) det.open = true; return; }
  [...det.children].filter(c => c.tagName === "DETAILS").forEach(expandOne);
}

/* ---------- trace routes ---------- */
function renderTraces() {
  if (ui.tab !== "traces") return;
  const c = S.conn, sel = $("#traceSel"), prev = sel.value;
  const cands = S.nodes.filter(n => !n.isLocal).sort((a, b) => a.displayName < b.displayName ? -1 : 1);
  const sig = JSON.stringify(cands.map(n => n.id));
  if (sel.dataset.sig !== sig) { sel.dataset.sig = sig;
    sel.replaceChildren(h("option", {value: ""}, cands.length ? "Select node..." : "No nodes"), ...cands.map(n => h("option", {value: n.id}, n.displayName)));
    sel.value = cands.some(n => String(n.id) === prev) ? prev : ""; }
  const active = c.activeTraceRoute, an = active && S.nodes.find(n => n.id === active);
  $("#btnTrace").disabled = !c.connected || !!active;
  $("#btnTraceCancel").disabled = !active;
  $("#traceWait").textContent = traceWaitText();
  const box = $("#traceList");
  if (!S.traces.length) { box.replaceChildren(h("div", {class: "empty"}, "No trace routes yet. Pick a node above, or use the Trace Route button on the Nodes tab.")); return; }
  const col = (title, p) => h("div", {class: "col"}, h("b", {}, p ? p.header : title), p ? p.nodes.map(n => h("div", {class: "hop"}, n)) : h("span", {class: "hint"}, "no data"));
  box.replaceChildren(...S.traces.map(t => h("div", {class: "trace"},
    h("h4", {}, `Trace route to ${t.nodeName}`, h("span", {class: "time"}, t.when)),
    t.error ? h("div", {class: "err"}, `No result: ${t.error}`) : h("div", {class: "cols"}, col("Forward", t.forward), col("Backward", t.backward)))));
}

/* ---------- settings ---------- */
function renderSettings() {
  const c = S.config;
  document.querySelectorAll("[data-cfg]").forEach(i => { i.checked = !!c[i.dataset.cfg]; });
  const set = (el, v) => { if (document.activeElement !== el) el.value = v; };
  set($("#logDir"), c.LogDirectory || ""); set($("#tbKeyword"), c.AutoTapbackKeyword || ""); set($("#logoUrl"), c.LogoUrl || "");
  const sel = $("#tbChannel"); if (!sel.options.length) for (let i = 0; i < 8; i++) sel.append(h("option", {value: i}, i));
  sel.value = c.AutoTapbackChannel ?? 0; $("#cfgPath").textContent = c.ConfigPath || "";
}

/* ---------- wiring ---------- */
$("#btnConnect").onclick = () => send({cmd: "connect", port: $("#portSel").value});
$("#portSel").onchange = e => ui.port = e.target.value;
$("#btnClose").onclick = () => send({cmd: "close"});
$("#btnClear").onclick = () => send({cmd: "clearLog", which: ui.logTab});
$("#btnSend").onclick = () => sendCurrent();
$("#btnClearMsg").onclick = () => { $("#msgInput").value = ""; updateCount(); };
$("#btnEmoji").onclick = () => openPicker("emoji");
$("#btnTapback").onclick = () => openPicker("tapback");
$("#replyCancel").onclick = () => { ui.sel[ui.page] = null; renderMessages(); renderReplyBar(); };
$("#pickerSearch").oninput = e => fillPicker(e.target.value);
$("#pickerSearch").onkeydown = e => { if (e.key === "Enter") { const b = $("#pickerGrid button"); if (b) b.click(); } };
$("#btnAddDm").onclick = () => { const v = $("#dmSel").value; if (v) send({cmd: "addDm", nodeId: Number(v)}); };
$("#msgInput").oninput = updateCount;
$("#msgInput").onkeydown = e => {
  if (e.key !== "Enter" || e.isComposing) return;
  const enterSends = !!S.config.UseEnterToSend;
  if (enterSends ? !e.shiftKey : (e.ctrlKey || e.metaKey)) { e.preventDefault(); sendCurrent(); }
};
$("#btnOpen").onclick = () => document.querySelectorAll("#nodeList > details").forEach(expandOne);
$("#btnCloseAll").onclick = () => { ui.openKeys.clear(); document.querySelectorAll("#nodeList details").forEach(d => d.open = false); };
["#nodeFilter", "#nodeSort", "#hideOld"].forEach(s => { $(s).oninput = renderNodes; $(s).onchange = renderNodes; });
document.querySelectorAll("[data-cfg]").forEach(i => i.onchange = () => send({cmd: "config", key: i.dataset.cfg, value: i.checked}));
$("#tbChannel").onchange = e => send({cmd: "config", key: "AutoTapbackChannel", value: Number(e.target.value)});
$("#tbKeyword").oninput = e => send({cmd: "config", key: "AutoTapbackKeyword", value: e.target.value});
$("#logDir").onkeydown = e => { if (e.key === "Enter") send({cmd: "config", key: "LogDirectory", value: e.target.value}); };
$("#logoUrl").onkeydown = e => { if (e.key === "Enter") send({cmd: "config", key: "LogoUrl", value: e.target.value}); };
$("#btnTrace").onclick = () => { const v = $("#traceSel").value; if (v) { ui.awaitingTrace = false; send({cmd: "nodeAction", action: "trace", nodeId: Number(v)}); } };
$("#btnTraceCancel").onclick = () => { if (S.conn.activeTraceRoute) send({cmd: "nodeAction", action: "cancel", nodeId: S.conn.activeTraceRoute}); };
$("#btnTraceClear").onclick = () => send({cmd: "clearTraces"});
$("#btnSaveCfg").onclick = () => send({cmd: "saveConfig"});
document.addEventListener("keydown", e => {
  if (e.key === "Escape") { if ($("#picker").style.display === "block") closePicker(); else if (ui.sel[ui.page] != null) { ui.sel[ui.page] = null; renderMessages(); renderReplyBar(); } }
});
document.addEventListener("click", e => { if ($("#picker").style.display === "block" && !e.target.closest("#picker") && !e.target.closest("#btnEmoji") && !e.target.closest("#btnTapback")) closePicker(); });
document.addEventListener("visibilitychange", () => { if (!document.hidden && ui.tab === "messages") { ui.unread[ui.page] = 0; renderSidebar(); } });
applyTheme(); renderNav(); showTab("home"); connectWs();
