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

The check reads saved text files. It never connects to anything and needs no
passwords. You can save those files by hand, or use the optional
`vlanpath capture` command, which collects them over SSH. Neither one changes
settings on your devices.

## Why I built this

I first set up VLANs at home as a test, to get to know networking better. They
sat unused because I had no real reason for them, until I started setting up a
guest Wi-Fi network.

The hardest part was getting the settings and rules on every device to match,
and then figuring out how to test them. When I ran vlanpath on my own network,
none of my five VLANs got through. Proxmox was fine, but the switch port facing
it was not a trunk, and OPNsense had no VLAN interfaces. I fixed the guest VLAN
first, and vlanpath confirmed that it reached OPNsense.

Along the way I learned how to set up and manage a switch, write proper firewall
rules, and use custom scripts to help build my network.

I built vlanpath with AI coding agents in T3 Code and tested it on my own
network.

## Try it

Needs Python 3.11 or newer. There are no other dependencies.

```bash
git clone https://github.com/xXGmoney/vlanpath
cd vlanpath
PYTHONPATH=src python3 -m vlanpath examples/broken
```

Or run `pipx install .` to get a `vlanpath` command.

## Use it on your network

The check needs four files in one folder. Collect them with one command, or by
hand.

### Collect the files with one command

This needs the `ssh` program, on Linux or macOS. Replace the addresses and the
VM ID with your own:

```bash
vlanpath capture captures \
  --opnsense root@192.0.2.1 \
  --proxmox root@192.0.2.10 --vm 101 \
  --switch admin@192.0.2.2
```

If you did not install vlanpath, start with
`PYTHONPATH=src python3 -m vlanpath` instead of `vlanpath`.

- **It only looks.** It runs a fixed list of commands that show settings. They
  are all at the top of [`capture.py`](src/vlanpath/capture.py).
- **It never sees your passwords.** `ssh` asks for them itself, normally once
  per device. vlanpath tells you which device is next.
- **First connection:** `ssh` asks whether you trust the device. Check the
  fingerprint before you say yes.
- **If a device fails,** it is named, its earlier files are kept, and the exit
  code is `1`. Run the command again with only that device to retry it.
- **Old switches:** if `ssh` says `no matching key exchange method` (or host key
  type, or cipher), add `--legacy-switch`. It allows old, weak encryption for
  the switch connection only, so use it only on a network you trust.

Only you can read the saved files.

### Or collect them by hand

| File | Contents |
|---|---|
| `switch.txt` | A saved session with `show vlan brief`, `show interfaces trunk` and `show mac address-table`. Keep the prompt lines, and run `terminal length 0` first. |
| `interfaces.txt` | `/etc/network/interfaces` from Proxmox |
| `vm.txt` | `qm config <OPNsense VM ID> \| grep ^net` from Proxmox |
| `opnsense.txt` | `ifconfig` from the OPNsense shell |

### Run the check

Run `vlanpath FOLDER`. You don't need to say which switch port goes to
Proxmox: it finds the port by looking up OPNsense's MAC address in the switch's
MAC table. Use `--uplink Gi0/3` to set it yourself.

These files describe your network, so don't publish them. The `captures/`
folder in this repo is ignored by git for that reason.

Capture all four at about the same time. vlanpath shows how old each file is and
warns if they were saved more than an hour apart. It goes by the file's saved
time, so copying a file can make it look newer.

Exit codes for the check: `0` every VLAN gets through, `1` at least one breaks, `2` something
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
