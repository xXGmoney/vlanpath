"""Turn saved command output into plain data. Nothing here touches a network."""

import re
from dataclasses import dataclass, field

SWITCH_COMMANDS = ("show vlan brief", "show interfaces trunk", "show mac address-table")
# VLAN 1 is the default everywhere; 1002-1005 are reserved by Cisco.
BUILT_IN_VLANS = frozenset({1, 1002, 1003, 1004, 1005})


@dataclass
class Vlan:
    name: str
    active: bool
    access_ports: list[str]


@dataclass
class Trunk:
    native: int = 1
    allowed: set[int] = field(default_factory=set)
    active: set[int] = field(default_factory=set)
    forwarding: set[int] = field(default_factory=set)


@dataclass
class Switch:
    """A value of None means that command was not in the capture."""

    vlans: dict[int, Vlan] | None = None
    trunks: dict[str, Trunk] | None = None
    macs: dict[str, str] | None = None


@dataclass
class Bridge:
    ports: list[str]
    vlan_aware: bool = False
    vids: set[int] | None = None
    pvid: int = 1


@dataclass
class VmNic:
    name: str
    mac: str
    bridge: str
    tag: int | None = None
    trunks: set[int] | None = None
    link_down: bool = False


@dataclass
class FirewallInterface:
    name: str
    up: bool
    mac: str | None = None
    addresses: list[str] = field(default_factory=list)
    vlan: int | None = None
    parent: str | None = None


def normalize_mac(text: str) -> str:
    digits = re.sub(r"[^0-9a-f]", "", text.lower())
    return ":".join(digits[i : i + 2] for i in range(0, 12, 2))


def parse_vlan_list(text: str) -> set[int]:
    """Read '10,20-22', '10 20-22' or Proxmox's '10;20-22'."""
    result: set[int] = set()
    for part in re.split(r"[,;\s]+", text.strip()):
        if not part or part.lower() == "none":
            continue
        start, _, end = part.partition("-")
        result.update(range(int(start), int(end or start) + 1))
    return result


def _clean(text: str) -> str:
    """Undo terminal editing so a saved console session reads like plain text."""
    text = text.replace("\r", "").replace("\a", "")
    lines = []
    for line in text.split("\n"):
        out: list[str] = []
        cursor = 0
        for char in line:
            if char == "\b":  # moves the cursor left; it does not delete
                cursor = max(0, cursor - 1)
            else:
                out[cursor : cursor + 1] = [char]
                cursor += 1
        lines.append("".join(out))
    return "\n".join(lines)


def _split_commands(text: str) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {}
    current: list[str] | None = None
    for line in _clean(text).split("\n"):
        prompt = re.match(r"^[\w.-]+(?:\([\w-]+\))?[#>]\s*(.*)$", line)
        if prompt:
            command = " ".join(prompt.group(1).lower().split())
            current = [] if command in SWITCH_COMMANDS else None
            if current is not None:
                sections[command] = current  # the latest run of a command wins
        elif current is not None:
            current.append(line)
    return sections


def _parse_vlan_brief(lines: list[str]) -> dict[int, Vlan]:
    vlans: dict[int, Vlan] = {}
    last: Vlan | None = None
    for line in lines:
        row = re.match(r"^(\d+)\s+(.+?)\s+(active|suspended|act/\S+|sus/\S+)\s*(.*)$", line)
        if row:
            last = Vlan(row[2], row[3] == "active", [])
            vlans[int(row[1])] = last
            ports = row[4]
        elif last is not None and line.startswith(" "):
            ports = line
        else:
            continue
        last.access_ports += re.findall(r"[A-Z][A-Za-z]+\d[\d/]*", ports)
    return vlans


def _parse_trunks(lines: list[str]) -> dict[str, Trunk]:
    trunks: dict[str, Trunk] = {}
    headings = {
        "Vlans allowed on trunk": "allowed",
        "Vlans allowed and active in management domain": "active",
        "Vlans in spanning tree forwarding state and not pruned": "forwarding",
    }
    section = ""
    port = ""
    for line in lines:
        if line.startswith("Port"):
            title = line[4:].strip()
            section = headings.get(title, "native" if "Native vlan" in title else "")
            continue
        if not line.strip() or not section:
            continue
        if section == "native":
            columns = line.split()
            if len(columns) >= 5 and columns[-1].isdigit():
                trunks[columns[0]] = Trunk(native=int(columns[-1]))
            continue
        if line[0].isspace():  # a long VLAN list continues on the next line
            values = line
        else:
            port, _, values = line.partition(" ")
        if port in trunks:
            getattr(trunks[port], section).update(parse_vlan_list(values))
    return trunks


