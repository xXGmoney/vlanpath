import contextlib
import io
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from vlanpath.check import Status, check_vlan, verdict
from vlanpath.cli import load, main
from vlanpath.parse import parse_bridges, parse_ifconfig, parse_switch, parse_vlan_list, parse_vm_nics

EXAMPLES = Path(__file__).parent.parent / "examples"


class Case(unittest.TestCase):
    """Start from the working example, break one thing, check who gets blamed."""

    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.folder)
        for file in (EXAMPLES / "working").iterdir():
            shutil.copy(file, self.folder)

    def edit(self, name, old, new):
        path = self.folder / name
        text = path.read_text()
        self.assertIn(old, text)
        path.write_text(text.replace(old, new))

    def check(self, vid=20, uplink=None):
        return check_vlan(load(self.folder, uplink), vid)

    def assert_breaks_at(self, where, vid=20):
        failed = [hop.where for hop in self.check(vid) if hop.status is Status.FAIL]
        self.assertEqual(failed, [where])

    def assert_works(self, vid=20):
        hops = self.check(vid)
        self.assertEqual(verdict(hops), Status.OK, hops)

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main([str(self.folder), *args])
        return code, out.getvalue(), err.getvalue()


class SwitchTests(Case):
    def test_working_example(self):
        for vid in (10, 20, 30):
            self.assert_works(vid)

    def test_vlan_missing(self):
        self.edit("switch.txt", "20   SERVERS ", "21   SERVERS ")
        self.assert_breaks_at("Switch VLAN")

    def test_vlan_suspended(self):
        self.edit("switch.txt", "SERVERS                          active   ", "SERVERS                          suspended")
        self.assert_breaks_at("Switch VLAN")

    def test_not_allowed_on_trunk(self):
        self.edit("switch.txt", "1,10,20,30", "1,10,30")
        self.assert_breaks_at("Switch Gi0/3")

    def test_blocked_by_spanning_tree(self):
        self.edit("switch.txt", "not pruned\nGi0/3       1,10,20,30", "not pruned\nGi0/3       none")
        self.assert_breaks_at("Switch Gi0/3")

    def test_uplink_not_a_trunk(self):
        self.edit("switch.txt", "Gi0/3       on ", "Gi0/9       on ")
        self.assert_breaks_at("Switch Gi0/3")

    def test_native_vlan_arrives_untagged(self):
        self.edit("switch.txt", "trunking      1", "trunking      20")
        hops = self.check()
        self.assertIn("untagged", hops[1].detail)
        # OPNsense has a tagged VLAN 20 interface, so untagged frames miss it.
        self.assert_breaks_at("OPNsense")

    def test_no_trunks_at_all_is_a_definite_break(self):
        (self.folder / "switch.txt").write_text(
            "sw1#show vlan brief\n1    default    active    Gi0/3\n20   SERVERS    active    \n"
            "sw1#show interfaces trunk\n\nsw1#\n"
        )
        hops = self.check()
        self.assertEqual(hops[0].status, Status.FAIL)
        self.assertEqual(verdict(hops), Status.FAIL)


