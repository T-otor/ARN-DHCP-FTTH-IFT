# DHCP FTTO piloté par COIN

Service Linux qui reçoit les affectations de COIN, crée les interfaces VLAN sur le trunk FTTO et pousse les sous-réseaux dans Kea via son Control Agent.

## Choix retenus

- Kea DHCPv4 et DHCPv6 sont les moteurs DHCP. Les préfixes IPv6 restent propres à chaque VLAN. Plusieurs VLAN peuvent partager un même sous-réseau IPv4 : Kea le déclare une seule fois et réserve une adresse client par VLAN, sélectionnée d'après l'interface d'arrivée.
- L'IPv4 est une adresse client avec son préfixe (par exemple `45.8.205.250/29`). Le DHCP ne distribue que cette adresse et annonce le masque et la gateway. La gateway fournie (par exemple `45.8.205.254`) est également configurée sur l'interface VLAN du serveur ; l'adresse technique `169.254.x.y/32` de Kea reste présente. COIN ne fournit pas de MAC/client-ID, donc une réservation à une identité matérielle n'est pas possible.
- Le `/56` reçu de COIN est attribué au routeur client en DHCPv6-PD (IA_PD) sur le VLAN : Kea propose uniquement ce préfixe, avec une longueur déléguée de `/56`. Le routeur client doit être configuré comme client DHCPv6-PD, puis annoncer sur ses LAN les sous-réseaux qu'il découpe dans ce `/56`. La délégation de préfixe remplace l'attribution du préfixe par Router Advertisement ; elle ne remplace pas les Router Advertisements eux-mêmes. DHCPv6 ne fournit pas de route par défaut : le routeur d'accès doit continuer à annoncer la route par défaut IPv6 sur le VLAN, et le routeur client doit écouter ces annonces.
- Le forwarding IPv6 Linux est activé par l'installateur et persiste dans `/etc/sysctl.d/90-coin-dhcp-ipv6-forwarding.conf`. Un hook Kea apprend l'adresse link-local source de chaque demande IA_PD et installe la route de retour du `/56` sur le VLAN correspondant. Le contrôleur conserve ce next-hop et restaure les routes au démarrage. Le routeur client n'a pas besoin d'une adresse WAN globale fixe. BIRD annonce l'agrégat/préfixe selon sa configuration existante.
- Le serveur écoute les interfaces VLAN locales, pas un relais. L'interface parente est le trunk FTTO.
- Le contrôleur donne à chaque interface VLAN une IPv4 serveur `169.254.x.y/32` déterministe et distincte de l'adresse client. Elle permet à Kea d'ouvrir son socket DHCPv4 et n'est pas distribuée au client.
- L'installateur prend l'IPv4 globale de `lo` comme identifiant serveur DHCPv4 si elle existe. Cette adresse est distincte du `/32` client et doit être joignable par le client pour ses renouvellements.
- La gateway IPv4 indiquée doit appartenir au sous-réseau de l'adresse client.
- Chaque bail DHCPv4 annonce systématiquement les DNS `89.234.141.66` et `185.233.100.100`, ainsi que les serveurs NTP IPv4 anycast de Cloudflare. Chaque réponse DHCPv6 annonce les DNS `2a00:5881:8100:1000::3` et `2a0c:e300::100`, et les adresses NTP IPv6 de Cloudflare via l'option SNTP prise en charge par Kea 2.6.

Le service d'API et les démons Kea tournent sur l'hôte Linux. Le contrôleur a besoin des droits root pour créer les VLAN et du socket Kea Control Agent local. Garder l'API derrière le réseau de gestion / un reverse proxy TLS.

Sur le routeur client, activer DHCPv6-PD sur l'interface WAN/VLAN et demander un préfixe `/56` (IA_PD). Désactiver l'attribution WAN d'un préfixe par SLAAC/RA si elle était utilisée pour obtenir ce `/56`. Garder l'écoute des RA sur le WAN afin d'apprendre la route par défaut, puis configurer l'annonce des préfixes délégués sur les interfaces LAN. Les noms exacts des options varient selon le constructeur.

## Installation rapide (Debian/Ubuntu)

Depuis une copie du dépôt, lancer l'installateur :

