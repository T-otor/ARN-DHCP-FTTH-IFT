from __future__ import annotations

import ipaddress
import base64
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


DHCP4_DNS_SERVERS = ("89.234.141.66", "185.233.100.100")
DHCP6_DNS_SERVERS = ("2a00:5881:8100:1000::3", "2a0c:e300::100")
# Cloudflare's public anycast NTP service; these addresses are documented for
# clients that receive numeric servers via DHCP rather than an NTP hostname.
DHCP4_NTP_SERVERS = ("162.159.200.1", "162.159.200.123")
DHCP6_NTP_SERVERS = ("2606:4700:f1::1", "2606:4700:f1::123")


class ControllerError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


class Controller:
    def __init__(self, parent_iface: str, state_file: Path, kea_url: str,
                 kea_user: str, kea_password_file: Path,
                 kea4_unit: str, kea6_unit: str,
                 dhcp4_server_identifier: str | None):
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,15}", parent_iface):
            raise ValueError("Invalid FTTO_PARENT_IFACE")
        self.parent_iface = parent_iface
        self.state_file = state_file
        self.kea_url = kea_url
        self.kea_user = kea_user
        self.kea_password_file = kea_password_file
        self.kea4_unit = kea4_unit
        self.kea6_unit = kea6_unit
        self.dhcp4_server_identifier = dhcp4_server_identifier
        self.kea6_run_script_library = os.getenv("KEA6_RUN_SCRIPT_LIBRARY", "")
        self.kea4_socket = Path(os.getenv("KEA4_CONTROL_SOCKET", "/run/kea/kea4-ctrl-socket"))
        self.kea6_socket = Path(os.getenv("KEA6_CONTROL_SOCKET", "/run/kea/kea6-ctrl-socket"))
        self.lock = threading.RLock()
        self.services: dict[str, dict[str, Any]] = self._load_state()

    @classmethod
    def from_env(cls) -> "Controller":
        parent = os.getenv("FTTO_PARENT_IFACE", "")
        if not parent:
            # Keep imports and /healthz usable while making mutations fail closed.
            parent = "UNCONFIGURED"
        server_id = os.getenv("DHCP4_SERVER_IDENTIFIER", "").strip() or None
        if not server_id:
            try:
                result = subprocess.run(
                    ["ip", "-4", "-o", "address", "show", "dev", "lo", "scope", "global"],
                    check=True, text=True, capture_output=True,
                )
                match = re.search(r"\binet\s+([0-9.]+)/", result.stdout)
                server_id = match.group(1) if match else None
            except (OSError, subprocess.CalledProcessError):
                server_id = None
        if server_id:
            try:
                parsed_server_id = ipaddress.ip_address(server_id)
            except ValueError as exc:
                raise ValueError("DHCP4_SERVER_IDENTIFIER must be an IPv4 address") from exc
            if parsed_server_id.version != 4:
                raise ValueError("DHCP4_SERVER_IDENTIFIER must be an IPv4 address")
            server_id = str(parsed_server_id)
        return cls(parent, Path(os.getenv("COIN_STATE_FILE", "/var/lib/coin-dhcp/services.json")),
                   os.getenv("KEA_CONTROL_URL", "http://127.0.0.1:8000/"),
                   os.getenv("KEA_CONTROL_USER", "coin-dhcp"),
                   Path(os.getenv("KEA_CONTROL_PASSWORD_FILE", "/etc/kea/kea-api-password")),
                   os.getenv("KEA4_UNIT", "kea-dhcp4-server.service"),
                   os.getenv("KEA6_UNIT", "kea-dhcp6-server.service"), server_id)

    def _load_state(self) -> dict[str, dict[str, Any]]:
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("state root must be an object")
            for assignment in data.values():
                if not isinstance(assignment, dict):
                    raise ValueError("each state entry must be an object")
                # Only routes learned from Kea are restored. Older experimental
                # configurations may contain a manually supplied next hop.
                if assignment.get("ipv6_next_hop_source") != "kea":
                    assignment["ipv6_next_hop"] = None
            return data
        except FileNotFoundError:
            return {}
        except (json.JSONDecodeError, ValueError) as exc:
            raise RuntimeError(f"Invalid state file {self.state_file}: {exc}") from exc

    def upsert(self, service_id: str, raw: dict[str, Any]) -> dict[str, object]:
        with self.lock:
            if self.parent_iface == "UNCONFIGURED":
                raise ControllerError("FTTO_PARENT_IFACE is not configured", 503)
            assignment = self._validate(service_id, raw)
            old = self.services.get(service_id)
            if (old and old["vlan"] == assignment["vlan"] and
                    old["ipv6_prefix"] == assignment["ipv6_prefix"] and
                    old.get("ipv6_next_hop_source") == "kea" and old.get("ipv6_next_hop")):
                assignment["ipv6_next_hop"] = old["ipv6_next_hop"]
                assignment["ipv6_next_hop_source"] = "kea"
            candidate = {**self.services, service_id: assignment}
            self._assert_unique(candidate)
            try:
                self._ensure_vlan(assignment["vlan"], assignment)
                self._apply_ipv6_route(assignment)
                self._apply_kea_with_interface_refresh(candidate)
                self._save(candidate)
            except Exception as exc:
                try:
                    if (assignment.get("ipv6_next_hop") and
                            (not old or old["ipv6_prefix"] != assignment["ipv6_prefix"])):
                        self._remove_ipv6_route(assignment)
                    if old and old.get("ipv6_next_hop"):
                        self._apply_ipv6_route(old)
                except Exception:
                    pass
                # If config-set succeeded but state persistence failed, restore the previous view.
                try:
                    self._apply_kea(self.services)
                except Exception:
                    pass
                if old is None or old["vlan"] != assignment["vlan"]:
                    self._remove_vlan_if_unused(assignment["vlan"], self.services)
                else:
                    self._ensure_vlan(old["vlan"], old)
                    if (old["ipv4_gateway"] != assignment["ipv4_gateway"] or
                            ipaddress.ip_interface(old["ipv4"]).network.prefixlen !=
                            ipaddress.ip_interface(assignment["ipv4"]).network.prefixlen):
                        self._remove_vlan_gateway(assignment["vlan"], assignment)
                if isinstance(exc, ControllerError):
                    raise
                raise ControllerError(f"Failed to apply assignment: {exc}", 502) from exc
            self.services = candidate
            if old and old["vlan"] != assignment["vlan"]:
                self._remove_vlan_if_unused(old["vlan"], candidate)
            if (old and old.get("ipv6_next_hop") and
                    (old["ipv6_prefix"] != assignment["ipv6_prefix"] or
                     old["vlan"] != assignment["vlan"])):
                self._remove_ipv6_route(old)
            elif old and (old["ipv4_gateway"] != assignment["ipv4_gateway"] or
                          ipaddress.ip_interface(old["ipv4"]).network.prefixlen !=
                          ipaddress.ip_interface(assignment["ipv4"]).network.prefixlen):
                self._remove_vlan_gateway(old["vlan"], old)
            return {"service_id": service_id, "vlan": assignment["vlan"],
                    "ipv4": assignment["ipv4"], "ipv4_gateway": assignment["ipv4_gateway"],
                    "ipv6_prefix": assignment["ipv6_prefix"],
                    "interface": self._ifname(assignment["vlan"]), "status": "applied"}

    def reconcile(self) -> None:
        """Restore Linux VLANs and Kea's in-memory config from persistent COIN state."""
        with self.lock:
            if self.parent_iface == "UNCONFIGURED":
                raise RuntimeError("FTTO_PARENT_IFACE is not configured")
            for assignment in self.services.values():
                self._ensure_vlan(assignment["vlan"], assignment)
                self._apply_ipv6_route(assignment)
            self._apply_kea_with_interface_refresh(self.services)

    def delete(self, service_id: str) -> None:
        with self.lock:
            if service_id not in self.services:
                raise ControllerError("Unknown service", 404)
            old = self.services[service_id]
            candidate = {key: value for key, value in self.services.items() if key != service_id}
            try:
                self._apply_kea(candidate)
                self._save(candidate)
            except Exception as exc:
                try:
                    self._apply_kea(self.services)
                except Exception:
                    pass
                raise ControllerError(f"Failed to remove assignment: {exc}", 502) from exc
            self.services = candidate
            if old.get("ipv6_next_hop"):
                self._remove_ipv6_route(old)
            self._remove_vlan_if_unused(old["vlan"], candidate)

    def learn_dhcp6_next_hop(self, prefix: str, remote_address: str | None) -> None:
        """Install or remove a return route learned from Kea's IA_PD lease event."""
        try:
            network = ipaddress.ip_network(prefix, strict=False)
        except ValueError as exc:
            raise ControllerError(f"Invalid delegated prefix: {exc}") from exc
        if network.version != 6 or network.prefixlen != 56:
            raise ControllerError("Delegated prefix must be an IPv6 /56")
        canonical_prefix = str(network)
        with self.lock:
            matches = [(sid, item) for sid, item in self.services.items()
                       if item["ipv6_prefix"] == canonical_prefix]
            if len(matches) != 1:
                raise ControllerError("No unique COIN service matches the delegated prefix", 404)
            service_id, current = matches[0]
            if remote_address is None:
                if not current.get("ipv6_next_hop"):
                    return
                self._remove_ipv6_route(current)
                updated = {**current, "ipv6_next_hop": None, "ipv6_next_hop_source": None}
            else:
                try:
                    next_hop = ipaddress.ip_address(remote_address.split("%", 1)[0])
                except ValueError as exc:
                    raise ControllerError(f"Invalid DHCPv6 client source address: {exc}") from exc
                if next_hop.version != 6 or not next_hop.is_link_local:
                    raise ControllerError("DHCPv6 client source must be link-local")
                updated = {**current, "ipv6_next_hop": str(next_hop),
                           "ipv6_next_hop_source": "kea"}
                self._apply_ipv6_route(updated)
            candidate = {**self.services, service_id: updated}
            try:
                self._save(candidate)
            except Exception as exc:
                if current.get("ipv6_next_hop"):
                    self._apply_ipv6_route(current)
                else:
                    self._remove_ipv6_route(updated)
                raise ControllerError(f"Failed to save learned DHCPv6 route: {exc}", 502) from exc
            self.services = candidate

    def _validate(self, service_id: str, raw: dict[str, Any]) -> dict[str, Any]:
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", service_id):
            raise ControllerError("service_id contains unsupported characters")
        try:
            v4 = ipaddress.ip_interface(raw["ipv4"])
            v4_gateway = ipaddress.ip_address(raw["ipv4_gateway"])
            v6 = ipaddress.ip_network(raw["ipv6_prefix"], strict=True)
        except (KeyError, ValueError, TypeError) as exc:
            raise ControllerError(f"Invalid address or prefix: {exc}") from exc
        if v4.version != 4 or v4.network.prefixlen > 30:
            raise ControllerError("ipv4 must be an IPv4 interface from /1 to /30")
        if v4_gateway.version != 4 or v4_gateway not in v4.network or v4_gateway == v4.ip:
            raise ControllerError("ipv4_gateway must be a different IPv4 host in the ipv4 subnet")
        if v4.ip in (v4.network.network_address, v4.network.broadcast_address):
            raise ControllerError("ipv4 must be a usable host address, not the network or broadcast address")
        if v6.version != 6 or v6.prefixlen != 56:
            raise ControllerError("ipv6_prefix must be an IPv6 /56")
        vlan = raw["vlan"]
        return {"vlan": vlan, "ipv4": str(v4), "ipv4_gateway": str(v4_gateway),
                "ipv6_prefix": str(v6), "ipv6_next_hop": None,
                "ipv6_next_hop_source": None}

    @staticmethod
    def _assert_unique(services: dict[str, dict[str, Any]]) -> None:
        for field in ("vlan", "ipv6_prefix"):
            values = [item[field] for item in services.values()]
            if len(values) != len(set(values)):
                raise ControllerError(f"Each service must have a unique {field}", 409)
        ipv4_addresses = [str(ipaddress.ip_interface(item["ipv4"]).ip)
                          for item in services.values()]
        if len(ipv4_addresses) != len(set(ipv4_addresses)):
            raise ControllerError("Each service must have a unique IPv4 address", 409)

    def _ifname(self, vlan: int) -> str:
        return f"{self.parent_iface}.{vlan}"

    def _run_ip(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(["ip", *args], check=check, text=True, capture_output=True)
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or exc.stdout or str(exc)).strip()
            command = " ".join(["ip", *args])
            raise ControllerError(f"{command} failed: {detail}", 502) from exc

    def _ensure_vlan(self, vlan: int, assignment: dict[str, Any] | None = None) -> None:
        name = self._ifname(vlan)
        probe = self._run_ip("link", "show", "dev", name, check=False)
        if probe.returncode:
            self._run_ip("link", "add", "link", self.parent_iface, "name", name, "type", "vlan", "id", str(vlan))
        # Kea's DHCPv4 raw socket needs its transport address. Keep it alongside
        # the service gateway, which is also the router address advertised to clients.
        address_check = self._run_ip("-4", "-o", "address", "show", "dev", name)
        server_ip = self._vlan_server_address(vlan)
        if f"{server_ip}/32" not in address_check.stdout:
            self._run_ip("address", "replace", f"{server_ip}/32", "dev", name, "scope", "link")
        if assignment:
            prefixlen = ipaddress.ip_interface(assignment["ipv4"]).network.prefixlen
            self._run_ip("address", "replace", f"{assignment['ipv4_gateway']}/{prefixlen}",
                         "dev", name, "scope", "link")
        self._run_ip("link", "set", "dev", name, "up")
        self._wait_for_ipv6_link_local(name)

    def _wait_for_ipv6_link_local(self, interface: str, timeout: float = 10.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            result = self._run_ip("-6", "-o", "address", "show", "dev", interface,
                                  "scope", "link", check=False)
            addresses = result.stdout
            if "dadfailed" in addresses:
                raise ControllerError(
                    f"IPv6 link-local address on {interface} failed duplicate-address detection", 502
                )
            if "inet6 fe80:" in addresses and "tentative" not in addresses:
                return
            time.sleep(0.1)
        raise ControllerError(
            f"IPv6 link-local address on {interface} was not ready after {timeout:g} seconds", 502
        )

    def _remove_vlan_gateway(self, vlan: int, assignment: dict[str, Any]) -> None:
        prefixlen = ipaddress.ip_interface(assignment["ipv4"]).network.prefixlen
        self._run_ip("address", "del", f"{assignment['ipv4_gateway']}/{prefixlen}",
                     "dev", self._ifname(vlan), check=False)

    def _apply_ipv6_route(self, assignment: dict[str, Any]) -> None:
        next_hop = assignment.get("ipv6_next_hop")
        if not next_hop:
            return
        self._run_ip("-6", "route", "replace", assignment["ipv6_prefix"],
                     "via", next_hop, "dev", self._ifname(assignment["vlan"]))

    def _remove_ipv6_route(self, assignment: dict[str, Any]) -> None:
        self._run_ip("-6", "route", "del", assignment["ipv6_prefix"],
                     "dev", self._ifname(assignment["vlan"]), check=False)

    @staticmethod
    def _vlan_server_address(vlan: int) -> str:
        # Map VLAN 1..4094 to unique addresses 169.254.1.1..169.254.17.254.
        host = 256 + vlan
        return f"169.254.{host // 256}.{host % 256}"

    def _remove_vlan_if_unused(self, vlan: int, services: dict[str, dict[str, Any]]) -> None:
        if any(s["vlan"] == vlan for s in services.values()):
            return
        self._run_ip("link", "delete", "dev", self._ifname(vlan), check=False)

    def _kea_configs(self, services: dict[str, dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any]]:
        interfaces = sorted({self._ifname(s["vlan"]) for s in services.values()})
        # Kea's raw sockets need an explicit address when an interface has
        # multiple IPv4 addresses. Bind each VLAN to its unique 169.254/32
        # transport address; the customer gateway may be duplicated across VLANs.
        interfaces4 = sorted({
            f"{self._ifname(s['vlan'])}/{self._vlan_server_address(s['vlan'])}"
            for s in services.values()
        })
        if self.dhcp4_server_identifier:
            dhcp4_server_option = [{
                "name": "dhcp-server-identifier", "data": self.dhcp4_server_identifier
            }]
        else:
            dhcp4_server_option = []
        subnet4 = []
        client_classes = []
        for sid, service in sorted(services.items()):
            interface = self._ifname(service["vlan"])
            service_address = ipaddress.ip_interface(service["ipv4"])
            network = service_address.network
            # Kea needs an explicit interface-to-subnet association when the
            # DHCP socket is bound to the distinct 169.254 transport address.
            # Keep each service's host bits in the subnet string so Kea can
            # distinguish identical prefixes on separate VLAN interfaces.
            subnet = {
                "id": self._subnet_id(sid, service),
                "subnet": str(service_address),
                "interface": interface,
                "option-data": [
                    {"name": "subnet-mask", "data": str(ipaddress.ip_network(network).netmask)},
                    *dhcp4_server_option,
                    {"name": "domain-name-servers", "data": ", ".join(DHCP4_DNS_SERVERS),
                     "always-send": True},
                    {"name": "ntp-servers", "data": ", ".join(DHCP4_NTP_SERVERS),
                     "always-send": True},
                ],
                "pools": [],
            }
            client_class = f"coin_vlan_{service['vlan']}"
            client_classes.append({
                "name": client_class,
                "test": f"pkt.iface == '{interface}'",
            })
            subnet["pools"].append({
                "pool": f"{service_address.ip} - {service_address.ip}",
                "client-class": client_class,
                "option-data": [{"name": "routers", "data": service["ipv4_gateway"]}],
            })
            subnet4.append(subnet)
        dhcp4 = {
            "interfaces-config": {"interfaces": interfaces4},
            "client-classes": client_classes,
            "control-socket": {"socket-type": "unix", "socket-name": "/run/kea/kea4-ctrl-socket"},
            "lease-database": {"type": "memfile", "persist": True, "name": "/var/lib/kea/kea-leases4.csv"},
            "valid-lifetime": 3600,
            "renew-timer": 900,
            "rebind-timer": 1800,
            "subnet4": subnet4,
            "loggers": [{"name": "kea-dhcp4", "output-options": [{"output": "stdout"}],
                         "severity": "INFO"}],
        }
        dhcp6 = {
            "interfaces-config": {"interfaces": interfaces},
            "control-socket": {"socket-type": "unix", "socket-name": "/run/kea/kea6-ctrl-socket"},
            "lease-database": {"type": "memfile", "persist": True, "name": "/var/lib/kea/kea-leases6.csv"},
            "preferred-lifetime": 1800,
            "valid-lifetime": 3600,
            "renew-timer": 900,
            "rebind-timer": 1800,
            "subnet6": [{
                "id": self._subnet_id(sid, s), "subnet": s["ipv6_prefix"],
                # DHCPv6-PD-only links have no global address from the delegated prefix.
                # Explicit interface selection binds this scope to the delivery VLAN.
                "interface": self._ifname(s["vlan"]),
                # Kea expects a bare IPv6 address in `prefix`; lengths are separate fields.
                "pd-pools": [{
                    "prefix": str(ipaddress.ip_network(s["ipv6_prefix"]).network_address),
                    "prefix-len": 56,
                    "delegated-len": 56,
                }],
                "option-data": [
                    {"name": "dns-servers", "data": ", ".join(DHCP6_DNS_SERVERS),
                     "always-send": True},
                    # Kea 2.6 (used by the current deployment) supports RFC 4075's
                    # IPv6 SNTP server option; advertise Cloudflare NTP endpoints.
                    {"name": "sntp-servers", "data": ", ".join(DHCP6_NTP_SERVERS),
                     "always-send": True},
                ],
            } for sid, s in sorted(services.items())],
            "hooks-libraries": ([{
                "library": self.kea6_run_script_library,
                "parameters": {
                    "name": "/usr/share/kea/scripts/coin-dhcp-route-hook.py",
                    "sync": False,
                },
            }] if self.kea6_run_script_library else []),
            "loggers": [{"name": "kea-dhcp6", "output-options": [{"output": "stdout"}],
                         "severity": "INFO"}],
        }
        return dhcp4, dhcp6

    @staticmethod
    def _subnet_id(service_id: str, service: dict[str, Any]) -> int:
        # Stable, positive 31-bit ID; collisions are checked before applying.
        import hashlib
        digest = hashlib.sha256(f"{service_id}:{service['vlan']}".encode()).digest()
        return int.from_bytes(digest[:4], "big") & 0x7fffffff or 1

    def _apply_kea(self, services: dict[str, dict[str, Any]]) -> None:
        cfg4, cfg6 = self._kea_configs(services)
        ids = [self._subnet_id(k, v) for k, v in services.items()]
        if len(ids) != len(set(ids)):
            raise ControllerError("Kea subnet ID collision", 409)
        try:
            password = self.kea_password_file.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise ControllerError(f"Cannot read Kea API password file: {exc}", 503) from exc
        auth = base64.b64encode(f"{self.kea_user}:{password}".encode("utf-8")).decode("ascii")
        for service, config in (("dhcp4", {"Dhcp4": cfg4}), ("dhcp6", {"Dhcp6": cfg6})):
            payload = json.dumps({"command": "config-set", "service": [service], "arguments": config}).encode()
            request = urllib.request.Request(self.kea_url, payload, {
                "Content-Type": "application/json", "Authorization": f"Basic {auth}"
            })
            try:
                with urllib.request.urlopen(request, timeout=5) as response:
                    result = json.loads(response.read())
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
                raise ControllerError(f"Kea {service} control request failed: {exc}", 502) from exc
            if not isinstance(result, list) or not result or result[0].get("result") != 0:
                raise ControllerError(f"Kea {service} rejected config: {result}", 502)

    def _apply_kea_with_interface_refresh(self, services: dict[str, dict[str, Any]]) -> None:
        try:
            self._apply_kea(services)
        except ControllerError as exc:
            if "is not present in the system" not in str(exc):
                raise
            # Kea 2.6's interface cache may predate a VLAN created by this request.
            # Restarting after the link exists refreshes it; config-set restores all scopes.
            try:
                subprocess.run(
                    ["systemctl", "restart", self.kea4_unit, self.kea6_unit],
                    check=True, text=True, capture_output=True,
                )
            except subprocess.CalledProcessError as restart_error:
                detail = (restart_error.stderr or restart_error.stdout or str(restart_error)).strip()
                raise ControllerError(f"Could not refresh Kea interfaces: {detail}", 502) from restart_error
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if self.kea4_socket.exists() and self.kea6_socket.exists():
                    break
                time.sleep(0.2)
            else:
                missing = [str(path) for path in (self.kea4_socket, self.kea6_socket) if not path.exists()]
                raise ControllerError(
                    f"Kea restarted but control sockets did not appear: {', '.join(missing)}", 502
                )
            self._apply_kea(services)

    def _save(self, data: dict[str, dict[str, Any]]) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix="services-", suffix=".json", dir=self.state_file.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, sort_keys=True)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_name, self.state_file)
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
