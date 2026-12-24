"use strict";
// LoraData: chat de la malla Meshtastic a través del nodo conectado por WiFi.

const $ = (id) => document.getElementById(id);
const S = {
  status: null, nodes: new Map(), convs: new Map(), conv: null, msgs: [], more: false,
  reply: null, tab: "chat", sort: { k: "last_heard", asc: false },
};
const BROADCAST = 4294967295;
const PAGE = 100;
const ERR = {
  MAX_RETRANSMIT: "sin respuesta", NO_ROUTE: "sin ruta", NO_CHANNEL: "canal desconocido en destino",
  PKI_FAILED: "fallo de cifrado", PKI_UNKNOWN_PUBKEY: "el destino no conoce tu clave", TOO_LARGE: "demasiado largo",
  PKI_SEND_FAIL_PUBLIC_KEY: "tu nodo no tiene su clave; se le ha pedido: reenvía en un momento",
  TIMEOUT: "tiempo agotado", NO_RESPONSE: "sin respuesta", DUTY_CYCLE_LIMIT: "límite de ocupación del canal",
  NOT_AUTHORIZED: "no autorizado", RATE_LIMIT_EXCEEDED: "demasiados mensajes seguidos",
};

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
async function api(path, opts = {}) {
  const r = await fetch(path, { headers: { "Content-Type": "application/json" }, ...opts });
  const body = await r.json().catch(() => null);
  if (!r.ok) throw new Error((body && body.detail && (typeof body.detail === "string" ? body.detail : "Datos no válidos")) || `Error ${r.status}`);
  return body;
}
const hex = (n) => "!" + (n >>> 0).toString(16).padStart(8, "0");
function nodeName(num, short = false) {
  const n = S.nodes.get(num);
  if (!n) return hex(num);
  return (short ? n.short_name || n.long_name : n.long_name || n.short_name) || n.id || hex(num);
}
const myNum = () => S.status && S.status.me && S.status.me.num;
function fmtTime(ts) {
  return new Date(ts * 1000).toLocaleTimeString("es-ES", { hour: "2-digit", minute: "2-digit" });
}
function fmtDay(ts) {
  const d = new Date(ts * 1000), today = new Date();
  const y = new Date(); y.setDate(today.getDate() - 1);
  if (d.toDateString() === today.toDateString()) return "Hoy";
  if (d.toDateString() === y.toDateString()) return "Ayer";
  return d.toLocaleDateString("es-ES", { weekday: "long", day: "numeric", month: "long", year: d.getFullYear() === today.getFullYear() ? undefined : "numeric" });
}
function ago(ts) {
  if (!ts) return "—";
  const s = Math.max(0, Date.now() / 1000 - ts);
  if (s < 60) return "ahora";
  if (s < 3600) return `hace ${Math.round(s / 60)} min`;
  if (s < 86400) return `hace ${Math.round(s / 3600)} h`;
  return `hace ${Math.round(s / 86400)} d`;
}
function shortTs(ts) {
  if (!ts) return "";
  const d = new Date(ts * 1000);
  return d.toDateString() === new Date().toDateString() ? fmtTime(ts) : d.toLocaleDateString("es-ES", { day: "numeric", month: "short" });
}

// ---- posición y distancia --------------------------------------------------------
const hasPos = (n) => n && n.lat != null && n.lon != null;
const home = () => S.status?.home || null;
function distKm(n) {
  const h = home();
  if (!h || !hasPos(n)) return null;
  const R = 6371, rad = Math.PI / 180;
  const dLat = (n.lat - h.lat) * rad, dLon = (n.lon - h.lon) * rad;
  const a = Math.sin(dLat / 2) ** 2 + Math.cos(h.lat * rad) * Math.cos(n.lat * rad) * Math.sin(dLon / 2) ** 2;
  return 2 * R * Math.asin(Math.sqrt(a));
}
// Meshtastic reduce la precisión de la posición compartida: con N bits el error es ≈ 23 906 km / 2^N.
const precisionM = (n) => (n.pos_precision && n.pos_precision < 32 ? 23905787.925 / 2 ** n.pos_precision : 0);
function fmtKm(km) {
  if (km == null) return "—";
  if (km < 1) return `${Math.round(km * 1000)} m`;
  return `${km.toLocaleString("es-ES", { maximumFractionDigits: km < 10 ? 1 : 0 })} km`;
}
function fmtDist(n) {
  if (n.num === myNum() || n.dist == null) return "—";
  return (precisionM(n) > 50 ? "≈ " : "") + fmtKm(n.dist);
}
function distTitle(n) {
  const p = precisionM(n);
  const parts = [];
  if (p > 50) parts.push(`posición aproximada (±${fmtKm(p / 1000)})`);
  if (n.pos_time) parts.push(`posición de ${new Date(n.pos_time * 1000).toLocaleString("es-ES")}`);
  if (home()?.source === "config") parts.push("distancia medida desde la posición de config.yaml");
  return parts.join(" · ");
}
function enrich(n) { n.dist = n.num === myNum() ? null : distKm(n); return n; }
function enrichAll() { for (const n of S.nodes.values()) enrich(n); }

// ---- conversaciones ------------------------------------------------------------
function convTitle(conv) {
  const [k, v] = conv.split(":");
  if (k === "ch") {
    const c = (S.status?.channels || []).find((c) => c.index === +v);
    return c ? `# ${c.name}` : `# Canal ${v}`;
  }
  return nodeName(+v);
}
function convItem(conv) {
  const c = S.convs.get(conv) || {};
  const last = c.last_text != null
    ? `${c.last_from === myNum() ? "Tú" : esc(nodeName(c.last_from, true))}: ${esc(c.last_text)}` : '<span class="muted">sin mensajes</span>';
  return `<li><button data-conv="${conv}" ${conv === S.conv ? 'aria-current="true"' : ""}>
    <span class="cv-n">${esc(convTitle(conv))}</span>
    ${c.unread ? `<span class="cv-u">${c.unread}</span>` : `<span class="cv-t">${shortTs(c.last_ts)}</span>`}
    <span class="cv-l">${last}</span></button></li>`;
}
function renderConvs() {
  const chans = (S.status?.channels || []).map((c) => `ch:${c.index}`);
  // canales que ya no están en el nodo pero tienen mensajes guardados
  for (const k of S.convs.keys()) if (k.startsWith("ch:") && !chans.includes(k)) chans.push(k);
  $("conv-ch").innerHTML = chans.map(convItem).join("");
  const dms = [...S.convs.values()].filter((c) => c.conv.startsWith("dm:")).sort((a, b) => b.last_id - a.last_id).map((c) => c.conv);
  if (S.conv && S.conv.startsWith("dm:") && !dms.includes(S.conv)) dms.unshift(S.conv);
  $("conv-dm").innerHTML = dms.map(convItem).join("");
  $("dm-hint").hidden = dms.length > 0;
  const unread = [...S.convs.values()].reduce((a, c) => a + (c.unread || 0), 0);
  document.title = unread ? `(${unread}) LoraData` : "LoraData";
}
async function loadConvs() {
  const rows = await api("/api/conversations");
  S.convs = new Map(rows.map((r) => [r.conv, r]));
  renderConvs();
}
let convsTimer = null;
function loadConvsSoon() { clearTimeout(convsTimer); convsTimer = setTimeout(() => loadConvs().catch(() => {}), 400); }

async function openConv(conv, push = true) {
  S.conv = conv;
  S.opened = true;
  S.reply = null;
  if (push) history.replaceState(null, "", `#${conv}`);
  $("tab-chat").classList.add("open");
  renderReply();
  renderConvs();
  renderRoomHead();
  $("msgs").innerHTML = '<div class="empty">Cargando…</div>';
  const rows = await api(`/api/messages?conv=${encodeURIComponent(conv)}&limit=${PAGE}`);
  if (S.conv !== conv) return;
  S.msgs = rows;
  S.more = rows.length === PAGE;
  renderMsgs(true);
  markRead();
  updateCompose();
  if (window.matchMedia("(min-width: 761px)").matches) $("text").focus();
}
function renderRoomHead() {
  if (!S.conv) return;
  $("room-t").textContent = convTitle(S.conv);
  const [k, v] = S.conv.split(":");
  let sub = "";
  if (k === "ch") {
    sub = `Canal ${v} · mensaje a todos los que tengan este canal`;
  } else {
    const n = S.nodes.get(+v);
    sub = [hex(+v), n?.hw_model, n?.last_heard ? `oído ${ago(n.last_heard)}` : null,
           n?.dist != null ? `a ${fmtDist(n)}` : null,
           n?.has_key ? "cifrado extremo a extremo" : null].filter(Boolean).join(" · ");
  }
  $("room-s").textContent = sub;
}
function markRead() {
  if (!S.conv || !S.msgs.length || document.hidden || S.tab !== "chat") return;
  const last = S.msgs[S.msgs.length - 1].id;
  const c = S.convs.get(S.conv);
  if (c && c.read_id >= last && !c.unread) return;
  if (c) { c.read_id = last; c.unread = 0; renderConvs(); }
  api(`/api/conversations/${encodeURIComponent(S.conv)}/read`, { method: "POST", body: JSON.stringify({ last_id: last }) }).catch(() => {});
}

