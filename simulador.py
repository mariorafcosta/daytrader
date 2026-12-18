#!/usr/bin/env python3
"""Simulador do passado: testa as estratégias automáticas nos últimos ~60 dias de bolsa
americana, com velas de 5 minutos do Yahoo (e de 1 minuto nos últimos ~30 dias).

Estratégias:
  acel      a aceleração do bot, com as mesmas regras (radar, limites, stops, fecho 15:50 ET)
  acel+vol  igual, mas só compra se o volume do dia já for >= 2x o normal àquela hora
  rapida    mesmas entradas da acel; sai a +5 %, a -3 %, ao fim de 2 h ou ao fecho
  orb       "Stocks in Play" (Zarattini, Barbon e Aziz, 2024): as 20 ações com volume mais
            anormal nos primeiros 5 min; compra quando passa o máximo desses 5 min (ou vende
            a descoberto quando passa o mínimo, se a vela foi de queda); stop a 10 % do ATR;
            fecha ao fim do dia.

Uso:
  python simulador.py             descarrega o que faltar (1.ª vez: ~5-10 min) e mostra o relatório
  python simulador.py --offline   só usa os dados já guardados em simulador_cache/

Cada vez que corre junta os dados novos aos antigos, por isso o histórico vai crescendo.
"""

import argparse
import bisect
import gzip
import heapq
import json
import math
import os
import statistics
import sys
import time
from array import array
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta

import requests

import bot

ET = bot.NY if hasattr(bot, "NY") else __import__("zoneinfo").ZoneInfo("America/New_York")
HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, "simulador_cache")
HTTP = requests.Session()
HTTP.headers["User-Agent"] = "Mozilla/5.0"

NSLOT = 78                      # velas de 5 min entre as 9:30 e as 16:00 (hora de Nova Iorque)
MIN_CAP = 3e8                   # universo: empresas com >= 300 milhões $ e preço >= 5 $
AMOUNT = bot.AUTO_AMOUNT        # 20 € por compra, como no bot
FEE = bot.FEE["stock"]          # 0,15 % por lado (câmbio), como no bot
ORB_N, ORB_STOP_ATR = 20, 0.10  # as 20 com volume mais anormal; stop a 10 % do ATR(14)
ORB_RISK, ORB_MAX_POS = 0.01 * 250, 4 * 250 / 20   # "como no artigo": 1 % de risco, até x4
LOOKBACK = 14


# ----------------------------------------------------------------------------- dados

def fetch_chart(sym, params):
    for attempt in range(4):
        try:
            r = HTTP.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}",
                         params=params, timeout=30)
            if r.status_code in (404, 400):
                return None
            if r.status_code == 429:
                time.sleep(5 * (attempt + 1))
                continue
            r.raise_for_status()
            res = (r.json()["chart"].get("result") or [None])[0]
            if not res or not res.get("timestamp"):
                return None
            q = res["indicators"]["quote"][0]
            return {"t": res["timestamp"], "o": q["open"], "h": q["high"], "l": q["low"],
                    "c": q["close"], "v": q["volume"]}
        except Exception:
            time.sleep(2 * (attempt + 1))
    return None


def load_gz(path):
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return json.load(f)


def save_gz(path, obj):
    tmp = path + ".tmp"
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        json.dump(obj, f, separators=(",", ":"))
    os.replace(tmp, path)


def merge(old, new):
    rows = {}
    for d in (old, new):
        if d:
            for i, t in enumerate(d["t"]):
                rows[t] = (d["o"][i], d["h"][i], d["l"][i], d["c"][i], d["v"][i])
    ts = sorted(rows)
    return {"t": ts, **{k: [rows[t][j] for t in ts] for j, k in enumerate("ohlcv")}}


def get_5m(sym, offline):
    path = os.path.join(CACHE, "5m", sym.replace("=", "_") + ".json.gz")
    old = load_gz(path) if os.path.exists(path) else None
    if offline or (old and time.time() - os.path.getmtime(path) < 12 * 3600):
        return old
    new = fetch_chart(sym, {"interval": "5m", "range": "60d"})
    if new is None:
        return old
    data = merge(old, new)
    save_gz(path, data)
    return data


