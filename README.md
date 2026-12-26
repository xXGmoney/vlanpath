# vlanpath

[![Tests](https://github.com/xXGmoney/vlanpath/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/xXGmoney/vlanpath/actions/workflows/tests.yml?query=branch%3Amain)

Find where a VLAN breaks between a Cisco switch, Proxmox and OPNsense.

A VLAN has to be set up the same way in several places: the switch, its trunk
port, the Proxmox bridge, the VM's network card and the firewall. Miss one and
nothing gets through, usually with no error. vlanpath checks each hop and names
the one that disagrees.

```
$ vlanpath examples/broken --vlan 20
VLAN 20 SERVERS: breaks at Proxmox VM net1
  ok    Switch VLAN      active, 5 access ports
  ok    Switch Gi0/3     trunk carries it tagged
  ok    Proxmox vmbr1    VLAN-aware, allows this VLAN
  FAIL  Proxmox VM net1  trunks= leaves out this VLAN
                         fix: add 20 to trunks=
  ok    OPNsense         vlan02 is up at 10.0.20.1

0 of 1 VLANs reach OPNsense
```

It reads saved text files. It never connects to your devices or changes them,
and it needs no passwords.

## Try it

Needs Python 3.11 or newer. There are no other dependencies.

```bash
git clone https://github.com/xXGmoney/vlanpath
cd vlanpath
PYTHONPATH=src python3 -m vlanpath examples/broken
```

Or run `pipx install .` to get a `vlanpath` command.

## Use it on your network

Put four files in one folder:

| File | Contents |
|---|---|
| `switch.txt` | A saved session with `show vlan brief`, `show interfaces trunk` and `show mac address-table`. Keep the prompt lines, and run `terminal length 0` first. |
| `interfaces.txt` | `/etc/network/interfaces` from Proxmox |
| `vm.txt` | `qm config <OPNsense VM ID> \| grep ^net` from Proxmox |
| `opnsense.txt` | `ifconfig` from the OPNsense shell |

Then run `vlanpath FOLDER`. You don't need to say which switch port goes to
Proxmox: it finds the port by looking up OPNsense's MAC address in the switch's
MAC table. Use `--uplink Gi0/3` to set it yourself.

These files describe your network, so don't publish them. The `captures/`
folder in this repo is ignored by git for that reason.

Capture all four at about the same time. vlanpath shows how old each file is and
warns if they were saved more than an hour apart. It goes by the file's saved
time, so copying a file can make it look newer.

Exit codes: `0` every VLAN gets through, `1` at least one breaks, `2` something
could not be checked. A missing file is never counted as a pass.

## Limits

- One Cisco IOS switch, with OPNsense running as a Proxmox VM. Any other switch
  in between is not checked.
- It checks settings, not traffic. Firewall rules, DHCP and cabling can still
  stop a VLAN that passes.
- Not supported: Proxmox SDN, OPNsense link aggregation, and network cards
  passed through to the VM. These show as `?` or a failed hop.

## Tests

```bash
PYTHONPATH=src python3 -m unittest discover tests
```