// ---- mensajes ------------------------------------------------------------------
function statusHtml(m) {
  if (m.direction !== "out") return "";
  const dm = m.to_num !== BROADCAST;
  let s = m.status, t;
  if (s === "pending" && Date.now() / 1000 - m.ts > 180) { s = "failed"; t = "sin confirmación"; }
  else if (s === "pending") t = "enviando…";
  else if (s === "relayed") t = dm ? "✓ en camino" : "✓ repetido por la malla";
  else if (s === "delivered") t = "✓✓ recibido";
  else if (s === "failed") t = "✗ " + (ERR[m.error] || m.error || "error");
  const failTitle = m.error === "PKI_SEND_FAIL_PUBLIC_KEY"
    ? "Tu nodo guarda como mucho 250 nodos y había borrado este, con su clave pública: sin ella no puede cifrar el mensaje privado. LoraData le ha pedido su información; cuando conteste, reenvía el mensaje."
    : m.error || "";
  const title = { pending: "El nodo aún no ha confirmado el envío", relayed: dm ? "Otro nodo lo ha repetido; falta la confirmación del destinatario" : "Al menos otro nodo lo ha repetido", delivered: "El destinatario ha confirmado la recepción", failed: failTitle }[m.status] || "";
  return `<span class="st-${s}" title="${esc(title)}">${esc(t || "")}</span>`;
}
function msgHtml(m) {
  const out = m.direction === "out";
  const byId = (pid) => S.msgs.find((x) => x.packet_id === pid);
  const q = m.reply_id ? byId(m.reply_id) : null;
  const meta = [];
  if (!out) {
    if (m.hops != null) meta.push(m.hops === 0 ? "directo" : `${m.hops} salto${m.hops > 1 ? "s" : ""}`);
    if (m.snr != null && m.hops === 0) meta.push(`SNR ${m.snr}`);
    if (m.via_mqtt) meta.push("MQTT");
    const sn = S.nodes.get(m.from_num);
    if (sn && sn.dist != null) meta.push(fmtDist(sn));
  }
  if (m.emoji) {
    return `<div class="m ${out ? "out" : ""}" data-id="${m.id}">
      <div class="m-txt">${out ? "Tú" : esc(nodeName(m.from_num))} ha reaccionado ${esc(m.text)}${q ? ` a «${esc(q.text.slice(0, 60))}»` : ""}</div>
      <div class="m-f"><span>${fmtTime(m.ts)}</span>${statusHtml(m)}</div></div>`;
  }
  return `<div class="m ${out ? "out" : ""}" data-id="${m.id}">
    ${out ? "" : `<div class="m-h"><button class="m-from" data-dm="${m.from_num}" title="Mensaje directo a ${esc(hex(m.from_num))}">${esc(nodeName(m.from_num))}</button><span class="muted">${esc(nodeName(m.from_num).includes(nodeName(m.from_num, true)) ? "" : nodeName(m.from_num, true))}</span></div>`}
    ${q ? `<div class="m-q">↪ ${esc(q.direction === "out" ? "Tú" : nodeName(q.from_num, true))}: ${esc(q.text)}</div>` : (m.reply_id ? '<div class="m-q">↪ respuesta a un mensaje anterior</div>' : "")}
    <div class="m-txt">${esc(m.text)}</div>
    <div class="m-f">${meta.length ? `<span>${esc(meta.join(" · "))}</span>` : ""}<span>${fmtTime(m.ts)}</span>${statusHtml(m)}${m.packet_id && (!out || m.status !== "failed") ? `<button data-reply="${m.id}">Responder</button>` : ""}${out && m.status === "failed" ? `<button data-resend="${m.id}" title="Enviar otra vez el mismo texto">Reenviar</button>` : ""}</div>
  </div>`;
}
function renderMsgs(scrollEnd) {
  const box = $("msgs");
  const nearEnd = box.scrollHeight - box.scrollTop - box.clientHeight < 80;
  if (!S.msgs.length) {
    box.innerHTML = `<div class="empty">${S.conv?.startsWith("dm:") ? "Aún no hay mensajes con este nodo." : "Aún no hay mensajes en este canal."}<br><span class="small">Los mensajes se guardan desde que LoraData está conectado.</span></div>`;
    return;
  }
  let html = S.more ? '<button class="more" id="more">Cargar anteriores</button>' : "";
  let day = null;
  for (const m of S.msgs) {
    const d = fmtDay(m.ts);
    if (d !== day) { html += `<div class="day">${esc(d)}</div>`; day = d; }
    html += msgHtml(m);
  }
  box.innerHTML = html;
  if (scrollEnd || nearEnd) box.scrollTop = box.scrollHeight;
}
async function loadOlder() {
  if (!S.msgs.length) return;
  const conv = S.conv, box = $("msgs"), h = box.scrollHeight;
  const rows = await api(`/api/messages?conv=${encodeURIComponent(conv)}&before_id=${S.msgs[0].id}&limit=${PAGE}`);
  if (S.conv !== conv) return;
  S.msgs = rows.concat(S.msgs);
  S.more = rows.length === PAGE;
  renderMsgs(false);
  box.scrollTop = box.scrollHeight - h;
}
function onMessage(m) {
  const c = S.convs.get(m.conv);
  if (!c || m.id >= c.last_id) loadConvsSoon();
  if (m.conv !== S.conv) return;
  const i = S.msgs.findIndex((x) => x.id === m.id);
  if (i >= 0) S.msgs[i] = m; else S.msgs.push(m);
  renderMsgs(m.direction === "out" && i < 0);
  markRead();
}

// ---- envío ---------------------------------------------------------------------
const enc = new TextEncoder();
function updateCompose() {
  const t = $("text").value.trim(), max = S.status?.max_bytes || 200;
  const n = enc.encode(t).length;
  $("bytes").textContent = t ? `${n} / ${max} bytes` : "";
  $("bytes").classList.toggle("err", n > max);
  const connected = !!S.status?.connected;
  $("send").disabled = !connected || !t || n > max || !S.conv;
  $("text").placeholder = connected ? (window.matchMedia("(min-width: 761px)").matches ? "Escribe un mensaje…  (Intro para enviar, Mayús+Intro para salto de línea)" : "Escribe un mensaje…") : "Sin conexión con el nodo";
  const ta = $("text");
  ta.style.height = "auto";
  ta.style.height = Math.min(ta.scrollHeight + 2, 140) + "px";
}
function renderReply() {
  const m = S.reply;
  $("reply").hidden = !m;
  if (m) $("reply-t").textContent = `Respondiendo a ${m.direction === "out" ? "ti" : nodeName(m.from_num, true)}: ${m.text}`;
}
async function send(ev) {
  ev.preventDefault();
  const text = $("text").value.trim();
  if (!text || $("send").disabled) return;
  $("send").disabled = true;
  $("send-err").textContent = "";
  try {
    const row = await api("/api/send", { method: "POST", body: JSON.stringify({ conv: S.conv, text, reply_id: S.reply?.packet_id ?? null }) });
    $("text").value = "";
    S.reply = null;
    renderReply();
    onMessage(row);
  } catch (e) {
    $("send-err").textContent = e.message;
  } finally {
    updateCompose();
  }
}

async function resend(id, btn) {
  const m = S.msgs.find((x) => x.id === id);
  if (!m) return;
  btn.disabled = true;
  $("send-err").textContent = "";
  try {
    onMessage(await api("/api/send", { method: "POST", body: JSON.stringify({ conv: m.conv, text: m.text, reply_id: m.reply_id ?? null }) }));
  } catch (e) {
    $("send-err").textContent = e.message;
    btn.disabled = false;
  }
}