def get_1m(sym, d, offline):
    path = os.path.join(CACHE, "1m", f"{sym}_{d}.json.gz")
    if os.path.exists(path):
        return load_gz(path)
    if offline:
        return None
    start = int(datetime.combine(date.fromisoformat(d), datetime.min.time(), ET)
                .replace(hour=9, minute=30).timestamp())
    data = fetch_chart(sym, {"interval": "1m", "period1": start, "period2": start + 390 * 60})
    if data:
        save_gz(path, data)
    return data


def universe(offline):
    path = os.path.join(CACHE, "universo.json")
    if os.path.exists(path) and (offline or time.time() - os.path.getmtime(path) < 86400):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    r = HTTP.get("https://api.nasdaq.com/api/screener/stocks",
                 params={"tableonly": "true", "download": "true"}, timeout=60)
    r.raise_for_status()
    caps = {}
    for x in r.json()["data"]["rows"]:
        sym = (x.get("symbol") or "").strip()
        if not sym or "^" in sym or " " in sym:
            continue
        try:
            cap = float(x.get("marketCap") or 0)
            price = float(str(x.get("lastsale") or "0").replace("$", "").replace(",", ""))
        except ValueError:
            continue
        if cap >= MIN_CAP and price >= 5:
            caps[sym.replace("/", "-")] = cap
    with open(path, "w", encoding="utf-8") as f:
        json.dump(caps, f)
    return caps


class Day:
    """Uma sessão de uma ação: velas de 5 min (o, h, l, c) e volume acumulado, por posição 0..77."""
    __slots__ = ("o", "h", "l", "c", "cv")

    def __init__(self, o, h, l, c, cv):
        self.o, self.h, self.l, self.c, self.cv = o, h, l, c, cv


def to_days(raw):
    if not raw:
        return {}
    per = {}
    for i, t in enumerate(raw["t"]):
        o, h, l, c = raw["o"][i], raw["h"][i], raw["l"][i], raw["c"][i]
        if None in (o, h, l, c) or o <= 0 or l <= 0:
            continue
        dt = datetime.fromtimestamp(t, ET)
        k = (dt.hour * 60 + dt.minute - 570) // 5
        if 0 <= k < NSLOT:
            per.setdefault(dt.date().isoformat(), {})[k] = (o, h, l, c, raw["v"][i] or 0)
    days = {}
    for d, bars in per.items():
        if 0 not in bars:  # sem negócio na abertura: fica de fora
            continue
        o, h, l, c, cv = (array("f", [0.0]) * NSLOT for _ in range(5))
        last, cum = None, 0.0
        for k in range(NSLOT):
            b = bars.get(k)
            if b:
                o[k], h[k], l[k], c[k] = b[0], b[1], b[2], b[3]
                cum += b[4]
                last = b[3]
            else:
                o[k] = h[k] = l[k] = c[k] = last
            cv[k] = cum
        days[d] = Day(o, h, l, c, cv)
    return days


def slot_end_ts(d, k):
    base = datetime.combine(date.fromisoformat(d), datetime.min.time(), ET).replace(hour=9, minute=30)
    return (base + timedelta(minutes=5 * (k + 1))).timestamp()


def load_all(offline):
    os.makedirs(os.path.join(CACHE, "5m"), exist_ok=True)
    os.makedirs(os.path.join(CACHE, "1m"), exist_ok=True)
    caps = universe(offline)
    watch = set(bot.STOCKS)
    syms = sorted(set(caps) | watch | {"SPY"})
    print(f"Universo: {len(syms)} ações/ETF. A carregar velas de 5 min…", flush=True)
    data, done = {}, [0]

    def one(s):
        raw = get_5m(s, offline)
        done[0] += 1
        if done[0] % 250 == 0:
            print(f"  {done[0]}/{len(syms)}", flush=True)
        return s, to_days(raw)

    with ThreadPoolExecutor(6) as ex:
        for s, days in ex.map(one, syms):
            if days:
                data[s] = days
    nq = get_5m("NQ=F", offline)
    return caps, watch, data, nq


# ----------------------------------------------------------------------------- calendário e Nasdaq

