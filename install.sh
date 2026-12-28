#!/usr/bin/env bash
set -Eeuo pipefail

if [[ ${EUID} -ne 0 ]]; then
  echo "Lancer ce script avec sudo : sudo bash ./install.sh" >&2
  exit 1
fi

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
if [[ ! -f "$SCRIPT_DIR/pyproject.toml" || ! -d "$SCRIPT_DIR/coin_dhcp" ]]; then
  echo "L'installateur doit être lancé depuis une copie complète du dépôt." >&2
  exit 1
fi

existing_env_value() {
  local key=$1
  if [[ -r /etc/coin-dhcp/environment ]]; then
    awk -F= -v wanted="$key" '$1 == wanted { sub(/^[^=]*=/, ""); print; exit }' \
      /etc/coin-dhcp/environment
  fi
}

if [[ ! -r /etc/os-release ]]; then
  echo "Distribution Linux non reconnue (fichier /etc/os-release absent)." >&2
  exit 1
fi
# shellcheck disable=SC1091
source /etc/os-release
if [[ ${ID:-} != debian && ${ID:-} != ubuntu && " ${ID_LIKE:-} " != *" debian "* ]]; then
  echo "Cet installateur prend en charge Debian et Ubuntu." >&2
  exit 1
fi

command -v apt-get >/dev/null || { echo "apt-get est introuvable." >&2; exit 1; }
command -v systemctl >/dev/null || { echo "systemd est requis." >&2; exit 1; }

PARENT_IFACE=${FTTO_PARENT_IFACE:-$(existing_env_value FTTO_PARENT_IFACE)}
if [[ -z "$PARENT_IFACE" ]]; then
  echo "Interfaces réseau disponibles :"
  ip -br link | sed '/^lo[[:space:]]/d'
  if [[ ! -t 0 ]]; then
    echo "Définir FTTO_PARENT_IFACE pour une installation sans interaction." >&2
    exit 1
  fi
  read -r -p "Interface physique portant le trunk FTTO : " PARENT_IFACE
fi
if [[ ! "$PARENT_IFACE" =~ ^[A-Za-z0-9_.:-]{1,15}$ ]]; then
  echo "Nom d'interface invalide : $PARENT_IFACE" >&2
  exit 1
fi
if ! ip link show dev "$PARENT_IFACE" >/dev/null 2>&1; then
  echo "Interface '$PARENT_IFACE' introuvable." >&2
  exit 1
fi

TOKEN=${COIN_API_TOKEN:-$(existing_env_value COIN_API_TOKEN)}
if [[ -z "$TOKEN" ]]; then
  TOKEN="$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')"
fi
if [[ ! "$TOKEN" =~ ^[A-Za-z0-9._~-]{32,}$ ]]; then
  echo "COIN_API_TOKEN doit avoir au moins 32 caractères alphanumériques (ou . _ ~ -)." >&2
  exit 1
fi
API_BIND=${COIN_API_BIND:-$(existing_env_value COIN_API_BIND)}
API_PORT=${COIN_API_PORT:-$(existing_env_value COIN_API_PORT)}
API_BIND=${API_BIND:-127.0.0.1}
API_PORT=${API_PORT:-8080}
if [[ ! "$API_BIND" =~ ^[A-Za-z0-9_.:-]+$ ]]; then
  echo "COIN_API_BIND doit être une adresse IP ou un nom d'hôte simple." >&2
  exit 1
fi
if [[ ! "$API_PORT" =~ ^[0-9]{1,5}$ ]] || (( API_PORT < 1 || API_PORT > 65535 )); then
  echo "COIN_API_PORT doit être compris entre 1 et 65535." >&2
  exit 1
fi
DHCP4_SERVER_IDENTIFIER=${DHCP4_SERVER_IDENTIFIER:-$(existing_env_value DHCP4_SERVER_IDENTIFIER)}
DHCP4_SERVER_IDENTIFIER=${DHCP4_SERVER_IDENTIFIER:-$(ip -4 -o addr show dev lo scope global 2>/dev/null | awk 'NR == 1 { split($4, a, "/"); print a[1] }')}
KEA_ROUTE_TOKEN=$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')

echo "Installation des paquets Debian/Ubuntu..."
# Prevent package post-install scripts from briefly starting Kea with default scopes.
POLICY=/usr/sbin/policy-rc.d
CREATED_POLICY=0
if [[ ! -e "$POLICY" ]]; then
  printf '#!/bin/sh\nexit 101\n' > "$POLICY"
  chmod 0755 "$POLICY"
  CREATED_POLICY=1
