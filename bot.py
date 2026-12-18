#!/usr/bin/env python3
"""
Daytrader bot — alertas de mercado e paper trading via Telegram.

- Resumo diário às 07:00 (hora de Lisboa) com cripto e ações voláteis.
- Alertas durante o dia: movimentos bruscos, volatilidade anormal, rompimentos.
- Paper trading com 250 € virtuais: /comprar, /vender, /carteira, /historico, /relatorio.

Corre de duas formas:
  python bot.py            -> uma passagem (é o que o GitHub Actions faz a cada 10 min)
  python bot.py --loop     -> fica a correr no teu PC, responde aos comandos na hora
  python bot.py --resumo   -> força o envio do resumo agora (útil para testar)
Sem TELEGRAM_TOKEN definido, corre em modo de teste e só imprime as mensagens.
"""
import argparse
import html
import json
import math
import os
import shutil
import statistics
import subprocess
import time
from collections import deque
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests

# ----------------------------------------------------------------------------
# Configuração
# ----------------------------------------------------------------------------
TZ = ZoneInfo("Europe/Lisbon")
NY = ZoneInfo("America/New_York")
HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(HERE, "state.json")

TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

# símbolo -> (par na Kraken, nome)
CRYPTO = {
    "BTC": ("XBTEUR", "Bitcoin"),
    "ETH": ("ETHEUR", "Ethereum"),
    "SOL": ("SOLEUR", "Solana"),
    "XRP": ("XRPEUR", "XRP"),
    "DOGE": ("XDGEUR", "Dogecoin"),
    "PEPE": ("PEPEEUR", "Pepe"),
    "SUI": ("SUIEUR", "Sui"),
    "AVAX": ("AVAXEUR", "Avalanche"),
    "DOT": ("DOTEUR", "Polkadot"),
}
# Ações conhecidas pela volatilidade (cotadas em USD)
STOCKS = {
    "TSLA": "Tesla",
    "NVDA": "Nvidia",
    "COIN": "Coinbase",
    "MSTR": "Strategy",
    "PLTR": "Palantir",
    "AMD": "AMD",
    "ANT": "Anthropic",  # em bolsa desde 19/11/2026
    # Muito voláteis e pouco ligadas ao bitcoin (diversificação, 10/12/2026)
    "IONQ": "IonQ (quântica)",
    "RGTI": "Rigetti (quântica)",
    "RKLB": "Rocket Lab (espaço)",
    "ASTS": "AST SpaceMobile (espaço)",
    "OKLO": "Oklo (nuclear)",
    "SMCI": "Supermicro (servidores IA)",
    "CRWV": "CoreWeave (cloud IA)",
    "VKTX": "Viking (biotecnologia)",
    "UNG": "Gás natural (ETF)",
    "SOXL": "Chips ×3 (ETF alavancado)",
}

# Radar: grandes movimentos FORA da tua lista
RADAR_STOCK_PCT = 10.0         # ação americana a mexer >= 10% no dia (primeiro nível)
RADAR_LEVELS = [10, 15, 20, 30, 50]  # volta a avisar quando passa cada nível
RADAR_ACCEL_PCT = 5.0          # aviso cedo: mexe >= 5 pontos em <= 30 minutos
RADAR_ACCEL_WINDOW = 30 * 60
RADAR_STOCK_MIN_CAP = 2e9      # só empresas com >= 2 mil milhões $ (evita "pump" de micro-empresas)
RADAR_CRYPTO_PCT = 15.0        # moeda na Kraken a mexer >= 15% desde a meia-noite (UTC)
GAP_PCT = 4.0                  # pré-abertura / pós-fecho: avisa a partir de 4%
PREMARKET_AT = (14, 0)         # alerta da pré-abertura (Lisboa)
AFTERHOURS_AT = (22, 15)       # alerta do pós-fecho (Lisboa)
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
RADAR_CRYPTO_MIN_VOL = 2e6     # com >= 2 milhões € negociados em 24h
RADAR_WAKE_PCT = 15.0          # acorda o Claude se uma gigante (>= 50 mil milhões $) mexer >= 15%
RADAR_WAKE_CAP = 50e9
STABLES = {"USDT", "USDC", "DAI", "EURT", "EURC", "PYUSD", "TUSD", "USDG", "RLUSD", "EUROP", "USDS"}

# Bolsas asiáticas: só como contexto (negociam de madrugada em Lisboa)
FUTURES = {"NQ=F": "Nasdaq", "ES=F": "S&P 500", "GC=F": "Ouro", "CL=F": "Petróleo"}
ASIA = {"^HSI": "Hang Seng", "000001.SS": "Xangai", "^N225": "Nikkei", "^AXJO": "Austrália"}

SUMMARY_HOUR = 7           # resumo diário às 7h (Lisboa)
MOVE_PCT = 3.0              # alerta se mexer >= 3% numa hora
MOVE_COOLDOWN = 2 * 3600    # não repetir o mesmo alerta durante 2h
VOL_RATIO_ALERT = 2.0       # alerta se a volatilidade recente for >= 2x o normal
VOL_COOLDOWN = 6 * 3600
BREAKOUT_COOLDOWN = 6 * 3600

START_CASH = 250.0
TEST_DAYS = 7
FEE = {"crypto": 0.008, "stock": 0.0015}  # 0,8% cripto (Kraken Pro, ordem imediata, escalão inicial desde 9/7/2026); 0,15% ações (câmbio)
MIN_TRADE = 5.0
BIG_TRADE = 100.0           # aviso se uma posição for grande demais para 250 €

# --- Acordar o Claude --------------------------------------------------------
# Análises fixas (hora de Lisboa)
CLAUDE_SLOTS = [
    ("07:00", "Análise da manhã: como está o mercado e o que farias hoje"),
    ("14:40", "Abertura de Wall Street: como abriu a sessão e possíveis compras para hoje"),
    ("21:15", "Fecho do dia: balanço do mercado e dos trades simulados de hoje"),
]
# Momentos importantes que acordam o Claude fora de horas (mais raros que os alertas)
WAKE_MOVE_PCT = {"crypto": 5.0, "stock": 4.0}    # numa hora
WAKE_DAY_PCT = {"crypto": 10.0, "stock": 8.0}    # em 24h / no dia
WAKE_VOL_RATIO = 3.0                             # volatilidade 3x o normal
WAKE_DRAWDOWN_PCT = 5.0                          # carteira cai 5% num dia
WAKE_MARK_COOLDOWN = 6 * 3600                    # mesmo motivo, no máximo de 6 em 6h
MAX_EVENT_WAKES = 4                              # por dia (protege o teu limite do plano)
EVENT_WAKE_GAP = 90 * 60                         # pelo menos 90 min entre eventos
MAX_USER_WAKES = 5                               # pedidos teus por dia (/claude e botão 🧠)
CLAUDE_TIMEOUT = 480
# Modo sempre ligado (servidor)
MARKET_EVERY = 60    # mercado, alertas e radar: a cada minuto
STOPS_EVERY = 30     # stops: a cada 30 segundos
LAST_SNAPS = []
WAKE_FLAG = os.path.join(HERE, ".wake")
PROMPT_FILE = os.path.join(HERE, "analista.md")

HTTP = requests.Session()
HTTP.headers["User-Agent"] = "Mozilla/5.0 (daytrader-bot)"

# ----------------------------------------------------------------------------
# Formatação (estilo português)
# ----------------------------------------------------------------------------
WEEKDAYS = ["seg", "ter", "qua", "qui", "sex", "sáb", "dom"]


def num(x, d=2):
    s = f"{x:,.{d}f}"
    return s.replace(",", "X").replace(".", ",").replace("X", " ")


def money(x, ccy="€"):
    return f"{'−' if x < 0 else ''}{num(abs(x), 2)} {ccy}"


def price_fmt(x, ccy="€"):
    return f"{num(x, 2 if abs(x) >= 1 else 4)} {ccy}"


def pct_str(x):
    if x is None:
        return "—"
    return f"{'+' if x >= 0 else '−'}{num(abs(x), 1)}%"


def pct(a, b):
    if a is None or not b:
        return None
    return (a / b - 1) * 100


def now_local():
    return datetime.now(TZ)


# ----------------------------------------------------------------------------
# Dados de mercado
# ----------------------------------------------------------------------------
def get_json(url, params=None):
    r = HTTP.get(url, params=params, timeout=20)
    r.raise_for_status()
    return r.json()


def kraken(pair, interval):
    """Velas (t, open, high, low, close) da Kraken. interval em minutos."""
    d = get_json("https://api.kraken.com/0/public/OHLC", {"pair": pair, "interval": interval})
    if d.get("error"):
        raise RuntimeError(", ".join(d["error"]))
    res = d["result"]
    key = next(k for k in res if k != "last")
    return [(int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4])) for r in res[key]]


def yahoo(sym, interval, rng, prepost=False):
    params = {"interval": interval, "range": rng}
    if prepost:
        params["includePrePost"] = "true"
    d = get_json(f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}", params)
    res = d["chart"]["result"][0]
    meta = res["meta"]
    q = res["indicators"]["quote"][0]
    out = []
    for i, t in enumerate(res.get("timestamp") or []):
        o, h, l, c = q["open"][i], q["high"][i], q["low"][i], q["close"][i]
        if None in (o, h, l, c):
            continue
        out.append((int(t), o, h, l, c))
    return out, meta


def close_at(candles, ts):
    """Fecho da última vela que começou antes de ts."""
    best = None
    for c in candles:
        if c[0] <= ts:
            best = c
        else:
            break
    return best


def vol_ratio(hourly, recent_n):
    """Volatilidade das últimas recent_n horas dividida pela volatilidade normal do mês."""
    closes = [c[4] for c in hourly]
    rets = [math.log(b / a) for a, b in zip(closes, closes[1:]) if a > 0 and b > 0]
    if len(rets) < max(recent_n * 3, 100):  # pouco histórico (ex.: ação acabada de entrar em bolsa)
        return None
    base = statistics.pstdev(rets[:-recent_n])
    recent = statistics.pstdev(rets[-recent_n:])
    return recent / base if base > 0 else None


def stock_is_open(meta, ts=None):
    reg = (meta.get("currentTradingPeriod") or {}).get("regular") or {}
    ts = ts or time.time()
    return reg.get("start", 0) <= ts < reg.get("end", 0)


_H1 = {}


def hourly_cached(key, fetch):
    """O histórico horário só serve para a volatilidade: chega atualizá-lo de 15 em 15 min."""
    hit = _H1.get(key)
    if hit and time.time() - hit[0] < 900:
        return hit[1]
    data = fetch()
    _H1[key] = (time.time(), data)
    return data


def snap_crypto(sym):
    pair, name = CRYPTO[sym]
    c5 = kraken(pair, 5)
    h1 = hourly_cached("c:" + sym, lambda: kraken(pair, 60))
    now = time.time()
    price = c5[-1][4]
    ref1h = close_at(c5, now - 3600)
    ref24 = close_at(c5, now - 86400)
    win = [c for c in c5 if c[0] > now - 86400]
    prev = win[:-3]  # últimas 24h sem os últimos 15 min (para detetar rompimentos)
    return {
        "sym": sym, "name": name, "kind": "crypto", "ccy": "€", "open": True,
        "price": price,
        "ch1h": pct(price, ref1h[4] if ref1h else None),
        "ch24h": pct(price, ref24[4] if ref24 else None),
        "hi": max(c[2] for c in win), "lo": min(c[3] for c in win),
        "prev_hi": max(c[2] for c in prev) if prev else None,
        "prev_lo": min(c[3] for c in prev) if prev else None,
        "vol": vol_ratio(h1, 24),
    }


def snap_stock(sym):
    c5, meta = yahoo(sym, "5m", "5d")
    h1 = hourly_cached("s:" + sym, lambda: yahoo(sym, "60m", "1mo")[0])
    now = time.time()
    price = meta.get("regularMarketPrice") or c5[-1][4]
    is_open = stock_is_open(meta)

    def day(t):
        return datetime.fromtimestamp(t, NY).date()

    last_day = day(c5[-1][0])
    session = [c for c in c5 if day(c[0]) == last_day]
    before = [c for c in c5 if day(c[0]) < last_day]
    prev_close = before[-1][4] if before else meta.get("chartPreviousClose")
    ch1h = None
    if is_open:
        ref = close_at(c5, now - 3600)
        if ref and day(ref[0]) == last_day:  # ignora o salto da abertura
            ch1h = pct(price, ref[4])
    return {
        "sym": sym, "name": STOCKS[sym], "kind": "stock", "ccy": "$", "open": is_open,
        "price": price, "ch1h": ch1h, "ch24h": pct(price, prev_close),
        "hi": max(c[2] for c in session), "lo": min(c[3] for c in session),
        "prev_hi": None, "prev_lo": None,
        "vol": vol_ratio(h1, 7),
    }


def collect():
    from concurrent.futures import ThreadPoolExecutor
    jobs = [(sym, snap_crypto) for sym in CRYPTO] + [(sym, snap_stock) for sym in STOCKS]

    def one(job):
        sym, fn = job
        try:
            return fn(sym), None
        except Exception as e:
            return None, f"{sym}: {e}"

    with ThreadPoolExecutor(max_workers=6) as ex:
        results = list(ex.map(one, jobs))  # mantém a ordem da lista
    return [r for r, _ in results if r], [e for _, e in results if e]


def stock_movers():
    """Maiores subidas e descidas do dia nos EUA (só empresas grandes, fora da tua lista)."""
    out, seen = [], set()
    for scr in ("day_gainers", "day_losers", "most_actives"):
        try:
            d = get_json("https://query1.finance.yahoo.com/v1/finance/screener/predefined/saved",
                         {"scrIds": scr, "count": 50})
            for q in d["finance"]["result"][0]["quotes"]:
                cap, price = q.get("marketCap") or 0, q.get("regularMarketPrice") or 0
                if q["symbol"] in seen:
                    continue
                seen.add(q["symbol"])
                if (q.get("quoteType") == "EQUITY" and cap >= RADAR_STOCK_MIN_CAP and price >= 5
                        and q["symbol"] not in STOCKS and "." not in q["symbol"]):
                    out.append({"sym": q["symbol"], "name": q.get("shortName") or q["symbol"],
                                "chg": round(q.get("regularMarketChangePercent") or 0, 2),
                                "cap": cap, "price": price})
        except Exception as e:
            print("Radar ações sem dados:", scr, e)
    return sorted(out, key=lambda m: -abs(m["chg"]))


_PAIRS = {}
RADAR_HIST = {}   # ação -> últimas variações do dia (memória, para medir aceleração)
CRYPTO_HIST = {}  # moeda -> últimos preços


def crypto_movers():
    """Moedas da Kraken (em €) que mais mexem desde a meia-noite UTC, com volume a sério."""
    try:
        if not _PAIRS:
            ap = get_json("https://api.kraken.com/0/public/AssetPairs")["result"]
            for k, v in ap.items():
                ws = v.get("wsname", "")
                if ws.endswith("/EUR"):
                    base = ws.split("/")[0]
                    _PAIRS[k] = {"XBT": "BTC", "XDG": "DOGE"}.get(base, base)
        tick = get_json("https://api.kraken.com/0/public/Ticker")["result"]
    except Exception as e:
        print("Radar cripto sem dados:", e)
        return []
    own = {v[0] for v in CRYPTO.values()}
    out = []
    for k, t in tick.items():
        base = _PAIRS.get(k)
        if not base or base in STABLES or base in CRYPTO or k in own:
            continue
        last, opn = float(t["c"][0]), float(t["o"])
        vol = float(t["v"][1]) * last
        if opn > 0 and vol >= RADAR_CRYPTO_MIN_VOL:
            out.append({"sym": base, "chg": round((last / opn - 1) * 100, 2), "price": last, "vol_eur": round(vol)})
    return sorted(out, key=lambda m: -abs(m["chg"]))


_EARN_CACHE = {}


_YH = {"crumb": None, "t": 0.0}


def yahoo_crumb():
    """Senha temporária que o Yahoo pede em alguns pedidos (vem com um cookie de fc.yahoo.com)."""
    if _YH["crumb"] and time.time() - _YH["t"] < 6 * 3600:
        return _YH["crumb"]
    try:
        HTTP.get("https://fc.yahoo.com", timeout=15, headers={"User-Agent": BROWSER_UA})
    except Exception:
        pass
    c = HTTP.get("https://query1.finance.yahoo.com/v1/test/getcrumb", timeout=15,
                 headers={"User-Agent": BROWSER_UA}).text.strip()
    if not c or "<" in c or len(c) > 40:
        raise RuntimeError("o Yahoo não deu o crumb")
    _YH.update(crumb=c, t=time.time())
    return c