def calendar(data):
    spy = data["SPY"]
    cal = sorted(spy)
    close = {}
    for d in cal:
        dd = spy[d]
        last = 0
        for k in range(NSLOT):  # última vela com negócio (meio-dia em vésperas de feriado)
            if k == 0 or dd.cv[k] > dd.cv[k - 1]:
                last = k
        close[d] = last
    return cal, close


def nasdaq_by_slot(nq, cal):
    """Variação do futuro do Nasdaq (vs. fecho das 16:00 da véspera) no fim de cada vela."""
    if not nq:
        return {}
    pts = [(t + 300, c) for t, c in zip(nq["t"], nq["c"]) if c]
    ts = [p[0] for p in pts]

    def at(t):
        i = bisect.bisect_right(ts, t) - 1
        return pts[i][1] if i >= 0 else None

    out = {}
    for i in range(1, len(cal)):
        prev = datetime.combine(date.fromisoformat(cal[i - 1]), datetime.min.time(), ET).replace(hour=16)
        settle = at(prev.timestamp())
        if not settle:
            continue
        out[cal[i]] = {k: (at(slot_end_ts(cal[i], k)) / settle - 1) * 100 for k in range(NSLOT)}
    return out


# ----------------------------------------------------------------------------- operações

class Pos:
    def __init__(self, sym, d, k, entry, amount=AMOUNT, slip=0.0):
        self.sym, self.d, self.k = sym, d, k
        self.entry = entry * (1 + slip)
        self.amount, self.slip = amount, slip
        self.left, self.proceeds = 1.0, 0.0
        self.fees = amount * FEE
        self.peak = self.entry
        self.stop = self.entry * (1 - bot.AUTO_STOP)
        self.half = self.tight = False

    def sell(self, frac, px):
        px *= (1 - self.slip)
        value = self.amount * frac * px / self.entry
        self.proceeds += value
        self.fees += value * FEE
        self.left -= frac

    def result(self, strat):
        pnl = self.proceeds - self.amount - self.fees
        return {"strat": strat, "d": self.d, "sym": self.sym, "pnl": pnl, "ret": pnl / self.amount * 100}


def manage_acel(pos, dd, k, nqk, exit_k):
    """As regras do bot: stop 5 %, stop móvel 5 % (3 % se o Nasdaq cair 1,5 %), tudo a +2 % (antes: metade a +10 %)."""
    o, h, l, c = dd.o[k], dd.h[k], dd.l[k], dd.c[k]
    if nqk is not None and nqk <= bot.AUTO_FUT_TIGHT:
        pos.tight = True
    if l <= pos.stop:
        pos.sell(pos.left, min(pos.stop, o))
        return True
    pos.peak = max(pos.peak, h)
    pos.stop = max(pos.stop, pos.peak * (1 - (bot.AUTO_TRAIL_TIGHT if pos.tight else bot.AUTO_TRAIL)))
    alvo = pos.entry * (1 + getattr(bot, "AUTO_TAKE_ALL", 1e9) / 100)
    if h >= alvo:  # Vende tudo no alvo (o bot vê o preço de 10 em 10 min: pode vender um pouco acima ou abaixo)
        pos.sell(pos.left, max(o, alvo))
        return True
    target = pos.entry * (1 + bot.AUTO_TAKE_HALF / 100)
    if not pos.half and h >= target:
        pos.sell(0.5, max(o, target))
        pos.half = True
        pos.stop = max(pos.stop, pos.entry)
    if k >= exit_k:
        pos.sell(pos.left, c)
        return True
    return False


def relvol(data, sym, cal, di, k):
    """Volume acumulado até à vela k, a dividir pela média dos 14 dias anteriores à mesma hora."""
    days = data[sym]
    past = [days[cal[j]].cv[k] for j in range(max(0, di - LOOKBACK), di) if cal[j] in days]
    if len(past) < 5 or not sum(past):
        return None
    return days[cal[di]].cv[k] / (sum(past) / len(past))