```sh
sudo bash ./install.sh
```

Le script demande le nom de l'interface trunk si elle n'est pas définie ou enregistrée dans l'installation précédente, et réutilise le jeton COIN existant lors d'une mise à jour. Il installe Kea/Python et son hook `run_script`, sauvegarde les configurations Kea existantes, configure les services systemd et démarre la stack.

Par défaut l'API écoute sur `127.0.0.1:8080`. Pour que COIN l'appelle à distance, la publier derrière un reverse proxy TLS et définir `COIN_API_BIND` dans `/etc/coin-dhcp/environment` selon ce montage. Le Control Agent Kea reste local sur `127.0.0.1:8000`, protégé par Basic Auth avec un secret généré par l'installateur. Si Kea ne connaît pas encore une nouvelle interface VLAN, le contrôleur redémarre DHCPv4/v6 une fois pour les lui faire découvrir, puis réapplique les livraisons existantes ; cela entraîne une brève interruption du traitement DHCP.

## Désinstallation

Depuis la copie du dépôt, lancer le script puis confirmer la suppression :

```sh
sudo bash ./uninstall.sh
```

Le script arrête et retire `coin-dhcp.service`, supprime l'application, ses secrets et son état, puis restaure les configurations Kea sauvegardées par l'installateur (ou retire les fichiers de configuration générés s'il n'y avait pas de sauvegarde). Il redémarre les services Kea concernés. Les paquets Kea/Python et les interfaces VLAN sont conservés, car ils peuvent être partagés avec d'autres services.

## API COIN

`PUT /v1/services/{service_id}` crée ou met à jour une livraison. En-tête requis : `Authorization: Bearer <COIN_API_TOKEN>`.

```json
{
  "vlan": 210,
  "ipv4": "45.8.205.250/29",
  "ipv4_gateway": "45.8.205.254",
  "ipv6_prefix": "2001:db8:1200::/56"
}
```

`DELETE /v1/services/{service_id}` retire le service et sa route IPv6 gérée. Les VLAN, adresses IPv4 client et préfixes IPv6 sont uniques ; plusieurs services peuvent partager le même sous-réseau et la même gateway IPv4 sur des VLAN différents. Le contrôleur valide l'adresse IPv4 et son préfixe (de `/1` à `/30`), la gateway IPv4 dans ce même sous-réseau, ainsi qu'un préfixe IPv6 `/56`. BIRD annonce/redistribue les préfixes selon sa configuration.

Exemple :

```sh
curl -X PUT http://127.0.0.1:8080/v1/services/client-123 \
  -H 'Authorization: Bearer secret-long-et-aleatoire' \
  -H 'Content-Type: application/json' \
  -d '{"vlan":210,"ipv4":"45.8.205.250/29","ipv4_gateway":"45.8.205.254","ipv6_prefix":"2001:db8:1200::/56"}'
```

Les erreurs de validation ou de configuration sont renvoyées en HTTP 4xx/5xx. L'état est stocké dans un fichier JSON atomique et rechargé au démarrage. En cas d'échec Kea, l'opération est annulée côté état ; vérifier les journaux Kea et du contrôleur avant de retenter.

## Limites d'exploitation

- Une seule livraison/port client est supposée par VLAN : le DHCP distribue une seule IPv4 par livraison, avec le masque et la gateway annoncés au client.
- Le contrôleur ne configure pas le routeur du client et ne modifie pas BIRD. Les routes sont annoncées/redistribuées par BIRD selon la configuration existante.
- Certaines architectures d'accès nécessitent un relais DHCP ou un réseau de transit distinct ; dans ce cas, le backend d'interface doit évoluer pour utiliser l'option relay/link-selection au lieu de créer une sous-interface serveur.
- Les VLAN, les adresses IPv4 client et les préfixes IPv6 sont uniques. Un même sous-réseau IPv4 et une même gateway peuvent être réutilisés sur plusieurs VLAN ; chaque adresse client doit rester distincte.
- La suppression de VLAN est volontairement séparée de la suppression d'un service : plusieurs équipements réseau peuvent dépendre du même VLAN et les ports ne sont pas gérés par cette API.