// ---- nodos ---------------------------------------------------------------------
function renderNodes() {
  const q = $("n-q").value.trim().toLowerCase();
  const age = +$("n-age").value;
  const now = Date.now() / 1000;
  const all = [...S.nodes.values()];
  const favOnly = $("n-fav").checked;
  let rows = all.filter((n) => (favOnly ? n.favorite : (!age || (n.last_heard && now - n.last_heard <= age) || n.num === myNum())) &&
    (!q || [n.long_name, n.short_name, n.id, n.hw_model].some((v) => v && String(v).toLowerCase().includes(q))));
  const { k, asc } = S.sort;
  rows.sort((a, b) => {
    const va = a[k], vb = b[k];
    if (va == null && vb == null) return 0;
    if (va == null) return 1;
    if (vb == null) return -1;
    const r = typeof va === "string" ? va.localeCompare(vb, "es") : va - vb;
    return asc ? r : -r;
  });
  $("n-body").innerHTML = rows.map((n) => `<tr>
    <td><div class="n-n">${n.num === myNum() ? "" : `<button class="fav" data-fav="${n.num}" aria-pressed="${!!n.favorite}" title="${n.favorite ? "Quitar de favoritos" : "Marcar como favorito en el nodo"}" aria-label="Favorito">${n.favorite ? "★" : "☆"}</button>`}${esc(n.long_name || n.id)}${n.num === myNum() ? '<span class="me">este nodo</span>' : ""}</div>
        <div class="n-id">${esc(n.id || hex(n.num))}${n.short_name ? " · " + esc(n.short_name) : ""}</div></td>
    <td class="hw">${esc(n.hw_model || "—")}</td>
    <td title="${n.last_heard ? esc(new Date(n.last_heard * 1000).toLocaleString("es-ES")) : ""}">${ago(n.last_heard)}</td>
    <td class="num">${n.snr != null && n.hops === 0 ? `${n.snr} dB` : "—"}</td>
    <td class="num">${n.hops ?? "—"}</td>
    <td class="num" title="${esc(distTitle(n))}">${hasPos(n) ? `<button class="dist-btn" data-map="${n.num}" title="Ver en el mapa">${n.num === myNum() ? "en el mapa" : esc(fmtDist(n))}</button>` : "—"}</td>
    <td class="num bat">${n.battery != null ? (n.battery > 100 ? "USB" : n.battery + " %") : "—"}</td>
    <td>${n.num === myNum() ? "" : `<button data-dm="${n.num}">Mensaje</button> <button data-trace="${n.num}" title="Ver la ruta hasta este nodo y sus datos">Traceroute</button>`}</td></tr>`).join("");
  $("n-shown").textContent = `${rows.length} de ${all.length} nodos`;
  const favs = all.filter((n) => n.favorite).length, role = S.status?.role;
  $("n-fav-txt").textContent = `★ ${favs} favorito${favs === 1 ? "" : "s"}, guardados en el nodo: no los borra nunca de su memoria` +
    (role === "CLIENT_BASE" ? " y, con su rol CLIENT_BASE, reenvía siempre sus paquetes como un Router tardío."
      : `. Con el rol ${role || "actual"} no se reenvían de forma distinta: eso solo lo hace el rol CLIENT_BASE.`);
  $("n-count").textContent = all.length ? all.length : "";
  document.querySelectorAll(".nodes th[data-k]").forEach((th) => {
    th.classList.toggle("sorted", th.dataset.k === k);
    th.classList.toggle("asc", th.dataset.k === k && asc);
  });
}
async function loadNodes() {
  const rows = await api("/api/nodes");
  S.nodes = new Map(rows.map((n) => [n.num, n]));
  enrichAll();
  renderNodes();
  if (S.tab === "mapa") renderMapSoon();
  if (S.tab === "sistema" && S.local) renderLocal(S.local);
  renderConvs();
  if (S.conv) { renderRoomHead(); renderMsgs(false); }
}
let nodesTimer = null;
function renderNodesSoon() { clearTimeout(nodesTimer); nodesTimer = setTimeout(renderNodes, 1000); }

// ---- mapa ------------------------------------------------------------------------
// Leaflet se carga solo al abrir la pestaña. Las teselas las pide el navegador directamente.
const LEAFLET = "https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/";
const CLASSES = [
  { k: "me", label: "Este nodo", color: "#f2c230" },
  { k: "d0", label: "Directo (0 saltos)", color: "#34b27b" },
  { k: "d1", label: "1–2 saltos", color: "#3d93dc" },
  { k: "d3", label: "3 o más saltos", color: "#c75fa8" },
  { k: "dx", label: "Saltos desconocidos", color: "#8a9099" },
];
const M = { map: null, group: null, markers: new Map(), fitted: false };
function nodeClass(n) {
  if (n.num === myNum()) return CLASSES[0];
  if (n.hops == null) return CLASSES[4];
  return n.hops === 0 ? CLASSES[1] : n.hops <= 2 ? CLASSES[2] : CLASSES[3];
}
function loadAsset(tag, attrs) {
  return new Promise((ok, ko) => {
    const el = document.createElement(tag);
    Object.assign(el, attrs);
    el.onload = ok;
    el.onerror = () => ko(new Error("sin acceso a " + (attrs.src || attrs.href)));
    document.head.appendChild(el);
  });
}
async function showMap() {
  if (!window.L) {
    await Promise.all([
      loadAsset("link", { rel: "stylesheet", href: LEAFLET + "leaflet.min.css" }),
      loadAsset("script", { src: LEAFLET + "leaflet.min.js" }),
    ]);
  }
  if (!M.map) {
    M.map = L.map("map", { worldCopyJump: true, preferCanvas: true });
    const bases = {
      "Oscuro": L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
        maxZoom: 19, className: "tiles-dark", attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>' }),
      "Callejero": L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
        maxZoom: 19, attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>' }),
      "Satélite": L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}", {
        maxZoom: 19, attribution: "Imágenes &copy; Esri" }),
    };
    bases["Oscuro"].addTo(M.map);
    L.control.layers(bases, null, { position: "topright" }).addTo(M.map);
    L.control.scale({ imperial: false, position: "bottomright" }).addTo(M.map);
    M.group = L.layerGroup().addTo(M.map);
    $("m-leg-d").open = window.matchMedia("(min-width: 761px)").matches;
    $("m-legend").innerHTML = CLASSES.map((c) => `<span><i style="background:${c.color}"></i>${esc(c.label)}</span>`).join("");
    const h = home();
    M.map.setView(h ? [h.lat, h.lon] : [40.4, -3.7], h ? 9 : 6);
  }
  M.map.invalidateSize();
  renderMap();
}
function popupHtml(n) {
  const rows = [
    ["Hardware", n.hw_model], ["Oído", n.last_heard ? ago(n.last_heard) : null],
    ["Distancia", n.num === myNum() ? null : fmtDist(n)],
    ["Precisión", precisionM(n) > 50 ? `±${fmtKm(precisionM(n) / 1000)}` : null],
    ["Saltos", n.hops], ["SNR", n.snr != null && n.hops === 0 ? `${n.snr} dB` : null],
    ["Altitud", n.alt != null ? `${n.alt} m` : null],
    ["Batería", n.battery != null ? (n.battery > 100 ? "USB" : `${n.battery} %`) : null],
  ].filter(([, v]) => v != null && v !== "");
  return `<div class="pop-t">${esc(n.long_name || n.id)}</div><div class="pop-id">${esc(n.id || hex(n.num))}${n.short_name ? " · " + esc(n.short_name) : ""}</div>
    <dl>${rows.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("")}</dl>
    ${n.num === myNum() ? '<span class="pop-id">este nodo</span>' : `<button data-dm="${n.num}">Mensaje</button> <button data-trace="${n.num}">Traceroute</button>`}`;
}
function renderMap() {
  if (!M.map) return;
  const age = +$("m-age").value, now = Date.now() / 1000, me = myNum(), h = home();
  const shown = [...S.nodes.values()].filter((n) => hasPos(n) &&
    (n.num === me || !age || (n.last_heard && now - n.last_heard <= age)));
  M.group.clearLayers();
  M.markers.clear();
  const mePos = h ? [h.lat, h.lon] : null;
  if ($("m-links").checked && mePos) {
    for (const n of shown) {
      if (n.num !== me && n.hops === 0 && n.last_heard && now - n.last_heard <= 86400) {
        L.polyline([mePos, [n.lat, n.lon]], { color: "#34b27b", weight: 1.5, opacity: 0.55, dashArray: "4 6", interactive: false }).addTo(M.group);
      }
    }
  }
  // los de más saltos primero, para que este nodo y los cercanos queden encima
  shown.sort((a, b) => (a.num === me) - (b.num === me) || (b.hops ?? 9) - (a.hops ?? 9));
  for (const n of shown) {
    const c = nodeClass(n), ll = [n.lat, n.lon];
    const p = precisionM(n);
    if (p > 50 && n.num !== me) {
      L.circle(ll, { radius: p, color: c.color, weight: 1, opacity: 0.35, fillOpacity: 0.05, interactive: false }).addTo(M.group);
    }
    const mk = L.circleMarker(ll, { radius: n.num === me ? 9 : 6, color: "#0b0c0e", weight: 2, fillColor: c.color, fillOpacity: 1 })
      .bindTooltip(`${esc(n.short_name || n.long_name || n.id)}${n.dist != null ? " · " + esc(fmtDist(n)) : ""}`, { direction: "top", offset: [0, -6] })
      .bindPopup(() => popupHtml(n))
      .addTo(M.group);
    M.markers.set(n.num, mk);
  }
  if (h && h.source === "config") {
    L.circleMarker(mePos, { radius: 9, color: "#f2c230", weight: 2, fill: false }).bindTooltip("Casa (config.yaml)").addTo(M.group);
  }
  const total = [...S.nodes.values()].filter(hasPos).length;
  $("m-shown").textContent = `${shown.length} nodos en el mapa · ${total} con posición de ${S.nodes.size}`;
  if (!M.fitted && shown.length > 1 && !h) {
    M.fitted = true;
    M.map.fitBounds(L.latLngBounds(shown.map((n) => [n.lat, n.lon])), { padding: [30, 30], maxZoom: 11 });
  }
}
let mapTimer = null;
function renderMapSoon() { clearTimeout(mapTimer); mapTimer = setTimeout(renderMap, 1500); }
async function focusNode(num) {
  showTab("mapa");
  await showMap();
  const n = S.nodes.get(num);
  if (!hasPos(n)) return;
  if (!M.markers.has(num)) { $("m-age").value = "0"; renderMap(); }
  M.map.setView([n.lat, n.lon], Math.max(M.map.getZoom(), 11));
  M.markers.get(num)?.openPopup();
}