def sim_acel(cal, close, data, caps, watch, nqs, start, vol_filter=False, slip=0.0):
    big = {s for s, cap in caps.items() if cap >= bot.RADAR_STOCK_MIN_CAP and s not in watch}
    trades, entries = [], []
    for di in range(start, len(cal)):
        d, pd = cal[di], cal[di - 1]
        cs = close[d]
        exit_k, last_k = cs - 2, cs - 7      # 10 min antes do fecho; não entra na última meia hora
        today = {}
        for s in big | watch:
            days = data.get(s)
            if days and d in days and pd in days:
                today[s] = (days[d], days[pd].c[close[pd]])
        nq = nqs.get(d, {})
        hist, bought, n, open_ = {}, set(), 0, {}
        for k in range(exit_k + 1):
            nqk = nq.get(k)
            for s in list(open_):
                if open_[s].k < k and manage_acel(open_[s], today[s][0], k, nqk, exit_k):
                    trades.append(open_.pop(s).result("acel"))
            # o radar do bot: 50 maiores subidas (> 3 %), 50 maiores descidas (< -2,5 %), 50 mais negociadas
            rows = []
            for s, (dd, pc) in today.items():
                if s in watch or dd.c[k] < 5:
                    continue
                rows.append(((dd.c[k] / pc - 1) * 100, dd.cv[k], s))
            members = {}
            for r in (heapq.nlargest(50, (r for r in rows if r[0] > 3)) +
                      heapq.nsmallest(50, (r for r in rows if r[0] < -2.5)) +
                      heapq.nlargest(50, rows, key=lambda r: r[1])):
                members[r[2]] = r[0]
            cands = []
            for s in sorted(watch & set(today)):   # a tua lista: subida na última hora
                dd, pc = today[s]
                if k >= 11:
                    cands.append((s, (dd.c[k] / pc - 1) * 100, (dd.c[k] / dd.c[k - 11] - 1) * 100))
            for s, chg in sorted(members.items(), key=lambda kv: -abs(kv[1])):
                h = hist.setdefault(s, deque())
                h.append((k, chg))
                while h and k - h[0][0] > 6:
                    h.popleft()
                if len(h) < 2:
                    acc = 0.0
                else:
                    up, down = chg - min(v for _, v in h), chg - max(v for _, v in h)
                    acc = up if abs(up) >= abs(down) else down
                cands.append((s, chg, acc))
            if not 2 <= k <= last_k:
                continue
            for s, chg, acc in cands:
                if acc < bot.AUTO_ACCEL_PCT or s in open_ or s in bought:
                    continue
                if n >= bot.AUTO_MAX_DAY or len(open_) >= bot.AUTO_MAX_OPEN or chg > bot.AUTO_MAX_CHG["stock"]:
                    continue
                if nqk is not None and nqk <= bot.AUTO_FUT_BLOCK["stock"]:
                    continue
                if vol_filter and (relvol(data, s, cal, di, k) or 0) < 2:
                    continue
                bought.add(s)
                n += 1
                open_[s] = Pos(s, d, k, today[s][0].c[k], slip=slip)
                entries.append((d, k, s, today[s][0].c[k]))
        for s in list(open_):  # segurança: nada fica aberto
            dd = today[s][0]
            open_[s].sell(open_[s].left, dd.c[exit_k])
            trades.append(open_.pop(s).result("acel"))
    return trades, entries


def sim_fast(entries, data, close, slip=0.0):
    """Conta rápida: mesmas entradas; sai a +5 %, -3 %, 2 h depois ou ao fecho."""
    out = []
    for d, k0, s, entry in entries:
        dd, exit_k = data[s][d], close[d] - 2
        e = entry * (1 + slip)
        px = None
        for k in range(k0 + 1, exit_k + 1):
            o, h, l, c = dd.o[k], dd.h[k], dd.l[k], dd.c[k]
            if l <= e * (1 - bot.FAST_SL / 100):            # pessimista: o stop conta primeiro
                px = min(e * (1 - bot.FAST_SL / 100), o)
            elif h >= e * (1 + bot.FAST_TP / 100):
                px = max(e * (1 + bot.FAST_TP / 100), o)
            elif k - k0 >= bot.FAST_MAX_H * 12 or k >= exit_k:
                px = c
            if px is not None:
                break
        px = (px if px is not None else dd.c[exit_k]) * (1 - slip)
        gross = AMOUNT * px / e
        pnl = gross - AMOUNT - (AMOUNT + gross) * FEE
        out.append({"strat": "rapida", "d": d, "sym": s, "pnl": pnl, "ret": pnl / AMOUNT * 100})
    return out