class ProxmoxTests(Case):
    def test_bridge_vids_leaves_out_vlan(self):
        self.edit("interfaces.txt", "bridge-vids 2-4094", "bridge-vids 10 30-40")
        self.assert_breaks_at("Proxmox vmbr1")

    def test_plain_bridge_passes_tags(self):
        self.edit("interfaces.txt", "\tbridge-vlan-aware yes\n\tbridge-vids 2-4094\n", "")
        self.edit("vm.txt", ",trunks=10;20;30", "")
        self.assert_works()

    def test_trunks_needs_vlan_aware_bridge(self):
        self.edit("interfaces.txt", "bridge-vlan-aware yes", "bridge-vlan-aware no")
        self.assert_breaks_at("Proxmox VM net1")

    def test_trunks_leaves_out_vlan(self):
        self.edit("vm.txt", "10;20;30", "10;30")
        self.assert_breaks_at("Proxmox VM net1")

    def test_other_tag_blocks_vlan(self):
        self.edit("vm.txt", "trunks=10;20;30", "tag=10")
        self.assert_breaks_at("Proxmox VM net1")

    def test_link_down(self):
        self.edit("vm.txt", "trunks=10;20;30", "link_down=1")
        self.assert_breaks_at("Proxmox VM net1")

    def test_tag_on_nic_arrives_untagged(self):
        self.edit("vm.txt", "trunks=10;20;30", "tag=20")
        # Wrong while OPNsense still expects the tag, right once it does not.
        self.assert_breaks_at("OPNsense")
        self.edit("opnsense.txt", "vlan: 20 ", "vlan: 25 ")
        self.assert_works()

    def test_bridge_dedicated_to_one_vlan(self):
        self.edit("interfaces.txt", "bridge-ports eno2", "bridge-ports eno2.20")
        self.edit("vm.txt", ",trunks=10;20;30", "")
        self.edit("opnsense.txt", "vlan: 20 ", "vlan: 25 ")
        self.assert_works()
        self.assertEqual(verdict(self.check(30)), Status.FAIL)

    def test_sdn_bridge_is_unknown_not_a_pass(self):
        self.edit("interfaces.txt", "iface vmbr1", "iface other")
        self.assertEqual(verdict(self.check()), Status.UNKNOWN)


class OpnsenseTests(Case):
    def test_no_vlan_interface(self):
        self.edit("opnsense.txt", "vlan: 20 ", "vlan: 25 ")
        self.assert_breaks_at("OPNsense")

    def test_vlan_on_wrong_parent(self):
        old = "vlan: 20 vlanproto: 802.1q vlanpcp: 0 parent interface: "
        self.edit("opnsense.txt", old + "vtnet1", old + "vtnet0")
        self.assert_breaks_at("OPNsense")
        self.assertIn("vtnet0", self.check()[-1].detail)

    def test_interface_down(self):
        self.edit(
            "opnsense.txt",
            "vlan02: flags=1008843<UP,",
            "vlan02: flags=1008842<",
        )
        self.assert_breaks_at("OPNsense")

    def test_no_address_is_a_break(self):
        # Seen on a real network: the VLAN existed, but its interface was not enabled.
        self.edit("opnsense.txt", "\tinet 10.0.20.1 netmask 0xffffff00 broadcast 10.0.20.255\n", "")
        self.assert_breaks_at("OPNsense")

    def test_link_local_address_is_not_a_gateway(self):
        ipv4 = "\tinet 10.0.20.1 netmask 0xffffff00 broadcast 10.0.20.255\n"
        self.edit("opnsense.txt", ipv4, "\tinet6 fe80::1%vlan02 prefixlen 64\n")
        self.assert_breaks_at("OPNsense")

    def test_ipv6_only_network_works(self):
        ipv4 = "\tinet 10.0.20.1 netmask 0xffffff00 broadcast 10.0.20.255\n"
        self.edit("opnsense.txt", ipv4, "\tinet6 2001:db8:20::1 prefixlen 64\n")
        self.assert_works()