def earnings_yahoo(day):
    body = {"sortType": "DESC", "entityIdType": "sp_earnings", "sortField": "intradaymarketcap",
            "includeFields": ["ticker", "companyshortname", "startdatetime", "startdatetimetype", "intradaymarketcap"],
            "query": {"operator": "and", "operands": [
                {"operator": "gte", "operands": ["startdatetime", day.isoformat()]},
                {"operator": "lt", "operands": ["startdatetime", (day + timedelta(days=1)).isoformat()]},
                {"operator": "eq", "operands": ["region", "us"]}]},
            "offset": 0, "size": 100}
    r = HTTP.post("https://query1.finance.yahoo.com/v1/finance/visualization", json=body, timeout=20,
                  params={"crumb": yahoo_crumb(), "lang": "en-US", "region": "US"}, headers={"User-Agent": BROWSER_UA})
    doc = r.json()["finance"]["result"][0]["documents"][0]
    cols = [c["id"] for c in doc["columns"]]
    out = []
    for row in doc["rows"]:
        d = dict(zip(cols, row))
        cap = float(d.get("intradaymarketcap") or 0)
        if cap < RADAR_STOCK_MIN_CAP:
            continue
        hora = str(d.get("startdatetime") or "")[11:16]  # em UTC; a bolsa abre às 14:30 UTC no inverno
        tipo = d.get("startdatetimetype")
        when = ("antes" if tipo == "BMO" or (hora and hora < "14:30") else
                "depois" if tipo == "AMC" or hora >= "20:00" else "?")
        out.append({"sym": d["ticker"], "name": d.get("companyshortname") or "", "quando": when, "cap": cap})
    return out


def earnings(day):
    """Empresas (>= 2 mil M$) que apresentam resultados nesse dia: calendário do Yahoo (a Nasdaq bloqueia
    o servidor desde dezembro de 2026, por isso fica só como segunda opção, com pouca espera)."""
    key = day.isoformat()
    if key in _EARN_CACHE and time.time() - _EARN_CACHE[key][0] < 3 * 3600:
        return _EARN_CACHE[key][1]
    try:
        out = earnings_yahoo(day)
        out.sort(key=lambda x: -x["cap"])
        _EARN_CACHE[key] = (time.time(), out)
        return out
    except Exception as e:
        print("Calendário do Yahoo sem dados:", e)
    out = []
    try:
        r = HTTP.get("https://api.nasdaq.com/api/calendar/earnings", params={"date": key}, timeout=8,
                     headers={"User-Agent": BROWSER_UA, "Accept": "application/json"})
        for row in (r.json().get("data") or {}).get("rows") or []:
            try:
                cap = float(row.get("marketCap", "").replace("$", "").replace(",", "") or 0)
            except ValueError:
                cap = 0
            if cap < RADAR_STOCK_MIN_CAP:
                continue
            when = {"time-pre-market": "antes", "time-after-hours": "depois"}.get(row.get("time"), "?")
            out.append({"sym": row["symbol"], "name": row.get("name", ""), "quando": when, "cap": cap})
    except Exception as e:
        print("Calendário de resultados sem dados:", e)
    out.sort(key=lambda x: -x["cap"])
    _EARN_CACHE[key] = (time.time(), out)
    return out


def prev_business_day(d):
    d -= timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def earnings_line(today):
    """Linha para o resumo das 7h."""
    y = [e for e in earnings(prev_business_day(today)) if e["quando"] == "depois"][:5]
    t = earnings(today)
    pre = [e for e in t if e["quando"] == "antes"][:5]
    post = [e for e in t if e["quando"] == "depois"][:6]
    fmt = lambda xs: ", ".join(("⭐" if e["sym"] in STOCKS else "") + e["sym"] for e in xs)
    parts = []
    if y:
        parts.append(f"ontem depois do fecho: {fmt(y)}")
    if pre:
        parts.append(f"hoje antes da abertura: {fmt(pre)}")
    if post:
        parts.append(f"hoje depois do fecho: {fmt(post)}")
    if not parts:
        return None
    return ("📅 <b>Resultados</b> (onde costumam nascer os saltos): " + " · ".join(parts))


def extended_moves(symbols):
    """Variação fora de horas (pré-abertura ou pós-fecho) face ao último fecho normal."""
    out = []
    for sym in dict.fromkeys(symbols):
        try:
            c, meta = yahoo(sym, "5m", "1d", prepost=True)
            if not c:
                continue
            last = c[-1][4]
            reg = meta.get("currentTradingPeriod", {}).get("regular", {})
            now = time.time()
            # Antes da abertura compara com o fecho de ontem; depois do fecho, com o fecho de hoje
            ref = meta.get("chartPreviousClose") if now < reg.get("start", 0) else meta.get("regularMarketPrice")
            chg = pct(last, ref)
            if chg is not None:
                out.append({"sym": sym, "chg": round(chg, 2), "price": last})
        except Exception as e:
            print("Fora de horas sem dados:", sym, e)
    return sorted(out, key=lambda m: -abs(m["chg"]))


def check_extended_hours(state):
    """14:00 — pré-abertura; 22:15 — pós-fecho. Uma vez por dia útil cada."""
    t = now_local()
    if t.weekday() >= 5:
        return
    today = t.date()
    done = state.setdefault("ext_done", {})
    for slot, (h, m) in (("pre", PREMARKET_AT), ("post", AFTERHOURS_AT)):
        start = t.replace(hour=h, minute=m, second=0, microsecond=0)
        if not (start <= t < start + timedelta(minutes=25)) or done.get(slot) == today.isoformat():
            continue
        done[slot] = today.isoformat()
        if slot == "pre":
            earn = [e for e in earnings(prev_business_day(today)) if e["quando"] == "depois"] + \
                   [e for e in earnings(today) if e["quando"] == "antes"]
        else:
            earn = [e for e in earnings(today) if e["quando"] != "antes"]
        reasons = {e["sym"]: "resultados" for e in earn}
        universe = [e["sym"] for e in earn[:25]] + [m["sym"] for m in stock_movers()[:20]] + list(STOCKS) + \
                   [s for s, p in state["paper"]["positions"].items() if p.get("kind") == "stock"]
        moves = [dict(m, resultados=m["sym"] in reasons)
                 for m in extended_moves(universe) if abs(m["chg"]) >= GAP_PCT][:8]
        if slot == "pre":
            state["premarket"] = {"dia": today.isoformat(), "saltos": moves}
            title = "🌅 <b>Pré-abertura</b> (Wall Street abre às 14:30)"
            fl = futures_line(futures_snapshot())
            if fl:
                title += "\n" + fl + "\n"
        else:
            title = "🌙 <b>Depois do fecho</b> (amanhã pode abrir assim)"
        if not moves:
            send(f"{title}\nSem saltos de {num(GAP_PCT, 0)}% ou mais nas ações que vigio.")
            continue
        lines = [f"{'🚀' if m['chg'] > 0 else '💥'} <b>{m['sym']}</b> {pct_str(m['chg'])} → {price_fmt(m['price'], '$')}"
                 + (" · 📅 resultados" if m["sym"] in reasons else "") + (" · ⭐ tua lista" if m["sym"] in STOCKS else "")
                 for m in moves]
        tip = ("<i>Tens meia hora para estudar antes da abertura. A análise do Claude às 14:40 vai olhar para isto.</i>"
               if slot == "pre" else "<i>Movimentos fora de horas têm pouco volume e podem inverter até amanhã.</i>")
        send(title + "\n" + "\n".join(lines) + "\n\n" + tip, buttons=opinion_keyboard([m["sym"] for m in moves]))


def cap_str(cap):
    return f"{num(cap / 1e9, 0)} mil M$"


def asia_snapshot():
    """Variação da última sessão dos índices asiáticos."""
    out = []
    for sym, name in ASIA.items():
        try:
            _, meta = yahoo(sym, "5m", "1d")
            price = float(meta["regularMarketPrice"])
            out.append({"indice": name, "valor": price,
                        "variacao_pct": round(pct(price, meta.get("chartPreviousClose")) or 0, 2),
                        "aberta": stock_is_open(meta)})
        except Exception as e:
            print("Ásia sem dados:", sym, e)
    return out


_FUT_CACHE = [0.0, []]


def futures_snapshot():
    """Futuros americanos (negociam quase 24h): antecipam a abertura das 14:30."""
    if time.time() - _FUT_CACHE[0] < 300:
        return _FUT_CACHE[1]
    out = []
    for sym, name in FUTURES.items():
        try:
            c, meta = yahoo(sym, "5m", "1d")
            price = c[-1][4] if c else float(meta["regularMarketPrice"])
            out.append({"sym": sym, "nome": name, "valor": price,
                        "variacao_pct": round(pct(price, meta.get("chartPreviousClose")) or 0, 2)})
        except Exception as e:
            print("Futuros sem dados:", sym, e)
    _FUT_CACHE[:] = [time.time(), out]
    return out


def nasdaq_fut():
    return next((f["variacao_pct"] for f in futures_snapshot() if f["sym"] == "NQ=F"), None)


def futures_line(fut):
    if not fut:
        return None
    parts = " · ".join(f"{f['nome']} {pct_str(f['variacao_pct'])}" for f in fut)
    nq = next((f["variacao_pct"] for f in fut if f["sym"] == "NQ=F"), None)
    if nq is None:
        hint = ""
    elif nq <= -1:
        hint = "\n→ Pressão para baixo: tecnológicas (NVDA, AMD, TSLA) devem abrir a descer."
    elif nq >= 1:
        hint = "\n→ Pressão para cima: tecnológicas devem abrir a subir."
    else:
        hint = "\n→ Sem grande pressão para a abertura."
    return f"📈 <b>Futuros dos EUA</b> (negociados de noite): {parts}{hint}"


def asia_line(asia):
    if not asia:
        return None
    parts = [f"{a['indice']} {pct_str(a['variacao_pct'])}" + (" (ainda aberta)" if a["aberta"] else "")
             for a in asia]
    return "🌏 <b>Ásia esta noite:</b> " + " · ".join(parts)


def eurusd():
    _, meta = yahoo("EURUSD=X", "5m", "1d")
    return float(meta["regularMarketPrice"])


_RESOLVED = {}


def resolve(sym):
    """Qualquer ativo -> (tipo, código para os dados, nome).
    Ordem: a tua lista, depois moedas da Kraken em euros, depois ações americanas."""
    sym = sym.upper().strip()
    if sym in CRYPTO:
        return "crypto", CRYPTO[sym][0], CRYPTO[sym][1]
    if sym in STOCKS:
        return "stock", sym, STOCKS[sym]
    if sym in _RESOLVED:
        return _RESOLVED[sym]
    res = None
    try:
        d = get_json("https://api.kraken.com/0/public/Ticker", {"pair": f"{sym}EUR"})
        if not d.get("error") and d.get("result"):
            res = ("crypto", f"{sym}EUR", sym)
    except Exception:
        pass
    if not res:
        try:
            _, meta = yahoo(sym, "1d", "5d")
            if meta.get("currency") == "USD" and meta.get("instrumentType") == "EQUITY":
                res = ("stock", sym, meta.get("shortName") or meta.get("longName") or sym)
        except Exception:
            pass
    if not res:
        raise RuntimeError(f"não encontrei {sym} nem como moeda na Kraken (em €) nem como ação americana.")
    _RESOLVED[sym] = res
    return res


def trade_price(sym, at=None):
    """Preço de execução (nativo, em €) no momento em que enviaste a ordem."""
    kind, code, _ = resolve(sym)
    now = time.time()
    at = at or now
    if kind == "crypto":
        if now - at < 11 * 3600:
            c1 = kraken(code, 1)
            c = close_at(c1, at)
            price = c[1] if c else c1[-1][4]  # abertura do minuto em que enviaste
        else:
            price = kraken(code, 1)[-1][4]
        return price, price, "crypto"
    c1, meta = yahoo(code, "1m", "1d")
    if not (stock_is_open(meta, at) or stock_is_open(meta)):
        raise RuntimeError(f"a bolsa americana está fechada. {sym} só negoceia "
                           "das 14:30 às 21:00 (hora de Lisboa), dias úteis.")
    c = close_at(c1, at) if c1 else None
    price = c[1] if c else float(meta["regularMarketPrice"])
    return price, price / eurusd(), "stock"


def current_price(sym):
    """Último preço nativo (€ para cripto, $ para ações) e em €."""
    kind, code, _ = resolve(sym)
    if kind == "crypto":
        p = kraken(code, 5)[-1][4]
        return p, p
    _, meta = yahoo(code, "5m", "1d")
    p = float(meta["regularMarketPrice"])
    return p, p / eurusd()


# ----------------------------------------------------------------------------
# Opinião: tendência + RSI + sentimento + notícias
# ----------------------------------------------------------------------------
FG_PT = {"extreme fear": "medo extremo", "fear": "medo", "neutral": "neutro",
         "greed": "ganância", "extreme greed": "ganância extrema"}


def daily_candles(sym):
    kind, code, _ = resolve(sym)
    if kind == "crypto":
        return kraken(code, 1440)
    c, _ = yahoo(code, "1d", "1y")
    return c


def sma(xs, n):
    return sum(xs[-n:]) / n if len(xs) >= n else None


def rsi(closes, n=14):
    if len(closes) < n + 1:
        return None
    gains = losses = 0.0
    for a, b in zip(closes[-n - 1:-1], closes[-n:]):
        gains += max(b - a, 0)
        losses += max(a - b, 0)
    if losses == 0:
        return 100.0
    return 100 - 100 / (1 + gains / losses)


def atr(c, n=14):
    trs = [max(h - l, abs(h - pc), abs(l - pc))
           for (_, _, h, l, _), (_, _, _, _, pc) in zip(c[1:], c[:-1])]
    return sum(trs[-n:]) / min(n, len(trs)) if trs else None


def sentiment(kind):
    """(valor 0-100 onde baixo = medo, rótulo, fonte) ou None."""
    try:
        if kind == "crypto":
            d = get_json("https://api.alternative.me/fng/", {"limit": 1})["data"][0]
            v = int(d["value"])
            return v, FG_PT.get(d["value_classification"].lower(), d["value_classification"]), "Fear & Greed cripto"
        # Ações: VIX (índice do medo). VIX 12 ≈ calma total, VIX 40 ≈ pânico.
        _, meta = yahoo("^VIX", "1d", "5d")
        vix = float(meta["regularMarketPrice"])
        v = max(0, min(100, round(100 - (vix - 12) / 28 * 100)))
        label = ("medo extremo" if vix >= 30 else "medo" if vix >= 22 else
                 "neutro" if vix >= 16 else "ganância" if vix >= 13 else "ganância extrema")
        return v, label, f"VIX {num(vix, 1)}"
    except Exception:
        return None


def headlines(query, n=3):
    import xml.etree.ElementTree as ET
    for hl, gl, ceid, q in (("pt-PT", "PT", "PT:pt-150", query), ("en-US", "US", "US:en", query)):
        try:
            r = HTTP.get("https://news.google.com/rss/search",
                         params={"q": f"{q} when:1d", "hl": hl, "gl": gl, "ceid": ceid}, timeout=15)
            items = ET.fromstring(r.content).findall("./channel/item")
            titles = [i.findtext("title") for i in items[:n] if i.findtext("title")]
            if len(titles) >= 2:
                return titles
        except Exception:
            pass
    return []