// ---- estado --------------------------------------------------------------------
function renderStatus() {
  renderOwner();
  const s = S.status;
  if (!s) return;
  const pill = $("pill");
  pill.className = "pill " + (s.connected ? "ok" : s.state === "connecting" ? "warn" : "err");
  const me = s.me?.long_name || s.me?.id;
  $("pill-txt").textContent = s.connected ? (me || "Conectado") : s.state === "connecting" ? "Conectando…" : "Sin conexión";
  pill.title = s.error || `${s.host}:${s.port}`;
  const rows = [
    ["Nodo", `${s.host}:${s.port}`],
    ["Estado", { connected: "Conectado", connecting: "Conectando…", waiting: "Sin conexión, reintentando", stopped: "Parado" }[s.state] || s.state],
    ["Este nodo", s.me?.num != null ? `${s.me.long_name || "?"} (${s.me.id})` : "—"],
    ["Firmware", s.firmware || "—"],
    ["Conectado desde", s.since ? new Date(s.since * 1000).toLocaleString("es-ES") : "—"],
    ["Último paquete", s.last_rx ? ago(s.last_rx) : "—"],
    ["Último error", s.error || "—"],
    ["Posición de referencia", s.home ? `${s.home.lat.toFixed(4)}, ${s.home.lon.toFixed(4)} (${s.home.source === "node" ? "del nodo" : "de config.yaml"})` : "sin posición: indícala en Ajustes"],
    ["Canales", (s.channels || []).map((c) => `${c.index}: ${c.name}`).join(" · ") || "—"],
    ["Guardado", `${s.nodes ?? "?"} nodos · ${s.messages ?? "?"} mensajes`],
  ];
  $("sys").innerHTML = rows.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("");
  updateCompose();
}

