"""Follow one VLAN from the switch to OPNsense and report every hop."""

from dataclasses import dataclass
from enum import Enum

from vlanpath.parse import Bridge, FirewallInterface, Switch, VmNic


class Status(Enum):
    OK = "ok"
    WARN = "warn"
    FAIL = "FAIL"
    UNKNOWN = "?"


@dataclass
class Hop:
    where: str
    status: Status
    detail: str
    fix: str = ""


@dataclass
class Network:
    """A value of None means that capture was not supplied."""

    switch: Switch
    bridges: dict[str, Bridge] | None = None
    nics: list[VmNic] | None = None
    firewall: dict[str, FirewallInterface] | None = None
    uplink: str | None = None


def verdict(hops: list[Hop]) -> Status:
    found = {hop.status for hop in hops}
    for status in (Status.FAIL, Status.UNKNOWN, Status.WARN):
        if status in found:
            return status
    return Status.OK


def check_vlan(net: Network, vid: int) -> list[Hop]:
    hops = [_switch_vlan(net.switch, vid)]
    if net.nics is None:
        if net.uplink:
            hops.append(_uplink(net.switch, net.uplink, vid)[0])
        detail = "vm.txt is missing"
        if not net.uplink:
            detail += ", so the switch port facing Proxmox is unknown too"
        hops.append(Hop("Proxmox VM", Status.UNKNOWN, detail))
        return hops
    if not net.nics:
        hops.append(Hop("Proxmox VM", Status.UNKNOWN, "vm.txt has no net lines"))
        return hops

    ports = _locate_bridges(net)
    candidates = [nic for nic in net.nics if nic.bridge in ports] or net.nics
    paths = [_vm_path(net, nic, ports.get(nic.bridge), vid) for nic in candidates]
    # A firewall VM has several NICs. Report the one that gets this VLAN furthest.
    return hops + min(paths, key=_brokenness)


def _brokenness(hops: list[Hop]) -> tuple[int, int]:
    statuses = [hop.status for hop in hops]
    return statuses.count(Status.FAIL), statuses.count(Status.UNKNOWN)


def _locate_bridges(net: Network) -> dict[str, str]:
    """Map each Proxmox bridge to the switch port the firewall was seen on."""
    if net.uplink:
        return {nic.bridge: net.uplink for nic in net.nics or []}
    macs = net.switch.macs or {}
    return {nic.bridge: macs[nic.mac] for nic in net.nics or [] if nic.mac in macs}


def _switch_vlan(switch: Switch, vid: int) -> Hop:
    where = "Switch VLAN"
    if switch.vlans is None:
        return Hop(where, Status.UNKNOWN, "'show vlan brief' is missing from switch.txt")
    vlan = switch.vlans.get(vid)
    if vlan is None:
        return Hop(where, Status.FAIL, f"VLAN {vid} does not exist on the switch", f"create it: vlan {vid}")
    if not vlan.active:
        return Hop(where, Status.FAIL, f"VLAN {vid} is not active", f"vlan {vid}, then: state active, no shutdown")
    if not vlan.access_ports:
        if switch.trunks is None:
            return Hop(where, Status.WARN, "active, but it has no access ports")
        if not any(vid in trunk.active for trunk in switch.trunks.values()):
            return Hop(
                where,
                Status.FAIL,
                "exists, but no port carries it",
                "add it to the trunk facing Proxmox, and give it an access port",
            )
    count = len(vlan.access_ports)
    return Hop(where, Status.OK, f"active, {count} access port{'' if count == 1 else 's'}")


def _uplink(switch: Switch, port: str | None, vid: int) -> tuple[Hop, bool | None]:
    """Check the port facing Proxmox. Also say whether the VLAN leaves it tagged."""
    if port is None and switch.macs is None:
        detail = "'show mac address-table' is missing from switch.txt"
        return Hop("Switch uplink", Status.UNKNOWN, detail, "capture it, or pass --uplink PORT"), None
    if port is None:
        return (
            Hop(
                "Switch uplink",
                Status.UNKNOWN,
                "OPNsense was not found in the switch's MAC table",
                "ping OPNsense and capture again, or pass --uplink PORT",
            ),
            None,
        )
    where = f"Switch {port}"
    if switch.trunks is None:
        return Hop(where, Status.UNKNOWN, "'show interfaces trunk' is missing from switch.txt"), None
    trunk = switch.trunks.get(port)
    if trunk is None:
        vlan = (switch.vlans or {}).get(vid)
        if vlan and port in vlan.access_ports:
            return Hop(where, Status.OK, "access port, sends this VLAN untagged"), False
        return (
            Hop(where, Status.FAIL, "is not a trunk, so it cannot carry this VLAN", f"make {port} a trunk"),
            None,
        )
    if vid not in trunk.allowed:
        return (
            Hop(where, Status.FAIL, "trunk does not allow this VLAN", f"switchport trunk allowed vlan add {vid}"),
            None,
        )
    if vid not in trunk.active:
        return Hop(where, Status.FAIL, "allowed on the trunk, but the VLAN is not active on the switch"), None
    if vid not in trunk.forwarding:
        return Hop(where, Status.FAIL, "blocked by spanning tree or pruned on this trunk"), None
    if vid == trunk.native:
        return Hop(where, Status.OK, "trunk carries it untagged, as the native VLAN"), False
    return Hop(where, Status.OK, "trunk carries it tagged"), True


