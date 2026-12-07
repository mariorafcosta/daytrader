"use strict";

// ---------------------------------------------------------------------------
// Configuração: os mesmos ativos do bot
// ---------------------------------------------------------------------------
const ASSETS = [
  { sym: "BTC",  name: "Bitcoin",  kind: "crypto", pair: "XBTEUR", tick: "XXBTZEUR", tv: "KRAKEN:BTCEUR" },
  { sym: "ETH",  name: "Ethereum", kind: "crypto", pair: "ETHEUR", tick: "XETHZEUR", tv: "KRAKEN:ETHEUR" },
  { sym: "SOL",  name: "Solana",   kind: "crypto", pair: "SOLEUR", tick: "SOLEUR",   tv: "KRAKEN:SOLEUR" },
  { sym: "XRP",  name: "XRP",      kind: "crypto", pair: "XRPEUR", tick: "XXRPZEUR", tv: "KRAKEN:XRPEUR" },
  { sym: "DOGE", name: "Dogecoin", kind: "crypto", pair: "XDGEUR", tick: "XDGEUR",   tv: "KRAKEN:DOGEEUR" },
  { sym: "TSLA", name: "Tesla",     kind: "stock", tv: "NASDAQ:TSLA" },
  { sym: "NVDA", name: "Nvidia",    kind: "stock", tv: "NASDAQ:NVDA" },
  { sym: "COIN", name: "Coinbase",  kind: "stock", tv: "NASDAQ:COIN" },
  { sym: "MSTR", name: "Strategy",  kind: "stock", tv: "NASDAQ:MSTR" },
  { sym: "PLTR", name: "Palantir",  kind: "stock", tv: "NASDAQ:PLTR" },
  { sym: "AMD",  name: "AMD",       kind: "stock", tv: "NASDAQ:AMD" },
  { sym: "ANT",  name: "Anthropic", kind: "stock", tv: "NASDAQ:ANT" },
];
// Período -> velas da Kraken (minutos, quantidade) e do Yahoo (intervalo, alcance)
const RANGES = {
  "1D": { kr: 15,   n: 96,  y: ["5m", "1d"]  },
  "1S": { kr: 60,   n: 168, y: ["30m", "5d"] },
  "1M": { kr: 240,  n: 180, y: ["60m", "1mo"] },
  "1A": { kr: 1440, n: 365, y: ["1d", "1y"]  },
};
const STATE_URL = "https://raw.githubusercontent.com/mariorafcosta/daytrader/main/state.json";
const START_CASH = 250, TEST_DAYS = 7;

let range = localStorage.getItem("range") || "1D";
let featured = localStorage.getItem("featured") || "BTC";
let eurusd = null, botState = null, botStateAt = 0;
const $ = (id) => document.getElementById(id);

