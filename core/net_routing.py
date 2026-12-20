"""Source-based policy routing for aria2's multi-interface downloads.

Why this exists
---------------
``--multiple-interface`` only makes aria2 *bind sockets* to the addresses of
the selected interfaces.  The kernel still picks the egress device from the
routing table, so when two interfaces both have a default route the one with
the lower metric wins and every connection leaves through it.  (Measured on a
Wi-Fi + USB-tether laptop: 8 connections were spread over both source
addresses, but 100% of the bytes left the tether.)

The fix is the standard multi-WAN setup: one routing table per interface plus
an ``ip rule`` that sends packets whose *source* is that interface's address
to its own table.  That needs root, so the actual work is done by
``utils/net_routing_helper.py`` started through pkexec.

This module only builds/validates plans, checks whether they are applied and
stores which rules FelfelDM created so they can be removed cleanly.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
from dataclasses import asdict, dataclass
from typing import Iterable, List, Optional, Tuple

CONFIG_DIR = os.path.expanduser("~/.config/felfelDM")
STATE_PATH = os.path.join(CONFIG_DIR, "routing_state.json")

# Tables/priorities FelfelDM owns.  Priorities below the usual VPN mark rules
# (throne/others use 9000+) so the selected interfaces really are used.
TABLE_BASE = 10000
PRIORITY_BASE = 1000

_PROBE = "1.1.1.1"


@dataclass(frozen=True)
class RouteSpec:
    iface: str
    address: str
    prefix: int
    network: str
    gateway: str
    table: int
    priority: int


@dataclass(frozen=True)
class Plan:
    specs: List[RouteSpec]
    problems: List[str]


def _ip(*args: str, timeout: float = 3.0) -> Optional[str]:
    try:
        proc = subprocess.run(
            ["ip", *args], capture_output=True, text=True, timeout=timeout
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def _ifindex(iface: str) -> Optional[int]:
    try:
        for index, name in socket.if_nameindex():
            if name == iface:
                return index
    except OSError:
        pass
    return None


def _interface_ipv4(iface: str) -> Optional[str]:
    out = _ip("-4", "-o", "addr", "show", "dev", iface)
    for line in (out or "").splitlines():
        match = re.search(r"\binet\s+(\S+)", line)
        if not match:
            continue
        cidr = match.group(1)
        if cidr.startswith("169.254."):
            continue
        return cidr
    return None


def default_route_ifaces() -> set:
    """Interfaces that own an IPv4 default route (i.e. can be aggregated)."""
    out = _ip("-4", "route", "show", "default") or ""
    names = set()
    for line in out.splitlines():
        match = re.search(r"\bdev\s+(\S+)", line)
        if match:
            names.add(match.group(1))
    return names


def default_gateway(iface: str) -> Optional[str]:
    """IPv4 gateway of the default route that belongs to `iface`."""
    out = _ip("-4", "route", "show", "default")
    for line in (out or "").splitlines():
        if f" dev {iface} " not in f" {line} ":
            continue
        match = re.search(r"\bvia\s+(\S+)", line)
        if match:
            return match.group(1)
    return None


def build_plan(interfaces: Iterable[str]) -> Plan:
    """Build per-interface routing specs for the given interface names."""
    specs: List[RouteSpec] = []
    problems: List[str] = []

    for iface in interfaces:
        index = _ifindex(iface)
        if index is None:
            problems.append(f"{iface}: interface not found")
            continue

        cidr = _interface_ipv4(iface)
        if not cidr:
            problems.append(f"{iface}: no IPv4 address")
            continue

        gateway = default_gateway(iface)
        if not gateway:
            problems.append(
                f"{iface}: no IPv4 default route of its own "
                "(VPN/tunnel interfaces cannot be aggregated this way)"
            )
            continue

        try:
            ip_iface = ipaddress.ip_interface(cidr)
            ipaddress.IPv4Address(gateway)
        except ValueError:
            problems.append(f"{iface}: unreadable address or gateway")
            continue

        table = TABLE_BASE + index
        priority = PRIORITY_BASE + index
        if priority > 32765:
            problems.append(f"{iface}: interface index too large")
            continue

        specs.append(
            RouteSpec(
                iface=iface,
                address=str(ip_iface.ip),
                prefix=ip_iface.network.prefixlen,
                network=str(ip_iface.network.network_address),
                gateway=gateway,
                table=table,
                priority=priority,
            )
        )

    return Plan(specs=specs, problems=problems)


def _rule_text() -> str:
    return _ip("rule", "show") or ""


def is_configured(specs: Iterable[RouteSpec]) -> bool:
    """True when every spec already has its rule and table in the kernel."""
    rules = _rule_text()
    for spec in specs:
        prefix = f"from {spec.address}"
        if prefix not in rules:
            return False
        if f"lookup {spec.table}" not in rules and f"table {spec.table}" not in rules:
            return False
        table_routes = _ip("-4", "route", "show", "table", str(spec.table)) or ""
        if "default" not in table_routes:
            return False
    return True


def verify_egress(specs: Iterable[RouteSpec], probe: str = _PROBE) -> List[str]:
    """Check that a packet from each source really leaves via its interface."""
    problems: List[str] = []
    for spec in specs:
        out = _ip("route", "get", probe, "from", spec.address)
        match = re.search(r"\bdev\s+(\S+)", out or "")
        device = match.group(1) if match else None
        if device != spec.iface:
            problems.append(
                f"{spec.iface}: traffic from {spec.address} would leave via "
                f"{device or 'unknown'}"
            )
    return problems


def same_specs(left: Iterable[RouteSpec], right: Iterable[RouteSpec]) -> bool:
    """True when both plans describe exactly the same rules/tables."""

    def key(spec: RouteSpec):
        return (spec.iface, spec.address, spec.gateway, spec.table, spec.priority)

    return {key(spec) for spec in left} == {key(spec) for spec in right}


def load_state() -> List[RouteSpec]:
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return [
            RouteSpec(
                iface=str(item["iface"]),
                address=str(item["address"]),
                prefix=int(item["prefix"]),
                network=str(item["network"]),
                gateway=str(item["gateway"]),
                table=int(item["table"]),
                priority=int(item["priority"]),
            )
            for item in data
        ]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def save_state(specs: Iterable[RouteSpec]) -> None:
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        payload = [asdict(spec) for spec in specs]
        fd = os.open(STATE_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
    except OSError as exc:
        print(f"⚠️ Could not save routing state: {exc}")


def clear_state() -> None:
    try:
        os.remove(STATE_PATH)
    except OSError:
        pass


def helper_path() -> str:
    # Works both from a source checkout and from the compiled bundle, where
    # the helper is installed next to the executable.
    from utils.helpers import get_resource_path

    return get_resource_path(os.path.join("utils", "net_routing_helper.py"))


def _run_helper(action: str, specs: Iterable[RouteSpec]) -> Tuple[bool, str]:
    helper = helper_path()
    if not os.path.isfile(helper):
        return False, f"routing helper not found: {helper}"

    payload = json.dumps([asdict(spec) for spec in specs], separators=(",", ":"))
    python = shutil.which("python3") or sys.executable

    if os.geteuid() == 0:
        # Running as a root service: no privilege escalation needed.
        command = [python, helper, action, payload]
    else:
        pkexec = shutil.which("pkexec")
        if not pkexec:
            return False, (
                "pkexec is not installed. Run this as root to apply the rules:\n"
                f"sudo {python} {helper} {action} '{payload}'"
            )
        command = [pkexec, python, helper, action, payload]

    try:
        proc = subprocess.run(
            command, capture_output=True, text=True, timeout=120
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"could not run the routing helper: {exc}"

    output = (proc.stdout or "").strip()
    if proc.returncode == 0:
        return True, output

    detail = (proc.stderr or proc.stdout or "").strip()
    if proc.returncode == 126:
        detail = detail or "authorization was dismissed"
    elif proc.returncode == 127:
        detail = detail or "authorization was not granted"
    return False, detail or f"routing helper exited with code {proc.returncode}"


def apply_routing(specs: Iterable[RouteSpec]) -> Tuple[bool, str]:
    specs = list(specs)
    if not specs:
        return False, "no interfaces to route"

    ok, message = _run_helper("apply", specs)
    if ok:
        save_state(specs)
    return ok, message


def clear_routing(specs: Iterable[RouteSpec]) -> Tuple[bool, str]:
    specs = list(specs)
    if not specs:
        clear_state()
        return True, "nothing to clear"

    ok, message = _run_helper("clear", specs)
    if ok:
        clear_state()
    return ok, message


def summarize(specs: Iterable[RouteSpec]) -> str:
    return ", ".join(
        f"{spec.iface} ({spec.address} → {spec.gateway})" for spec in specs
    )