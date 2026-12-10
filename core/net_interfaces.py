"""Network-interface discovery for aria2 link aggregation.

aria2's ``--multiple-interface`` option takes a comma-separated list of
interfaces and splits its connections round-robin across them.  The option is
process-wide and is read from the config file only when aria2 starts, so every
listed interface must exist and be usable *at that moment*: if one is missing,
down, or has no address, aria2 aborts on startup.

This module is read-only. It inspects link state with ``ip`` (iproute2) and
never brings an interface up or changes routes.
"""

from __future__ import annotations

import re
import socket
import subprocess
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

# `ip -o link show`:
#   2: wlan0: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 ... state UP ...
#   3: eth0@if7: <...> ...
_LINK_RE = re.compile(
    r"^\d+:\s+(?P<name>[^:@\s]+)(?:@[^:\s]+)?:?\s+"
    r"<(?P<flags>[^>]*)>(?P<rest>.*)$"
)
# `ip -o addr show`:
#   2: wlan0    inet 192.168.1.9/24 brd ... scope global wlan0
_ADDR_RE = re.compile(
    r"^\d+:\s+(?P<name>[^:@\s]+)(?:@[^:\s]+)?:?\s+"
    r"(?P<family>inet6?)\s+(?P<addr>\S+)"
)
_STATE_RE = re.compile(r"\bstate\s+(?P<state>\S+)")


@dataclass(frozen=True)
class InterfaceInfo:
    """One local network interface as reported by iproute2."""

    name: str
    up: bool
    state: str
    flags: Tuple[str, ...]
    addresses: Tuple[str, ...] = ()
    # False when link state could not be read (iproute2 missing); in that
    # case we do not claim an interface is unusable.
    verified: bool = True

    @property
    def loopback(self) -> bool:
        return self.name == "lo" or "LOOPBACK" in self.flags

    @property
    def usable(self) -> bool:
        if self.loopback:
            return False
        if not self.verified:
            return True
        return self.up and bool(self.addresses)


@dataclass(frozen=True)
class InterfaceProblem:
    name: str
    reason: str


@dataclass(frozen=True)
class Resolution:
    requested: List[str]
    usable: List[str]
    problems: List[InterfaceProblem]

    @property
    def enabled(self) -> bool:
        return bool(self.usable)


def _run_ip(*args: str) -> Optional[str]:
    """Run `ip -o <args>` and return stdout, or None if iproute2 is missing."""
    try:
        proc = subprocess.run(
            ["ip", "-o", *args],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def _read_links() -> Optional[Dict[str, Tuple[Tuple[str, ...], str]]]:
    """Map interface name -> (flags, state); None when iproute2 is unavailable."""
    out = _run_ip("link", "show")
    if out is None:
        return None

    links: Dict[str, Tuple[Tuple[str, ...], str]] = {}
    for line in out.splitlines():
        match = _LINK_RE.match(line)
        if not match:
            # Indented "altname ..." lines and other decorations are skipped.
            continue
        rest = match.group("rest")
        state_match = _STATE_RE.search(rest)
        flags = tuple(f for f in match.group("flags").split(",") if f)
        links[match.group("name")] = (
            flags,
            state_match.group("state") if state_match else "UNKNOWN",
        )
    return links


def _read_addresses() -> Dict[str, List[str]]:
    out = _run_ip("addr", "show")
    if out is None:
        return {}

    addresses: Dict[str, List[str]] = {}
    for line in out.splitlines():
        match = _ADDR_RE.match(line)
        if not match:
            continue
        addresses.setdefault(match.group("name"), []).append(match.group("addr"))
    return addresses


def list_interfaces() -> List[InterfaceInfo]:
    """Return all non-loopback interfaces, usable ones first, then by name."""
    addresses = _read_addresses()
    links = _read_links()

    if not links:
        # iproute2 unavailable or produced nothing: fall back to names only
        # and let aria2 do the final check.
        try:
            names = sorted({name for _index, name in socket.if_nameindex()})
        except OSError:
            names = sorted(addresses)
        return [
            InterfaceInfo(
                name=name,
                up=True,
                state="unknown",
                flags=(),
                addresses=tuple(addresses.get(name, ())),
                verified=False,
            )
            for name in names
        ]

    infos: List[InterfaceInfo] = []
    for name, (flags, state) in links.items():
        flag_set = set(flags)
        up = "UP" in flag_set and "NO-CARRIER" not in flag_set
        infos.append(
            InterfaceInfo(
                name=name,
                up=up,
                state=state,
                flags=flags,
                addresses=tuple(addresses.get(name, ())),
            )
        )

    infos.sort(key=lambda info: (info.loopback, not info.usable, info.name))
    return infos


def parse_spec(spec: str) -> List[str]:
    """Split an aria2 ``--multiple-interface`` value into unique names."""
    names: List[str] = []
    for part in (spec or "").split(","):
        name = part.strip()
        if name and name not in names:
            names.append(name)
    return names


def status_text(info: InterfaceInfo) -> str:
    """Short human-readable state used by the interface picker."""
    if info.loopback:
        return "loopback"
    if not info.verified:
        return "state unknown"
    if not info.up:
        if "NO-CARRIER" in info.flags:
            return "down (no carrier)"
        return "down"
    if not info.addresses:
        return "no IP address"
    return "up · " + ", ".join(info.addresses)


def _problem_for(info: InterfaceInfo) -> Optional[str]:
    if info.loopback:
        return "loopback cannot be used for downloads"
    if not info.verified:
        return None
    if not info.up:
        if "NO-CARRIER" in info.flags:
            return "is down (no carrier)"
        return "is down"
    if not info.addresses:
        return "has no IP address"
    return None


def resolve_spec(spec: str) -> Resolution:
    """Validate a user/conf interface list without changing anything.

    ``usable`` keeps the requested order and contains only interfaces that
    aria2 can bind to right now.  ``problems`` explains the rest so the UI can
    show a useful error instead of letting aria2 die with a cryptic message.
    """
    requested = parse_spec(spec)
    if not requested:
        return Resolution(requested=[], usable=[], problems=[])

    infos = {info.name: info for info in list_interfaces()}
    usable: List[str] = []
    problems: List[InterfaceProblem] = []

    for name in requested:
        info = infos.get(name)
        if info is None:
            problems.append(InterfaceProblem(name, "not found on this system"))
            continue
        reason = _problem_for(info)
        if reason:
            problems.append(InterfaceProblem(name, reason))
        else:
            usable.append(name)

    return Resolution(requested=requested, usable=usable, problems=problems)


def describe_resolution(resolution: Resolution) -> str:
    """Multi-line summary suitable for a QMessageBox or a log line."""
    lines: List[str] = []
    if resolution.usable:
        lines.append("Will use: " + ", ".join(resolution.usable))
    for problem in resolution.problems:
        lines.append(f"• {problem.name}: {problem.reason}")
    return "\n".join(lines)