def _vm_path(net: Network, nic: VmNic, port: str | None, vid: int) -> list[Hop]:
    uplink, tagged = _uplink(net.switch, port, vid)
    hops = [uplink]
    # After a break, assume a normal tagged trunk so later hops still get checked.
    bridge_hop, tagged = _bridge(net.bridges, nic.bridge, vid, tagged is not False)
    hops.append(bridge_hop)
    bridge = (net.bridges or {}).get(nic.bridge)
    nic_hop, tagged = _vm_nic(nic, bridge, vid, tagged)
    hops.append(nic_hop)
    hops.append(_firewall(net.firewall, nic, vid, tagged))
    return hops


def _bridge(bridges: dict[str, Bridge] | None, name: str, vid: int, tagged: bool) -> tuple[Hop, bool]:
    where = f"Proxmox {name}"
    if bridges is None:
        return Hop(where, Status.UNKNOWN, "interfaces.txt is missing"), tagged
    bridge = bridges.get(name)
    if bridge is None:
        return Hop(where, Status.UNKNOWN, "not in interfaces.txt (Proxmox SDN is not supported)"), tagged
    if not bridge.ports:
        return Hop(where, Status.FAIL, "has no physical port, so it is not connected to the switch"), tagged

    subinterfaces = [p.rpartition(".")[2] for p in bridge.ports if p.rpartition(".")[2].isdigit() and "." in p]
    if subinterfaces and len(subinterfaces) == len(bridge.ports):
        if str(vid) in subinterfaces and tagged:
            return Hop(where, Status.OK, f"dedicated to VLAN {vid}, removes the tag"), False
        return Hop(where, Status.FAIL, f"only accepts tagged VLAN {', '.join(subinterfaces)}"), tagged
    if not tagged:
        if bridge.pvid != 1:
            return Hop(where, Status.UNKNOWN, f"untagged traffic is moved to VLAN {bridge.pvid} here"), False
        return Hop(where, Status.OK, "passes untagged traffic"), False
    if not bridge.vlan_aware:
        return Hop(where, Status.OK, "not VLAN-aware, passes every tag through"), True
    if bridge.vids is None:
        return Hop(where, Status.UNKNOWN, "VLAN-aware, but bridge-vids is not set"), True
    if vid not in bridge.vids:
        return Hop(where, Status.FAIL, "bridge-vids leaves out this VLAN", f"add {vid} to bridge-vids"), True
    return Hop(where, Status.OK, "VLAN-aware, allows this VLAN"), True


def _vm_nic(nic: VmNic, bridge: Bridge | None, vid: int, tagged: bool) -> tuple[Hop, bool]:
    where = f"Proxmox VM {nic.name}"
    if nic.link_down:
        return Hop(where, Status.FAIL, "is set to disconnected", "remove link_down=1"), tagged
    if not tagged:
        if nic.tag is not None:
            return (
                Hop(
                    where,
                    Status.FAIL,
                    f"expects tag {nic.tag}, but this VLAN arrives untagged",
                    "send it tagged from the switch, or remove the tag here",
                ),
                False,
            )
        return Hop(where, Status.OK, "passes untagged traffic"), False
    if nic.trunks is not None and bridge is not None and not bridge.vlan_aware:
        return Hop(where, Status.FAIL, f"trunks= needs {nic.bridge} to be VLAN-aware"), True
    if nic.tag == vid:
        return Hop(where, Status.OK, f"tag={vid}, hands it to OPNsense untagged"), False
    if nic.trunks is not None:
        if vid in nic.trunks:
            return Hop(where, Status.OK, "trunks= includes this VLAN"), True
        return Hop(where, Status.FAIL, "trunks= leaves out this VLAN", f"add {vid} to trunks="), True
    if nic.tag is not None:
        return (
            Hop(where, Status.FAIL, f"tag={nic.tag} blocks every other VLAN", "remove the tag, or add trunks="),
            True,
        )
    return Hop(where, Status.OK, "no tag set, passes every VLAN"), True


def _firewall(interfaces: dict[str, FirewallInterface] | None, nic: VmNic, vid: int, tagged: bool) -> Hop:
    where = "OPNsense"
    if interfaces is None:
        return Hop(where, Status.UNKNOWN, "opnsense.txt is missing")
    parent = next((i for i in interfaces.values() if i.mac == nic.mac and i.vlan is None), None)
    if parent is None:
        return Hop(where, Status.UNKNOWN, f"no interface has {nic.name}'s MAC address")
    target = parent
    match = next((i for i in interfaces.values() if i.vlan == vid and i.parent == parent.name), None)
    if not tagged and match is not None:
        return Hop(
            where,
            Status.FAIL,
            f"{match.name} expects tag {vid}, but the traffic arrives untagged",
            "keep the tag on all the way from the switch",
        )
    if tagged:
        if match is None:
            elsewhere = next((i for i in interfaces.values() if i.vlan == vid), None)
            detail = f"no VLAN {vid} interface on {parent.name}"
            if elsewhere:
                detail += f" (it is on {elsewhere.parent})"
            return Hop(where, Status.FAIL, detail, f"add VLAN {vid} with parent {parent.name}")
        target = match
    if not (parent.up and target.up):
        down = target if parent.up else parent
        return Hop(where, Status.FAIL, f"{down.name} is down", "enable the interface")
    if not target.addresses:
        return Hop(
            where,
            Status.FAIL,
            f"{target.name} has no IP address, so devices cannot use it as a gateway",
            "check that the interface is assigned, enabled and has a static address",
        )
    return Hop(where, Status.OK, f"{target.name} is up at {target.addresses[0]}")