def opinion(state, sym, log=True, news_on=True):
    sym = sym.upper()
    kind, _, name = resolve(sym)
    ccy = "€" if kind == "crypto" else "$"
    c = daily_candles(sym)
    closes = [x[4] for x in c]
    price = closes[-1]
    s20, s50, r, a = sma(closes, 20), sma(closes, 50), rsi(closes), atr(c)
    ch7 = pct(price, closes[-8]) if len(closes) >= 8 else None

    score, why = 0, []
    if s20:
        if price > s20:
            score += 1
            why.append("✅ Preço acima da média de 20 dias: tendência curta a subir")
        else:
            score -= 1
            why.append("❌ Preço abaixo da média de 20 dias: tendência curta a descer")
    if s20 and s50:
        if s20 > s50:
            score += 1
            why.append("✅ Média de 20 dias acima da de 50: tendência de fundo positiva")
        else:
            score -= 1
            why.append("❌ Média de 20 dias abaixo da de 50: tendência de fundo negativa")
    if r is not None:
        if r >= 70:
            score -= 1
            why.append(f"⚠️ RSI {num(r, 0)}: sobrecomprado, subiu depressa demais")
        elif r <= 30:
            score += 1
            why.append(f"✅ RSI {num(r, 0)}: sobrevendido, pode haver ressalto")
        else:
            why.append(f"➖ RSI {num(r, 0)}: neutro")
    sent = sentiment(kind)
    if sent:
        v, label, src = sent
        if v <= 25:
            score += 1
            why.append(f"✅ Sentimento: {label} ({src}). O pânico costuma dar melhores preços de entrada")
        elif v >= 75:
            score -= 1
            why.append(f"⚠️ Sentimento: {label} ({src}). A euforia costuma anteceder correções")
        else:
            why.append(f"➖ Sentimento: {label} ({src})")

    if score >= 2:
        verdict, tag = "🟢 <b>Inclino-me para COMPRAR</b> (posição pequena)", "comprar"
    elif score <= -2:
        verdict, tag = "🔴 <b>Eu NÃO compraria agora</b>", "evitar"
    else:
        verdict, tag = "🟡 <b>ESPERAR</b>: os sinais estão mistos", "esperar"

    out = [f"🤔 <b>Opinião: {name} ({sym})</b>",
           f"Preço: {price_fmt(price, ccy)} | 7 dias: {pct_str(ch7)}", "", verdict, ""] + why
    if len(closes) < 50:
        out += ["", f"⚠️ Só {len(closes)} dias de bolsa: as médias e o RSI ainda não são fiáveis para este ativo."]
    if sym == "ANT":
        out.append("⚠️ Conflito de interesses: o Claude é feito pela Anthropic.")
    if a and tag == "comprar":
        p = state["paper"]
        equity = p["cash"] + sum(x["cost"] for x in p["positions"].values())
        stop_pct = a / price * 100
        risk = equity * 0.02
        size = max(MIN_TRADE, min(risk / (stop_pct / 100), equity * 0.25, p["cash"]))
        out += ["", f"📐 Para paper trade: cerca de {money(size)}, com stop em "
                    f"{price_fmt(price - a, ccy)} (−{num(stop_pct, 1)}%). "
                    f"Assim arriscas no máximo {money(risk)} (2% da carteira).",
                f"→ /comprar {sym} {num(size, 0)}"]
    news = headlines(name if kind == "crypto" else f"{name} stock") if news_on else []
    if news:
        out += ["", "📰 <b>Notícias das últimas 24h</b>"] + [f"• {html.escape(t)}" for t in news]
    out += ["", "<i>Regras automáticas (tendência, RSI, sentimento), não uma previsão. "
                "O relatório final mostra se estas opiniões acertaram.</i>"]

    hist = state.setdefault("opinions", [])
    now = int(time.time())
    if log and not any(o["sym"] == sym and now - o["ts"] < 3600 for o in hist):
        hist.append({"ts": now, "sym": sym, "v": tag, "price": price})
        del hist[:-300]
    return "\n".join(out)


def opinion_buttons(text, sym):
    rows = (trade_buttons(orders_in_text(text)) or {}).get("inline_keyboard", [])
    rows.append([{"text": f"🧠 Perguntar ao Claude sobre {sym}", "callback_data": f"cl:{sym}"}])
    return {"inline_keyboard": rows}


def opinion_scorecard(state):
    """Desde cada opinião, quanto variou o preço? Agrupado por veredicto."""
    log = [o for o in state.get("opinions", []) if time.time() - o["ts"] >= 6 * 3600]
    if not log:
        return []
    prices = {}
    groups = {"comprar": [], "esperar": [], "evitar": []}
    for o in log:
        try:
            if o["sym"] not in prices:
                prices[o["sym"]] = current_price(o["sym"])[0]
            groups[o["v"]].append(pct(prices[o["sym"]], o["price"]))
        except Exception:
            pass
    out = ["", "🤔 <b>As minhas opiniões acertaram?</b> (variação desde que as pediste)"]
    names = {"comprar": "🟢 Comprar", "esperar": "🟡 Esperar", "evitar": "🔴 Não comprar"}
    for k, xs in groups.items():
        if xs:
            up = sum(1 for x in xs if x > 0)
            out.append(f"{names[k]}: {len(xs)}x, média {pct_str(sum(xs) / len(xs))}, subiu em {up} de {len(xs)}")
    out.append("<i>Se as de «Comprar» não subirem mais do que as de «Não comprar», as regras não têm valor.</i>")
    return out


def opinion_keyboard(syms):
    btns = [{"text": f"🤔 {s}", "callback_data": f"op:{s}"} for s in syms]
    return {"inline_keyboard": [btns[i:i + 4] for i in range(0, len(btns), 4)]}


# ----------------------------------------------------------------------------
# Estado
# ----------------------------------------------------------------------------
def new_paper():
    return {"start": now_local().isoformat(timespec="minutes"), "cash": START_CASH,
            "positions": {}, "trades": [], "final_sent": False}


def load_state():
    state = {"tg_offset": 0, "last_summary": "", "alerts": {}, "paper": new_paper()}
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
    for k, v in (("pending_wake", []), ("wakes", []), ("claude_log", []), ("marks", {}),
                 ("slots_done", {}), ("day_start", {})):
        state.setdefault(k, v)
    return state


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)


# ----------------------------------------------------------------------------
# Telegram
# ----------------------------------------------------------------------------
def tg(method, **params):
    if not TOKEN:
        if method == "sendMessage":
            print("\n[TESTE — mensagem que seria enviada]\n" + params.get("text", ""))
        kb = params.get("reply_markup")
        if kb:
            print("[botões] " + " ".join(b["text"] for row in kb["inline_keyboard"] for b in row))
        return {}
    for attempt in range(3):  # resiste a quebras de ligação momentâneas
        try:
            r = HTTP.post(f"https://api.telegram.org/bot{TOKEN}/{method}", json=params,
                          timeout=params.get("timeout", 0) + 20)
            return r.json()
        except requests.RequestException as e:
            print(f"Telegram {method} falhou (tentativa {attempt + 1}):", e)
            time.sleep(2 * (attempt + 1))
    return {}


def send(text, chat=None, buttons=None):
    params = dict(chat_id=chat or CHAT_ID, text=text, parse_mode="HTML",
                  disable_web_page_preview=True)
    if buttons:
        params["reply_markup"] = buttons
    if not 7 <= now_local().hour < 23:  # de noite chega sem som, para não te acordar
        params["disable_notification"] = True
    tg("sendMessage", **params)


def send_reply(reply):
    if isinstance(reply, tuple):
        send(reply[0], buttons=reply[1])
    elif reply:
        send(reply)


def send_plain(text, buttons=None):
    """Texto simples (sem HTML), partido em blocos que o Telegram aceita."""
    chunks = [text[i:i + 4000] for i in range(0, len(text), 4000)]
    for i, chunk in enumerate(chunks):
        params = dict(chat_id=CHAT_ID, text=chunk, disable_web_page_preview=True)
        if buttons and i == len(chunks) - 1:
            params["reply_markup"] = buttons
        tg("sendMessage", **params)


# ----------------------------------------------------------------------------
# Paper trading
# ----------------------------------------------------------------------------
def parse_amount(s):
    return float(s.replace("€", "").replace(",", "."))


def buy(state, sym, amount, at):
    p = state["paper"]
    if amount < MIN_TRADE:
        return f"O mínimo por ordem é {money(MIN_TRADE)}."
    if amount > p["cash"] + 1e-9:
        return f"Não tens saldo suficiente. Disponível: {money(p['cash'])}."
    native, eur, kind = trade_price(sym, at)
    fee = amount * FEE[kind]
    qty = (amount - fee) / eur
    pos = p["positions"].setdefault(sym, {"qty": 0.0, "cost": 0.0, "kind": kind})
    pos["qty"] += qty
    pos["cost"] += amount
    p["cash"] -= amount
    p["trades"].append({"t": now_local().isoformat(timespec="minutes"), "side": "compra",
                        "sym": sym, "qty": qty, "price": native, "eur": amount, "fee": fee})
    ccy = "€" if kind == "crypto" else "$"
    if not pos.get("stop"):
        pos["stop"] = default_stop(sym, native)
    msg = (f"🟢 <b>Compra simulada: {sym}</b>\n"
           f"Valor: {money(amount)} (comissão {money(fee)})\n"
           f"Preço: {price_fmt(native, ccy)}\nQuantidade: {num(qty, 6)}\n"
           f"Saldo livre: {money(p['cash'])}\n"
           + stop_line(sym, pos, native))
    if amount > BIG_TRADE:
        msg += "\n\n⚠️ Posição grande para uma conta de 250 €."
    return msg


def default_stop(sym, price):
    """Stop a uma distância de ~1 oscilação diária normal (ATR de 14 dias), entre 3% e 15%."""
    try:
        a = atr(daily_candles(sym)) or price * 0.05
    except Exception:
        a = price * 0.05
    dist = min(max(a / price, 0.03), 0.15)
    return round(price * (1 - dist), 8)


def stop_line(sym, pos, price):
    ccy = "€" if pos.get("kind", "crypto") == "crypto" else "$"
    if not pos.get("stop"):
        return f"⚠️ Sem stop. Define com /stop {sym} PREÇO"
    return (f"🛑 Stop: {price_fmt(pos['stop'], ccy)} ({pct_str(pct(pos['stop'], price))}) — "
            f"vendo tudo sozinho se o preço lá chegar. Mudar: /stop {sym} PREÇO")


def check_stops(state, snaps):
    """De 10 em 10 min: põe stop nas posições sem stop e vende as que o atingiram."""
    open_us = any(s["open"] for s in snaps if s["kind"] == "stock")
    for sym, pos in list(state["paper"]["positions"].items()):
        try:
            if pos.get("kind") == "stock" and not open_us:
                continue
            price = current_price(sym)[0]
            if "stop" not in pos:  # posições antigas, de antes dos stops automáticos
                pos["stop"] = default_stop(sym, price)
                send(f"🛑 Pus um stop automático no teu {sym}.\n" + stop_line(sym, pos, price))
                continue
            if pos.get("auto"):
                cfd_check(state, sym, price)
            if pos.get("auto") and auto_manage(state, sym, pos, price):
                continue
            if pos["stop"] and price <= pos["stop"]:
                reply = do_trade(state, "s", sym)
                text = reply[0] if isinstance(reply, tuple) else reply
                send(f"🛑 <b>Stop atingido em {sym}</b> ({price_fmt(price, '€' if pos.get('kind') == 'crypto' else '$')})."
                     " Vendi a posição toda, como combinado.\n\n" + text)
        except Exception as e:
            print("Stop falhou:", sym, e)
    fast_check(state, open_us)


# ----------------------------------------------------------------------------
# Modo automático (SÓ na carteira de teste; nunca com dinheiro real)
# ----------------------------------------------------------------------------
AUTO_AMOUNT = 20.0            # cada compra automática: até 20 € (8% da carteira)...
AUTO_MIN_AMOUNT = 10.0        # ...ou o saldo livre que houver, se for pelo menos 10 €
AUTO_MAX_OPEN = 5             # no máximo 5 posições automáticas abertas ao mesmo tempo
AUTO_MAX_DAY = 8              # no máximo 8 compras automáticas por dia
AUTO_ACCEL_PCT = 4.0          # gatilho da aceleração (o alerta do radar continua nos 5%)
AUTO_ACCEL_KINDS = {"stock"}  # desde 18/12/2026 só ações: nas cripto a ida e volta custa 1,6% (Kraken) e os saltos
                              # de 15 min a 4 h tendem a voltar para trás; as cripto ficam na conta lenta de tendência
# Estratégia "gap de resultados": na abertura, compra as ações que saltaram >= 5% (para cima
# OU para baixo) depois de apresentarem resultados. Nos dados de 1 a 9/12 foi a que deu mais
# (comprar na abertura e vender às 20:50: média +2%), mas são poucos casos: é para testar.
GAP_TRADE_PCT = 4.0
GAP_TRADE_MAX_PCT = 30.0
GAP_TRADE_N = 3               # no máximo 3 por dia
GAP_TRADE_AT = (14, 31)       # logo após a abertura
GAP_TRADE_STOP = 0.08         # stop mais largo (8%): estes movimentos precisam de espaço
AUTO_STOP = 0.05              # stop inicial 5% abaixo da entrada
AUTO_TRAIL = 0.05             # stop móvel: sobe atrás do preço, 5% abaixo do máximo atingido
AUTO_TAKE_ALL = 2.0           # a +2% vende tudo (decidido a 18/12/2026; antes vendia metade a +10%)
AUTO_TAKE_HALF = 10.0         # a +10% vende metade e o stop passa para o preço de entrada (já não chega a acontecer)
AUTO_STOCK_FROM = (14, 45)    # não entra nos primeiros 15 min da sessão (os mais enganadores)
AUTO_STOCK_UNTIL = (20, 30)   # nem na última meia hora
AUTO_STOCK_CLOSE = (20, 50)   # ações automáticas fecham antes do fecho (nada fica de um dia para o outro)
AUTO_CRYPTO_MAX_H = 24        # cripto automática: no máximo 24 h
AUTO_MAX_CHG = {"stock": 30.0, "crypto": 40.0}  # depois disto já é correr atrás: não entra
# Sabedoria dos futuros: não nadar contra a maré
AUTO_FUT_BLOCK = {"stock": -1.0, "crypto": -2.0}  # futuro do Nasdaq abaixo disto: não compra
AUTO_FUT_TIGHT = -1.5         # futuro do Nasdaq abaixo disto: o stop móvel aperta...
AUTO_TRAIL_TIGHT = 0.03       # ...para 3% abaixo do máximo


def auto_state(state):
    a = state.setdefault("auto", {"on": True})
    today = now_local().date().isoformat()
    if a.get("day") != today:
        a.update(day=today, n=0, syms=[], gap_done=False, cash_told=False, score_done=False)
    return a


def auto_try_buy(state, sym, kind, chg, acc, why):
    """Compra automática quando um ativo acelera para cima, dentro de limites apertados."""
    a = auto_state(state)
    p = state["paper"]
    if not a["on"] or kind not in AUTO_ACCEL_KINDS or acc < AUTO_ACCEL_PCT or sym in p["positions"] or sym in a["syms"]:
        return
    if a["n"] >= AUTO_MAX_DAY or sum(1 for x in p["positions"].values() if x.get("auto")) >= AUTO_MAX_OPEN:
        return
    if chg is not None and chg > AUTO_MAX_CHG[kind]:
        return
    t = now_local()
    if kind == "stock" and not (AUTO_STOCK_FROM <= (t.hour, t.minute) < AUTO_STOCK_UNTIL):
        return
    auto_open(state, sym, kind, why, "acel", AUTO_STOP, trail_now=True)


def auto_free_cash(state):
    p = state["paper"]
    return p["cash"] - sum(q["amount"] for q in state.get("queued") or [])


