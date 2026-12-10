#!/usr/bin/env python3
"""Root helper for FelfelDM's multi-interface routing.

FelfelDM calls this through pkexec when the user enables "Network
Interfaces" and accepts the routing prompt.  It only ever runs ``ip`` with
values that pass the strict validation below; nothing else is executed.

Usage (root):
    net_routing_helper.py apply '<json list of specs>'
    net_routing_helper.py clear '<json list of specs>'

A spec is produced by core/net_routing.py:
    {"iface": "wlan0", "address": "192.168.1.9", "prefix": 24,
     "network": "192.168.1.0", "gateway": "192.168.1.1",
     "table": 10002, "priority": 1002}

For each interface it:
  * stores the connected route + default route in a private table, and
  * adds an ``ip rule`` sending packets whose source is that interface's
    address to that table.

``clear`` removes the rule (by priority) and flushes the table.  It does not
touch anything it did not create, and it never takes an interface down.
"""

from __future__ import annotations

import ipaddress
import json
import re
import subprocess
import sys
from typing import NoReturn

IFACE_RE = re.compile(r"^[A-Za-z0-9_.:@-]{1,32}$")
MAX_SPECS = 8


def _fail(message: str) -> NoReturn:
    print(f"felfeldm-net-routing: {message}", file=sys.stderr)
    raise SystemExit(1)


def _ip(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    try:
        proc = subprocess.run(
            ["ip", *args], capture_output=True, text=True, timeout=15
        )
    except (OSError, subprocess.SubprocessError) as exc:
        _fail(f"cannot run ip {args[0]}: {exc}")
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        _fail(f"ip {' '.join(args)}: {detail or proc.returncode}")
    return proc


def _interface_addresses(iface: str) -> set:
    out = _ip("-4", "-o", "addr", "show", "dev", iface, check=False).stdout
    addresses = set()
    for match in re.finditer(r"\binet\s+(\S+)", out or ""):
        try:
            addresses.add(ipaddress.ip_interface(match.group(1)).ip)
        except ValueError:
            continue
    return addresses


def parse_specs(raw: str) -> list:
    if not raw or len(raw) > 8192:
        _fail("invalid payload")

    try:
        data = json.loads(raw)
    except ValueError:
        _fail("payload is not valid JSON")

    if not isinstance(data, list) or not data or len(data) > MAX_SPECS:
        _fail("payload must be a non-empty list of at most 8 interfaces")

    specs = []
    for item in data:
        if not isinstance(item, dict):
            _fail("each spec must be an object")

        iface = str(item.get("iface", ""))
        if not IFACE_RE.match(iface):
            _fail("invalid interface name")

        try:
            address = ipaddress.IPv4Address(str(item.get("address", "")))
            gateway = ipaddress.IPv4Address(str(item.get("gateway", "")))
            prefix = int(item.get("prefix"))
            table = int(item.get("table"))
            priority = int(item.get("priority"))
            network = ipaddress.IPv4Network(
                f"{item.get('network', '')}/{prefix}", strict=False
            )
        except (TypeError, ValueError):
            _fail(f"{iface}: invalid address, gateway, prefix or table")

        if not 0 <= prefix <= 32:
            _fail(f"{iface}: invalid prefix length")
        if not 1 <= table <= 2_147_483_647:
            _fail(f"{iface}: invalid routing table")
        if not 1 <= priority <= 32765:
            _fail(f"{iface}: invalid rule priority")
        if address not in network:
            _fail(f"{iface}: address {address} is outside {network}")

        specs.append(
            {
                "iface": iface,
                "address": address,
                "gateway": gateway,
                "network": network,
                "prefix": prefix,
                "table": table,
                "priority": priority,
            }
        )
    return specs


def apply_spec(spec: dict) -> None:
    iface = spec["iface"]
    address = spec["address"]
    gateway = spec["gateway"]
    network = spec["network"]
    table = str(spec["table"])
    priority = str(spec["priority"])

    # Refuse to route a source address the interface does not own.  This keeps
    # a bad/hostile spec from hijacking unrelated traffic.
    if address not in _interface_addresses(iface):
        _fail(f"{iface}: {address} is not assigned to this interface")

    # Idempotent: replace our own rule/table instead of stacking duplicates.
    _ip("rule", "del", "priority", priority, check=False)

    _ip(
        "route",
        "replace",
        str(network),
        "dev",
        iface,
        "src",
        str(address),
        "table",
        table,
    )

    extra = [] if gateway in network else ["onlink"]
    _ip(
        "route",
        "replace",
        "default",
        "via",
        str(gateway),
        "dev",
        iface,
        *extra,
        "table",
        table,
    )

    _ip(
        "rule",
        "add",
        "from",
        f"{address}/32",
        "lookup",
        table,
        "priority",
        priority,
    )
    print(f"applied: {iface} {address} table {table} priority {priority}")


def clear_spec(spec: dict) -> None:
    # Remove by the identifiers we created; the interface/address may be gone
    # (unplugged, DHCP changed), so nothing here depends on them.
    _ip("rule", "del", "priority", str(spec["priority"]), check=False)
    _ip("route", "flush", "table", str(spec["table"]), check=False)
    print(f"cleared: {spec['iface']} table {spec['table']}")


def main(argv: list) -> int:
    if len(argv) != 3 or argv[1] not in ("apply", "clear"):
        print(__doc__, file=sys.stderr)
        return 2

    action = argv[1]
    specs = parse_specs(argv[2])

    if action == "apply":
        for spec in specs:
            apply_spec(spec)
    else:
        for spec in specs:
            clear_spec(spec)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))