// ---- telemetría del nodo local -----------------------------------------------------
function fmtUptime(s) {
  if (s == null) return null;
  const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60);
  return d ? `${d} d ${h} h` : h ? `${h} h ${m} min` : `${m} min`;
}
const nf = (v, d = 1) => (v == null ? null : Number(v).toLocaleString("es-ES", { maximumFractionDigits: d }));
function tile(label, value, unit, sub, pct, levels) {
  if (value == null) return "";
  let bar = "";
  if (pct != null) {
    const cls = levels ? (pct >= levels[1] ? "crit" : pct >= levels[0] ? "warn" : "") : "";
    bar = `<div class="bar"><i class="${cls}" style="width:${Math.max(0, Math.min(100, pct))}%"></i></div>`;
  }
  return `<div class="tile"><div class="l">${esc(label)}</div><div class="v">${esc(value)}${unit ? `<small>${esc(unit)}</small>` : ""}</div>${sub ? `<div class="s">${esc(sub)}</div>` : ""}${bar}</div>`;
}
function group(title, rows) {
  rows = rows.filter(([, v]) => v != null && v !== "");
  if (!rows.length) return "";
  return `<div><h3>${esc(title)}</h3><dl>${rows.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("")}</dl></div>`;
}
const ENV_LABELS = {
  temperature: ["Temperatura", "°C"], relativeHumidity: ["Humedad", "%"], barometricPressure: ["Presión", "hPa"],
  gasResistance: ["Resistencia de gas", "MΩ"], iaq: ["Calidad del aire (IAQ)", ""], lux: ["Luz", "lx"],
  windSpeed: ["Viento", "m/s"], windDirection: ["Dirección del viento", "°"], rainfall1h: ["Lluvia 1 h", "mm"],
  voltage: ["Tensión", "V"], current: ["Corriente", "mA"], soilMoisture: ["Humedad del suelo", "%"], soilTemperature: ["Temperatura del suelo", "°C"],
};
function renderLocal(L) {
  if (!L) return;
  S.local = L;
  renderRole(L.radio?.role);
  const t = L.telemetry || {}, dm = t.deviceMetrics || {}, ls = t.localStats || {}, rep = L.report || {}, ra = L.radio || {};
  const pw = rep.power || {}, air = rep.airtime || {}, mem = rep.memory || {}, wifi = rep.wifi || {}, rad = rep.radio || {};
  const bat = dm.batteryLevel ?? (pw.battery_percent != null ? pw.battery_percent : null);
  const volt = dm.voltage ?? (pw.battery_voltage_mv != null ? pw.battery_voltage_mv / 1000 : null);
  const usb = bat != null && bat > 100;
  const charging = pw.is_charging === true || pw.is_charging === "true";
  const chUtil = ls.channelUtilization ?? dm.channelUtilization ?? air.channel_utilization;
  const airTx = ls.airUtilTx ?? dm.airUtilTx ?? air.utilization_tx;
  const up = ls.uptimeSeconds ?? dm.uptimeSeconds ?? air.seconds_since_boot;
  const heapFree = ls.heapFreeBytes ?? mem.heap_free, heapTot = ls.heapTotalBytes ?? mem.heap_total;
  const be = L.battery;
  const hrs = (h) => (h >= 48 ? `${nf(h / 24, 1)} días` : h >= 1 ? `${nf(h, 1)} h` : `${Math.round(h * 60)} min`);
  let auton = null;
  if (be) {
    if (be.state === "discharging") auton = be.hours != null ? `quedan ≈ ${hrs(be.hours)} (−${nf(be.rate, 1)} %/h)` : be.slow ? "autonomía de muchas horas (< 1 %/h)" : "calculando autonomía…";
    else if (be.state === "charging") auton = be.hours != null ? `cargando · llena en ≈ ${hrs(be.hours)}` : "cargando";
    else auton = "con USB: sin consumir batería";
  }
  // Recuentos de LoraData: el firmware guarda como mucho 250 nodos y sus cifras se quedan en ese tope.
  // «En línea» = oído en las últimas 2 h, el mismo criterio que usa el firmware.
  const since = Date.now() / 1000 - 7200;
  const all = [...S.nodes.values()];
  const online = all.filter((n) => n.last_heard >= since);
  const direct = online.filter((n) => n.num !== myNum() && n.hops === 0).length;
  const fwNodes = ls.numTotalNodes;
  $("tel-tiles").innerHTML = [
    tile("Batería", usb ? "USB" : nf(bat, 0), usb ? "" : "%", [volt != null ? `${nf(volt, 2)} V` : null, auton || (charging ? "cargando" : usb ? "alimentado por USB" : null)].filter(Boolean).join(" · "), usb ? null : bat, null),
    tile("Utilización del canal", nf(chUtil), "%", "todo lo que se oye en el aire", chUtil, [25, 40]),
    tile("Transmisión propia", nf(airTx, 2), "%", "tiempo en el aire en la última hora", airTx != null ? airTx * 10 : null, [5, 8]),
    tile("Encendido", fmtUptime(up), "", rep.device?.reboot_counter != null ? `${rep.device.reboot_counter} reinicios` : null),
    tile("Nodos en línea", all.length ? nf(online.length, 0) : null, "", [`de ${nf(all.length, 0)} conocidos`,
      `${direct} ${direct === 1 ? "directo" : "directos"} (0 saltos)`,
      fwNodes != null ? `el nodo guarda ${fwNodes}${fwNodes >= 250 ? " (lleno)" : ""}` : null].filter(Boolean).join(" · ")),
    tile("Ruido de fondo", ls.noiseFloor, "dBm", null),
    tile("WiFi", wifi.rssi, "dBm", wifi.ip || null),
  ].join("") || '<p class="muted small">Aún no ha llegado telemetría del nodo.</p>';
  const env = t.environmentMetrics || {};
  const envRows = Object.entries(env).filter(([k]) => k !== "_t" && ENV_LABELS[k]).map(([k, v]) => [ENV_LABELS[k][0], `${nf(v, 2)} ${ENV_LABELS[k][1]}`.trim()]);
  const p = t.powerMetrics || {};
  const powRows = [1, 2, 3, 4, 5, 6, 7, 8].flatMap((i) => [
    [`Canal ${i} tensión`, p[`ch${i}Voltage`] != null ? `${nf(p[`ch${i}Voltage`], 2)} V` : null],
    [`Canal ${i} corriente`, p[`ch${i}Current`] != null ? `${nf(p[`ch${i}Current`], 0)} mA` : null]]);
  $("tel-groups").innerHTML = [
    group("Tráfico (desde el arranque)", [
      ["Paquetes enviados", nf(ls.numPacketsTx, 0)], ["Paquetes recibidos", nf(ls.numPacketsRx, 0)],
      ["Recibidos con error", nf(ls.numPacketsRxBad, 0)], ["Duplicados", nf(ls.numRxDupe, 0)],
      ["Repetidos para otros", nf(ls.numTxRelay, 0)], ["Repeticiones canceladas", nf(ls.numTxRelayCanceled, 0)],
      ["Envíos descartados", nf(ls.numTxDropped, 0)],
    ]),
    group("Radio", [
      ["Región", ra.region], ["Preset", ra.preset], ["Frecuencia", rad.frequency != null ? `${nf(rad.frequency, 3)} MHz` : null],
      ["Potencia TX", ra.tx_power != null ? `${ra.tx_power} dBm` : null], ["Saltos máximos", ra.hop_limit],
      ["Transmisión", ra.tx_enabled === false ? "desactivada" : ra.tx_enabled ? "activada" : null],
      ["Rol", ra.role], ["Repetición", ra.rebroadcast],
    ]),
    group("Dispositivo", [
      ["Hardware", ra.hw_model], ["Firmware", ra.firmware || S.status?.firmware],
      ["Memoria libre", heapFree != null ? `${nf(heapFree / 1024, 0)} KB${heapTot ? ` de ${nf(heapTot / 1024, 0)} KB` : ""}` : null],
      ["PSRAM libre", mem.psram_free != null ? `${nf(mem.psram_free / 1048576, 1)} MB de ${nf(mem.psram_total / 1048576, 1)} MB` : null],
      ["Almacenamiento libre", mem.fs_free != null ? `${nf(mem.fs_free / 1048576, 1)} MB de ${nf(mem.fs_total / 1048576, 1)} MB` : null],
      ["WiFi / Bluetooth", ra.has_wifi != null ? `${ra.has_wifi ? "sí" : "no"} / ${ra.has_bluetooth ? "sí" : "no"}` : null],
    ]),
    group("Sensores", envRows),
    group("Medidor de energía", powRows),
  ].join("");
  const secs = ra.screen_on_secs, off = secs != null && secs === L.screen_off_secs;
  $("screen").hidden = secs == null;
  $("screen").dataset.off = off ? "1" : "";
  $("screen").textContent = off ? "Encender pantalla" : "Apagar pantalla";
  $("screen-txt").textContent = secs == null ? "" : off
    ? "Pantalla apagada: solo se enciende un instante al pulsar el botón o al llegar un mensaje."
    : `Pantalla normal: se apaga ${secs === 0 ? "1 min" : secs >= 4294967295 ? "nunca" : secs < 60 ? secs + " s" : fmtUptime(secs)} después de pulsar el botón o de recibir un mensaje.`;
  const times = Object.values(t).map((x) => x._t).filter(Boolean);
  if (L.report_at) times.push(L.report_at);
  $("tel-when").textContent = times.length ? `actualizado ${ago(Math.max(...times))}` : "";
}
async function loadLocal() { renderLocal(await api("/api/local")); }
async function rebootNode() {
  const msg = $("reboot-msg");
  if (!confirm("¿Reiniciar el nodo? Dejará de recibir y repetir mensajes durante unos segundos y LoraData se reconectará al terminar.")) return;
  $("reboot").disabled = true;
  msg.className = "small muted"; msg.textContent = "Enviando orden…";
  try {
    await api("/api/node/reboot", { method: "POST" });
    msg.className = "small ok-txt"; msg.textContent = "El nodo se reinicia en 5 s. LoraData se reconectará solo.";
  } catch (e) {
    msg.className = "small err"; msg.textContent = e.message;
  } finally {
    setTimeout(() => { $("reboot").disabled = false; }, 15000);
  }
}
$("reboot").addEventListener("click", rebootNode);
$("prune").addEventListener("click", async () => {
  const msg = $("prune-msg");
  const old = [...S.nodes.values()].filter((n) => n.num !== myNum() && !(n.last_heard >= Date.now() / 1000 - 86400)).length;
  if (!confirm(`¿Olvidar los nodos que llevan más de 24 h sin oírse (hasta ${old})?\n\nSe conservan los favoritos y los que aparecen en algún mensaje. Solo se borran de LoraData: el nodo no se toca, y si un nodo se vuelve a oír aparecerá de nuevo.`)) return;
  $("prune").disabled = true;
  msg.className = "small muted"; msg.textContent = "Limpiando…";
  try {
    const r = await api("/api/nodes/prune", { method: "POST", body: JSON.stringify({ max_age_s: 86400 }) });
    msg.className = "small ok-txt";
    msg.textContent = `${nf(r.deleted, 0)} nodos olvidados. Quedan ${nf(r.nodes, 0)}.`;
    await loadNodes();
  } catch (e) {
    msg.className = "small err"; msg.textContent = e.message;
  } finally {
    $("prune").disabled = false;
  }
});
$("screen").addEventListener("click", async () => {
  const off = !$("screen").dataset.off, msg = $("reboot-msg");
  $("screen").disabled = true;
  msg.className = "small muted"; msg.textContent = "Enviando al nodo…";
  try {
    renderLocal(await api("/api/node/screen", { method: "POST", body: JSON.stringify({ off }) }));
    msg.className = "small ok-txt"; msg.textContent = off ? "Pantalla apagada." : "Pantalla restaurada.";
  } catch (e) {
    msg.className = "small err"; msg.textContent = e.message;
  } finally {
    $("screen").disabled = false;
  }
});