def auto_open(state, sym, kind, why, strategy, stop_pct, trail_now):
    """Abre uma posição automática. Devolve True se comprou."""
    a = auto_state(state)
    p = state["paper"]
    amount = min(AUTO_AMOUNT, auto_free_cash(state))
    if amount < AUTO_MIN_AMOUNT:
        print(f"Compra automática de {sym} travada: só há {auto_free_cash(state):.2f} € livres")
        if not a.get("cash_told"):
            a["cash_told"] = True
            send(f"🤖💸 Vi uma oportunidade ({why}), mas a carteira só tem {money(auto_free_cash(state))} livres "
                 f"e o modo automático precisa de pelo menos {money(AUTO_MIN_AMOUNT)}.\n"
                 "Se quiseres que ele jogue, liberta saldo (vende parte de uma posição em /carteira). "
                 "Só aviso disto uma vez por dia.")
        return False
    nq = nasdaq_fut()
    if nq is not None and nq <= AUTO_FUT_BLOCK[kind]:
        print(f"Compra automática de {sym} travada: futuro do Nasdaq a {nq}%")
        return False
    a["syms"].append(sym)  # mesmo que falhe, não volta a tentar hoje
    try:
        reply = do_trade(state, "b", sym, amount)
    except Exception as e:
        print("Compra automática falhou:", sym, e)
        return False
    if not isinstance(reply, tuple):
        print("Compra automática recusada:", sym, reply)
        return False
    a["n"] += 1
    entry = p["trades"][-1]["price"]
    p["trades"][-1]["auto"] = strategy
    pos = p["positions"][sym]
    pos.update(auto=strategy, entry=entry, peak=entry, stop=round(entry * (1 - stop_pct), 8),
               opened=int(time.time()), trail_after_half=not trail_now)
    # Havia notícia nas últimas 24 h? Só fica registado (não muda a compra): saltos com notícia costumam
    # continuar e saltos sem notícia costumam voltar para trás; daqui a umas centenas de compras dá para ver
    try:
        noticias = headlines(sym if kind == "crypto" else f"{sym} stock", 3)
    except Exception:
        noticias = []
    pos["noticia"] = p["trades"][-1]["noticia"] = bool(noticias)
    cfd_msg = cfd_open(state, sym, kind, amount, entry)
    fast_open(state, sym, kind, amount, entry)
    body = reply[0].rsplit("\n🛑", 1)[0] + (f"\n{cfd_msg}" if cfd_msg else "")
    trail_txt = (f"o stop sobe atrás do preço ({num(AUTO_TRAIL * 100, 0)}% abaixo do máximo). "
                 if trail_now else "o stop fica parado para dar espaço ao movimento. ")
    plan = (f"\n{stop_line(sym, pos, entry)}\n\n"
            f"<b>Plano automático</b>: {trail_txt}"
            f"A +{num(AUTO_TAKE_ALL, 0)}% vendo tudo. "
            + ("Fecho tudo às 20:50, antes de a bolsa fechar." if kind == "stock"
               else f"Fecho tudo ao fim de {AUTO_CRYPTO_MAX_H} h.")
            + (f"\nMaré do mercado: futuro do Nasdaq {pct_str(nq)}." if nq is not None else "")
            + f"\nCompras automáticas hoje: {a['n']} de {AUTO_MAX_DAY}. Desligar: /auto off")
    send(f"🤖 <b>Compra automática</b> — {why}\n\n" + body + plan,
         buttons={"inline_keyboard": [[{"text": f"🔴 Vender já o {sym}", "callback_data": f"tr:s:{sym}:all"}],
                                      [{"text": "↩️ Anular esta compra", "callback_data": "undo"}]]})
    return True


REVIEW_AT = 100   # fechos da aceleração a partir dos quais se faz a revisão do teste


def trade_pct(x):
    """Resultado de um fecho em % do dinheiro lá posto (já com comissões)."""
    if "margin" in x:
        stake = x["margin"]                        # conta CFD
    elif "eur" in x:
        stake = x["eur"] - x["fee"] - x["pnl"]     # carteira: o que a posição custou
    else:
        stake = AUTO_AMOUNT                        # conta rápida: não guarda o valor
    return x["pnl"] / stake * 100 if stake > 0 else 0.0


def strategy_verdict(trades):
    """(emoji, frase) sobre uma estratégia, por regras fixas: lucro, sorte e nº de fechos."""
    n = len(trades)
    if n < 10:
        return "⚪", "ainda é cedo para dizer"
    xs = [trade_pct(x) for x in trades]
    avg = sum(xs) / n
    sd = (sum((x - avg) ** 2 for x in xs) / (n - 1)) ** 0.5
    t = avg / (sd / n ** 0.5) if sd else 0.0
    total = sum(x["pnl"] for x in trades)
    if abs(avg) < 0.1:
        return "🟡", "empatada: nem ganha nem perde"
    if avg < 0 or total <= 0:
        return "🔴", ("a correr mal, e já não parece só azar" if t <= -2
                      else "a correr mal, mas ainda pode ser azar")
    if total - sum(sorted(x["pnl"] for x in trades)[-2:]) <= 0:
        return "🟡", "com lucro, mas só graças a uma ou duas jogadas"
    if t < 2 or n < REVIEW_AT:
        return "🟡", "a correr bem, mas ainda pode ser sorte"
    return "🟢", "a correr bem, e já não parece só sorte"


def scoreboard_opinion(strategies, day):
    """A opinião do placar. O veredicto geral é o da aceleração, a estratégia em teste."""
    by_name = {short: trades for _, short, trades in strategies if short}
    main = by_name["aceleração"]
    emoji, text = strategy_verdict(main)
    out = [f"{emoji} <b>A minha opinião</b>: a aceleração está {text}."
           if emoji != "⚪" else f"{emoji} <b>A minha opinião</b>: {text}."]
    if main:
        avg = sum(trade_pct(x) for x in main) / len(main)
        out.append(f"Em média dá {pct_str(avg)} por jogada, já com comissões.")
    auto_today = [x["pnl"] for name in ("aceleração", "gap") for x in by_name[name]
                  if x["t"].startswith(day)]
    if auto_today:
        tot = sum(auto_today)
        out.append(f"O dia foi {'bom' if tot > 0 else 'mau'} para o modo automático: {money(tot)}.")
    for name, label in (("rápida", "Conta rápida"), ("CFD", "CFD"), ("gap", "Gap")):
        if by_name[name]:
            e, txt = strategy_verdict(by_name[name])
            out.append(f"{e} {label}: {txt}.")
    tag = [x for x in main if "noticia" in x]
    if tag:
        com = [trade_pct(x) for x in tag if x["noticia"]]
        sem = [trade_pct(x) for x in tag if not x["noticia"]]
        if len(com) >= 10 and len(sem) >= 10:
            out.append(f"📰 Com notícia: {pct_str(sum(com) / len(com))} por jogada ({len(com)}) · "
                       f"sem notícia: {pct_str(sum(sem) / len(sem))} ({len(sem)}).")
        else:
            out.append(f"📰 Notícias (só a registar): {len(com)} compras com notícia, {len(sem)} sem.")
    if len(main) < REVIEW_AT:
        out.append(f"Revisão do teste: {len(main)} de {REVIEW_AT} fechos da aceleração.")
    else:
        out.append(f"Já há {len(main)} fechos da aceleração: está na hora de rever o teste.")
    return "\n".join(out)


def check_scoreboard(state):
    """21:05 — placar do dia: as 4 formas de jogar lado a lado, com o total da semana."""
    t = now_local()
    if t.weekday() >= 5 or (t.hour, t.minute) < (21, 5) or t.hour >= 23:
        return
    a = auto_state(state)
    if a.get("score_done"):
        return
    a["score_done"] = True
    day = t.date().isoformat()
    p = state["paper"]
    all_sells = [x for x in p["trades"] if x["side"] == "venda"]
    buys = [x for x in p["trades"] if x["side"] == "compra" and x["t"].startswith(day) and x.get("auto")]

    # (rótulo da linha, nome curto, todos os fechos desde o início do teste)
    strategies = [
        ("🤖 Aceleração", "aceleração", [x for x in all_sells if x.get("auto") in ("acel", True)]),
        ("🎯 Gap de resultados", "gap", [x for x in all_sells if x.get("auto") == "gap"]),
        ("⚡ Conta rápida", "rápida", fast_acct(state)["trades"]),
        ("📈 CFD ×5/×2", "CFD", cfd_acct(state)["trades"]),
        ("👤 Tu (manual)", None, [x for x in all_sells if not x.get("auto")]),
    ]

    def line(label, today, week):
        # cada conta começou num dia diferente: mostra desde quando conta o total
        since = min(x["t"][:10] for x in week)[8:10] + "/" + min(x["t"][:10] for x in week)[5:7] if week else ""
        wk = (f" · desde {since}: {len(week)} fechos, <b>{money(sum(x['pnl'] for x in week))}</b>"
              if week else "")
        if not today:
            return f"{label}: hoje sem jogadas{wk}"
        tot = sum(x["pnl"] for x in today)
        return (f"{label}: hoje {len(today)} fechos · {sum(1 for x in today if x['pnl'] > 0)} ganhos · "
                f"<b>{money(tot)}</b>{wk}")

    rows, day_res, week_res = [], [], []
    for label, short, week in strategies:
        today = [x for x in week if x["t"].startswith(day)]
        rows.append(line(label, today, week))
        if short and today:
            day_res.append((short, sum(x["pnl"] for x in today)))
        if short and week:
            week_res.append((short, sum(x["pnl"] for x in week)))
    total, _ = portfolio_value(state)
    best = max(day_res, key=lambda kv: kv[1], default=None)
    best_wk = max(week_res, key=lambda kv: kv[1], default=None)
    send("🏆 <b>Placar do dia</b>\n" + "\n".join(rows)
         + f"\n\nCompras automáticas hoje: {len(buys)}"
         + (f"\nVencedora do dia: <b>{best[0]}</b>" if best else "")
         + (f" · no total: <b>{best_wk[0]}</b> (atenção: nem todas começaram no mesmo dia)"
            if best_wk else "")
         + f"\nCarteira: {money(total)} ({pct_str(pct(total, START_CASH))}) · "
           f"CFD: {money(cfd_value(state))} · Rápida: {money(fast_value(state))}"
         + ("\n\n" + "\n".join(slow_report(state)) if state["paper"].get("slow") else "")
         + "\n\n" + scoreboard_opinion(strategies, day)
         + "\n<i>Um dia não prova nada; o que conta é o total (/relatorio).</i>")


def check_gap_trades(state):
    """14:31 — compra os saltos de resultados da pré-abertura (para cima ou para baixo)."""
    t = now_local()
    if t.weekday() >= 5:
        return
    start = t.replace(hour=GAP_TRADE_AT[0], minute=GAP_TRADE_AT[1], second=0, microsecond=0)
    a = auto_state(state)
    if not (start <= t < start + timedelta(minutes=10)) or a.get("gap_done") or not a["on"]:
        return
    if not any(s["open"] for s in LAST_SNAPS if s["kind"] == "stock"):
        return
    a["gap_done"] = True
    pm = state.get("premarket") or {}
    if pm.get("dia") != t.date().isoformat():
        return
    cands = [m for m in pm.get("saltos", []) if m.get("resultados")
             and GAP_TRADE_PCT <= abs(m["chg"]) <= GAP_TRADE_MAX_PCT]
    bought = 0
    for m in sorted(cands, key=lambda m: -abs(m["chg"])):
        if bought >= GAP_TRADE_N or a["n"] >= AUTO_MAX_DAY:
            break
        if m["sym"] in state["paper"]["positions"] or m["sym"] in a["syms"]:
            continue
        if sum(1 for x in state["paper"]["positions"].values() if x.get("auto")) >= AUTO_MAX_OPEN:
            break
        kind_txt = "subiu" if m["chg"] > 0 else "caiu"
        why = (f"{m['sym']} {kind_txt} {pct_str(m['chg'])} antes da abertura depois de apresentar resultados "
               "(estratégia «gap de resultados»: segue o movimento ou a recuperação até ao fim do dia)")
        if auto_open(state, m["sym"], "stock", why, "gap", GAP_TRADE_STOP, trail_now=False):
            bought += 1


def auto_manage(state, sym, pos, price):
    """Stop móvel, venda de tudo a +2% e saída por tempo. Devolve True se vendeu tudo."""
    ccy = "€" if pos.get("kind") == "crypto" else "$"
    entry = pos.get("entry") or price
    pos["peak"] = max(pos.get("peak") or entry, price)
    nq = nasdaq_fut()
    tight = nq is not None and nq <= AUTO_FUT_TIGHT
    if tight and not pos.get("tight"):
        pos["tight"] = True
        send(f"🤖⚠️ O futuro do Nasdaq caiu para {pct_str(nq)}: o mercado está a virar. "
             f"Apertei o stop móvel do {sym} para {num(AUTO_TRAIL_TIGHT * 100, 0)}% abaixo do máximo.")
    trail = round(pos["peak"] * (1 - (AUTO_TRAIL_TIGHT if pos.get("tight") else AUTO_TRAIL)), 8)
    if pos.get("trail_after_half") and not pos.get("half_taken"):
        trail = 0
    if pos.get("stop") and trail > pos["stop"]:
        pos["stop"] = trail
    gain = pct(price, entry) or 0
    if gain >= AUTO_TAKE_ALL:
        reply = do_trade(state, "s", sym)
        text = reply[0] if isinstance(reply, tuple) else reply
        send(f"🤖💰 <b>{sym} subiu {pct_str(gain)}</b>: chegou ao alvo de +{num(AUTO_TAKE_ALL, 0)}% e vendi tudo.\n\n" + text)
        return True
    if not pos.get("half_taken") and gain >= AUTO_TAKE_HALF:
        reply = do_trade(state, "s", sym, frac=0.5)
        pos = state["paper"]["positions"].get(sym)
        if pos:
            pos["half_taken"] = True
            pos["stop"] = max(pos.get("stop") or 0, entry)
        text = reply[0] if isinstance(reply, tuple) else reply
        send(f"🤖💰 <b>{sym} subiu {pct_str(gain)}</b>: vendi metade para garantir lucro. "
             f"O resto fica com o stop, no mínimo, no preço de entrada ({price_fmt(entry, ccy)}), por isso já não perde.\n\n" + text)
        return False
    t = now_local()
    reason = None
    if pos.get("kind") == "stock" and (t.hour, t.minute) >= AUTO_STOCK_CLOSE:
        reason = "a bolsa fecha daqui a 10 min e não deixo posições automáticas durante a noite"
    elif pos.get("kind") == "crypto" and time.time() - pos.get("opened", time.time()) > AUTO_CRYPTO_MAX_H * 3600:
        reason = f"passaram {AUTO_CRYPTO_MAX_H} h sem o stop ser atingido"
    if reason:
        reply = do_trade(state, "s", sym)
        text = reply[0] if isinstance(reply, tuple) else reply
        send(f"🤖 <b>Saída automática de {sym}</b>: {reason}.\n\n" + text)
        return True
    return False


# ----------------------------------------------------------------------------
# Conta CFD simulada: copia o modo automático com alavancagem (só para comparar)
# ----------------------------------------------------------------------------
CFD_START = 250.0
CFD_LEV = {"stock": 5, "crypto": 2}         # máximos da ESMA para pequenos investidores
CFD_SPREAD = {"stock": 0.002, "crypto": 0.01}  # custo de entrar+sair, em % da exposição
CFD_OVERNIGHT = 0.0003                      # financiamento por noite, em % da exposição
CFD_CLOSEOUT = 0.5                          # regra ESMA: fecho forçado ao perder 50% da margem


def cfd_acct(state):
    return state["paper"].setdefault("cfd", {"cash": CFD_START, "positions": {}, "trades": []})


def cfd_open(state, sym, kind, margin, entry):
    c = cfd_acct(state)
    margin = min(margin, c["cash"])
    if margin < MIN_TRADE:
        return None
    c["cash"] -= margin
    c["positions"][sym] = {"margin": margin, "lev": CFD_LEV[kind], "entry": entry, "kind": kind,
                           "opened": int(time.time())}
    return (f"📈 <i>Conta CFD (simulação): {money(margin)} de margem × {CFD_LEV[kind]} = "
            f"{money(margin * CFD_LEV[kind])} de exposição.</i>")