def daily_stats(data, cal, close):
    """Por ação e dia: máximo, mínimo, fecho, volume e volume da 1.ª vela de 5 min."""
    st = {}
    for s, days in data.items():
        st[s] = {}
        for d, dd in days.items():
            if d not in close:
                continue
            cs = close[d]
            st[s][d] = (max(dd.h[:cs + 1]), min(dd.l[:cs + 1]), dd.c[cs], dd.cv[cs], dd.cv[0])
    return st


def orb_pick(cal, di, data, st, watch):
    """As 20 ações 'em jogo': volume dos primeiros 5 min >= 1x o normal, as 20 maiores."""
    d = cal[di]
    picks = []
    for s, days in data.items():
        if s == "SPY" or d not in days:
            continue
        past = [st[s].get(cal[j]) for j in range(di - LOOKBACK - 1, di)]
        if any(p is None for p in past):
            continue
        dd = days[d]
        trs = [max(p[0] - p[1], abs(p[0] - q[2]), abs(p[1] - q[2])) for q, p in zip(past, past[1:])]
        atr = sum(trs) / len(trs)
        avg_vol = sum(p[3] for p in past[1:]) / LOOKBACK
        avg_v0 = sum(p[4] for p in past[1:]) / LOOKBACK
        if dd.o[0] <= 5 or avg_vol < 1e6 or atr <= 0.5 or avg_v0 <= 0:
            continue
        rv = dd.cv[0] / avg_v0
        side = 1 if dd.c[0] > dd.o[0] else -1 if dd.c[0] < dd.o[0] else 0
        if rv >= 1 and side:
            picks.append((rv, s, side, atr))
    return heapq.nlargest(ORB_N, picks)


def orb_trade(bars, start_k, exit_k, orh, orl, side, atr):
    """bars: lista de (o, h, l, c). Devolve (entrada, saída) ou None se não rompeu."""
    entry = stop = None
    for k in range(start_k, exit_k + 1):
        o, h, l, c = bars[k]
        if entry is None:
            if side > 0 and h >= orh:
                entry = max(orh, o)
                stop = entry - ORB_STOP_ATR * atr
            elif side < 0 and l <= orl:
                entry = min(orl, o)
                stop = entry + ORB_STOP_ATR * atr
            else:
                continue
            # pessimista: se a vela da entrada também tocou no stop, conta como perda
            if (side > 0 and l <= stop) or (side < 0 and h >= stop):
                return entry, stop
        elif side > 0 and l <= stop:
            return entry, min(stop, o)
        elif side < 0 and h >= stop:
            return entry, max(stop, o)
        if k >= exit_k:
            return entry, c
    return (entry, bars[exit_k][3]) if entry is not None else None


def orb_record(strat, d, s, side, atr, entry, exit_, slip, sized):
    entry_f = entry * (1 + slip * side)
    exit_f = exit_ * (1 - slip * side)
    r = (exit_f / entry_f - 1) * side
    amount = min(ORB_RISK / (ORB_STOP_ATR * atr / entry), ORB_MAX_POS) if sized else AMOUNT
    pnl = amount * r - amount * FEE - amount * (1 + r) * FEE
    return {"strat": strat, "d": d, "sym": s, "side": side, "pnl": pnl, "ret": pnl / amount * 100,
            "amount": amount}


