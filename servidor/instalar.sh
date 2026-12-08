#!/bin/bash
# Instala o bot no servidor (corre como root). Seguro de repetir.
set -e

sudo -u bot bash -c '
  cd ~
  ssh-keyscan -t ed25519,rsa github.com > ~/.ssh/known_hosts 2>/dev/null
  [ -d daytrader ] || git clone -q git@github.com:mariorafcosta/daytrader.git
  cd daytrader
  git config user.name "daytrader-bot"
  git config user.email "daytrader-bot@users.noreply.github.com"
  [ -d venv ] || python3 -m venv venv
  venv/bin/pip install -q -r requirements.txt
'

cat > /etc/systemd/system/daytrader.service <<'EOF'
[Unit]
Description=Daytrader bot (Telegram, sempre ligado)
After=network-online.target
Wants=network-online.target

[Service]
User=bot
WorkingDirectory=/home/bot/daytrader
EnvironmentFile=/etc/daytrader.env
Environment=PATH=/home/bot/.local/bin:/usr/local/bin:/usr/bin:/bin
Environment=PYTHONUNBUFFERED=1
Environment=PUSH_STATE=1
ExecStart=/home/bot/daytrader/venv/bin/python bot.py --loop
Restart=always
RestartSec=10
TimeoutStopSec=60

[Install]
WantedBy=multi-user.target
EOF

[ -f /etc/daytrader.env ] || touch /etc/daytrader.env
chown root:bot /etc/daytrader.env
chmod 640 /etc/daytrader.env
systemctl daemon-reload

sudo -u bot bash -c 'cd ~/daytrader && git log --oneline -1 && venv/bin/python -c "import requests, tzdata; print(\"dependências ok\")"'
echo "Instalação concluída."