// ---- rol del nodo ------------------------------------------------------------------
const ROLES = {
  CLIENT: ["Cliente", "Lo normal: envía, recibe y reenvía los paquetes que no ha oído repetir a otro nodo."],
  CLIENT_MUTE: ["Cliente silencioso", "Envía y recibe, pero no reenvía nada. Para nodos junto a otro que ya repite."],
  CLIENT_BASE: ["Cliente base", "Como Cliente, pero reenvía siempre los paquetes de sus favoritos y los dirigidos a ellos, como un Router tardío. Pensado para la base de casa que da cobertura a tus nodos móviles."],
  CLIENT_HIDDEN: ["Cliente oculto", "Solo emite lo imprescindible: no anuncia su información ni su posición."],
  ROUTER_LATE: ["Router tardío", "Reenvía todos los paquetes, pero después de los demás nodos: solo cubre huecos. Para nodos fijos bien situados."],
  ROUTER: ["Router", "Reenvía todo con prioridad. Solo para nodos en lugares muy altos y despejados: en un sitio normal empeora la malla."],
  TRACKER: ["Rastreador", "Prioriza enviar su posición GPS."],
  SENSOR: ["Sensor", "Prioriza enviar telemetría de sensores."],
};
function renderRole(cur) {
  const sel = $("role");
  if (!sel.dataset.ready || sel.dataset.cur !== cur) {
    const keys = Object.keys(ROLES);
    sel.innerHTML = keys.map((k) => `<option value="${k}">${esc(ROLES[k][0])} (${k})</option>`).join("") +
      (cur && !keys.includes(cur) ? `<option value="${esc(cur)}" disabled>${esc(cur)} (no editable desde aquí)</option>` : "");
    sel.value = cur || "CLIENT";
    sel.dataset.ready = "1"; sel.dataset.cur = cur || "";
  }
  roleText();
}
function roleText() {
  const v = $("role").value, cur = $("role").dataset.cur;
  if (!cur) { $("role-txt").textContent = "Sin datos del nodo: hace falta estar conectado."; $("role-save").disabled = true; return; }
  $("role-txt").textContent = (ROLES[v]?.[1] || "") + (v !== cur ? " Al cambiarlo, el nodo se reinicia y LoraData se reconecta sola." : "");
  $("role-save").disabled = v === cur;
}
$("role").addEventListener("change", roleText);
$("role-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const role = $("role").value, msg = $("role-msg");
  if (!confirm(`¿Cambiar el rol del nodo a ${ROLES[role][0]} (${role})?\n\nEl nodo se reiniciará y estará unos segundos sin recibir ni reenviar.`)) return;
  $("role-save").disabled = true;
  msg.className = "small muted"; msg.textContent = "Enviando al nodo…";
  try {
    renderLocal(await api("/api/node/role", { method: "PUT", body: JSON.stringify({ role }) }));
    msg.className = "small ok-txt"; msg.textContent = `Rol cambiado a ${ROLES[role][0]}. El nodo se reinicia; LoraData se reconectará sola.`;
  } catch (e) {
    msg.className = "small err"; msg.textContent = e.message;
    roleText();
  }
});

// ---- nombre del nodo ----------------------------------------------------------------
function renderOwner() {
  const me = S.status?.me || {}, f = $("owner-form");
  if (f.contains(document.activeElement) || f.dataset.dirty) return;   // no pisar lo que se está escribiendo
  $("owner-long").value = me.long_name || ""; $("owner-short").value = me.short_name || "";
  $("owner-save").disabled = !S.status?.connected;
}
$("owner-form").addEventListener("input", () => { $("owner-form").dataset.dirty = "1"; });
$("owner-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const long_name = $("owner-long").value.trim(), short_name = $("owner-short").value.trim(), msg = $("owner-msg");
  $("owner-save").disabled = true;
  msg.className = "small muted"; msg.textContent = "Enviando al nodo…";
  try {
    await api("/api/node/owner", { method: "PUT", body: JSON.stringify({ long_name, short_name }) });
    msg.className = "small ok-txt"; msg.textContent = `Nombre cambiado a «${long_name}» (${short_name}).`;
    delete $("owner-form").dataset.dirty;
  } catch (e) {
    msg.className = "small err"; msg.textContent = e.message;
  }
  $("owner-save").disabled = false;
});

// ---- ajustes -----------------------------------------------------------------------
async function loadSettings() {
  const s = await api("/api/settings");
  $("s-host").value = s.host ?? "";
  $("s-port").value = s.port ?? 4403;
  $("s-lat").value = s.home_lat ?? "";
  $("s-lon").value = s.home_lon ?? "";
}
async function saveSettings(ev) {
  ev.preventDefault();
  const msg = $("s-msg");
  const num = (id) => ($(id).value.trim() === "" ? null : Number($(id).value));
  const body = { host: $("s-host").value.trim(), port: num("s-port"), home_lat: num("s-lat"), home_lon: num("s-lon") };
  if ((body.home_lat == null) !== (body.home_lon == null)) {
    msg.className = "small err"; msg.textContent = "Indica latitud y longitud, o deja las dos vacías"; return;
  }
  $("s-save").disabled = true;
  msg.className = "small muted"; msg.textContent = "Guardando…";
  try {
    await api("/api/settings", { method: "PUT", body: JSON.stringify(body) });
    msg.className = "small ok-txt";
    msg.textContent = "Guardado. El estado de la conexión se actualiza arriba.";
  } catch (e) {
    msg.className = "small err"; msg.textContent = e.message;
  } finally {
    $("s-save").disabled = false;
  }
}
$("settings").addEventListener("submit", saveSettings);
function scanItem(n) {
  const name = n.meshtastic ? (n.long_name || n.id || "Nodo Meshtastic") : "Equipo desconocido";
  const bits = [n.short_name && n.long_name !== n.short_name ? n.short_name : null, n.id, n.hw_model, n.firmware && `firmware ${n.firmware}`]
    .filter(Boolean).map(esc).join(" · ");
  const note = n.current ? ' <span class="ok-txt">· conectado ahora</span>'
    : n.meshtastic ? "" : ' <span class="muted">· el puerto está abierto pero no responde como un nodo Meshtastic</span>';
  return `<li><span><b>${esc(name)}</b> <span class="muted">${esc(n.host)}:${n.port}</span></span>
    <span class="small muted">${bits}${note}</span>
    <button type="button" data-host="${esc(n.host)}" data-port="${n.port}">Usar</button></li>`;
}
async function scanNodes() {
  const msg = $("scan-msg"), list = $("scan-list");
  const port = Number($("s-port").value) || 4403;
  $("s-scan").disabled = true; list.hidden = true;
  msg.className = "small muted"; msg.textContent = `Buscando equipos con el puerto ${port} abierto…`;
  try {
    const r = await api("/api/scan", { method: "POST", body: JSON.stringify({ port }) });
    const nets = r.networks.join(", ") || "ninguna";
    if (!r.nodes.length) {
      msg.className = "small err";
      msg.textContent = `No se ha encontrado ningún nodo en ${nets}. Comprueba que el nodo está encendido y con el WiFi activado.`;
      return;
    }
    const mesh = r.nodes.filter((n) => n.meshtastic).length;
    msg.className = "small muted";
    msg.textContent = `${mesh} nodo${mesh === 1 ? "" : "s"} en ${nets}. Pulsa «Usar» y después «Guardar».`;
    list.innerHTML = r.nodes.map(scanItem).join("");
    list.hidden = false;
  } catch (e) {
    msg.className = "small err"; msg.textContent = e.message;
  } finally {
    $("s-scan").disabled = false;
  }
}
$("s-scan").addEventListener("click", scanNodes);
$("scan-list").addEventListener("click", (ev) => {
  const b = ev.target.closest("button[data-host]");
  if (!b) return;
  $("s-host").value = b.dataset.host; $("s-port").value = b.dataset.port;
  $("s-msg").className = "small muted"; $("s-msg").textContent = `Dirección ${b.dataset.host} puesta. Pulsa «Guardar» para conectarte.`;
  $("s-host").focus();
});

// ---- canales del nodo ------------------------------------------------------------
const CRYPTO = { none: "Sin cifrar", default: "Clave pública por defecto", simple: "Clave pública simple",
  aes128: "AES-128 (privado)", aes256: "AES-256 (privado)", custom: "Clave propia" };