def sim_orb(cal, close, data, st, watch, start, slip=0.0, one_minute=False, offline=False, only_days=None):
    out = []
    limit_1m = time.time() - 29 * 86400
    for di in range(start, len(cal)):
        d = cal[di]
        if only_days is not None and d not in only_days:
            continue
        if one_minute and slot_end_ts(d, 0) < limit_1m:
            continue
        exit_k = close[d] - 2
        for rv, s, side, atr in orb_pick(cal, di, data, st, watch):
            dd = data[s][d]
            orh, orl = dd.h[0], dd.l[0]
            if one_minute:
                raw = get_1m(s, d, offline)
                if not raw:
                    continue
                bars = [None] * 390
                for i, t in enumerate(raw["t"]):
                    m = (datetime.fromtimestamp(t, ET).hour * 60 + datetime.fromtimestamp(t, ET).minute) - 570
                    if 0 <= m < 390 and None not in (raw["o"][i], raw["h"][i], raw["l"][i], raw["c"][i]):
                        bars[m] = (raw["o"][i], raw["h"][i], raw["l"][i], raw["c"][i])
                last = None
                for m in range(390):
                    if bars[m] is None:
                        bars[m] = (last, last, last, last) if last else None
                    else:
                        last = bars[m][3]
                if any(b is None for b in bars[5:]):
                    continue
                res = orb_trade(bars, 5, (exit_k + 2) * 5 - 6, orh, orl, side, atr)
            else:
                bars = [(dd.o[k], dd.h[k], dd.l[k], dd.c[k]) for k in range(NSLOT)]
                res = orb_trade(bars, 1, exit_k, orh, orl, side, atr)
            if res:
                tag = "orb1m" if one_minute else "orb"
                out.append(orb_record(tag, d, s, side, atr, *res, slip, False))
                out.append(orb_record(tag + "_x4", d, s, side, atr, *res, slip, True))
    return out


# ----------------------------------------------------------------------------- relatório

def eur(x):
    return f"{x:+.2f} €".replace(".", ",")


