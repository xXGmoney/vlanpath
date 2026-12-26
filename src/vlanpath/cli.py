"""Command line entry point."""

import argparse
import sys
from pathlib import Path

from vlanpath.check import Hop, Network, Status, check_vlan, verdict
from vlanpath.parse import (
    BUILT_IN_VLANS,
    SWITCH_COMMANDS,
    parse_bridges,
    parse_ifconfig,
    parse_switch,
    parse_vlan_list,
    parse_vm_nics,
)

EXIT_CODES = {Status.OK: 0, Status.WARN: 0, Status.FAIL: 1, Status.UNKNOWN: 2}


def load(folder: Path, uplink: str | None) -> Network:
    def read(name: str) -> str | None:
        path = folder / name
        return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else None

    switch_text = read("switch.txt")
    if switch_text is None:
        raise ValueError(f"{folder / 'switch.txt'} not found")
    switch = parse_switch(switch_text)
    if switch.vlans is None and switch.trunks is None:
        raise ValueError(
            "switch.txt has no usable output. Keep the prompt lines, such as 'sw1#show vlan brief'. "
            f"Commands read: {', '.join(SWITCH_COMMANDS)}"
        )
    bridges, vm, firewall = read("interfaces.txt"), read("vm.txt"), read("opnsense.txt")
    return Network(
        switch=switch,
        bridges=None if bridges is None else parse_bridges(bridges),
        nics=None if vm is None else parse_vm_nics(vm),
        firewall=None if firewall is None else parse_ifconfig(firewall),
        uplink=uplink,
    )


def find_vlans(net: Network) -> set[int]:
    found = set(net.switch.vlans or {})
    found |= {i.vlan for i in (net.firewall or {}).values() if i.vlan is not None}
    return found - BUILT_IN_VLANS


def summary(hops: list[Hop]) -> str:
    result = verdict(hops)
    if result is Status.FAIL:
        return f"breaks at {next(h.where for h in hops if h.status is Status.FAIL)}"
    if result is Status.UNKNOWN:
        return "not fully checked"
    return "reaches OPNsense" + (", with a warning" if result is Status.WARN else "")


def report(vid: int, name: str, hops: list[Hop]) -> str:
    lines = [f"VLAN {vid}{f' {name}' if name else ''}: {summary(hops)}"]
    width = max(len(hop.where) for hop in hops)
    for hop in hops:
        lines.append(f"  {hop.status.value:<4}  {hop.where:<{width}}  {hop.detail}")
        if hop.fix:
            lines.append(f"  {'':<4}  {'':<{width}}  fix: {hop.fix}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="vlanpath",
        description="Find where a VLAN breaks between a Cisco switch, Proxmox and OPNsense. "
        "Reads saved text files and never connects to anything.",
        epilog="Exit codes: 0 all VLANs get through, 1 at least one breaks, 2 something could not be checked.",
    )
    parser.add_argument("folder", type=Path, help="folder with switch.txt, interfaces.txt, vm.txt and opnsense.txt")
    parser.add_argument("--vlan", metavar="LIST", help="only check these VLANs, for example 20 or 10,20-40")
    parser.add_argument("--skip", metavar="LIST", default="", help="leave these VLANs out, for example 999")
    parser.add_argument("--uplink", metavar="PORT", help="switch port facing Proxmox, for example Gi0/3")
    args = parser.parse_args(argv)

    try:
        net = load(args.folder, args.uplink)
        vlans = parse_vlan_list(args.vlan) if args.vlan else find_vlans(net)
        vlans -= parse_vlan_list(args.skip)
    except (OSError, ValueError) as error:
        print(f"vlanpath: {error}", file=sys.stderr)
        return 2
    if not vlans:
        print("vlanpath: no VLANs to check", file=sys.stderr)
        return 2

    results = {vid: check_vlan(net, vid) for vid in sorted(vlans)}
    names = {vid: vlan.name for vid, vlan in (net.switch.vlans or {}).items()}
    print("\n\n".join(report(vid, names.get(vid, ""), hops) for vid, hops in results.items()))
    outcomes = [verdict(hops) for hops in results.values()]
    passed = sum(EXIT_CODES[outcome] == 0 for outcome in outcomes)
    print(f"\n{passed} of {len(outcomes)} VLANs reach OPNsense")
    # A definite break matters more than something that could not be checked.
    return 1 if Status.FAIL in outcomes else max(EXIT_CODES[outcome] for outcome in outcomes)


if __name__ == "__main__":
    sys.exit(main())