// ---------------------------------------------------------------------------
// Formatação
// ---------------------------------------------------------------------------
function money(v, ccy = "€") {
  const d = Math.abs(v) < 1 ? 4 : 2;
  return new Intl.NumberFormat("pt-PT", {
    style: "currency", currency: ccy === "€" ? "EUR" : "USD",
    minimumFractionDigits: d, maximumFractionDigits: d,
  }).format(v);
}
function pctText(p) {
  if (p == null || !isFinite(p)) return "";
  const arrow = p >= 0 ? "▲" : "▼";
  return `${arrow} ${Math.abs(p).toLocaleString("pt-PT", { minimumFractionDigits: 1, maximumFractionDigits: 1 })}%`;
}
function setDelta(el, p) {
  el.textContent = pctText(p);
  el.className = "delta " + (p == null ? "" : p >= 0 ? "up" : "down");
}
function timeLabel(t, full = false) {
  const d = new Date(t);
  if (range === "1D" && !full) return d.toLocaleTimeString("pt-PT", { hour: "2-digit", minute: "2-digit" });
  if (range === "1S" && !full) return d.toLocaleDateString("pt-PT", { weekday: "short" }) + " " + d.getHours() + "h";
  if (!full) return d.toLocaleDateString("pt-PT", { day: "2-digit", month: "2-digit" });
  return d.toLocaleString("pt-PT", { weekday: "short", day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" });
}

// ---------------------------------------------------------------------------
// Dados
// ---------------------------------------------------------------------------
async function getJSON(url) {
  const r = await fetch(url, { cache: "no-store" });
  if (!r.ok) throw new Error(`HTTP ${r.status}`);
  return r.json();
}
async function krakenCandles(a) {
  const R = RANGES[range];
  const since = Math.floor(Date.now() / 1000) - R.n * R.kr * 60;
  const d = await getJSON(`https://api.kraken.com/0/public/OHLC?pair=${a.pair}&interval=${R.kr}&since=${since}`);
  if (d.error && d.error.length) throw new Error(d.error.join(", "));
  const key = Object.keys(d.result).find((k) => k !== "last");
  return d.result[key].map((c) => ({ t: c[0] * 1000, v: +c[4] }));
}
async function yahooChart(sym, interval, rng) {
  const d = await getJSON(`https://query1.finance.yahoo.com/v8/finance/chart/${encodeURIComponent(sym)}?interval=${interval}&range=${rng}`);
  const res = d.chart.result[0];
  const close = res.indicators.quote[0].close || [];
  const pts = (res.timestamp || []).map((t, i) => ({ t: t * 1000, v: close[i] })).filter((p) => p.v != null);
  return { pts, meta: res.meta };
}
function isOpen(meta) {
  const reg = meta && meta.currentTradingPeriod && meta.currentTradingPeriod.regular;
  const now = Date.now() / 1000;
  return !!reg && reg.start <= now && now < reg.end;
}

async function loadAssets() {
  const tick = await getJSON(`https://api.kraken.com/0/public/Ticker?pair=${ASSETS.filter((a) => a.kind === "crypto").map((a) => a.pair).join(",")}`)
    .catch(() => null);
  await Promise.all(ASSETS.map(async (a) => {
    try {
      if (a.kind === "crypto") {
        a.pts = await krakenCandles(a);
        const last = tick && tick.result && tick.result[a.tick];
        a.price = last ? +last.c[0] : a.pts[a.pts.length - 1].v;
        a.ccy = "€";
        a.base = a.pts[0].v;
        a.open = true;
      } else {
        const [iv, rg] = RANGES[range].y;
        const { pts, meta } = await yahooChart(a.sym, iv, rg);
        a.pts = pts;
        a.price = meta.regularMarketPrice;
        a.ccy = "$";
        a.base = range === "1D" ? (meta.chartPreviousClose || pts[0].v) : pts[0].v;
        a.open = isOpen(meta);
        a.meta = meta;
      }
      if (!a.pts.length) throw new Error("sem dados");
      if (a.open) a.pts.push({ t: Date.now(), v: a.price });  // bolsa fechada: o gráfico acaba no fecho
      a.delta = (a.price / a.base - 1) * 100;
      a.lo = Math.min(...a.pts.map((p) => p.v));
      a.hi = Math.max(...a.pts.map((p) => p.v));
      a.err = null;
    } catch (e) {
      a.err = e.message || "erro";
    }
  }));
}

// ---------------------------------------------------------------------------
// Gráfico de linha (SVG) com cruz e tooltip
// ---------------------------------------------------------------------------
const NS = "http://www.w3.org/2000/svg";
function el(tag, attrs, parent) {
  const n = document.createElementNS(NS, tag);
  for (const k in attrs) n.setAttribute(k, attrs[k]);
  if (parent) parent.appendChild(n);
  return n;
}

function drawLine(box, a, axes) {
  box.innerHTML = "";
  const pts = a.pts;
  if (!pts || pts.length < 2) { box.innerHTML = `<div class="err">Sem dados (${a.err || "—"})</div>`; return; }
  const w = box.clientWidth, h = box.clientHeight;
  const pad = axes ? { l: 4, r: 72, t: 10, b: 26 } : { l: 2, r: 2, t: 6, b: 6 };
  const t0 = pts[0].t, t1 = pts[pts.length - 1].t;
  let lo = Math.min(...pts.map((p) => p.v)), hi = Math.max(...pts.map((p) => p.v));
  const span = (hi - lo) || hi * 0.01 || 1;
  lo -= span * 0.06; hi += span * 0.06;
  const X = (t) => pad.l + (t - t0) / (t1 - t0 || 1) * (w - pad.l - pad.r);
  const Y = (v) => pad.t + (1 - (v - lo) / (hi - lo)) * (h - pad.t - pad.b);

  const svg = el("svg", { viewBox: `0 0 ${w} ${h}`, role: "img",
    "aria-label": `${a.name}: ${money(a.price, a.ccy)}, ${pctText(a.delta)} no período` }, box);
  const css = getComputedStyle(box);
  const C = (v) => css.getPropertyValue(v).trim();

  if (axes) {
    for (let i = 0; i <= 3; i++) {
      const v = lo + (hi - lo) * (i + 0.5) / 4;
      el("line", { x1: pad.l, x2: w - pad.r, y1: Y(v), y2: Y(v), stroke: C("--grid"), "stroke-width": 1 }, svg);
      const tx = el("text", { x: w - pad.r + 8, y: Y(v) + 4, fill: C("--text-secondary"), "font-size": 11 }, svg);
      tx.textContent = money(v, a.ccy);
    }
    for (let i = 0; i <= 3; i++) {
      const t = t0 + (t1 - t0) * i / 3;
      const tx = el("text", { x: X(t), y: h - 6, fill: C("--text-secondary"), "font-size": 11,
        "text-anchor": i === 0 ? "start" : i === 3 ? "end" : "middle" }, svg);
      tx.textContent = timeLabel(t);
    }
    // Linha de referência: preço no início do período (ou fecho anterior)
    if (a.base >= lo && a.base <= hi) {
      el("line", { x1: pad.l, x2: w - pad.r, y1: Y(a.base), y2: Y(a.base), stroke: C("--text-secondary"),
        "stroke-width": 1, "stroke-dasharray": "3 4", opacity: 0.6 }, svg);
    }
  }

  const d = pts.map((p, i) => `${i ? "L" : "M"}${X(p.t).toFixed(1)},${Y(p.v).toFixed(1)}`).join("");
  el("path", { d, fill: "none", stroke: C("--series-1"), "stroke-width": 2,
    "stroke-linejoin": "round", "stroke-linecap": "round" }, svg);

  // Camada de hover
  const cross = el("line", { y1: pad.t, y2: h - pad.b, stroke: C("--text-secondary"), "stroke-width": 1, visibility: "hidden" }, svg);
  const dot = el("circle", { r: 4, fill: C("--series-1"), stroke: C("--surface-1"), "stroke-width": 2, visibility: "hidden" }, svg);
  const hit = el("rect", { x: 0, y: 0, width: w, height: h, fill: "transparent" }, svg);
  const tip = $("tooltip");
  hit.addEventListener("mousemove", (ev) => {
    const r = svg.getBoundingClientRect();
    const mx = ev.clientX - r.left;
    let lo2 = 0, hi2 = pts.length - 1;
    while (hi2 - lo2 > 1) { const m = (lo2 + hi2) >> 1; if (X(pts[m].t) < mx) lo2 = m; else hi2 = m; }
    const p = Math.abs(X(pts[lo2].t) - mx) < Math.abs(X(pts[hi2].t) - mx) ? pts[lo2] : pts[hi2];
    cross.setAttribute("x1", X(p.t)); cross.setAttribute("x2", X(p.t)); cross.setAttribute("visibility", "visible");
    dot.setAttribute("cx", X(p.t)); dot.setAttribute("cy", Y(p.v)); dot.setAttribute("visibility", "visible");
    tip.innerHTML = `<b>${money(p.v, a.ccy)}</b><br>${timeLabel(p.t, true)}`;
    tip.hidden = false;
    const tx = Math.min(ev.clientX + 14, window.innerWidth - tip.offsetWidth - 8);
    tip.style.left = tx + "px";
    tip.style.top = (ev.clientY - tip.offsetHeight - 12) + "px";
  });
  hit.addEventListener("mouseleave", () => {
    cross.setAttribute("visibility", "hidden"); dot.setAttribute("visibility", "hidden"); tip.hidden = true;
  });
}

// ---------------------------------------------------------------------------
// Render
// ---------------------------------------------------------------------------
function renderTiles() {
  for (const kind of ["crypto", "stock"]) {
    const wrap = $(kind === "crypto" ? "tiles-crypto" : "tiles-stock");
    wrap.innerHTML = "";
    for (const a of ASSETS.filter((x) => x.kind === kind)) {
      const b = document.createElement("button");
      b.className = "tile" + (a.sym === featured ? " selected" : "");
      b.setAttribute("aria-pressed", a.sym === featured);
      b.innerHTML = `
        <div class="tile-top"><span class="tile-sym">${a.sym}</span>
          ${a.kind === "stock" && !a.err && !a.open ? '<span class="badge">fechado</span>' : `<span class="tile-name">${a.name}</span>`}</div>
        <div class="tile-price">${a.err ? "—" : money(a.price, a.ccy)} <span class="delta"></span></div>
        <div class="spark"></div>`;
      if (!a.err) setDelta(b.querySelector(".delta"), a.delta);
      b.addEventListener("click", () => { featured = a.sym; localStorage.setItem("featured", featured); renderAll(); });
      wrap.appendChild(b);
      drawLine(b.querySelector(".spark"), a, false);
    }
  }
}

function renderFeature() {
  const a = ASSETS.find((x) => x.sym === featured) || ASSETS[0];
  $("f-name").textContent = `${a.name} (${a.sym})`;
  $("f-price").textContent = a.err ? "—" : money(a.price, a.ccy);
  setDelta($("f-delta"), a.err ? null : a.delta);
  $("f-tv").href = `https://www.tradingview.com/chart/?symbol=${encodeURIComponent(a.tv)}`;
  drawLine($("f-chart"), a, true);
}

function renderTable() {
  $("table-body").innerHTML = ASSETS.map((a) => a.err
    ? `<tr><td>${a.sym} · ${a.name}</td><td colspan="4">sem dados</td></tr>`
    : `<tr><td>${a.sym} · ${a.name}</td><td>${money(a.price, a.ccy)}</td>
       <td class="delta ${a.delta >= 0 ? "up" : "down"}">${pctText(a.delta)}</td>
       <td>${money(a.lo, a.ccy)}</td><td>${money(a.hi, a.ccy)}</td></tr>`).join("");
}

function renderPortfolio() {
  if (!botState) return;
  const p = botState.paper;
  let total = p.cash;
  const rows = [];
  for (const [sym, pos] of Object.entries(p.positions || {})) {
    const a = ASSETS.find((x) => x.sym === sym);
    let val = pos.cost;
    if (a && !a.err) val = pos.qty * (a.kind === "crypto" ? a.price : (eurusd ? a.price / eurusd : NaN));
    if (!isFinite(val)) val = pos.cost;
    total += val;
    const pnl = (val / pos.cost - 1) * 100;
    rows.push(`<li><span>${sym}</span><span>${money(val)} <span class="delta ${pnl >= 0 ? "up" : "down"}">${pctText(pnl)}</span></span></li>`);
  }
  $("p-total").textContent = money(total);
  setDelta($("p-delta"), (total / START_CASH - 1) * 100);
  const day = Math.floor((Date.now() - new Date(p.start).getTime()) / 86400000) + 1;
  $("p-day").textContent = `· dia ${Math.min(day, TEST_DAYS)} de ${TEST_DAYS}`;
  $("p-pos").innerHTML = rows.join("") || '<li><span class="sub">Sem posições abertas</span></li>';
  $("p-cash").textContent = `Saldo livre: ${money(p.cash)} · ${(p.trades || []).length} ordens`;

  const log = botState.claude_log || [];
  const last = log[log.length - 1];
  if (last) {
    $("c-when").textContent = new Date(last.quando).toLocaleString("pt-PT", { weekday: "long", hour: "2-digit", minute: "2-digit" })
      + (last.motivos && last.motivos.length ? " · " + last.motivos[0] : "");
    $("c-text").textContent = last.texto;
  } else {
    $("c-text").textContent = "Ainda não há análises.";
  }
}

function renderAll() {
  document.querySelectorAll("#ranges button").forEach((b) => b.classList.toggle("on", b.dataset.range === range));
  renderFeature();
  renderTiles();
  renderTable();
  renderPortfolio();
}

// ---------------------------------------------------------------------------
// Extras: sentimento, relógio, estado do bot
// ---------------------------------------------------------------------------
const FG_PT = { "extreme fear": "medo extremo", "fear": "medo", "neutral": "neutro", "greed": "ganância", "extreme greed": "ganância extrema" };

async function loadExtras() {
  const tasks = [
    getJSON("https://api.alternative.me/fng/?limit=1").then((d) => {
      const x = d.data[0];
      $("chip-fg").querySelector(".chip-value").textContent = `${x.value} · ${FG_PT[x.value_classification.toLowerCase()] || x.value_classification}`;
    }),
    yahooChart("^VIX", "1d", "5d").then(({ meta }) => {
      const v = meta.regularMarketPrice;
      const label = v >= 30 ? "medo forte" : v >= 22 ? "nervoso" : v >= 16 ? "normal" : "calmo";
      $("chip-vix").querySelector(".chip-value").textContent = `${v.toLocaleString("pt-PT", { maximumFractionDigits: 1 })} · ${label}`;
    }),
    yahooChart("EURUSD=X", "1d", "5d").then(({ meta }) => { eurusd = meta.regularMarketPrice; }),
  ];
  if (Date.now() - botStateAt > 4 * 60 * 1000) {
    tasks.push(getJSON(STATE_URL + "?t=" + Date.now()).then((s) => { botState = s; botStateAt = Date.now(); }));
  }
  await Promise.allSettled(tasks);
  const stock = ASSETS.find((a) => a.kind === "stock" && a.meta);
  $("chip-us").querySelector(".chip-value").textContent = stock ? (isOpen(stock.meta) ? "aberta" : "fechada") : "—";
}

function tickClock() {
  const d = new Date();
  $("time").textContent = d.toLocaleTimeString("pt-PT", { hour: "2-digit", minute: "2-digit" });
  const s = d.toLocaleDateString("pt-PT", { weekday: "long", day: "numeric", month: "long" });
  $("date").textContent = s.charAt(0).toUpperCase() + s.slice(1);
}

async function refresh() {
  $("updated").textContent = "A atualizar…";
  await Promise.all([loadAssets(), loadExtras()]);
  renderAll();
  $("updated").textContent = "Atualizado às " + new Date().toLocaleTimeString("pt-PT");
}

// ---------------------------------------------------------------------------
document.querySelectorAll("#ranges button").forEach((b) => b.addEventListener("click", () => {
  range = b.dataset.range; localStorage.setItem("range", range); refresh();
}));
$("toggle-table").addEventListener("click", (e) => {
  const on = e.currentTarget.getAttribute("aria-pressed") !== "true";
  e.currentTarget.setAttribute("aria-pressed", on);
  e.currentTarget.textContent = on ? "Esconder tabela" : "Ver tabela";
  $("table-view").hidden = !on;
});
let resizeTimer;
window.addEventListener("resize", () => { clearTimeout(resizeTimer); resizeTimer = setTimeout(renderAll, 150); });
matchMedia("(prefers-color-scheme: dark)").addEventListener("change", renderAll);

tickClock();
setInterval(tickClock, 10 * 1000);
refresh();
setInterval(refresh, 60 * 1000);
