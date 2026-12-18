"""Simulador lento das cripto: seguir a tendência com velas diárias (Yahoo, em euros).

Regras escritas ANTES de ver os resultados (18/12/2026):
  D20/10  compra quando o fecho passa o máximo dos 20 fechos anteriores; vende quando cai abaixo do mínimo dos 10 anteriores
  MM50    fica comprado enquanto o fecho está acima da média dos últimos 50 fechos
  ENS     média de 5 canais (10/5, 20/10, 40/20, 80/40, 160/80): a posição é a fração de canais "ligados"
Afinação: até 31/12/2021. Teste: 2022 a hoje, uma única vez. Custos: 0,80 % por lado (Kraken, ordem imediata)
e 0,40 % (ordem que espera), mais 0,05 % de derrapagem. Comparação: comprar e manter.
Uso: python simulador_cripto.py [--offline]
"""
import gzip, json, math, os, sys, time
from datetime import datetime, timezone
import requests

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, "simulador_cache", "1d")
MOEDAS = ["BTC", "ETH", "XRP", "SOL", "ADA", "DOGE", "LTC", "LINK", "DOT", "AVAX"]
CORTE = "2022-01-01"
SLIP = 0.0005
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"}


def diario(sym, offline):
    os.makedirs(CACHE, exist_ok=True)
    f = os.path.join(CACHE, f"{sym}-EUR.json.gz")
    if offline or (os.path.exists(f) and time.time() - os.path.getmtime(f) < 6 * 3600):
        with gzip.open(f, "rt") as g:
            return json.load(g)
    r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}-EUR",
                     params={"period1": 1262304000, "period2": int(time.time()), "interval": "1d"}, headers=UA, timeout=30)
    r.raise_for_status()
    res = r.json()["chart"]["result"][0]
    assert res["meta"].get("dataGranularity") == "1d", res["meta"].get("dataGranularity")  # com range=max vinham velas mensais
    ts, c = res["timestamp"], res["indicators"]["quote"][0]["close"]
    hoje = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    out = [(datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d"), x) for t, x in zip(ts, c) if x]
    out = [p for p in out if p[0] < hoje]  # a vela de hoje ainda não fechou
    with gzip.open(f, "wt") as g:
        json.dump(out, g)
    return out


def canal(closes, i, n, m, ligado):
    """Donchian com fechos: liga acima do máximo dos n anteriores, desliga abaixo do mínimo dos m anteriores."""
    if i < n:
        return False
    if not ligado and closes[i] > max(closes[i - n:i]):
        return True
    if ligado and closes[i] < min(closes[i - m:i]):
        return False
    return ligado


def posicoes(closes, regra):
    alvo, estado = [], {}
    for i in range(len(closes)):
        if regra == "D20/10":
            estado[0] = canal(closes, i, 20, 10, estado.get(0, False))
            alvo.append(1.0 if estado[0] else 0.0)
        elif regra == "MM50":
            alvo.append(1.0 if i >= 50 and closes[i] > sum(closes[i - 50:i]) / 50 else 0.0)
        elif regra == "ENS":
            for k, n in enumerate((10, 20, 40, 80, 160)):
                estado[k] = canal(closes, i, n, n // 2, estado.get(k, False))
            alvo.append(sum(estado.values()) / 5)
        elif regra == "manter":
            alvo.append(1.0)
    return alvo


def correr(datas, closes, alvo, custo, desde, ate):
    """Executa no fecho do dia do sinal. Devolve a curva de valor e as operações completas."""
    v, pos, curva, ops, entrada = 1.0, 0.0, [], [], None
    for i in range(1, len(closes)):
        if not (desde <= datas[i] < ate):
            continue
        v *= 1 + pos * (closes[i] / closes[i - 1] - 1)
        novo = alvo[i] if datas[i - 1] >= desde or i == 1 else alvo[i]
        if abs(novo - pos) > 1e-9:
            v *= 1 - abs(novo - pos) * (custo + SLIP)
            if pos == 0 and novo > 0:
                entrada = (closes[i], v)
            if novo == 0 and entrada:
                ops.append(v / entrada[1] - 1)
                entrada = None
            pos = novo
        curva.append((datas[i], v))
    if entrada and curva:
        ops.append(curva[-1][1] / entrada[1] - 1)
    return curva, ops


def stats(curva, ops):
    if len(curva) < 30:
        return None
    anos = len(curva) / 365
    final = curva[-1][1] / curva[0][1]
    pico, dd = 0, 0
    for _, v in curva:
        pico = max(pico, v)
        dd = min(dd, v / pico - 1)
    rets = [curva[i][1] / curva[i - 1][1] - 1 for i in range(1, len(curva))]
    m = sum(rets) / len(rets)
    sd = math.sqrt(sum((r - m) ** 2 for r in rets) / len(rets)) or 1e-9
    return {"cagr": final ** (1 / anos) - 1, "dd": dd, "sharpe": m / sd * math.sqrt(365), "n": len(ops),
            "ganhas": sum(o > 0 for o in ops) / len(ops) if ops else 0, "total": final - 1}


def linha(nome, s):
    if not s:
        return f"  {nome:22} sem dados"
    return (f"  {nome:22} {s['cagr'] * 100:+7.1f}%/ano · queda máx {s['dd'] * 100:6.1f}% · Sharpe {s['sharpe']:4.2f}"
            f" · {s['n']:3d} op. · {s['ganhas'] * 100:3.0f}% ganhas")


def main():
    offline = "--offline" in sys.argv
    dados = {}
    for s in MOEDAS:
        try:
            dados[s] = diario(s, offline)
        except Exception as e:
            print("sem dados", s, e)
    hoje = "9999"
    texto = [f"SIMULADOR CRIPTO (diário, em euros) · {datetime.now():%Y-%m-%d %H:%M}", ""]
    for custo in (0.008, 0.004):
        texto.append(f"Custo {custo * 100:.2f}% por lado + {SLIP * 100:.2f}% de derrapagem")
        for periodo, (a, b) in (("AFINAÇÃO até 2021", ("2000", CORTE)), ("TESTE 2022 → hoje", (CORTE, hoje))):
            texto.append(f" {periodo}")
            for s in ("BTC", "ETH"):
                d = dados.get(s)
                if not d:
                    continue
                datas, closes = [x[0] for x in d], [x[1] for x in d]
                for regra in ("manter", "D20/10", "MM50", "ENS"):
                    alvo = posicoes(closes, regra)
                    texto.append(linha(f"{s} {regra}", stats(*correr(datas, closes, alvo, custo if regra != "manter" else custo, a, b))))
            # Cabaz: as 10 moedas, peso igual entre as que têm dados, rebalanceado implicitamente (média das curvas diárias)
            for regra in ("manter", "D20/10", "ENS"):
                curvas = []
                for s, d in dados.items():
                    datas, closes = [x[0] for x in d], [x[1] for x in d]
                    c, o = correr(datas, closes, posicoes(closes, regra), custo, a, b)
                    if c:
                        curvas.append((dict(c), o))
                dias = sorted(set().union(*[c.keys() for c, _ in curvas])) if curvas else []
                cur, v, ant = [], 1.0, {}
                for dia in dias:
                    rs = []
                    for c, _ in curvas:
                        if dia in c:
                            if id(c) in ant:
                                rs.append(c[dia] / ant[id(c)] - 1)
                            ant[id(c)] = c[dia]
                    if rs:
                        v *= 1 + sum(rs) / len(rs)
                    cur.append((dia, v))
                texto.append(linha(f"10 moedas {regra}", stats(cur, [x for _, o in curvas for x in o])))
        texto.append("")
    # Ano a ano no BTC, custo de ordem imediata
    d = dados["BTC"]
    datas, closes = [x[0] for x in d], [x[1] for x in d]
    texto.append("BTC ano a ano (0,80% por lado):  manter | D20/10 | MM50 | ENS")
    for ano in range(int(datas[0][:4]) + 1, int(datas[-1][:4]) + 1):
        a, b = f"{ano}", f"{ano + 1}"
        r = []
        for regra in ("manter", "D20/10", "MM50", "ENS"):
            c, _ = correr(datas, closes, posicoes(closes, regra), 0.008, a, b)
            r.append(f"{(c[-1][1] / c[0][1] - 1) * 100:+7.0f}%" if c else "   —")
        texto.append(f"  {ano}: " + " | ".join(r))
    texto.append("\nNotas: as 10 moedas são as maiores de hoje (viés de sobrevivência: as que morreram não estão cá). "
                 "Execução ao fecho diário (00:00 UTC). 'ganhas' = operações completas com lucro.")
    print("\n".join(texto))
    with open(os.path.join(HERE, "simulador_cripto_resultado.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(texto) + "\n")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    main()