class ParserTests(unittest.TestCase):
    def test_vlan_lists(self):
        self.assertEqual(parse_vlan_list("1,10-12"), {1, 10, 11, 12})
        self.assertEqual(parse_vlan_list("10;20"), {10, 20})
        self.assertEqual(parse_vlan_list("none"), set())

    def test_console_editing_is_undone(self):
        switch = parse_switch("sw1#\ashow vlanx\b \b brief\r\n20   A    active    Fa0/1\r\nsw1#")
        self.assertEqual(switch.vlans[20].access_ports, ["Fa0/1"])

    def test_recalled_and_corrected_command(self):
        # Real IOS output after pressing Up and changing "man" to "mac".
        line = "sw1#show man address-table" + "\b" * 17 + "man\b address-table " + "\b" * 15
        line += "c address-table" + "\b" * 14
        switch = parse_switch(line + "\r\n  50    0200.5e00.0001    DYNAMIC     Gi0/4\r\nsw1#")
        self.assertEqual(switch.macs, {"02:00:5e:00:00:01": "Gi0/4"})

    def test_wrapped_trunk_list(self):
        text = (
            "sw1#show interfaces trunk\n"
            "Port        Mode         Encapsulation  Status        Native vlan\n"
            "Gi0/1       on           802.1q         trunking      1\n\n"
            "Port        Vlans allowed on trunk\n"
            "Gi0/1       1,10,\n            20-21\n"
        )
        self.assertEqual(parse_switch(text).trunks["Gi0/1"].allowed, {1, 10, 20, 21})

    def test_missing_command_is_none_but_empty_output_is_not(self):
        self.assertIsNone(parse_switch("sw1#show vlan brief\n").trunks)
        self.assertEqual(parse_switch("sw1#show interfaces trunk\n\nsw1#").trunks, {})

    def test_underscore_bridge_options(self):
        bridge = parse_bridges("iface vmbr0 inet manual\n bridge_ports eno1\n bridge_vlan_aware yes\n")["vmbr0"]
        self.assertEqual((bridge.ports, bridge.vlan_aware), (["eno1"], True))

    def test_only_net_lines_are_read(self):
        nics = parse_vm_nics("cipassword: hunter2\nnet3: e1000=AA:BB:CC:DD:EE:FF,bridge=vmbr0,tag=5\n")
        self.assertEqual([(n.name, n.mac, n.tag) for n in nics], [("net3", "aa:bb:cc:dd:ee:ff", 5)])

    def test_ifconfig(self):
        found = parse_ifconfig((EXAMPLES / "working/opnsense.txt").read_text())
        self.assertEqual((found["vlan02"].vlan, found["vlan02"].parent), (20, "vtnet1"))


class CliTests(Case):
    def test_exit_codes(self):
        self.assertEqual(self.run_cli()[0], 0)
        self.edit("vm.txt", "10;20;30", "10;30")
        self.assertEqual(self.run_cli()[0], 1)
        self.assertEqual(self.run_cli("--skip", "20")[0], 0)
        self.assertEqual(self.run_cli("--vlan", "10")[0], 0)

    def test_missing_capture_is_never_a_pass(self):
        for name in ("interfaces.txt", "vm.txt", "opnsense.txt"):
            with self.subTest(name):
                saved = (self.folder / name).read_text()
                (self.folder / name).unlink()
                self.assertEqual(self.run_cli()[0], 2)
                (self.folder / name).write_text(saved)

    def test_missing_vm_file_does_not_blame_the_mac_table(self):
        (self.folder / "vm.txt").unlink()
        output = self.run_cli()[1]
        self.assertIn("vm.txt is missing", output)
        self.assertNotIn("MAC table", output)

    def test_firewall_missing_from_mac_table(self):
        self.edit("switch.txt", "0200.5e00.0001", "0200.5e00.0009")
        self.assertEqual(self.run_cli()[0], 2)
        self.assertEqual(self.run_cli("--uplink", "Gi0/3")[0], 0)

    def test_warns_when_captures_were_taken_apart(self):
        for file in self.folder.iterdir():
            os.utime(file, (1_000_000, 1_000_000))
        self.assertNotIn("warning", self.run_cli()[2])
        os.utime(self.folder / "switch.txt", (1_000_000 - 7200, 1_000_000 - 7200))
        code, _, err = self.run_cli()
        self.assertEqual(code, 0)
        self.assertIn("2h apart", err)

    def test_unusable_input(self):
        (self.folder / "switch.txt").write_text("nothing useful\n")
        code, _, err = self.run_cli()
        self.assertEqual(code, 2)
        self.assertIn("prompt", err)


if __name__ == "__main__":
    unittest.main()
