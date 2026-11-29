#!/usr/bin/env bash
# Install on a fresh Debian/Ubuntu VPS (Hetzner, OVH...). Run as root from the repository folder:
#   sudo bash deploy/install.sh
set -euo pipefail

apt-get update -qq
apt-get install -y -qq python3 python3-venv dnsutils >/dev/null

id leadgen >/dev/null 2>&1 || useradd --system --home /var/lib/leadgen --shell /usr/sbin/nologin leadgen

install -d -o root -g root /opt/leadgen
cp -r leadgen config pyproject.toml README.md /opt/leadgen/
python3 -m venv /opt/leadgen/venv
/opt/leadgen/venv/bin/pip install -q --upgrade pip
/opt/leadgen/venv/bin/pip install -q /opt/leadgen

if [ ! -f /etc/leadgen.env ]; then
  install -m 640 -o root -g leadgen /dev/null /etc/leadgen.env
  cat >/etc/leadgen.env <<'ENV'
# Fill in, then: systemctl restart leadgen
ANTHROPIC_API_KEY=
TELEGRAM_BOT_TOKEN=
TELEGRAM_CHAT_ID=
LEADGEN_COUNTRIES=FR
LEADGEN_SENDER_NAME=
LEADGEN_SENDER_EMAIL=
LEADGEN_COMPANY_LEGAL=
SMTP_HOST=
SMTP_PORT=587
SMTP_USER=
SMTP_PASSWORD=
IMAP_HOST=
IMAP_USER=
IMAP_PASSWORD=
LEADGEN_OFFER=/etc/leadgen-offer.md
ENV
  echo "-> edit /etc/leadgen.env (secrets stay on the server, readable by root and the service only)"
fi
[ -f /etc/leadgen-offer.md ] || install -m 640 -o root -g leadgen config/offer.template.md /etc/leadgen-offer.md

cp deploy/leadgen.service /etc/systemd/system/leadgen.service
systemctl daemon-reload
systemctl enable leadgen
echo "Done. After editing /etc/leadgen.env: systemctl start leadgen && journalctl -u leadgen -f"
echo "CRM: ssh -L 8820:localhost:8820 root@<vps>  then open http://localhost:8820"