fi
restore_policy() {
  if [[ $CREATED_POLICY -eq 1 ]]; then
    rm -f "$POLICY"
  fi
}
trap restore_policy EXIT
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends \
  ca-certificates iproute2 openssl python3 python3-venv \
  kea-dhcp4-server kea-dhcp6-server kea-ctrl-agent
restore_policy
trap - EXIT

find_unit() {
  local candidate
  for candidate in "$@"; do
    if systemctl cat "$candidate" >/dev/null 2>&1; then
      printf '%s' "$candidate"
      return 0
    fi
  done
  return 1
}
KEA4_UNIT=$(find_unit kea-dhcp4-server.service isc-kea-dhcp4-server.service kea-dhcp4.service isc-kea-dhcp4.service) || {
  echo "Unité systemd Kea DHCPv4 introuvable." >&2; exit 1;
}
KEA6_UNIT=$(find_unit kea-dhcp6-server.service isc-kea-dhcp6-server.service kea-dhcp6.service isc-kea-dhcp6.service) || {
  echo "Unité systemd Kea DHCPv6 introuvable." >&2; exit 1;
}
KEA_CTRL_UNIT=$(find_unit kea-ctrl-agent.service isc-kea-ctrl-agent.service) || {
  echo "Unité systemd Kea Control Agent introuvable." >&2; exit 1;
}
KEA6_RUN_SCRIPT_LIBRARY=$(find /usr/lib /usr/local/lib -name libdhcp_run_script.so -print -quit 2>/dev/null || true)
if [[ -z "$KEA6_RUN_SCRIPT_LIBRARY" ]]; then
  echo "Hook Kea run_script introuvable (libdhcp_run_script.so)." >&2
  exit 1
fi
KEA6_USER=$(systemctl show "$KEA6_UNIT" -p User --value)
KEA6_GROUP=$(systemctl show "$KEA6_UNIT" -p Group --value)
KEA6_USER=${KEA6_USER:-root}
KEA6_GROUP=${KEA6_GROUP:-$(id -gn "$KEA6_USER")}

install -d -m 0755 /etc/coin-dhcp /var/lib/coin-dhcp /opt/coin-dhcp
install -d -m 0755 /var/lib/kea /run/kea
install -d -m 0755 /usr/share/kea/scripts

backup_config() {
  local target=$1
  if [[ -f "$target" ]]; then
    cp -a "$target" "$target.backup.$(date +%Y%m%d%H%M%S)"
  fi
}
for conf in /etc/kea/kea-dhcp4.conf /etc/kea/kea-dhcp6.conf /etc/kea/kea-ctrl-agent.conf; do
  backup_config "$conf"
done
install -m 0644 "$SCRIPT_DIR/deploy/kea-dhcp4.conf" /etc/kea/kea-dhcp4.conf
install -m 0644 "$SCRIPT_DIR/deploy/kea-dhcp6.conf" /etc/kea/kea-dhcp6.conf
install -m 0644 "$SCRIPT_DIR/deploy/kea-ctrl-agent.conf" /etc/kea/kea-ctrl-agent.conf
backup_config /etc/sysctl.d/90-coin-dhcp-ipv6-forwarding.conf
install -m 0644 "$SCRIPT_DIR/deploy/90-coin-dhcp-ipv6-forwarding.conf" \
  /etc/sysctl.d/90-coin-dhcp-ipv6-forwarding.conf
sysctl -w net.ipv6.conf.all.forwarding=1

KEA_API_PASSWORD="$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')"
KEA_CTRL_USER="$(systemctl show "$KEA_CTRL_UNIT" -p User --value)"
KEA_CTRL_GROUP="$(systemctl show "$KEA_CTRL_UNIT" -p Group --value)"
KEA_CTRL_USER=${KEA_CTRL_USER:-root}
KEA_CTRL_GROUP=${KEA_CTRL_GROUP:-$(id -gn "$KEA_CTRL_USER")}
printf '%s\n' "$KEA_API_PASSWORD" > /etc/kea/kea-api-password
chown "$KEA_CTRL_USER:$KEA_CTRL_GROUP" /etc/kea/kea-api-password
chmod 0640 /etc/kea/kea-api-password

cp -a "$SCRIPT_DIR/coin_dhcp" /opt/coin-dhcp/
install -m 0755 "$SCRIPT_DIR/coin_dhcp/kea_route_hook.py" \
  /usr/share/kea/scripts/coin-dhcp-route-hook.py

