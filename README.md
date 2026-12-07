# Daytrader bot (paper trading + alertas no Telegram)

Bot que te envia para o telemóvel:
- ☀️ **Resumo diário às 7h** com cripto (BTC, ETH, SOL, XRP, DOGE) e ações voláteis (TSLA, NVDA, COIN, MSTR, PLTR, AMD).
- ⚡ **Alertas durante o dia**: movimento de 3% ou mais numa hora, volatilidade 2x acima do normal, rompimento do máximo ou do mínimo das últimas 24h (só cripto).
- 💼 **Paper trading** com 250 € virtuais durante 7 dias, com comissões realistas e relatório final.

**Tudo é simulado. Não há ligação a nenhuma corretora nem dinheiro real.**

## Comandos no Telegram
| Comando | O que faz |
|---|---|
| `/comprar BTC 25` | compra simulada de 25 € |
| `/vender BTC` | vende a posição toda |
| `/vender BTC 10` | vende 10 € dessa posição |
| `/carteira` | saldo e posições |
| `/historico` | últimos trades |
| `/relatorio` | estatísticas do teste |
| `/precos` | preços agora |
| `/opiniao BTC` | leitura automática: comprar, esperar ou não comprar |
| `/reiniciar sim` | recomeça com 250 € |

### Botão «Devo comprar?»
O resumo e os alertas trazem botões 🤔 por ativo. A opinião combina:
- **tendência**: o preço face às médias de 20 e 50 dias;
- **RSI**: se o ativo subiu ou caiu depressa demais;
- **sentimento**: o Fear & Greed (cripto) ou o VIX (ações);
- as **3 notícias mais recentes** sobre o ativo.

O resultado é 🟢 comprar (com tamanho de posição e stop sugeridos), 🟡 esperar ou 🔴 não comprar. Cada opinião fica registada e o `/relatorio` mostra se acertaram. São regras automáticas, não previsões.

As ordens são executadas ao preço do **minuto em que envias a mensagem**, mesmo que o bot só a processe uns minutos depois.

## Instalação (cerca de 10 minutos)

### 1. Criar o bot no Telegram
1. No Telegram, procura **@BotFather** e envia `/newbot`.
2. Escolhe um nome e um username (tem de acabar em `bot`).
3. Guarda o **token** que ele te dá (algo como `123456:ABC...`). **Não o partilhes com ninguém.**

### 2. Criar o repositório no GitHub
1. Em github.com, carrega em **New repository**, com o nome `daytrader`.
2. Escolhe **Public**. Num repositório público o GitHub Actions é gratuito sem limite de minutos. O token fica guardado nos Secrets (encriptado e nunca visível). A única coisa pública é o ficheiro da carteira de teste (`state.json`).
   - Se preferires **Private**: o plano gratuito tem 2000 minutos por mês, por isso altera em `.github/workflows/bot.yml` o `*/10` para `*/30` (alertas de 30 em 30 minutos).
3. Envia esta pasta para o repositório. No PowerShell, dentro desta pasta:
   ```
   git init
   git add .
   git commit -m "bot inicial"
   git branch -M main
   git remote add origin https://github.com/O_TEU_UTILIZADOR/daytrader.git
   git push -u origin main
   ```

### 3. Configurar os Secrets
No repositório: **Settings → Secrets and variables → Actions → New repository secret**
1. `TELEGRAM_TOKEN` = o token do BotFather.
2. Abre o teu bot no Telegram e envia `/start`.
3. Vai a **Actions → daytrader-bot → Run workflow**. Quando terminar (cerca de 1 minuto), o bot responde com o teu **chat id**.
4. Cria o secret `TELEGRAM_CHAT_ID` com esse número.
5. Corre outra vez **Run workflow**. Envia `/ajuda` ao bot e espera pela resposta.

A partir daqui corre sozinho a cada 10 minutos, com o teu PC desligado.

### 4. Ligar o Claude (análises a sério)
1. No PowerShell do teu PC, corre `claude setup-token` e segue os passos. Usa o teu plano do Claude atual, sem custos extra de API.
2. Copia o token que aparece e cria o secret `CLAUDE_CODE_OAUTH_TOKEN` no GitHub.

O Claude passa a ser acordado:
- **3 vezes por dia**: às 7:00 (manhã), às 14:45 (abertura de Wall Street) e às 21:15 (fecho e balanço dos teus trades);
- **em momentos importantes**: um movimento de 5% ou mais numa hora (4% nas ações), 10% ou mais em 24h (8% nas ações), volatilidade 3x acima do normal, ou a carteira de teste a cair 5% num dia. No máximo 4 vezes por dia, com pelo menos 90 minutos de intervalo;
- **quando pedes**: `/claude devo vender o SOL?` ou o botão 🧠 nas opiniões, até 5 vezes por dia.

Cada análise demora cerca de 30 segundos e gasta uma parte pequena do limite do teu plano. Os limites estão no topo de `bot.py` (`MAX_EVENT_WAKES`, `MAX_USER_WAKES`, `CLAUDE_SLOTS`). As instruções que o Claude segue estão em `analista.md`.

## Limitações a conhecer
- O GitHub pode atrasar as execuções agendadas (às vezes 10 a 20 minutos). Os comandos são respondidos na execução seguinte, mas o preço usado é o do momento em que os enviaste.
- Para respostas imediatas com o PC ligado, corre `python bot.py --loop` com as variáveis `TELEGRAM_TOKEN` e `TELEGRAM_CHAT_ID` definidas. Desliga o workflow enquanto o fizeres, para não haver dois bots a ler as mesmas mensagens.
- Os dados das ações vêm da API não oficial do Yahoo Finance e podem falhar de vez em quando. As cripto vêm da Kraken.
- As ações só negoceiam das 14:30 às 21:00 (hora de Lisboa), em dias úteis.

## Afinar
No topo de `bot.py`: ativos (`CRYPTO`, `STOCKS`), hora do resumo (`SUMMARY_HOUR`), sensibilidade dos alertas (`MOVE_PCT`, `VOL_RATIO_ALERT`) e comissões (`FEE`).