function renderChannels(rows) {
  const used = rows.filter((c) => c.role !== "disabled");
  $("ch-rows").innerHTML = used.map((c) => `<tr>
    <td>${c.index}</td><td><b>${esc(c.name || "—")}</b></td>
    <td>${c.role === "primary" ? "Principal" : "Secundario"}</td>
    <td>${esc(CRYPTO[c.crypto] || c.crypto)}</td>
    <td>${c.psk ? `<button type="button" data-copy="${esc(c.psk)}" title="Copiar la clave para ponerla en otro nodo">Copiar clave</button>` : "—"}</td>
    <td>${c.role === "primary" ? "" : `<button type="button" data-key="${c.index}" data-name="${esc(c.name)}" title="Poner la clave que tiene este canal en otro nodo">Cambiar clave</button>
      <button type="button" class="danger" data-del="${c.index}" data-name="${esc(c.name)}">Quitar</button>`}</td>
  </tr>`).join("");
  const free = rows.length - used.length;
  $("ch-msg").className = "muted small";
  $("ch-msg").textContent = `${used.length} de ${rows.length} canales en uso${free ? "" : " · no queda hueco para añadir otro"}.`;
  $("ch-add").disabled = !free;
}
async function loadChannels() {
  try {
    renderChannels(await api("/api/channels"));
  } catch (e) {
    $("ch-rows").innerHTML = "";
    $("ch-msg").className = "small err"; $("ch-msg").textContent = e.message;
  }
}
$("ch-key").addEventListener("change", () => {
  const custom = $("ch-key").value === "custom";
  $("ch-psk-l").hidden = !custom; $("ch-psk").required = custom;
});
$("ch-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const msg = $("ch-add-msg");
  const body = { name: $("ch-name").value.trim(), key: $("ch-key").value, psk: $("ch-psk").value.trim() || null };
  $("ch-add").disabled = true;
  msg.className = "small muted"; msg.textContent = "Guardando en el nodo…";
  try {
    const r = await api("/api/channels", { method: "POST", body: JSON.stringify(body) });
    renderChannels(r.channels);
    msg.className = "small ok-txt"; msg.textContent = `Canal «${body.name}» añadido como canal ${r.index}.`;
    $("ch-form").reset(); $("ch-psk-l").hidden = true; $("ch-psk").required = false;
  } catch (e) {
    msg.className = "small err"; msg.textContent = e.message;
    $("ch-add").disabled = false;
  }
});
$("ch-rows").addEventListener("click", async (ev) => {
  const copy = ev.target.closest("button[data-copy]");
  if (copy) {
    try { await navigator.clipboard.writeText(copy.dataset.copy); copy.textContent = "Copiada"; }
    catch { prompt("Copia la clave:", copy.dataset.copy); }
    setTimeout(() => { copy.textContent = "Copiar clave"; }, 2000);
    return;
  }
  const key = ev.target.closest("button[data-key]");
  if (key) {
    const psk = prompt(`Nueva clave para «${key.dataset.name}» (base64, la que da «Copiar clave» en el otro nodo).\n\nLos mensajes ya guardados de este canal se conservan.`);
    if (psk === null || !psk.trim()) return;
    key.disabled = true;
    $("ch-msg").className = "small muted"; $("ch-msg").textContent = "Guardando en el nodo…";
    try {
      renderChannels((await api(`/api/channels/${key.dataset.key}/key`, { method: "PUT", body: JSON.stringify({ key: "custom", psk }) })).channels);
      $("ch-msg").className = "small ok-txt"; $("ch-msg").textContent = `Clave del canal «${key.dataset.name}» cambiada.`;
    } catch (e) {
      $("ch-msg").className = "small err"; $("ch-msg").textContent = e.message;
      key.disabled = false;
    }
    return;
  }
  const del = ev.target.closest("button[data-del]");
  if (!del) return;
  if (!confirm(`¿Quitar el canal «${del.dataset.name}» del nodo?\n\nDejarás de recibir y enviar por él. Los mensajes ya guardados se conservan en LoraData.`)) return;
  del.disabled = true;
  $("ch-msg").className = "small muted"; $("ch-msg").textContent = "Guardando en el nodo…";
  try {
    renderChannels((await api(`/api/channels/${del.dataset.del}`, { method: "DELETE" })).channels);
    $("ch-msg").className = "small ok-txt"; $("ch-msg").textContent = `Canal «${del.dataset.name}» quitado.`;
  } catch (e) {
    $("ch-msg").className = "small err"; $("ch-msg").textContent = e.message;
    del.disabled = false;
  }
});

// ---- ficha del nodo y traceroute ------------------------------------------------------
const TRACE_ERR = { NO_RESPONSE: "el nodo no ha respondido", MAX_RETRANSMIT: "no se ha podido entregar",
  NO_ROUTE: "no hay ruta", TIMEOUT: "tiempo agotado", RATE_LIMIT_EXCEEDED: "demasiados traceroute seguidos (espera un poco)",
  NO_CHANNEL: "el destino no tiene el canal", PKI_FAILED: "fallo de cifrado", PKI_UNKNOWN_PUBKEY: "el destino no conoce tu clave" };
function dur(s) {
  if (s == null) return null;
  const d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60);
  return d ? `${d} d ${h} h` : h ? `${h} h ${m} min` : `${m} min`;
}
function nodeFacts(n) {
  return [
    ["Id", `${n.id || hex(n.num)}${n.short_name ? " · " + n.short_name : ""}`], ["Hardware", n.hw_model], ["Rol", n.role],
    ["Oído", n.last_heard ? `${ago(n.last_heard)} (${new Date(n.last_heard * 1000).toLocaleString("es-ES")})` : null],
    ["Saltos", n.hops], ["SNR directo", n.snr != null && n.hops === 0 ? `${n.snr} dB` : null],
    ["RSSI directo", n.rssi != null && n.hops === 0 ? `${n.rssi} dBm` : null],
    ["Distancia", hasPos(n) && n.num !== myNum() ? fmtDist(n) : null], ["Altitud", n.alt != null ? `${n.alt} m` : null],
    ["Batería", n.battery != null ? (n.battery > 100 ? "USB" : `${n.battery} %`) : null],
    ["Tensión", n.voltage != null ? `${nf(n.voltage, 2)} V` : null],
    ["Canal ocupado", n.ch_util != null ? `${nf(n.ch_util)} %` : null], ["Emisión propia", n.air_util != null ? `${nf(n.air_util)} %` : null],
    ["Encendido", dur(n.uptime)], ["Cifrado directo", n.has_key ? "clave pública conocida (PKI)" : n.has_key === 0 ? "tu nodo no tiene su clave: pídesela" : null],
  ].filter(([, v]) => v != null && v !== "");
}
function pathHtml(hops) {
  return `<ol class="tr-path">${hops.map((h, i) => `<li>
    <span class="tr-n">${h.num === myNum() ? "Este nodo" : esc(h.name || (h.id ?? "nodo sin identificar"))}</span>
    ${h.id && h.num !== myNum() && h.name ? `<span class="pop-id">${esc(h.id)}</span>` : ""}
    ${i ? `<span class="tr-snr ${h.snr == null ? "" : h.snr >= 0 ? "ok-txt" : h.snr < -10 ? "err" : ""}">${h.snr == null ? "SNR ?" : `${nf(h.snr, 2)} dB`}</span>` : ""}</li>`).join("")}</ol>`;
}
function renderTrace(t) {
  const box = $("tr-result");
  if (!t) { box.innerHTML = '<p class="muted small">Aún no se ha hecho ningún traceroute a este nodo desde que arrancó LoraData.</p>'; return; }
  const when = new Date(t.started * 1000).toLocaleTimeString("es-ES");
  if (t.status === "pending") {
    box.innerHTML = `<p class="small muted">Traceroute enviado a las ${when}. Esperando respuesta… puede tardar hasta un par de minutos si hay muchos saltos.</p>`;
  } else if (t.status === "done") {
    box.innerHTML = `<p class="small ok-txt">Respuesta en ${nf(t.elapsed, 1)} s (enviado a las ${when})${t.via_mqtt ? " · la respuesta llegó por MQTT" : ""}.
        Ida: ${t.towards.length - 2} salto${t.towards.length === 3 ? "" : "s"} intermedio${t.towards.length === 3 ? "" : "s"}.</p>
      <h3>Ida</h3>${pathHtml(t.towards)}
      ${t.back ? `<h3>Vuelta</h3>${pathHtml(t.back)}` : '<p class="small muted">El nodo no ha informado de la ruta de vuelta (firmware antiguo).</p>'}
      <p class="small muted">El SNR de cada nodo es con el que oyó al anterior: por encima de 0 dB es buena señal; por debajo de −10 dB, al límite.</p>`;
  } else {
    box.innerHTML = `<p class="small err">Sin ruta (${t.status === "timeout" ? "sin respuesta en 2 min" : esc(TRACE_ERR[t.error] || t.error)}). Enviado a las ${when}.</p>`;
  }
}
async function openTrace(num) {
  const n = S.nodes.get(num);
  if (!n) return;
  S.traceNum = num;
  $("tr-title").textContent = n.long_name || n.id || hex(num);
  $("tr-facts").innerHTML = nodeFacts(n).map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("");
  $("tr-msg").textContent = "";
  $("tr-go").disabled = !S.status?.connected;
  $("tr-key").disabled = !S.status?.connected;
  renderTrace(null);
  $("trace-dlg").showModal();
  try { renderTrace(await api(`/api/nodes/${num}/traceroute`)); } catch { /* sin datos previos */ }
}
function onTrace(t) { if ($("trace-dlg").open && t.num === S.traceNum) renderTrace(t); }
$("tr-go").addEventListener("click", async () => {
  $("tr-go").disabled = true; $("tr-msg").className = "small muted"; $("tr-msg").textContent = "";
  try {
    renderTrace(await api(`/api/nodes/${S.traceNum}/traceroute`, { method: "POST" }));
  } catch (e) {
    $("tr-msg").className = "small err"; $("tr-msg").textContent = e.message;
  }
  setTimeout(() => { $("tr-go").disabled = !S.status?.connected; }, 30000);
});
$("tr-key").addEventListener("click", async () => {
  $("tr-key").disabled = true; $("tr-msg").className = "small muted"; $("tr-msg").textContent = "";
  try {
    await api(`/api/nodes/${S.traceNum}/userinfo`, { method: "POST" });
    $("tr-msg").className = "small ok-txt";
    $("tr-msg").textContent = "Pedida. Cuando conteste, tu nodo tendrá su clave y podrás mandarle mensajes privados.";
  } catch (e) {
    $("tr-msg").className = "small err"; $("tr-msg").textContent = e.message;
  }
  setTimeout(() => { $("tr-key").disabled = !S.status?.connected; }, 30000);
});
$("tr-close").addEventListener("click", () => $("trace-dlg").close());
$("trace-dlg").addEventListener("click", (e) => { if (e.target === $("trace-dlg")) $("trace-dlg").close(); });

