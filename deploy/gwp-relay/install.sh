#!/usr/bin/env bash
# Install/update gwp-relay on the MVPS ES VPS (run from a machine with Doppler +
# SSH key access to that VPS). Does not touch x-ui/xray: adds one systemd
# service on port 8787 and one ufw allow rule for the prod bot IP only, and
# verifies VPN sockets are identical before/after.
#
# Token/URL live in Doppler notifications-bot/prd (GWP_RELAY_TOKEN, GWP_RELAY_URL).
set -euo pipefail
cd "$(dirname "$0")"

PROD_IP="51.83.161.127"
PORT=8787
H=$(doppler secrets get MVPS_ES_VPN_HOST --project server-configs --config prd --plain)
U=$(doppler secrets get MVPS_ES_VPN_USER --project server-configs --config prd --plain)
TOK=$(doppler secrets get GWP_RELAY_TOKEN --project notifications-bot --config prd --plain)

es() { ssh -o BatchMode=yes -o ConnectTimeout=8 "$U@$H" "$@"; }
# Stable VPN listeners only: xray rotates high UDP ports on its own, so compare
# TCP listeners + UDP 443 (the real VPN port), not ephemeral UDP sockets.
vpn_sockets() { es 'ss -tulnpH | grep -E "xray|x-ui" | awk "{print \$1,\$5}" | grep -E "^tcp|:443\$" | sort'; }

before=$(vpn_sockets)
[ -n "$before" ] || { echo "no xray/x-ui sockets seen — aborting"; exit 1; }
echo "VPN sockets before:"; echo "$before"

if es "ss -tlnpH | grep ':$PORT ' | grep -v gwp_relay" ; then
  echo "port $PORT is taken by something else — aborting"; exit 1
fi

es 'mkdir -p /opt/gwp-relay'
scp -q -o BatchMode=yes gwp_relay.py "$U@$H:/opt/gwp-relay/gwp_relay.py"
scp -q -o BatchMode=yes gwp-relay.service "$U@$H:/etc/systemd/system/gwp-relay.service"
printf 'GWP_RELAY_TOKEN=%s\nGWP_RELAY_PORT=%s\n' "$TOK" "$PORT" \
  | es 'umask 077; cat > /etc/gwp-relay.env; chmod 644 /opt/gwp-relay/gwp_relay.py'
es 'systemctl daemon-reload && systemctl enable gwp-relay >/dev/null 2>&1 && systemctl restart gwp-relay && sleep 2 && systemctl is-active gwp-relay'
es "ufw status | grep -q '$PORT/tcp.*$PROD_IP' || ufw allow from $PROD_IP to any port $PORT proto tcp comment 'gwp-relay notification-bot prod'"

es "curl -sf -H 'Authorization: Bearer $TOK' http://127.0.0.1:$PORT/disconnections" \
  | python3 -c 'import json,sys; print("relay OK, items:", len(json.load(sys.stdin)))'

after=$(vpn_sockets)
if [ "$before" = "$after" ]; then echo "VPN sockets unchanged ✓"; else
  echo "VPN SOCKETS CHANGED:"; diff <(echo "$before") <(echo "$after"); exit 1; fi
es 'systemctl is-active x-ui'
