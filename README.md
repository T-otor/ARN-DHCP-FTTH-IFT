# DHCP FTTO piloté par COIN

Service Linux qui reçoit les affectations de COIN, crée les interfaces VLAN sur le trunk FTTO et pousse les sous-réseaux dans Kea via son Control Agent.

## Choix retenus

- Kea DHCPv4 et DHCPv6 sont les moteurs DHCP. Chaque VLAN a un scope propre.
- L'IPv4 `/32` est l'unique adresse du pool sur son VLAN. Le premier client DHCPv4 du VLAN la reçoit ; le bail Kea la maintient liée à son client tant qu'il est valide. COIN ne fournit pas de MAC/client-ID, donc une réservation à une identité matérielle n'est pas possible.
- Le `/64` reçu de COIN est délégué en DHCPv6-PD (IA_PD) au routeur qui le demande sur le VLAN. Il faut configurer le routeur client pour demander un préfixe et l'annoncer sur son LAN.
- Le serveur écoute les interfaces VLAN locales, pas un relais. L'interface parente est le trunk FTTO.
- Le contrôleur donne à chaque interface VLAN une IPv4 serveur `169.254.x.y/32` déterministe et distincte de l'adresse client. Elle permet à Kea d'ouvrir son socket DHCPv4 et n'est pas distribuée au client.
- L'installateur prend l'IPv4 globale de `lo` comme identifiant serveur DHCPv4 si elle existe. Cette adresse est distincte du `/32` client et doit être joignable par le client pour ses renouvellements.
- Le contrôleur ne devine pas de passerelle IPv4. Un `/32` a besoin d'un modèle de routage défini par l'opérateur (par exemple option DHCP 121, ou next-hop configuré côté client) pour donner de la connectivité au-delà du lien.

Le service d'API et les démons Kea tournent sur l'hôte Linux. Le contrôleur a besoin des droits root pour créer les VLAN et du socket Kea Control Agent local. Garder l'API derrière le réseau de gestion / un reverse proxy TLS.

## Installation rapide (Debian/Ubuntu)

Depuis une copie du dépôt, lancer l'installateur :

```sh
sudo bash ./install.sh
```

Le script demande le nom de l'interface trunk si `FTTO_PARENT_IFACE` n'est pas défini et génère un jeton COIN si `COIN_API_TOKEN` n'est pas défini. Ces deux variables permettent une installation sans interaction. Il installe Kea/Python, sauvegarde les configurations Kea existantes, configure les services systemd et démarre la stack.

Par défaut l'API écoute sur `127.0.0.1:8080`. Pour que COIN l'appelle à distance, la publier derrière un reverse proxy TLS et définir `COIN_API_BIND` dans `/etc/coin-dhcp/environment` selon ce montage. Le Control Agent Kea reste local sur `127.0.0.1:8000`, protégé par Basic Auth avec un secret généré par l'installateur. Si Kea ne connaît pas encore une nouvelle interface VLAN, le contrôleur redémarre DHCPv4/v6 une fois pour les lui faire découvrir, puis réapplique les livraisons existantes ; cela entraîne une brève interruption du traitement DHCP.

## API COIN

`PUT /v1/services/{service_id}` crée ou met à jour une livraison. En-tête requis : `Authorization: Bearer <COIN_API_TOKEN>`.

```json
{
  "vlan": 210,
  "ipv4": "192.0.2.10/32",
  "ipv6_prefix": "2001:db8:1200:210::/64"
}
```

`DELETE /v1/services/{service_id}` retire le service. Les VLAN et préfixes sont uniques. Le contrôleur valide le format `/32` et `/64`; BIRD annonce/redistribue les routes selon sa configuration.

Exemple :

```sh
curl -X PUT http://127.0.0.1:8080/v1/services/client-123 \
  -H 'Authorization: Bearer secret-long-et-aleatoire' \
  -H 'Content-Type: application/json' \
  -d '{"vlan":210,"ipv4":"192.0.2.10/32","ipv6_prefix":"2001:db8:1200:210::/64"}'
```

Les erreurs de validation ou de configuration sont renvoyées en HTTP 4xx/5xx. L'état est stocké dans un fichier JSON atomique et rechargé au démarrage. En cas d'échec Kea, l'opération est annulée côté état ; vérifier les journaux Kea et du contrôleur avant de retenter.

## Limites d'exploitation

- Une seule livraison/port client est supposée par VLAN : l'IPv4 est un pool singleton.
- Le contrôleur ne configure pas le routeur du client et ne modifie pas BIRD. Les routes sont annoncées/redistribuées par BIRD selon la configuration existante.
- Vérifier le support Kea de DHCPv4 avec un scope `/32` sur la version distribuée. Certaines architectures d'accès nécessitent un relais DHCP ou un réseau de transit distinct ; dans ce cas, le backend d'interface doit évoluer pour utiliser l'option relay/link-selection au lieu de créer une sous-interface serveur.
- La suppression de VLAN est volontairement séparée de la suppression d'un service : plusieurs équipements réseau peuvent dépendre du même VLAN et les ports ne sont pas gérés par cette API.