def cfd_pnl(cp, price, frac=1.0):
    margin = cp["margin"] * frac
    expo = margin * cp["lev"]
    nights = int((time.time() - cp["opened"]) // 86400)
    pnl = expo * (price / cp["entry"] - 1) - expo * CFD_SPREAD[cp["kind"]] - expo * CFD_OVERNIGHT * nights
    return max(pnl, -margin), margin  # proteção de saldo negativo: nunca perdes mais do que a margem


def cfd_close(state, sym, frac, price, forced=False):
    c = cfd_acct(state)
    cp = c["positions"].get(sym)
    if not cp:
        return None
    pnl, margin = cfd_pnl(cp, price, frac)
    c["cash"] += margin + pnl
    c["trades"].append({"t": now_local().isoformat(timespec="minutes"), "sym": sym, "pnl": pnl,
                        "margin": margin, "forced": forced})
    if frac >= 0.999:
        del c["positions"][sym]
    else:
        cp["margin"] -= margin
    return (f"📈 <i>Conta CFD (×{cp['lev']}): {'FECHO FORÇADO, ' if forced else ''}"
            f"{money(pnl)} ({pct_str(pnl / margin * 100)} da margem). Conta: {money(cfd_value(state))}</i>")


def cfd_value(state, prices=None):
    c = cfd_acct(state)
    total = c["cash"]
    for sym, cp in c["positions"].items():
        price = (prices or {}).get(sym)
        if price is None:
            total += cp["margin"]
            continue
        pnl, margin = cfd_pnl(cp, price)
        total += margin + pnl
    return total


def cfd_check(state, sym, price):
    """Regra ESMA: se a perda chegar a 50% da margem, a corretora fecha a posição."""
    cp = cfd_acct(state)["positions"].get(sym)
    if not cp:
        return
    pnl, margin = cfd_pnl(cp, price)
    if pnl <= -CFD_CLOSEOUT * margin:
        msg = cfd_close(state, sym, 1.0, price, forced=True)
        send(f"📈⚠️ <b>CFD {sym}: fecho forçado pela corretora</b> (perdeste metade da margem). "
             "Na carteira normal a posição continua.\n" + msg)


FAST_TP, FAST_SL, FAST_MAX_H = 5.0, 3.0, 2   # sai a +5%, a −3% ou ao fim de 2 h


def fast_acct(state):
    return state["paper"].setdefault("fast", {"cash": CFD_START, "positions": {}, "trades": []})


def fast_open(state, sym, kind, amount, entry):
    f = fast_acct(state)
    amount = min(amount, f["cash"])
    if amount < MIN_TRADE or sym in f["positions"]:
        return
    f["cash"] -= amount
    f["positions"][sym] = {"amount": amount, "entry": entry, "kind": kind, "opened": int(time.time())}


def fast_check(state, open_us):
    """Conta rápida: fecha a +5%, a −3%, ao fim de 2 h ou às 20:50 (ações)."""
    f = fast_acct(state)
    t = now_local()
    for sym, fp in list(f["positions"].items()):
        if fp["kind"] == "stock" and not open_us:
            continue
        try:
            price = current_price(sym)[0]
        except Exception as e:
            print("Conta rápida sem preço:", sym, e)
            continue
        chg = pct(price, fp["entry"]) or 0
        why = ("alvo +5%" if chg >= FAST_TP else "stop −3%" if chg <= -FAST_SL
               else "2 h" if time.time() - fp["opened"] >= FAST_MAX_H * 3600
               else "fecho do dia" if fp["kind"] == "stock" and (t.hour, t.minute) >= AUTO_STOCK_CLOSE else None)
        if not why:
            continue
        gross = fp["amount"] * (1 + chg / 100)
        fees = (fp["amount"] + gross) * FEE[fp["kind"]]
        pnl = gross - fp["amount"] - fees
        f["cash"] += fp["amount"] + pnl
        f["trades"].append({"t": t.isoformat(timespec="minutes"), "sym": sym, "pnl": pnl, "why": why})
        del f["positions"][sym]
        send(f"⚡ <i>Conta rápida: {sym} fechado ({why}) → {money(pnl)} ({pct_str(pnl / fp['amount'] * 100)}). "
             f"Conta: {money(fast_value(state))}</i>")


def fast_value(state):
    f = fast_acct(state)
    return f["cash"] + sum(fp["amount"] for fp in f["positions"].values())


def fast_report(state):
    f = fast_acct(state)
    if not f["trades"] and not f["positions"]:
        return []
    v = fast_value(state)
    return [f"⚡ Conta rápida (+5% / −3% / 2 h, mesmas compras do automático): {money(v)} "
            f"({pct_str(pct(v, CFD_START))}) · {len(f['trades'])} fechos, "
            f"{sum(1 for t in f['trades'] if t['pnl'] > 0)} com lucro"]


def cfd_report(state):
    c = cfd_acct(state)
    if not c["trades"] and not c["positions"]:
        return []
    val = cfd_value(state)
    closed = c["trades"]
    wins = sum(1 for t in closed if t["pnl"] > 0)
    forced = sum(1 for t in closed if t.get("forced"))
    return [f"📈 Conta CFD simulada (×5 ações, ×2 cripto, mesmas compras do automático): "
            f"{money(val)} ({pct_str(pct(val, CFD_START))}) · {len(closed)} fechos, {wins} com lucro"
            + (f", {forced} forçado(s)" if forced else "")]


# ----------------------------------------------------------------------------
# Contas lentas (desde 18/12/2026): as ideias com mais evidência na pesquisa, cada uma com 250 €
# fictícios e ao lado do simples "comprar e manter". Trocam pouco, por isso pagam o custo poucas vezes.
# Teste antes de ligar (simulador_cripto.py, 2022 a dez/2026, 0,8% por lado): tendência no BTC +4,4%/ano
# com queda máxima −53% (manter: −0,1%/ano, −64%); nas 10 moedas +1,0%/ano, −48% (manter: −18,6%/ano, −80%).
# ----------------------------------------------------------------------------
SLOW_START = 250.0
TREND_PAIRS = {"BTC": "XBTEUR", "ETH": "ETHEUR", "XRP": "XRPEUR", "SOL": "SOLEUR", "ADA": "ADAEUR",
               "DOGE": "XDGEUR", "LTC": "LTCEUR", "LINK": "LINKEUR", "DOT": "DOTEUR", "AVAX": "AVAXEUR"}
TREND_IN, TREND_OUT = 20, 10   # liga quando o fecho diário passa o máximo dos 20 anteriores; desliga abaixo do mínimo dos 10
# 100 das maiores empresas americanas (lista fixa de 18/12/2026; como o teste é daqui para a frente, não há
# o viés de só olhar para as que sobreviveram)
MOM_UNIVERSE = [
    "AAPL", "ABBV", "ABT", "ACN", "ADBE", "AIG", "AMD", "AMGN", "AMT", "AMZN", "AVGO", "AXP", "BA", "BAC", "BK",
    "BKNG", "BLK", "BMY", "BRK-B", "C", "CAT", "CHTR", "CL", "CMCSA", "COF", "COP", "COST", "CRM", "CSCO", "CVS",
    "CVX", "DE", "DHR", "DIS", "DUK", "EMR", "F", "FDX", "GD", "GE", "GILD", "GM", "GOOGL", "GS", "HD", "HON",
    "IBM", "INTC", "INTU", "ISRG", "JNJ", "JPM", "KO", "LIN", "LLY", "LMT", "LOW", "MA", "MCD", "MDLZ", "MDT",
    "MET", "META", "MMM", "MO", "MRK", "MS", "MSFT", "NEE", "NFLX", "NKE", "NOW", "NVDA", "ORCL", "PEP", "PFE",
    "PG", "PLTR", "PM", "PYPL", "QCOM", "RTX", "SBUX", "SCHW", "SO", "SPG", "T", "TGT", "TMO", "TMUS", "TSLA",
    "TXN", "UBER", "UNH", "UNP", "UPS", "USB", "V", "VZ", "WFC", "WMT", "XOM"]
MOM_N, MOM_KEEP = 10, 30       # as 10 que mais subiram em 12 meses (sem o último); só sai quem cair do top 30
MOM_AT = (15, 0)               # 1.º dia útil de cada mês, meia hora depois da abertura
SLOW_ACCTS = {
    "tendencia": "🐢 Tendência cripto (10 moedas, canal 20/10 dias)",
    "cripto_manter": "🪙 Referência: manter as mesmas 10 moedas",
    "momentum": "🚀 Momentum ações (10 que mais subiram em 12 meses)",
    "resultados": "📈 Surpresas de resultados (lucro acima do esperado, ~60 sessões)",
    "spy": "📊 Referência: manter o SPY (S&P 500)",
}


def slow_acct(state, key):
    return state["paper"].setdefault("slow", {}).setdefault(
        key, {"cash": SLOW_START, "positions": {}, "trades": [], "start": now_local().date().isoformat()})


def slow_price(sym, kind):
    """(preço nativo, preço em €). Não usa resolve(): há tickers de ações iguais a moedas da Kraken."""
    if kind == "crypto":
        p = kraken(TREND_PAIRS[sym], 5)[-1][4]
        return p, p
    _, meta = yahoo(sym, "5m", "1d")
    p = float(meta["regularMarketPrice"])
    return p, p / eurusd()


def slow_buy(state, key, sym, kind, amount):
    a = slow_acct(state, key)
    amount = min(amount, a["cash"])
    if amount < 1:
        return None
    native, eur = slow_price(sym, kind)
    fee = amount * FEE[kind]
    a["cash"] -= amount
    a["positions"][sym] = {"qty": (amount - fee) / eur, "cost": amount, "kind": kind, "entry": native,
                           "opened": now_local().isoformat(timespec="minutes")}
    a["trades"].append({"t": now_local().isoformat(timespec="minutes"), "side": "compra", "sym": sym,
                        "price": native, "eur": amount, "fee": fee})
    return native


def slow_sell(state, key, sym):
    a = slow_acct(state, key)
    pos = a["positions"][sym]
    native, eur = slow_price(sym, pos["kind"])
    gross = pos["qty"] * eur
    fee = gross * FEE[pos["kind"]]
    pnl = gross - fee - pos["cost"]
    a["cash"] += gross - fee
    del a["positions"][sym]
    a["trades"].append({"t": now_local().isoformat(timespec="minutes"), "side": "venda", "sym": sym,
                        "price": native, "eur": gross, "fee": fee, "pnl": pnl})
    return pnl


def slow_value(state, key):
    a = slow_acct(state, key)
    total = a["cash"]
    for sym, pos in a["positions"].items():
        try:
            total += pos["qty"] * slow_price(sym, pos["kind"])[1]
        except Exception:
            total += pos["cost"]
    return total


def trend_on(closes):
    """Repete a regra em todo o histórico, como no simulador: está ligada no último fecho?"""
    on = False
    for i in range(TREND_IN, len(closes)):
        if not on and closes[i] > max(closes[i - TREND_IN:i]):
            on = True
        elif on and closes[i] < min(closes[i - TREND_OUT:i]):
            on = False
    return on


def check_trend(state):
    """Uma vez por dia, depois de fechar a vela diária da Kraken (00:00 UTC)."""
    utc = time.gmtime()
    day = time.strftime("%Y-%m-%d", utc)
    s = state["paper"].setdefault("slow", {})
    if s.get("trend_day") == day or (utc.tm_hour == 0 and utc.tm_min < 10):
        return
    hold, t = slow_acct(state, "cripto_manter"), slow_acct(state, "tendencia")
    slot = SLOW_START / len(TREND_PAIRS)
    msgs, falhas = [], 0
    for sym, pair in TREND_PAIRS.items():
        try:
            if sym not in hold.setdefault("bought", []):
                slow_buy(state, "cripto_manter", sym, "crypto", slot)
                hold["bought"].append(sym)
            closes = [c[4] for c in kraken(pair, 1440)[:-1]]  # sem a vela de hoje, que ainda não fechou
            if len(closes) < 60:
                continue
            want, held = trend_on(closes), sym in t["positions"]
            if want and not held:
                if slow_buy(state, "tendencia", sym, "crypto", slot):
                    msgs.append(f"comprei {sym}")
            elif held and not want:
                msgs.append(f"vendi {sym} ({money(slow_sell(state, 'tendencia', sym))})")
        except Exception as e:
            falhas += 1
            print("Tendência cripto:", sym, e)
    if falhas > 3:
        return  # volta a tentar no minuto seguinte
    s["trend_day"] = day
    if msgs:
        send(f"🐢 <i>Tendência cripto (conta lenta): {'; '.join(msgs)}. "
             f"Conta: {money(slow_value(state, 'tendencia'))} · manter as 10: "
             f"{money(slow_value(state, 'cripto_manter'))}</i>")


def check_momentum(state, snaps):
    """1.º dia útil de cada mês, com a bolsa aberta: as 10 ações que mais subiram em 12 meses (sem o último)."""
    t = now_local()
    if t.weekday() >= 5 or not (MOM_AT <= (t.hour, t.minute) < (20, 30)):
        return
    if not any(x["open"] for x in snaps if x["kind"] == "stock"):
        return
    s = state["paper"].setdefault("slow", {})
    month = t.strftime("%Y-%m")
    if s.get("mom_month") == month or time.time() - s.get("mom_try", 0) < 1800:
        return
    s["mom_try"] = time.time()
    spy = slow_acct(state, "spy")
    if not spy.get("bought"):
        try:
            slow_buy(state, "spy", "SPY", "stock", SLOW_START)
            spy["bought"] = True
        except Exception as e:
            print("Conta SPY:", e)
    scores = []
    for sym in MOM_UNIVERSE:
        try:
            closes = [c[4] for c in yahoo(sym, "1d", "2y")[0]]
            if len(closes) >= 260:
                scores.append((closes[-22] / closes[-253] - 1, sym))
        except Exception:
            pass
    if len(scores) < 60:
        print("Momentum: poucos dados,", len(scores))
        return
    scores.sort(reverse=True)
    ranked = [sym for _, sym in scores]
    m = slow_acct(state, "momentum")
    sold, bought = [], []
    for sym in list(m["positions"]):
        if sym not in ranked[:MOM_KEEP]:
            try:
                sold.append(f"{sym} ({money(slow_sell(state, 'momentum', sym))})")
            except Exception as e:
                print("Momentum, venda:", sym, e)
    for sym in ranked[:MOM_N]:
        free = MOM_N - len(m["positions"])
        if free <= 0:
            break
        if sym not in m["positions"]:
            try:
                if slow_buy(state, "momentum", sym, "stock", m["cash"] / free):
                    bought.append(sym)
            except Exception as e:
                print("Momentum, compra:", sym, e)
    s["mom_month"] = month
    top = ", ".join(f"{sym} {pct_str(r * 100)}" for r, sym in scores[:5])
    send(f"🚀 <b>Momentum ações</b> (conta lenta, revisão mensal)\n"
         + (f"Vendi: {', '.join(sold)}\n" if sold else "")
         + (f"Comprei: {', '.join(bought)}\n" if bought else "Sem mudanças.\n")
         + f"As que mais subiram (12 meses sem o último): {top}\n"
         + f"Conta: {money(slow_value(state, 'momentum'))} · SPY: {money(slow_value(state, 'spy'))}")


# Deriva depois de resultados: a evidência mais recente (2023–2026, dados do Yahoo) dá +1,7 pontos em 60 dias
# entre as maiores e as piores surpresas, a enfraquecer em 2025–26. É a mais fraca das três: está cá para medir.
PEAD_MIN_CAP = 10e9            # só empresas grandes (nas pequenas o custo come o efeito)
PEAD_MIN_SURPRISE = 5.0        # lucro pelo menos 5% acima do que os analistas esperavam
PEAD_MIN_REACTION = 1.0        # e a bolsa confirmou: subiu pelo menos 1% na sessão da reação
PEAD_HOLD_DAYS = 84            # cerca de 60 sessões
PEAD_N = 10
PEAD_AT = (15, 0)


def business_days(a, b):
    """Dias úteis depois de a, até b inclusive."""
    n, d = 0, a
    while d < b:
        d += timedelta(days=1)
        n += d.weekday() < 5
    return n


def earnings_surprises(desde, ate):
    body = {"sortType": "DESC", "entityIdType": "sp_earnings", "sortField": "intradaymarketcap",
            "includeFields": ["ticker", "startdatetime", "startdatetimetype", "intradaymarketcap",
                              "epsestimate", "epsactual", "epssurprisepct"],
            "query": {"operator": "and", "operands": [
                {"operator": "gte", "operands": ["startdatetime", desde.isoformat()]},
                {"operator": "lt", "operands": ["startdatetime", ate.isoformat()]},
                {"operator": "eq", "operands": ["region", "us"]},
                {"operator": "gte", "operands": ["intradaymarketcap", PEAD_MIN_CAP]}]},
            "offset": 0, "size": 100}
    r = HTTP.post("https://query1.finance.yahoo.com/v1/finance/visualization", json=body, timeout=20,
                  params={"crumb": yahoo_crumb(), "lang": "en-US", "region": "US"}, headers={"User-Agent": BROWSER_UA})
    doc = r.json()["finance"]["result"][0]["documents"][0]
    cols = [c["id"] for c in doc["columns"]]
    return [dict(zip(cols, row)) for row in doc["rows"]]


def check_pead(state, snaps):
    """Todos os dias úteis às 15:00: compra as grandes empresas que bateram o lucro esperado e subiram com isso."""
    t = now_local()
    if t.weekday() >= 5 or not (PEAD_AT <= (t.hour, t.minute) < (20, 30)):
        return
    if not any(x["open"] for x in snaps if x["kind"] == "stock"):
        return
    s = state["paper"].setdefault("slow", {})
    today = t.date()
    if s.get("pead_day") == today.isoformat() or time.time() - s.get("pead_try", 0) < 1800:
        return
    s["pead_try"] = time.time()
    a = slow_acct(state, "resultados")
    msgs = []
    for sym, pos in list(a["positions"].items()):
        if (today - datetime.fromisoformat(pos["opened"]).date()).days >= PEAD_HOLD_DAYS:
            msgs.append(f"vendi {sym} ao fim de ~60 sessões ({money(slow_sell(state, 'resultados', sym))})")
    seen = s.setdefault("pead_seen", [])
    for d in earnings_surprises(today - timedelta(days=7), today + timedelta(days=1)):
        sym, quando = d.get("ticker") or "", str(d.get("startdatetime") or "")
        key = f"{sym}:{quando[:10]}"
        if not sym or "." in sym or key in seen or sym in a["positions"] or len(quando) < 16:
            continue
        # Sessão em que a bolsa reagiu: o próprio dia (antes da abertura) ou o dia útil seguinte (depois do fecho)
        reacao = datetime.fromisoformat(quando[:10]).date()
        tipo, hora = d.get("startdatetimetype"), quando[11:16]
        if tipo == "AMC" or (tipo != "BMO" and hora >= "14:30"):
            reacao += timedelta(days=1)
            while reacao.weekday() >= 5:
                reacao += timedelta(days=1)
        if reacao >= today:
            continue  # a reação ainda não acabou: volta a ver amanhã
        seen.append(key)
        surpresa = d.get("epssurprisepct")
        if surpresa is None or d.get("epsactual") is None or surpresa < PEAD_MIN_SURPRISE:
            continue
        if business_days(reacao, today) > 3 or len(a["positions"]) >= PEAD_N:
            continue
        try:
            fechos = {time.strftime("%Y-%m-%d", time.gmtime(c[0])): c[4] for c in yahoo(sym, "1d", "1mo")[0]}
            dias = sorted(fechos)
            i = dias.index(reacao.isoformat())
            subida = (fechos[dias[i]] / fechos[dias[i - 1]] - 1) * 100 if i > 0 else None
        except (ValueError, Exception) as e:
            print("Resultados, sem preços:", sym, e)
            continue
        if subida is None or subida < PEAD_MIN_REACTION:
            continue
        if slow_buy(state, "resultados", sym, "stock", min(SLOW_START / PEAD_N, a["cash"])):
            msgs.append(f"comprei {sym} (lucro {pct_str(surpresa)} acima do esperado; subiu {pct_str(subida)} na reação)")
    del seen[:-600]
    s["pead_day"] = today.isoformat()
    if msgs:
        send(f"📈 <i>Surpresas de resultados (conta lenta): {'; '.join(msgs)}. "
             f"Conta: {money(slow_value(state, 'resultados'))} · SPY: {money(slow_value(state, 'spy'))}</i>")


def slow_report(state):
    slow = state["paper"].get("slow")
    if not slow:
        return []
    out = ["🐢 <b>Contas lentas</b> (250 € cada; cada estratégia ao lado da sua referência)"]
    for key, label in SLOW_ACCTS.items():
        a = slow.get(key)
        if not a:
            continue
        v = slow_value(state, key)
        sells = [x for x in a["trades"] if x["side"] == "venda"]
        out.append(f"{label}: <b>{money(v)}</b> ({pct_str(pct(v, SLOW_START))}) · "
                   f"{len(a['positions'])} posições · {len(sells)} fechos · desde {a['start'][8:10]}/{a['start'][5:7]}")
    return out


def sell(state, sym, amount, at, frac=None):
    p = state["paper"]
    pos = p["positions"].get(sym)
    if not pos or pos["qty"] <= 0:
        return f"Não tens {sym} na carteira."
    native, eur, kind = trade_price(sym, at)
    value_all = pos["qty"] * eur
    if frac is None:
        frac = 1.0 if amount is None or amount >= value_all * 0.999 else amount / value_all
    qty = pos["qty"] * frac
    cost_part = pos["cost"] * frac
    gross = qty * eur
    fee = gross * FEE[kind]
    net = gross - fee
    pnl = net - cost_part
    p["cash"] += net
    if frac >= 1.0:
        del p["positions"][sym]
    else:
        pos["qty"] -= qty
        pos["cost"] -= cost_part
    p["trades"].append({"t": now_local().isoformat(timespec="minutes"), "side": "venda",
                        "sym": sym, "qty": qty, "price": native, "eur": gross, "fee": fee,
                        "pnl": pnl, "auto": pos.get("auto") or False,
                        **({"noticia": pos["noticia"]} if "noticia" in pos else {})})
    cfd_msg = cfd_close(state, sym, frac, native) if pos.get("auto") else None
    ccy = "€" if kind == "crypto" else "$"
    emoji = "✅" if pnl >= 0 else "🔻"
    return (f"🔴 <b>Venda simulada: {sym}</b>\n"
            f"Recebido: {money(net)} (comissão {money(fee)})\n"
            f"Preço: {price_fmt(native, ccy)}\n"
            f"{emoji} Resultado deste trade: {money(pnl)} ({pct_str(pnl / cost_part * 100)})\n"
            f"Saldo livre: {money(p['cash'])}" + (f"\n{cfd_msg}" if cfd_msg else ""))


UNDO_WINDOW = 60 * 60  # podes anular a última ordem durante 1 hora


def do_trade(state, side, sym, amount=None, at=None, frac=None):
    """Executa uma ordem e, se correr bem, devolve-a com o botão ↩️ Anular."""
    import copy
    before = copy.deepcopy(state["paper"])
    n = len(state["paper"]["trades"])
    if side == "b":
        msg = buy(state, sym, amount, at)
    else:
        msg = sell(state, sym, amount, at, frac)
    if len(state["paper"]["trades"]) == n:
        return msg  # a ordem não foi feita (saldo, ativo desconhecido…)
    state["undo"] = {"ts": int(time.time()), "n": n + 1, "paper": before}
    return msg, {"inline_keyboard": [[{"text": "↩️ Anular esta ordem", "callback_data": "undo"}]]}


def undo_trade(state):
    u = state.get("undo")
    if not u or time.time() - u["ts"] > UNDO_WINDOW:
        return "Já não há nenhuma ordem para anular (só dá durante 1 hora após a ordem)."
    if len(state["paper"]["trades"]) != u["n"]:
        return "Só posso anular a última ordem, e já fizeste outra depois dessa."
    state["paper"] = u["paper"]
    state.pop("undo")
    return "↩️ Ordem anulada. A carteira voltou ao que estava antes."


def trade_buttons(orders):
    """orders: lista de (side, sym, arg). arg = valor em €, 'all' ou 'half'."""
    btns = []
    for side, sym, arg in orders[:4]:
        if side == "b":
            label = f"🟢 Comprar {sym} {arg}€"
        elif arg == "all":
            label = f"🔴 Vender todo o {sym}"
        elif arg == "half":
            label = f"🔴 Vender metade {sym}"
        else:
            label = f"🔴 Vender {arg}€ de {sym}"
        btns.append([{"text": label, "callback_data": f"tr:{side}:{sym}:{arg}"}])
    return {"inline_keyboard": btns} if btns else None


def orders_in_text(text):
    """Encontra os comandos /comprar e /vender que o Claude sugeriu."""
    import re
    found = []
    for verb, sym, val in re.findall(r"/(comprar|vender)\s+([A-Za-z]{2,5})(?:\s+(\d+(?:[.,]\d+)?))?", text):
        sym = sym.upper()
        if verb == "comprar" and val:
            item = ("b", sym, num(parse_amount(val), 0).replace(" ", ""))
        elif verb == "vender":
            item = ("s", sym, num(parse_amount(val), 0).replace(" ", "") if val else "all")
        else:
            continue
        if item not in found:
            found.append(item)
    return found


def run_trade_callback(state, data):
    _, side, sym, arg = data.split(":")
    if side == "b":
        return do_trade(state, "b", sym, amount=parse_amount(arg))
    if arg == "all":
        return do_trade(state, "s", sym)
    if arg == "half":
        return do_trade(state, "s", sym, frac=0.5)
    return do_trade(state, "s", sym, amount=parse_amount(arg))


def portfolio_value(state):
    p = state["paper"]
    lines, total = [], p["cash"]
    for sym, pos in p["positions"].items():
        try:
            val = pos["qty"] * current_price(sym)[1]
        except Exception:
            val = pos["cost"]
        total += val
        stop = (f" · 🛑 {price_fmt(pos['stop'], '€' if pos.get('kind') == 'crypto' else '$')}"
                if pos.get("stop") else " · ⚠️ sem stop")
        lines.append(f"• {sym}: {money(val)} ({pct_str(pct(val, pos['cost']))}){stop}")
    return total, lines


def stats(state):
    sells = [t for t in state["paper"]["trades"] if t["side"] == "venda"]
    wins = [t["pnl"] for t in sells if t["pnl"] > 0]
    losses = [t["pnl"] for t in sells if t["pnl"] <= 0]
    fees = sum(t["fee"] for t in state["paper"]["trades"])
    return sells, wins, losses, fees


def test_day(state):
    start = datetime.fromisoformat(state["paper"]["start"])
    return (now_local() - start).days + 1


def carteira(state):
    p = state["paper"]
    total, lines = portfolio_value(state)
    out = [f"💼 <b>Carteira de teste</b> (dia {min(test_day(state), TEST_DAYS)} de {TEST_DAYS})",
           f"Valor total: <b>{money(total)}</b> ({pct_str(pct(total, START_CASH))})",
           f"Saldo livre: {money(p['cash'])}"]
    for q in state.get("queued") or []:
        out.append(f"⏰ À espera da abertura: comprar {money(q['amount'])} de {q['sym']} (/cancelar)")
    if lines:
        out += ["Posições abertas:"] + lines
    else:
        out.append("Sem posições abertas.")
        return "\n".join(out)
    rows = [[{"text": f"🔴 Vender todo o {s}", "callback_data": f"tr:s:{s}:all"},
             {"text": "Metade", "callback_data": f"tr:s:{s}:half"}] for s in p["positions"]]
    return "\n".join(out), {"inline_keyboard": rows}


def historico(state):
    trades = state["paper"]["trades"][-15:]
    if not trades:
        return "Ainda não fizeste nenhum trade. Experimenta: /comprar BTC 25"
    out = ["📜 <b>Últimos trades</b>"]
    for t in trades:
        when = t["t"][5:16].replace("T", " ")
        extra = f" → {money(t['pnl'])}" if "pnl" in t else ""
        out.append(f"{when} {t['side']} {t['sym']} {money(t['eur'])}{extra}")
    return "\n".join(out)


def relatorio(state, final=False):
    total, _ = portfolio_value(state)
    sells, wins, losses, fees = stats(state)
    n = len(sells)
    out = [("🏁 <b>Relatório final da semana de teste</b>" if final
            else f"📊 <b>Relatório</b> (dia {min(test_day(state), TEST_DAYS)} de {TEST_DAYS})"),
           f"Valor: {money(total)} → {pct_str(pct(total, START_CASH))} ({money(total - START_CASH)})",
           f"Trades fechados: {n}"]
    if n:
        out.append(f"Acertos: {len(wins)} de {n} ({num(len(wins) / n * 100, 0)}%)")
        if wins:
            out.append(f"Ganho médio: {money(sum(wins) / len(wins))}")
        if losses:
            out.append(f"Perda média: {money(sum(losses) / len(losses))}")
    names = {"acel": "aceleração", "gap": "gap de resultados", True: "aceleração"}
    for key in ("acel", "gap"):
        auto = [t for t in sells if t.get("auto") in ((key, True) if key == "acel" else (key,))]
        if auto:
            out.append(f"🤖 Automático ({names[key]}): {len(auto)} vendas, resultado "
                       f"{money(sum(t['pnl'] for t in auto))} ({sum(1 for t in auto if t['pnl'] > 0)} com lucro)")
    out += cfd_report(state)
    out += fast_report(state)
    out += slow_report(state)
    manual = [t for t in sells if not t.get("auto")]
    if manual:
        out.append(f"👤 Manual: {len(manual)} vendas, resultado {money(sum(t['pnl'] for t in manual))}")
    out.append(f"Comissões pagas: {money(fees)}")
    out += opinion_scorecard(state)
    if final:
        out.append("")
        if n < 5:
            out.append("Poucos trades para tirar conclusões. Faz mais uma semana de teste (/reiniciar sim).")
        elif total > START_CASH:
            out.append("Semana positiva 👏 Mas uma semana é pouco: repete 2–3 semanas antes de usar "
                       "dinheiro real, para veres se não foi sorte.")
        else:
            out.append("Semana negativa. É exatamente para isto que serve o teste: perdeste 0 € reais. "
                       "Vamos analisar os trades e ajustar antes de tentar outra semana.")
    return "\n".join(out)


HELP = (
    "🤖 <b>Comandos</b>\n"
    "/comprar BTC 25 — compra simulada de 25 €\n"
    "/vender BTC — vende tudo\n"
    "/vender BTC 10 — vende 10 € dessa posição\n"
    "/carteira — saldo, posições e botões para vender\n"
    "/cancelar — cancela ordens de ações à espera da abertura\n"
    "/stop — vê os stops · /stop BTC 42000 — muda o stop\n"
    "/auto — modo automático (on/off)\n"
    "/cfd — conta CFD simulada (compara com o automático)\n"
    "/lentas — contas lentas: tendência cripto e momentum ações, ao lado de comprar e manter\n"
    "/historico — últimos trades\n"
    "/relatorio — estatísticas do teste\n"
    "/precos — preços agora\n"
    "/opiniao BTC — leitura automática por regras (imediata)\n"
    f"/claude pergunta — acorda o Claude para analisar (até {MAX_USER_WAKES}x por dia)\n"
    "/reiniciar sim — recomeça com 250 €\n\n"
    f"Ativos: {', '.join(CRYPTO)} (cripto, 24h) e {', '.join(STOCKS)} "
    "(ações, 14:30–21:00 em Lisboa).\n"
    "As ordens são executadas ao preço do minuto em que as envias, com comissões realistas.\n"
    "Tudo é simulado: não há dinheiro real envolvido."
)


def handle(state, text, at):
    parts = text.strip().split()
    if not parts:
        return None
    cmd = parts[0].lower().lstrip("/").split("@")[0]
    args = parts[1:]
    if cmd in ("start", "ajuda", "help"):
        return HELP
    if cmd in ("comprar", "compra", "buy"):
        if len(args) < 2:
            return "Usa assim: /comprar BTC 25"
        sym, amount = args[0].upper(), parse_amount(args[1])
        try:
            return do_trade(state, "b", sym, amount, at)
        except RuntimeError as e:
            if "fechada" not in str(e):
                raise
            if amount > state["paper"]["cash"] - sum(q["amount"] for q in state.setdefault("queued", [])):
                return f"Não tens saldo livre suficiente para guardar esta ordem de {money(amount)}."
            state["queued"].append({"side": "b", "sym": sym, "amount": amount, "ts": int(time.time())})
            return (f"⏰ A bolsa americana está fechada. Guardei a ordem: <b>comprar {money(amount)} de {sym}</b> "
                    "assim que abrir (14:30), ao preço desse momento.\n"
                    "Atenção: os primeiros minutos da sessão são os mais agitados.\n"
                    "Para desistir: /cancelar")
    if cmd == "stop":
        pos_all = state["paper"]["positions"]
        if not args:
            if not pos_all:
                return "Não tens posições abertas."
            return "🛑 <b>Os teus stops</b>\n" + "\n".join(
                f"• {s}: {stop_line(s, p, current_price(s)[0])}" for s, p in pos_all.items())
        sym = args[0].upper()
        pos = pos_all.get(sym)
        if not pos:
            return f"Não tens {sym} na carteira."
        if len(args) < 2:
            return f"Usa assim: /stop {sym} PREÇO  (ou /stop {sym} 0 para tirar o stop)"
        new = parse_amount(args[1].replace(" ", ""))
        price = current_price(sym)[0]
        if new and new >= price:
            return f"O stop tem de ficar abaixo do preço atual ({price_fmt(price)})."
        pos["stop"] = new or None
        if not new:
            return f"⚠️ Tiraste o stop do {sym}. A posição fica sem proteção."
        return "✅ " + stop_line(sym, pos, price)
    if cmd in ("lentas", "lenta"):
        out = slow_report(state) or ["As contas lentas ainda não começaram."]
        for key, label in SLOW_ACCTS.items():
            a = state["paper"].get("slow", {}).get(key)
            if a and a["positions"]:
                out.append(f"\n{label}:\n" + ", ".join(sorted(a["positions"])))
        out.append("\n<i>Tendência: decide uma vez por dia (00:10 UTC). Momentum: revê no 1.º dia útil de cada mês. "
                   "Resultados: procura surpresas todos os dias úteis às 15:00. "
                   "O que interessa é ganhar mais do que a referência ao lado, durante meses.</i>")
        return "\n".join(out)
    if cmd == "cfd":
        c = cfd_acct(state)
        prices = {}
        for sym in c["positions"]:
            try:
                prices[sym] = current_price(sym)[0]
            except Exception:
                pass
        val = cfd_value(state, prices)
        lines = [f"📈 <b>Conta CFD simulada</b> (só para comparar; copia o modo automático)",
                 f"Valor: <b>{money(val)}</b> ({pct_str(pct(val, CFD_START))}) · livre {money(c['cash'])}",
                 f"Alavancagem: ×{CFD_LEV['stock']} ações, ×{CFD_LEV['crypto']} cripto (máximos legais na UE). "
                 f"Custos: spread {num(CFD_SPREAD['stock'] * 100, 1)}% ações / {num(CFD_SPREAD['crypto'] * 100, 0)}% cripto, "
                 "financiamento por noite. Fecho forçado ao perder 50% da margem."]
        for sym, cp in c["positions"].items():
            if sym in prices:
                pnl, m = cfd_pnl(cp, prices[sym])
                lines.append(f"• {sym}: margem {money(m)} × {cp['lev']} → {money(pnl)} ({pct_str(pnl / m * 100)})")
        for t in c["trades"][-5:]:
            lines.append(f"  {t['t'][5:16].replace('T', ' ')} {t['sym']} {money(t['pnl'])}"
                         + (" (forçado)" if t.get("forced") else ""))
        return "\n".join(lines + ["<i>Na vida real, ~70–85% das contas de CFD de pequenos investidores perdem dinheiro.</i>"])
    if cmd == "auto":
        a = auto_state(state)
        if args and args[0].lower() in ("on", "ligar", "sim"):
            a["on"] = True
        elif args and args[0].lower() in ("off", "desligar", "nao", "não"):
            a["on"] = False
        open_auto = [s for s, x in state["paper"]["positions"].items() if x.get("auto")]
        return (f"🤖 Modo automático: <b>{'ligado' if a['on'] else 'desligado'}</b>\n"
                f"1) <b>Aceleração</b>: compra até {money(AUTO_AMOUNT)} quando uma ação acelera {num(AUTO_ACCEL_PCT, 0)}% "
                "ou mais em pouco tempo (entre 14:45 e 20:30; cripto não, desde 18/12: o custo de 1,6% por ida e volta não deixa).\n"
                f"2) <b>Gap de resultados</b>: às 14:31 compra até {GAP_TRADE_N} ações que saltaram ≥ {num(GAP_TRADE_PCT, 0)}% "
                f"antes da abertura por causa de resultados (stop {num(GAP_TRADE_STOP * 100, 0)}%).\n"
                f"Máx. {AUTO_MAX_OPEN} abertas e {AUTO_MAX_DAY} por dia. Saldo livre: {money(auto_free_cash(state))}\n"
                f"Stop inicial −{num(AUTO_STOP * 100, 0)}%, sobe atrás do preço; vende tudo a +{num(AUTO_TAKE_ALL, 0)}%; "
                "ações fecham às 20:50.\n"
                f"Maré: não compra ações se o futuro do Nasdaq estiver a {pct_str(AUTO_FUT_BLOCK['stock'])} ou pior "
                f"(cripto: {pct_str(AUTO_FUT_BLOCK['crypto'])}); abaixo de {pct_str(AUTO_FUT_TIGHT)} aperta os stops para "
                f"{num(AUTO_TRAIL_TIGHT * 100, 0)}%. Agora: {pct_str(nasdaq_fut()) if nasdaq_fut() is not None else 'sem dados'}\n"
                f"Hoje: {a['n']} compras. Abertas: {', '.join(open_auto) or 'nenhuma'}\n"
                + ("Desligar: /auto off" if a["on"] else "Ligar: /auto on")
                + "\n<i>Só na carteira de teste.</i>")
    if cmd == "cancelar":
        q = state.get("queued") or []
        if not q:
            return "Não tens ordens à espera."
        state["queued"] = []
        return "❌ Ordens canceladas: " + ", ".join(f"{o['sym']} {money(o['amount'])}" for o in q)
    if cmd in ("vender", "venda", "sell"):
        if not args:
            return "Usa assim: /vender BTC  (ou /vender BTC 10)"
        amount = None if len(args) < 2 or args[1].lower() == "tudo" else parse_amount(args[1])
        return do_trade(state, "s", args[0].upper(), amount, at)
    if cmd in ("opiniao", "opinião"):
        if not args:
            return "Escolhe um ativo:", opinion_keyboard(list(CRYPTO) + list(STOCKS))
        text = opinion(state, args[0])
        return text, opinion_buttons(text, args[0].upper())
    if cmd == "claude":
        question = " ".join(args) or "Análise geral: o que farias agora com a carteira de teste?"
        syms = [w.strip("?.,!").upper() for w in args
                if w.strip("?.,!").upper() in CRYPTO or w.strip("?.,!").upper() in STOCKS]
        return request_claude(state, question, syms)
    if cmd == "carteira":
        return carteira(state)
    if cmd in ("historico", "histórico"):
        return historico(state)
    if cmd in ("relatorio", "relatório"):
        return relatorio(state)
    if cmd in ("precos", "preços"):
        snaps, _ = collect()
        return "💹 <b>Preços agora</b>\n" + "\n".join(line(s) for s in snaps)
    if cmd == "reiniciar":
        if args and args[0].lower() == "sim":
            state["paper"] = new_paper()
            return f"🔄 Nova semana de teste iniciada com {money(START_CASH)}."
        return "Isto apaga a carteira de teste. Para confirmar: /reiniciar sim"
    return "Não percebi. Escreve /ajuda para ver os comandos."


def process_commands(state, long_poll=0):
    if not TOKEN:
        return
    res = tg("getUpdates", offset=state.get("tg_offset", 0), timeout=long_poll,
             allowed_updates=["message", "callback_query"])
    for u in res.get("result", []):
        state["tg_offset"] = u["update_id"] + 1
        cq = u.get("callback_query")
        if cq:  # carregaste num botão
            try:
                tg("answerCallbackQuery", callback_query_id=cq["id"], text="A analisar…")
            except Exception:
                pass  # se o bot demorou, o Telegram já não aceita a resposta — não faz mal
            chat = str((cq.get("message") or {}).get("chat", {}).get("id", ""))
            data = cq.get("data", "")
            if CHAT_ID and chat == CHAT_ID:
                sym = data[3:]
                try:
                    if data.startswith("op:"):
                        text = opinion(state, sym)
                        send(text, buttons=opinion_buttons(text, sym))
                    elif data.startswith("cl:"):
                        send(request_claude(state, f"Devo comprar {sym} agora? Dá-me a tua leitura.", [sym]))
                    elif data.startswith("tr:"):
                        send_reply(run_trade_callback(state, data))
                    elif data == "undo":
                        send(undo_trade(state))
                except Exception as e:
                    send(f"⚠️ Não consegui analisar: {html.escape(str(e))}")
            continue
        msg = u.get("message") or {}
        if "text" not in msg:
            continue
        chat = str(msg["chat"]["id"])
        if not CHAT_ID:
            send(f"Olá! O teu TELEGRAM_CHAT_ID é: <code>{chat}</code>\n"
                 "Guarda-o nos Secrets do GitHub para ativar o bot.", chat)
            continue
        if chat != CHAT_ID:
            continue  # ignora mensagens de outras pessoas
        try:
            reply = handle(state, msg["text"], msg.get("date"))
        except Exception as e:
            reply = f"⚠️ Não consegui fazer isso: {html.escape(str(e))}"
        send_reply(reply)


# ----------------------------------------------------------------------------
# Alertas e resumo
# ----------------------------------------------------------------------------
def line(s):
    rng = pct(s["hi"], s["lo"])
    vol = f" | vol {num(s['vol'], 1)}x" if s.get("vol") else ""
    closed = "" if s["open"] else " (fechado)"
    return (f"• <b>{s['sym']}</b> {price_fmt(s['price'], s['ccy'])} {pct_str(s['ch24h'])}"
            f" | amplitude {pct_str(rng).lstrip('+')}{vol}{closed}")


def check_alerts(state, snaps):
    now = int(time.time())
    msgs, alerted = [], []
    for s in snaps:
        if not s["open"]:
            continue
        n_before = len(msgs)
        a = state["alerts"].setdefault(s["sym"], {})
        sym, price = s["sym"], price_fmt(s["price"], s["ccy"])
        if s["ch1h"] is not None and abs(s["ch1h"]) >= MOVE_PCT and now - a.get("move", 0) >= MOVE_COOLDOWN:
            verb = "subiu" if s["ch1h"] > 0 else "caiu"
            msgs.append(f"⚡ <b>{sym}</b> {verb} {pct_str(abs(s['ch1h'])).lstrip('+')} na última hora → {price}")
            a["move"] = now
        if s["vol"] and s["vol"] >= VOL_RATIO_ALERT and now - a.get("vol", 0) >= VOL_COOLDOWN:
            msgs.append(f"📊 <b>{sym}</b> está {num(s['vol'], 1)}x mais volátil do que o normal ({price})")
            a["vol"] = now
        if s["prev_hi"] and s["price"] > s["prev_hi"] and now - a.get("brk_up", 0) >= BREAKOUT_COOLDOWN:
            msgs.append(f"🎯 Sinal de estudo: <b>{sym}</b> rompeu o máximo das últimas 24h ({price})")
            a["brk_up"] = now
        if s["prev_lo"] and s["price"] < s["prev_lo"] and now - a.get("brk_dn", 0) >= BREAKOUT_COOLDOWN:
            msgs.append(f"🎯 Sinal de estudo: <b>{sym}</b> rompeu o mínimo das últimas 24h ({price})")
            a["brk_dn"] = now
        if len(msgs) > n_before:
            alerted.append(sym)
    if msgs:
        send("\n".join(msgs) + "\n\n<i>Queres a minha leitura? Carrega no botão.</i>",
             buttons=opinion_keyboard(alerted))


def summary(state, snaps, errors):
    t = now_local()
    crypto = [s for s in snaps if s["kind"] == "crypto"]
    stocks = [s for s in snaps if s["kind"] == "stock"]
    hot = sorted(snaps, key=lambda s: (s["vol"] or 0) * (pct(s["hi"], s["lo"]) or 0), reverse=True)[:3]
    total, _ = portfolio_value(state)
    state["day_start"] = {"date": t.date().isoformat(), "equity": total}
    out = [f"☀️ <b>Resumo das {SUMMARY_HOUR}h</b> — {WEEKDAYS[t.weekday()]} {t:%d/%m}", ""]
    if crypto:
        out += ["<b>Cripto</b> (últimas 24h)"] + [line(s) for s in crypto] + [""]
    if stocks:
        out += ["<b>Ações</b> (último dia de bolsa)"] + [line(s) for s in stocks] + [""]
    al = asia_line(asia_snapshot())
    if al:
        out += [al, "<i>Como isto pode mexer com os teus ativos: na análise do Claude, a seguir.</i>", ""]
    fl = futures_line(futures_snapshot())
    if fl:
        out += [fl, ""]
    if now_local().weekday() < 5:
        el = earnings_line(now_local().date())
        if el:
            out += [el, ""]
    sm, cm = stock_movers(), crypto_movers()
    if sm or cm:
        out.append("📡 <b>Radar: fora da tua lista</b>")
        if sm:
            ups = [m for m in sm if m["chg"] > 0][:3]
            downs = [m for m in sm if m["chg"] < 0][:2]
            out.append("Ações (último dia): " + " · ".join(f"{m['sym']} {pct_str(m['chg'])}" for m in ups + downs))
        if cm:
            out.append("Cripto (desde a meia-noite): " + " · ".join(f"{m['sym']} {pct_str(m['chg'])}" for m in cm[:4]))
        out.append("")
    if hot:
        out.append("🔥 Mais agitados: " + ", ".join(s["sym"] for s in hot))
    out.append(f"💼 Carteira de teste: {money(total)} ({pct_str(pct(total, START_CASH))}) "
               f"— dia {min(test_day(state), TEST_DAYS)} de {TEST_DAYS}")
    if errors:
        out.append("⚠️ Sem dados: " + ", ".join(e.split(":")[0] for e in errors))
    out += ["", "<i>vol = volatilidade das últimas horas face ao normal do mês. "
                "Amplitude = distância entre máximo e mínimo.</i>",
            "", "👇 <b>Devo comprar?</b> Carrega num ativo para a minha leitura."]
    send("\n".join(out), buttons=opinion_keyboard([s["sym"] for s in snaps]))


def market_pass(state, force_summary=False):
    global LAST_SNAPS
    snaps, errors = collect()
    LAST_SNAPS = snaps
    for e in errors:
        print("Erro de dados:", e)
    run_queued_orders(state, snaps)
    check_stops(state, snaps)
    check_alerts(state, snaps)
    t = now_local()
    today = t.date().isoformat()
    if force_summary or (t.hour >= SUMMARY_HOUR and state.get("last_summary") != today):
        summary(state, snaps, errors)
        state["last_summary"] = today
    check_claude_slots(state)
    check_wake_events(state, snaps)
    try:
        check_radar(state, snaps)
    except Exception as e:
        print("Radar falhou:", e)
    try:
        check_extended_hours(state)
    except Exception as e:
        print("Pré-abertura/pós-fecho falhou:", e)
    try:
        check_gap_trades(state)
    except Exception as e:
        print("Gap de resultados falhou:", e)
    try:
        check_trend(state)
    except Exception as e:
        print("Tendência cripto falhou:", e)
    try:
        check_momentum(state, snaps)
    except Exception as e:
        print("Momentum falhou:", e)
    try:
        check_pead(state, snaps)
    except Exception as e:
        print("Surpresas de resultados falhou:", e)
    try:
        check_scoreboard(state)
    except Exception as e:
        print("Placar falhou:", e)
    if test_day(state) > TEST_DAYS and not state["paper"].get("final_sent"):
        send(relatorio(state, final=True))
        state["paper"]["final_sent"] = True


# ----------------------------------------------------------------------------
# Acordar o Claude
# ----------------------------------------------------------------------------
def wakes_today(state, kind):
    today = now_local().date()
    done = sum(1 for w in state["wakes"]
               if w["kind"] == kind and datetime.fromtimestamp(w["ts"], TZ).date() == today)
    return done + sum(1 for w in state["pending_wake"] if w["kind"] == kind)


def queue_wake(state, kind, reasons, question=None, syms=()):
    state["pending_wake"].append({"ts": int(time.time()), "kind": kind, "reasons": reasons,
                                  "question": question, "syms": list(syms)})


def request_claude(state, question, syms):
    if wakes_today(state, "pedido") >= MAX_USER_WAKES:
        return (f"Já usaste os {MAX_USER_WAKES} pedidos ao Claude de hoje (é para proteger o "
                "limite do teu plano). Usa /opiniao para a leitura automática.")
    queue_wake(state, "pedido", ["Pedido do utilizador"], question, syms)
    return "🧠 Pedido registado. O Claude responde nos próximos minutos."


def check_claude_slots(state):
    t = now_local()
    today = t.date().isoformat()
    for hhmm, label in CLAUDE_SLOTS:
        h, m = map(int, hhmm.split(":"))
        start = t.replace(hour=h, minute=m, second=0, microsecond=0)
        if start <= t < start + timedelta(hours=2) and state["slots_done"].get(hhmm) != today:
            state["slots_done"][hhmm] = today
            queue_wake(state, "agendado", [label])


def check_wake_events(state, snaps):
    now = int(time.time())
    reasons, syms = [], []

    def mark(key):
        if now - state["marks"].get(key, 0) < WAKE_MARK_COOLDOWN:
            return False
        state["marks"][key] = now
        return True

    for s in snaps:
        if not s["open"]:
            continue
        sym, k = s["sym"], s["kind"]
        if s["ch1h"] is not None and abs(s["ch1h"]) >= WAKE_MOVE_PCT[k] and mark(f"{sym}:1h"):
            reasons.append(f"{sym} mexeu {pct_str(s['ch1h'])} numa hora")
            syms.append(sym)
        if s["ch24h"] is not None and abs(s["ch24h"]) >= WAKE_DAY_PCT[k] and mark(f"{sym}:24h"):
            reasons.append(f"{sym} mexeu {pct_str(s['ch24h'])} em 24h")
            syms.append(sym)
        if s["vol"] and s["vol"] >= WAKE_VOL_RATIO and mark(f"{sym}:vol"):
            reasons.append(f"{sym} está {num(s['vol'], 1)}x mais volátil do que o normal")
            syms.append(sym)

    ds = state.get("day_start") or {}
    if state["paper"]["positions"] and ds.get("date") == now_local().date().isoformat():
        total, _ = portfolio_value(state)
        dd = pct(total, ds["equity"])
        if dd is not None and dd <= -WAKE_DRAWDOWN_PCT and mark("carteira:dd"):
            reasons.append(f"A carteira de teste caiu {pct_str(dd)} hoje")
            syms += list(state["paper"]["positions"])

    queue_event(state, reasons, syms)


def run_queued_orders(state, snaps):
    """Executa as ordens de ações guardadas quando a bolsa abre."""
    queued = state.get("queued") or []
    if not queued or not any(s["open"] for s in snaps if s["kind"] == "stock"):
        return
    state["queued"] = []
    for q in queued:
        try:
            reply = do_trade(state, q["side"], q["sym"], q["amount"])
            if isinstance(reply, tuple):
                send("⏰ <b>Ordem guardada executada na abertura</b>\n\n" + reply[0], buttons=reply[1])
            else:
                send("⏰ Ordem guardada não executada: " + reply)
        except Exception as e:
            send(f"⚠️ Não consegui executar a ordem guardada de {q['sym']}: {html.escape(str(e))}")


def check_radar(state, snaps):
    """Alerta quando algo FORA da tua lista dá um salto grande."""
    now = time.time()
    today = now_local().date().isoformat()
    marks = state.setdefault("radar_marks", {})
    for k in [k for k, v in marks.items() if not isinstance(v, dict) or v.get("d") != today]:
        del marks[k]
    msgs, syms, wake, wake_syms = [], [], [], []

    def accel(hist, key, value, is_price):
        """Quanto mexeu nos últimos 30 min (em pontos de % ou em % do preço)."""
        h = hist.setdefault(key, deque())
        h.append((now, value))
        while h and now - h[0][0] > RADAR_ACCEL_WINDOW:
            h.popleft()
        if len(h) < 2:
            return 0.0
        if is_price:
            lo, hi = min(v for _, v in h), max(v for _, v in h)
            up, down = pct(value, lo) or 0, pct(value, hi) or 0
        else:
            up = value - min(v for _, v in h)
            down = value - max(v for _, v in h)
        return up if abs(up) >= abs(down) else down

    def level_of(chg, first):
        return max([l for l in RADAR_LEVELS if l >= first and abs(chg) >= l] or [0])

    def consider(m, label, first, acc, extra):
        mk = marks.setdefault(m["sym"], {"d": today, "lvl": 0, "acc": 0})
        lvl = level_of(m["chg"], first)
        why = None
        if lvl > mk["lvl"]:
            why = "novo no radar" if mk["lvl"] == 0 else f"passou os {lvl}%"
            mk["lvl"] = lvl
        if abs(acc) >= RADAR_ACCEL_PCT and now - mk["acc"] > 2 * RADAR_ACCEL_WINDOW:
            mk["acc"] = now
            why = (why + " · " if why else "") + f"⚡ {pct_str(acc)} nos últimos 30 min"
        if why is None:
            return False
        arrow = "🚀" if (acc if abs(acc) >= RADAR_ACCEL_PCT else m["chg"]) > 0 else "💥"
        msgs.append(f"{arrow} <b>{m['sym']}</b> {label} {pct_str(m['chg'])} · {why}\n      {extra}")
        syms.append(m["sym"])
        return True

    for s in snaps:  # a tua lista também conta
        if s.get("open") and s.get("ch1h") is not None:
            auto_try_buy(state, s["sym"], s["kind"], s.get("ch24h"), s["ch1h"],
                         f"{s['sym']} subiu {pct_str(s['ch1h'])} na última hora")
    us_open = any(s["open"] for s in snaps if s["kind"] == "stock")
    if us_open:
        n = 0
        for m in stock_movers():
            acc = accel(RADAR_HIST, m["sym"], m["chg"], False)
            auto_try_buy(state, m["sym"], "stock", m["chg"], acc,
                         f"{m['sym']} ({html.escape(m['name'])}) acelerou {pct_str(acc)} em 30 min (hoje {pct_str(m['chg'])})")
            if n >= 5:
                continue
            if consider(m, f"({html.escape(m['name'])}) hoje", RADAR_STOCK_PCT, acc,
                        f"→ {price_fmt(m['price'], '$')} · {cap_str(m['cap'])}"):
                n += 1
                if abs(m["chg"]) >= RADAR_WAKE_PCT and m["cap"] >= RADAR_WAKE_CAP:
                    wake.append(f"Radar: {m['sym']} ({m['name']}, {cap_str(m['cap'])}) mexeu {pct_str(m['chg'])} hoje")
                    wake_syms.append(m["sym"])
    n = 0
    for m in crypto_movers():
        acc = accel(CRYPTO_HIST, m["sym"], m["price"], True)
        auto_try_buy(state, m["sym"], "crypto", m["chg"], acc,
                     f"{m['sym']} (cripto) acelerou {pct_str(acc)} em 30 min")
        if n >= 3:
            continue
        if consider(m, "(cripto) desde a meia-noite", RADAR_CRYPTO_PCT, acc,
                    f"→ {price_fmt(m['price'])} · {num(m['vol_eur'] / 1e6, 1)} M€ negociados em 24h"):
            n += 1
    if msgs:
        send("📡 <b>Radar: fora da tua lista</b>\n" + "\n".join(msgs)
             + "\n\n<i>Saltos destes muitas vezes já aconteceram quando os vês. Perceber o porquê "
               "vale mais do que correr atrás. Carrega para a leitura automática:</i>",
             buttons=opinion_keyboard(syms))
    if wake:
        queue_event(state, wake, wake_syms)


def queue_event(state, reasons, syms):
    if not reasons:
        return
    now = int(time.time())
    last_event = max([w["ts"] for w in state["wakes"] + state["pending_wake"]
                      if w["kind"] == "evento"] or [0])
    if wakes_today(state, "evento") >= MAX_EVENT_WAKES or now - last_event < EVENT_WAKE_GAP:
        print("Evento importante, mas o limite de despertares foi atingido:", reasons)
        return
    queue_wake(state, "evento", reasons, syms=dict.fromkeys(syms))


def build_context(state, pending):
    snaps, errors = collect()
    p = state["paper"]
    total, _ = portfolio_value(state)
    hot = sorted(snaps, key=lambda s: (s["vol"] or 0) * (pct(s["hi"], s["lo"]) or 0), reverse=True)[:3]
    focus = list(dict.fromkeys([s for w in pending for s in w["syms"]] + list(p["positions"])
                               + [s["sym"] for s in hot]))[:6]
    rules = {}
    for sym in focus:
        try:
            rules[sym] = opinion(state, sym, log=False, news_on=False)
        except Exception as e:
            rules[sym] = f"erro: {e}"
    sells, wins, losses, fees = stats(state)
    return {
        "agora_lisboa": now_local().strftime("%A %d/%m/%Y %H:%M"),
        "tipo": sorted({w["kind"] for w in pending}),
        "motivos": [r for w in pending for r in w["reasons"]],
        "perguntas_do_utilizador": [w["question"] for w in pending if w.get("question")],
        "ativos_em_foco": focus,
        "mercado": [{k: (round(v, 4) if isinstance(v, float) else v) for k, v in s.items()
                     if k not in ("prev_hi", "prev_lo")} for s in snaps],
        "dados_em_falta": errors,
        "sentimento": {"cripto": sentiment("crypto"), "acoes": sentiment("stock")},
        "asia_ultima_sessao": asia_snapshot(),
        "futuros_eua": futures_snapshot(),
        "radar_fora_da_lista": {"acoes_eua": stock_movers()[:8], "cripto_kraken_eur": crypto_movers()[:6]},
        "resultados_empresas": {"ontem_depois_do_fecho": [e for e in earnings(prev_business_day(now_local().date()))
                                                          if e["quando"] == "depois"][:10],
                                "hoje": earnings(now_local().date())[:15]},
        "pre_abertura_hoje": (state.get("premarket") or {}).get("saltos")
                             if (state.get("premarket") or {}).get("dia") == now_local().date().isoformat() else None,
        "noticias_china_24h": headlines("China bolsa economia") + headlines("China stocks Hang Seng"),
        "regras_automaticas": rules,
        "carteira_teste": {
            "capital_inicial": START_CASH, "valor_total": round(total, 2),
            "saldo_livre": round(p["cash"], 2),
            "dia_do_teste": f"{min(test_day(state), TEST_DAYS)} de {TEST_DAYS}",
            "posicoes": {k: {"quantidade": v["qty"], "custo_eur": round(v["cost"], 2), "stop": v.get("stop"), "automatica": bool(v.get("auto"))}
                         for k, v in p["positions"].items()},
            "ultimos_trades": p["trades"][-10:],
            "trades_fechados": len(sells), "ganhos": len(wins), "perdas": len(losses),
            "comissoes_pagas": round(fees, 2),
        },
        "analises_anteriores": state["claude_log"][-2:],
    }


def start_claude(state):
    """Prepara uma análise (contexto + prompt). Devolve o 'trabalho' ou None."""
    pending = state["pending_wake"]
    if not pending:
        return None
    exe = shutil.which("claude")
    if not exe:
        # No GitHub Actions o Claude só é instalado quando é preciso: deixamos um sinal.
        open(WAKE_FLAG, "w").close()
        print("Há uma análise pendente; à espera do Claude.")
        return None
    with open(PROMPT_FILE, encoding="utf-8") as f:
        prompt = f.read()
    ctx = build_context(state, pending)
    prompt += "\n\n## Contexto\n```json\n" + json.dumps(ctx, ensure_ascii=False, indent=1, default=str) + "\n```\n"
    kinds = {w["kind"] for w in pending}
    title = ("🧠 Resposta do Claude" if kinds == {"pedido"} else
             "🧠 Análise do Claude — " + pending[0]["reasons"][0] if kinds == {"agendado"} else
             "🚨 Momento importante — análise do Claude")
    now = int(time.time())
    state["wakes"] += [{"ts": now, "kind": k} for k in kinds]
    state["wakes"] = [w for w in state["wakes"] if now - w["ts"] < 3 * 86400]
    state["pending_wake"] = []
    if os.path.exists(WAKE_FLAG):
        os.remove(WAKE_FLAG)
    return {"exe": exe, "prompt": prompt, "ctx": ctx, "title": title}


def run_claude(job):
    """Corre o Claude (pode demorar 30–90 s). Não mexe no estado: pode correr noutra thread."""
    try:
        r = subprocess.run([job["exe"], "-p", "--allowedTools", "WebSearch", "WebFetch"], input=job["prompt"],
                           capture_output=True, text=True, encoding="utf-8",
                           timeout=CLAUDE_TIMEOUT, cwd=HERE)
        text = (r.stdout or "").strip()
        if r.returncode == 0 and text:
            return text
        print("Claude falhou:", r.returncode)
        print("stdout:", (r.stdout or "")[-500:])
        print("stderr:", (r.stderr or "")[-500:])
    except Exception as e:
        print("Claude falhou:", e)
    return None


def wake_claude(state):
    job = start_claude(state)
    if job:
        finish_claude(state, job, run_claude(job))


def finish_claude(state, job, text):
    title, ctx = job["title"], job["ctx"]
    ok = bool(text)
    if ok:
        orders = [o for o in orders_in_text(text)
                  if o[0] == "b" or o[1] in state["paper"]["positions"]]
        send_plain(f"{title}\n\n{text}" + ("\n\n👇 Um toque executa a ordem (dá para anular)." if orders else ""),
                   buttons=trade_buttons(orders))
        state["claude_log"].append({"quando": now_local().isoformat(timespec="minutes"),
                                    "motivos": ctx["motivos"], "texto": text[:2500]})
        del state["claude_log"][:-5]
    else:
        send_plain("⚠️ Tentei acordar o Claude mas não consegui (limite do plano atingido ou "
                   "CLAUDE_CODE_OAUTH_TOKEN em falta). Os alertas automáticos continuam a funcionar.")


def push_state():
    """No servidor: envia o state.json para o GitHub (para o painel do Brave)."""
    def git(*a):
        return subprocess.run(["git", *a], cwd=HERE, capture_output=True, text=True, timeout=60)
    git("add", "state.json")
    if git("diff", "--cached", "--quiet").returncode == 0:
        return
    git("commit", "-q", "-m", "estado do bot")
    git("pull", "-q", "--rebase", "origin", "main")
    r = git("push", "-q", "origin", "main")
    if r.returncode != 0:
        print("push do estado falhou:", r.stderr[-300:])


# ----------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--loop", action="store_true", help="corre continuamente (no teu PC)")
    ap.add_argument("--resumo", action="store_true", help="envia o resumo agora")
    ap.add_argument("--acordar", action="store_true", help="só corre a análise do Claude pendente")
    ap.add_argument("--claude", metavar="PERGUNTA", help="acorda o Claude já com esta pergunta (teste)")
    ap.add_argument("--ordem", metavar="COMANDOS", help="executa comandos, separados por ';' (ex.: '/comprar BTC 50')")
    args = ap.parse_args()

    if os.environ.get("GITHUB_ACTIONS") and not TOKEN:
        print("TELEGRAM_TOKEN ainda não configurado nos Secrets — nada a fazer.")
        return

    if TOKEN and not CHAT_ID:
        print("TELEGRAM_CHAT_ID em falta: só respondo com o chat id a quem enviar /start.")
        me = tg("getMe")
        print("Telegram getMe:", me.get("ok"), me.get("result", {}).get("username"), me.get("description", ""))
        upd = tg("getUpdates", timeout=0)
        print("Mensagens por ler:", len(upd.get("result", [])), upd.get("description", ""))
        process_commands({"tg_offset": 0})
        return

    state = load_state()
    if args.claude:
        queue_wake(state, "pedido", ["Teste manual"], args.claude)
        wake_claude(state)
        save_state(state)
        return
    if args.acordar:
        wake_claude(state)
        save_state(state)
        return
    if args.ordem:
        for cmd in filter(None, (c.strip() for c in args.ordem.split(";"))):
            try:
                send_reply(handle(state, cmd, None))
            except Exception as e:
                send(f"⚠️ Não consegui fazer «{html.escape(cmd)}»: {html.escape(str(e))}")
    if not args.loop:
        process_commands(state)
        market_pass(state, force_summary=args.resumo)
        wake_claude(state)
        save_state(state)
        return

    # --- Modo sempre ligado (servidor) ---
    import signal
    from concurrent.futures import ThreadPoolExecutor

    def stop_now(*_):
        raise SystemExit
    signal.signal(signal.SIGTERM, stop_now)  # o systemd para o bot com SIGTERM: guardamos o estado antes

    pool = ThreadPoolExecutor(max_workers=1)
    claude_job = claude_future = None
    last_market = last_stops = last_push = 0
    snaps = []
    push = os.environ.get("PUSH_STATE") == "1"
    print("A correr em modo contínuo. Ctrl+C para parar.", flush=True)
    while True:
        try:
            now = time.time()
            if now - last_market >= MARKET_EVERY:
                last_market = last_stops = now
                market_pass(state, force_summary=args.resumo)
                args.resumo = False
                snaps = LAST_SNAPS
            elif now - last_stops >= STOPS_EVERY and state["paper"]["positions"]:
                last_stops = now
                check_stops(state, snaps)
            process_commands(state, long_poll=10 if TOKEN else 0)
            # Análises do Claude numa thread à parte: os comandos continuam a responder na hora
            if claude_future is None and state["pending_wake"]:
                claude_job = start_claude(state)
                if claude_job:
                    claude_future = pool.submit(run_claude, claude_job)
            if claude_future is not None and claude_future.done():
                finish_claude(state, claude_job, claude_future.result())
                claude_job = claude_future = None
            save_state(state)
            if push and now - last_push >= 300:
                last_push = now
                push_state()
            if not TOKEN:
                time.sleep(30)
        except (KeyboardInterrupt, SystemExit):
            save_state(state)
            if push:
                push_state()
            print("Parado; estado guardado.", flush=True)
            break
        except Exception as e:
            print("Erro:", e, flush=True)
            time.sleep(10)


if __name__ == "__main__":
    main()