def summary(name, trades, days):
    if not trades:
        return f"{name:<34} sem operações"
    rets = [t["ret"] for t in trades]
    wins = [r for r in rets if r > 0]
    losses = [r for r in rets if r <= 0]
    per_day = {d: 0.0 for d in days}
    for t in trades:
        per_day[t["d"]] = per_day.get(t["d"], 0.0) + t["pnl"]
    cum = peak = dd = 0.0
    for d in sorted(per_day):
        cum += per_day[d]
        peak = max(peak, cum)
        dd = min(dd, cum - peak)
    half = sorted(per_day)[len(per_day) // 2] if per_day else ""
    first = sum(v for d, v in per_day.items() if d < half)
    second = sum(v for d, v in per_day.items() if d >= half)
    tstat = (statistics.mean(rets) / (statistics.stdev(rets) / math.sqrt(len(rets)))
             if len(rets) > 2 and statistics.stdev(rets) > 0 else 0)
    total = sum(t["pnl"] for t in trades)
    return (f"{name:<34} {len(trades):>4} op. · {len(wins) / len(rets) * 100:>3.0f} % ganhas · "
            f"ganho méd. {statistics.mean(wins) if wins else 0:+.2f} % · perda méd. "
            f"{statistics.mean(losses) if losses else 0:+.2f} % · por op. {statistics.mean(rets):+.2f} % "
            f"(t={tstat:+.1f})\n{'':<34} total {eur(total)} · por dia {eur(total / max(1, len(days)))} · "
            f"pior queda {eur(dd)} · 1.ª metade {eur(first)} · 2.ª metade {eur(second)} · "
            f"dias positivos {sum(1 for v in per_day.values() if v > 0)}/{len(per_day)}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--offline", action="store_true", help="não descarrega nada, só usa a cache")
    ap.add_argument("--sem-1m", action="store_true", help="salta o teste com velas de 1 minuto")
    args = ap.parse_args()
    t0 = time.time()
    caps, watch, data, nq = load_all(args.offline)
    cal, close = calendar(data)
    nqs = nasdaq_by_slot(nq, cal)
    st = daily_stats(data, cal, close)
    start = LOOKBACK + 1
    days = cal[start:]
    print(f"Dados prontos em {time.time() - t0:.0f} s: {len(data)} ativos, {len(cal)} sessões "
          f"({cal[0]} a {cal[-1]}). Período testado: {days[0]} a {days[-1]} ({len(days)} sessões).\n", flush=True)

    lines = [f"SIMULADOR DO PASSADO · {datetime.now(ET):%Y-%m-%d %H:%M} (Nova Iorque)",
             f"Período: {days[0]} a {days[-1]} · {len(days)} sessões · 20 € por operação · "
             f"custo 0,15 % por lado (como no bot)", ""]
    res = {}
    for slip in (0.0, 0.001):
        tag = "" if not slip else " +derrapagem"
        acel, entries = sim_acel(cal, close, data, caps, watch, nqs, start, slip=slip)
        acel_vol, _ = sim_acel(cal, close, data, caps, watch, nqs, start, vol_filter=True, slip=slip)
        fast = sim_fast(entries, data, close, slip=slip)
        orb = sim_orb(cal, close, data, st, watch, start, slip=slip)
        res[slip] = {"acel": acel, "acel_vol": acel_vol, "fast": fast, "orb": orb, "entries": entries}
        lines.append("Sem derrapagem (preços exatos, como o paper trading do bot):" if not slip else
                     "Com derrapagem de 0,1 % em cada compra e venda (mais realista):")
        lines.append(summary("🤖 Aceleração (regras do bot)" + tag, acel, days))
        lines.append(summary("🤖 Aceleração só c/ volume ≥2x" + tag, acel_vol, days))
        lines.append(summary("⚡ Conta rápida" + tag, fast, days))
        o = [t for t in orb if t["strat"] == "orb"]
        lines.append(summary("🎯 Stocks in Play (compra+venda)" + tag, o, days))
        lines.append(summary("🎯 Stocks in Play (só compra)" + tag, [t for t in o if t["side"] > 0], days))
        lines.append(summary("🎯 Stocks in Play, artigo (x4)" + tag,
                             [t for t in orb if t["strat"] == "orb_x4"], days))
        lines.append("")
        print("\n".join(lines[-8:]), flush=True)

    if not args.sem_1m:
        print("A buscar velas de 1 minuto para as ações escolhidas (últimos ~30 dias)…", flush=True)
        orb1 = sim_orb(cal, close, data, st, watch, start, one_minute=True, offline=args.offline)
        d1 = sorted({t["d"] for t in orb1})
        if d1:
            d1_all = [d for d in days if d >= d1[0]]
            orb5 = [t for t in res[0.0]["orb"] if t["d"] >= d1[0]]
            acel1 = [t for t in res[0.0]["acel"] if t["d"] >= d1[0]]
            lines += [f"Últimas {len(d1_all)} sessões ({d1_all[0]} a {d1_all[-1]}) com velas de 1 minuto "
                      "(mais preciso para o stop curto da Stocks in Play):",
                      summary("🎯 SiP 1 min (compra+venda)", [t for t in orb1 if t["strat"] == "orb1m"], d1_all),
                      summary("🎯 SiP 1 min (só compra)",
                              [t for t in orb1 if t["strat"] == "orb1m" and t["side"] > 0], d1_all),
                      summary("🎯 SiP 1 min, artigo (x4)", [t for t in orb1 if t["strat"] == "orb1m_x4"], d1_all),
                      summary("🎯 SiP 5 min, mesmas sessões", [t for t in orb5 if t["strat"] == "orb"], d1_all),
                      summary("🤖 Aceleração, mesmas sessões", acel1, d1_all), ""]
            print("\n".join(lines[-7:]), flush=True)

    # Validação: o que a simulação teria feito nos dias em que o bot jogou a sério
    real = {}
    try:
        with open(os.path.join(HERE, "state.json"), encoding="utf-8") as f:
            for t in json.load(f)["paper"]["trades"]:
                if t.get("auto") and t["side"] == "compra":
                    real.setdefault(t["t"][:10], []).append(t["sym"])
    except Exception:
        pass
    for d, syms in sorted(real.items()):
        if d in cal:
            sim = [s for dd, k, s, _ in res[0.0]["entries"] if dd == d]
            lines.append(f"Validação {d}: o bot comprou {', '.join(syms)} · a simulação comprou "
                         f"{', '.join(sim) or 'nada'}")
    lines.append("")
    lines.append("Notas: t = quanto o resultado médio se afasta de zero (abaixo de ~2 pode ser só sorte). "
                 "Velas de 5 min não mostram a ordem dos preços dentro da vela: quando há dúvida, "
                 "a simulação assume o pior. O universo usa o valor de mercado de hoje.")
    text = "\n".join(lines)
    print("\n" + "\n".join(lines[-len(real) - 2:]))
    with open(os.path.join(HERE, "simulador_resultado.txt"), "w", encoding="utf-8") as f:
        f.write(text + "\n")
    print(f"\nRelatório guardado em simulador_resultado.txt ({time.time() - t0:.0f} s).")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    main()