def _parse_macs(lines: list[str]) -> dict[str, str]:
    macs: dict[str, str] = {}
    for line in lines:
        row = re.match(r"^\s*\d+\s+([0-9a-f]{4}(?:\.[0-9a-f]{4}){2})\s+DYNAMIC\s+(\S+)", line, re.I)
        if row:
            macs[normalize_mac(row[1])] = row[2]
    return macs


def parse_switch(text: str) -> Switch:
    sections = _split_commands(text)
    switch = Switch()
    if "show vlan brief" in sections:
        # No rows means the output was cut off: a switch always has VLAN 1.
        switch.vlans = _parse_vlan_brief(sections["show vlan brief"]) or None
    if "show interfaces trunk" in sections:
        switch.trunks = _parse_trunks(sections["show interfaces trunk"])
    if "show mac address-table" in sections:
        switch.macs = _parse_macs(sections["show mac address-table"])
    return switch


def parse_bridges(text: str) -> dict[str, Bridge]:
    """Read the bridges from Proxmox's /etc/network/interfaces."""
    stanzas: dict[str, dict[str, str]] = {}
    options: dict[str, str] | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        words = line.split(None, 1)
        if words[0] == "iface":
            options = stanzas.setdefault(words[1].split()[0], {})
        elif words[0] in {"auto", "source", "source-directory", "mapping"} or words[0].startswith("allow-"):
            options = None
        elif options is not None:
            # Both bridge-ports and bridge_ports are accepted by Proxmox.
            options[words[0].replace("_", "-")] = words[1] if len(words) > 1 else ""

    bridges = {}
    for name, values in stanzas.items():
        if "bridge-ports" not in values:
            continue
        vids = values.get("bridge-vids")
        bridges[name] = Bridge(
            ports=[p for p in values["bridge-ports"].split() if p != "none"],
            vlan_aware=values.get("bridge-vlan-aware", "no").lower() in {"yes", "1", "true", "on"},
            vids=parse_vlan_list(vids) if vids else None,
            pvid=int(values.get("bridge-pvid", "1")),
        )
    return bridges


def parse_vm_nics(text: str) -> list[VmNic]:
    """Read the net lines from 'qm config'. Every other line is ignored."""
    nics = []
    for line in text.splitlines():
        match = re.match(r"^(net\d+):\s*(.+)$", line.strip())
        if not match:
            continue
        pairs = [item.partition("=")[::2] for item in match[2].split(",")]
        options = dict(pairs)
        mac = pairs[0][1]
        if not re.fullmatch(r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", mac) or "bridge" not in options:
            continue
        nics.append(
            VmNic(
                name=match[1],
                mac=normalize_mac(mac),
                bridge=options["bridge"],
                tag=int(options["tag"]) if "tag" in options else None,
                trunks=parse_vlan_list(options["trunks"]) if "trunks" in options else None,
                link_down=options.get("link_down") == "1",
            )
        )
    return nics


def parse_ifconfig(text: str) -> dict[str, FirewallInterface]:
    """Read 'ifconfig' output from OPNsense (FreeBSD)."""
    interfaces: dict[str, FirewallInterface] = {}
    current: FirewallInterface | None = None
    for line in text.splitlines():
        header = re.match(r"^(\S+): flags=\w+<([^>]*)>", line)
        if header:
            current = FirewallInterface(header[1], "UP" in header[2].split(","))
            interfaces[current.name] = current
            continue
        if current is None:
            continue
        if match := re.match(r"\s+ether ([0-9a-f:]{17})", line):
            current.mac = normalize_mac(match[1])
        elif match := re.match(r"\s+inet (\d+(?:\.\d+){3})", line):
            current.addresses.append(match[1])
        elif match := re.match(r"\s+inet6 (?!fe80:)([0-9a-f:]+)", line):
            current.addresses.append(match[1])
        elif match := re.match(r"\s+vlan: (\d+) .*parent interface: (\S+)", line):
            current.vlan = int(match[1])
            current.parent = match[2]
    return interfaces
