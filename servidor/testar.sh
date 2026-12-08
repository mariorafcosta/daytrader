#!/bin/bash
# Testa Telegram e Claude no servidor (corre como root; usa o utilizador bot).
sudo -u bot bash <<'EOF'
set -a; . /etc/daytrader.env; set +a
cd ~/daytrader
venv/bin/python - <<'PY'
import bot
r = bot.tg("getMe")
print("Telegram:", r.get("ok"), r.get("result", {}).get("username"), r.get("description", ""))
PY
echo -n "Claude: "
~/.local/bin/claude -p "Responde apenas: OK servidor" 2>&1 | tail -2
EOF
