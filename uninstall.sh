#!/usr/bin/env bash
set -Eeuo pipefail

if [[ ${EUID} -ne 0 ]]; then
  echo "Lancer ce script avec sudo : sudo bash ./uninstall.sh" >&2
  exit 1
fi

if ! command -v systemctl >/dev/null 2>&1; then
  echo "systemd est requis pour désinstaller le service coin-dhcp." >&2
  exit 1
fi

ENV_FILE=/etc/coin-dhcp/environment
KEA4_UNIT=""
KEA6_UNIT=""
KEA_CTRL_UNIT=""
if [[ -r "$ENV_FILE" ]]; then
  while IFS='=' read -r key value; do
    case "$key" in
      KEA4_UNIT) KEA4_UNIT=$value ;;
      KEA6_UNIT) KEA6_UNIT=$value ;;
    esac
  done < "$ENV_FILE"
fi

read -r -p "Supprimer complètement coin-dhcp et restaurer les configurations Kea sauvegardées ? [o/N] " answer
if [[ ! "$answer" =~ ^[oOyY]$ ]]; then
  echo "Désinstallation annulée."
  exit 0
fi

echo "Arrêt et suppression du service coin-dhcp..."
systemctl disable --now coin-dhcp.service >/dev/null 2>&1 || true
rm -f /etc/systemd/system/coin-dhcp.service
systemctl daemon-reload
systemctl reset-failed coin-dhcp.service >/dev/null 2>&1 || true

restore_config() {
  local target=$1
  local backup
  backup=$(find "$(dirname "$target")" -maxdepth 1 -type f \
    -name "$(basename "$target").backup.*" -printf '%T@ %p\n' 2>/dev/null \
    | sort -nr | head -n 1 | cut -d' ' -f2- || true)
  if [[ -n "$backup" ]]; then
    cp -a -- "$backup" "$target"
    rm -f -- "$(dirname "$target")/$(basename "$target").backup."*
    echo "Configuration restaurée : $target"
  else
    rm -f -- "$target"
    echo "Configuration générée supprimée : $target"
  fi
}

restore_config /etc/kea/kea-dhcp4.conf
restore_config /etc/kea/kea-dhcp6.conf
restore_config /etc/kea/kea-ctrl-agent.conf
restore_config /etc/sysctl.d/90-coin-dhcp-ipv6-forwarding.conf
rm -f /etc/kea/kea-api-password /etc/kea/coin-dhcp-route-hook.json

for unit in "$KEA4_UNIT" "$KEA6_UNIT"; do
  if [[ -n "$unit" && "$unit" =~ ^[A-Za-z0-9_.@:-]+\.service$ ]] && systemctl cat "$unit" >/dev/null 2>&1; then
    systemctl restart "$unit" || echo "Attention : impossible de redémarrer $unit après restauration." >&2
  fi
done
if systemctl cat kea-ctrl-agent.service >/dev/null 2>&1; then
  systemctl restart kea-ctrl-agent.service || echo "Attention : impossible de redémarrer kea-ctrl-agent.service après restauration." >&2
elif systemctl cat isc-kea-ctrl-agent.service >/dev/null 2>&1; then
  systemctl restart isc-kea-ctrl-agent.service || echo "Attention : impossible de redémarrer isc-kea-ctrl-agent.service après restauration." >&2
fi

rm -f /usr/share/kea/scripts/coin-dhcp-route-hook.py
KEA6_APPARMOR_PROFILE=/etc/apparmor.d/usr.sbin.kea-dhcp6
KEA6_APPARMOR_LOCAL=/etc/apparmor.d/local/usr.sbin.kea-dhcp6
if [[ -f "$KEA6_APPARMOR_LOCAL" ]]; then
  sed -i '/^# BEGIN coin-dhcp run_script$/,/^# END coin-dhcp run_script$/d' \
    "$KEA6_APPARMOR_LOCAL"
fi
if [[ -f "$KEA6_APPARMOR_PROFILE" ]] && command -v apparmor_parser >/dev/null 2>&1; then
  apparmor_parser -r "$KEA6_APPARMOR_PROFILE"
fi
rm -rf /etc/coin-dhcp /var/lib/coin-dhcp /opt/coin-dhcp
echo
echo "Désinstallation de coin-dhcp terminée."
echo "Les paquets Kea et Python sont conservés, car ils peuvent être utilisés par d'autres services."
echo "Les interfaces VLAN éventuellement créées restent en place pour éviter de supprimer une interface partagée."
