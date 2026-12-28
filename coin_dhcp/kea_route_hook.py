#!/usr/bin/python3
"""Forward Kea IA_PD lease changes to the privileged COIN controller."""

from __future__ import annotations

import ipaddress
import json
import os
import sys
import syslog
import urllib.error
import urllib.request
from pathlib import Path


CONFIG_FILE = Path("/etc/kea/coin-dhcp-route-hook.json")
syslog.openlog("coin-dhcp-route-hook", syslog.LOG_PID, syslog.LOG_DAEMON)


def log(message: str) -> None:
    syslog.syslog(syslog.LOG_INFO, f"coin-dhcp-route-hook: {message}")


def post_event(config: dict[str, str], prefix: str, remote_address: str | None) -> None:
    payload = json.dumps({"prefix": prefix, "remote_address": remote_address}).encode("utf-8")
    request = urllib.request.Request(config["url"], payload, {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {config['token']}",
    })
    with urllib.request.urlopen(request, timeout=3) as response:
        response.read()


def prefix_from_fields(address: str, prefix_length: str) -> str | None:
    try:
        value = address if "/" in address else f"{address}/{prefix_length}"
        network = ipaddress.ip_network(value, strict=False)
    except ValueError:
        return None
    if network.version != 6 or network.prefixlen != 56:
        return None
    return str(network)


def call_api(config: dict[str, str], prefix: str, remote_address: str | None) -> None:
    try:
        post_event(config, prefix, remote_address)
        log(f"updated {prefix} remote={remote_address or '-'}")
    except (OSError, urllib.error.URLError, TimeoutError) as exc:
        log(f"API error for {prefix}: {exc}")
        print(f"coin-dhcp route hook: {prefix}: {exc}", file=sys.stderr)


def committed(config: dict[str, str]) -> None:
    remote = os.environ.get("QUERY6_REMOTE_ADDR", "")
    try:
        count = int(os.environ.get("DELETED_LEASES6_SIZE", "0"))
    except ValueError:
        count = 0
    for index in range(count):
        prefix = prefix_from_fields(
            os.environ.get(f"DELETED_LEASES6_AT{index}_ADDRESS", ""),
            os.environ.get(f"DELETED_LEASES6_AT{index}_PREFIX_LEN", ""),
        )
        if prefix:
            call_api(config, prefix, None)
    try:
        count = int(os.environ.get("LEASES6_SIZE", "0"))
    except ValueError:
        count = 0
    try:
        remote_ip = ipaddress.ip_address(remote)
    except ValueError:
        return
    if remote_ip.version != 6 or not remote_ip.is_link_local:
        return
    for index in range(count):
        prefix = prefix_from_fields(
            os.environ.get(f"LEASES6_AT{index}_ADDRESS", ""),
            os.environ.get(f"LEASES6_AT{index}_PREFIX_LEN", ""),
        )
        if prefix:
            call_api(config, prefix, str(remote_ip))


def released(config: dict[str, str]) -> None:
    prefix = prefix_from_fields(
        os.environ.get("LEASE6_ADDRESS", ""), os.environ.get("LEASE6_PREFIX_LEN", "")
    )
    if prefix:
        call_api(config, prefix, None)


def renewed(config: dict[str, str]) -> None:
    """Refresh a delegated route when Kea renews or rebinds an IA_PD."""
    remote = os.environ.get("QUERY6_REMOTE_ADDR", "")
    try:
        remote_ip = ipaddress.ip_address(remote)
    except ValueError:
        return
    if remote_ip.version != 6 or not remote_ip.is_link_local:
        return
    prefix = prefix_from_fields(
        os.environ.get("LEASE6_ADDRESS", ""),
        os.environ.get("LEASE6_PREFIX_LEN", ""),
    )
    if prefix:
        call_api(config, prefix, str(remote_ip))


def main() -> int:
    if len(sys.argv) != 2:
        return 2
    try:
        config = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"coin-dhcp route hook: cannot read configuration: {exc}", file=sys.stderr)
        return 1
    hook = sys.argv[1]
    log(
        f"called hook={hook} remote={os.environ.get('QUERY6_REMOTE_ADDR', '-') } "
        f"leases={os.environ.get('LEASES6_SIZE', '-')} "
        f"deleted={os.environ.get('DELETED_LEASES6_SIZE', '-')} "
        f"lease={os.environ.get('LEASE6_ADDRESS', '-')} "
        f"prefix_len={os.environ.get('LEASE6_PREFIX_LEN', '-')}"
    )
    if hook == "leases6_committed":
        committed(config)
    elif hook in {"lease6_renew", "lease6_rebind"}:
        renewed(config)
    elif hook in {"lease6_release", "lease6_expire", "lease6_decline"}:
        released(config)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