# Debian and Ubuntu confine Kea with AppArmor. Permit this one hook script to
# run under the existing Kea profile, and grant only the Python, config-file,
# local HTTP and syslog access it needs.
KEA6_APPARMOR_PROFILE=/etc/apparmor.d/usr.sbin.kea-dhcp6
KEA6_APPARMOR_LOCAL=/etc/apparmor.d/local/usr.sbin.kea-dhcp6
if [[ -f "$KEA6_APPARMOR_PROFILE" ]]; then
  if ! grep -Eq '^[[:space:]]*#include.*<local/usr\.sbin\.kea-dhcp6>' \
      "$KEA6_APPARMOR_PROFILE"; then
    echo "Le profil AppArmor Kea existe sans include local attendu : $KEA6_APPARMOR_PROFILE" >&2
    echo "Ajoute #include <local/usr.sbin.kea-dhcp6> au profil, puis relance l'installation." >&2
    exit 1
  fi
  install -d -m 0755 /etc/apparmor.d/local
  if ! grep -q '^# BEGIN coin-dhcp run_script$' "$KEA6_APPARMOR_LOCAL" 2>/dev/null; then
    cat >> "$KEA6_APPARMOR_LOCAL" <<'EOF'
# BEGIN coin-dhcp run_script
/usr/share/kea/scripts/coin-dhcp-route-hook.py rix,
/usr/bin/python3 ix,
#include <abstractions/python>
/etc/kea/coin-dhcp-route-hook.json r,
/dev/log w,
network inet stream,
network unix dgram,
# END coin-dhcp run_script
EOF
  fi
  if ! command -v apparmor_parser >/dev/null 2>&1; then
    echo "apparmor_parser introuvable; impossible de recharger le profil Kea." >&2
    exit 1
  fi
  apparmor_parser -r "$KEA6_APPARMOR_PROFILE"
fi
install -m 0644 "$SCRIPT_DIR/pyproject.toml" /opt/coin-dhcp/pyproject.toml
python3 -m venv /opt/coin-dhcp/.venv
/opt/coin-dhcp/.venv/bin/pip install --upgrade pip
/opt/coin-dhcp/.venv/bin/pip install /opt/coin-dhcp

umask 077
cat > /etc/coin-dhcp/environment <<EOF
COIN_API_TOKEN=$TOKEN
COIN_STATE_FILE=/var/lib/coin-dhcp/services.json
FTTO_PARENT_IFACE=$PARENT_IFACE
KEA_CONTROL_URL=http://127.0.0.1:8000/
COIN_API_BIND=$API_BIND
COIN_API_PORT=$API_PORT
KEA4_UNIT=$KEA4_UNIT
KEA6_UNIT=$KEA6_UNIT
KEA6_RUN_SCRIPT_LIBRARY=$KEA6_RUN_SCRIPT_LIBRARY
DHCP4_SERVER_IDENTIFIER=$DHCP4_SERVER_IDENTIFIER
KEA_ROUTE_TOKEN=$KEA_ROUTE_TOKEN
EOF
chmod 0600 /etc/coin-dhcp/environment
cat > /etc/kea/coin-dhcp-route-hook.json <<EOF
{"url":"http://127.0.0.1:$API_PORT/internal/dhcp6-route","token":"$KEA_ROUTE_TOKEN"}
EOF
chown root:"$KEA6_GROUP" /etc/kea/coin-dhcp-route-hook.json
chmod 0640 /etc/kea/coin-dhcp-route-hook.json

UNIT_TMP=$(mktemp)
sed \
  -e "s|@KEA_CTRL_UNIT@|$KEA_CTRL_UNIT|g" \
  -e "s|@KEA4_UNIT@|$KEA4_UNIT|g" \
  -e "s|@KEA6_UNIT@|$KEA6_UNIT|g" \
  "$SCRIPT_DIR/deploy/coin-dhcp.service" > "$UNIT_TMP"
install -m 0644 "$UNIT_TMP" /etc/systemd/system/coin-dhcp.service
rm -f "$UNIT_TMP"

systemctl daemon-reload
systemctl enable "$KEA4_UNIT" "$KEA6_UNIT" "$KEA_CTRL_UNIT" coin-dhcp.service
systemctl restart "$KEA4_UNIT" "$KEA6_UNIT" "$KEA_CTRL_UNIT"
systemctl restart coin-dhcp.service

echo
echo "Installation terminée."
echo "Trunk FTTO : $PARENT_IFACE"
echo "Identifiant serveur DHCPv4 : ${DHCP4_SERVER_IDENTIFIER:-Kea choisira l'adresse de l'interface}"
echo "API locale : http://${API_BIND}:${API_PORT}"
echo "Jeton COIN : $TOKEN"
echo "Services : $KEA4_UNIT, $KEA6_UNIT, $KEA_CTRL_UNIT, coin-dhcp.service"
echo "Le jeton est aussi conservé dans /etc/coin-dhcp/environment (droits 600)."
echo "Le secret local du Control Agent Kea est dans /etc/kea/kea-api-password."
echo "Pour un appel COIN distant, publier l'API derrière un reverse proxy TLS."