// ---- eventos en vivo -----------------------------------------------------------
function connectEvents() {
  const es = new EventSource("/api/events");
  let first = true;
  es.addEventListener("status", (e) => {
    const prev = S.status;
    S.status = JSON.parse(e.data);
    if (JSON.stringify(prev?.home) !== JSON.stringify(S.status.home)) { enrichAll(); if (S.tab === "mapa") renderMapSoon(); }
    renderStatus();
    if (!prev || JSON.stringify(prev.channels) !== JSON.stringify(S.status.channels)) { renderConvs(); renderRoomHead(); }
    if (first) { first = false; } else if (S.status.connected && !(prev && prev.connected)) loadNodes().catch(() => {});
  });
  es.addEventListener("message", (e) => onMessage(JSON.parse(e.data)));
  es.addEventListener("node", (e) => {
    const n = JSON.parse(e.data);
    if (n) {
      S.nodes.set(n.num, enrich(n));
      if (S.tab === "nodos") renderNodesSoon();
      if (S.tab === "mapa") renderMapSoon();
    }
  });
  es.addEventListener("nodes", () => loadNodes().catch(() => {}));
  es.addEventListener("trace", (e) => onTrace(JSON.parse(e.data)));
  es.addEventListener("local", (e) => { if (S.tab === "sistema") renderLocal(JSON.parse(e.data)); });
  es.onerror = () => { $("pill").className = "pill err"; $("pill-txt").textContent = "Sin conexión con LoraData"; };
  let opened = false;
  es.onopen = () => {   // al reconectar se recarga lo que haya podido llegar mientras tanto
    if (!opened) { opened = true; return; }
    loadConvs().catch(() => {});
    loadNodes().catch(() => {});
    if (S.conv && S.opened) openConv(S.conv, false).catch(() => {});
  };
}

// ---- interfaz ------------------------------------------------------------------
function showTab(name) {
  S.tab = name;
  const hash = name === "chat" ? (S.conv ? `#${S.conv}` : "") : `#${name}`;
  if (location.hash !== hash) history.replaceState(null, "", hash || location.pathname);
  document.querySelectorAll(".tabs button").forEach((b) => b.setAttribute("aria-selected", b.dataset.tab === name));
  document.querySelectorAll("main.tab").forEach((m) => { m.hidden = m.id !== `tab-${name}`; });
  if (name === "nodos") renderNodes();
  if (name === "chat") markRead();
  if (name === "sistema") loadLocal().catch(() => {});
  if (name === "sistema") loadSettings().catch((e) => { $("s-msg").className = "small err"; $("s-msg").textContent = e.message; });
  if (name === "canales") loadChannels();
  if (name === "mapa") showMap().catch((e) => { $("m-shown").textContent = "No se puede cargar el mapa: " + e.message; });
}
document.querySelector(".tabs").addEventListener("click", (e) => { const b = e.target.closest("button[data-tab]"); if (b) showTab(b.dataset.tab); });
$("convs").addEventListener("click", (e) => { const b = e.target.closest("button[data-conv]"); if (b) openConv(b.dataset.conv); });
$("back").addEventListener("click", () => { $("tab-chat").classList.remove("open"); });
document.addEventListener("click", (e) => {
  const dm = e.target.closest("[data-dm]");
  if (dm) { M.map?.closePopup(); showTab("chat"); openConv(`dm:${dm.dataset.dm}`); return; }
  const tr = e.target.closest("[data-trace]");
  if (tr) { M.map?.closePopup(); openTrace(+tr.dataset.trace); return; }
  const mp = e.target.closest("[data-map]");
  if (mp) { focusNode(+mp.dataset.map).catch(() => {}); return; }
  const rs = e.target.closest("[data-resend]");
  if (rs) { resend(+rs.dataset.resend, rs).catch(() => {}); return; }
  const rp = e.target.closest("[data-reply]");
  if (rp) { S.reply = S.msgs.find((m) => m.id === +rp.dataset.reply) || null; renderReply(); $("text").focus(); return; }
  if (e.target.id === "more") loadOlder().catch(() => {});
});
$("reply-x").addEventListener("click", () => { S.reply = null; renderReply(); });
$("compose").addEventListener("submit", send);
$("text").addEventListener("input", updateCompose);
$("text").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); $("compose").requestSubmit(); }
});
$("n-q").addEventListener("input", renderNodes);
$("n-age").addEventListener("change", renderNodes);
$("n-fav").addEventListener("change", renderNodes);
$("n-body").addEventListener("click", async (ev) => {
  const b = ev.target.closest("button[data-fav]");
  if (!b) return;
  const num = +b.dataset.fav, n = S.nodes.get(num), fav = !n?.favorite;
  b.disabled = true;
  try {
    const row = await api(`/api/nodes/${num}/favorite`, { method: "PUT", body: JSON.stringify({ favorite: fav }) });
    S.nodes.set(num, enrich(row));
    renderNodes();
  } catch (e) {
    b.disabled = false;
    alert(e.message);
  }
});
$("m-age").addEventListener("change", renderMap);
$("m-links").addEventListener("change", renderMap);
document.querySelector(".nodes thead").addEventListener("click", (e) => {
  const th = e.target.closest("th[data-k]");
  if (!th) return;
  S.sort = { k: th.dataset.k, asc: S.sort.k === th.dataset.k ? !S.sort.asc : ["long_name", "dist", "hops"].includes(th.dataset.k) };
  renderNodes();
});
document.addEventListener("visibilitychange", markRead);
setInterval(() => { if (S.conv && S.msgs.some((m) => m.status === "pending")) renderMsgs(false); renderStatus(); }, 30000);
setInterval(() => { if (S.tab === "sistema" && !document.hidden) loadLocal().catch(() => {}); }, 60000);

(async function init() {
  try {
    S.status = await api("/api/status");
    renderStatus();
    await Promise.all([loadNodes(), loadConvs()]);
  } catch (e) {
    $("pill-txt").textContent = "Error: " + e.message;
  }
  const h = decodeURIComponent(location.hash.slice(1));
  if (["nodos", "mapa", "canales", "sistema"].includes(h)) showTab(h);
  const start = /^(ch|dm):\d+$/.test(h) ? h : `ch:${(S.status?.channels || [{ index: 0 }])[0]?.index ?? 0}`;
  if (window.matchMedia("(min-width: 761px)").matches || /^(ch|dm):/.test(h)) await openConv(start, /^(ch|dm):/.test(h)).catch(() => {});
  else { S.conv = start; renderConvs(); }
  connectEvents();
})();
