"""Run the capture command against a fake ssh program. No network is used."""

import contextlib
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vlanpath import capture
from vlanpath.cli import main

EXAMPLES = Path(__file__).parent.parent / "examples" / "working"

# Behaves like the three devices. FAKE_SSH names a folder with its settings and log.
FAKE_SSH = r'''
import json, os, sys, time
from pathlib import Path

home = Path(os.environ["FAKE_SSH"])
modes = json.loads((home / "modes.json").read_text())
args = sys.argv[1:]
with open(home / "log", "a") as log:
    log.write(json.dumps(args) + "\n")
split = args.index("--")
device, command = args[split + 1], " ".join(args[split + 2:])
mode = modes.get(device.split("@")[1], "")
examples = Path(os.environ["FAKE_EXAMPLES"])

def out(text):
    sys.stdout.write(text)
    sys.stdout.flush()

if mode == "login fails":
    sys.exit("Permission denied")
if mode == "login fails 255":
    sys.exit(255)
if mode == "empty":
    sys.exit(0)

if device.endswith("@fw"):
    assert command == "ifconfig", command
    out((examples / "opnsense.txt").read_text())
    sys.exit(255 if mode == "drops" else 0)

if device.endswith("@pve"):
    before, after = command.split(" && qm config ")
    assert before.startswith("cat /etc/network/interfaces && echo "), command
    assert after == "101 | grep '^net[0-9]'", command
    out((examples / "interfaces.txt").read_text())
    out(before.split("'")[1] + "\n")
    if mode == "no vm":
        sys.exit(1)
    if mode == "unfiltered":
        out("cipassword: made-up-secret\n")
    out("\n".join(l for l in (examples / "vm.txt").read_text().splitlines() if l.startswith("net")) + "\n")
    sys.exit(0)

# The switch: an interactive session that prints a prompt and repeats commands.
assert device.endswith("@sw") and command == "", args
replies, name = {}, None
for line in (examples / "switch.txt").read_text().splitlines():
    if line.startswith("sw1#"):
        name = line[4:].strip()
        replies[name] = []
    elif name:
        replies[name].append(line)
out("\r\nAuthorised users only\r\n\r\nsw1#")
while True:
    typed = b""
    while not typed.endswith(b"\r"):
        byte = os.read(0, 1)
        if not byte:
            sys.exit(0)
        typed += byte
    typed = typed.decode().strip()
    with open(home / "typed", "a") as log:
        log.write(typed + "\n")
    if typed == "exit":
        sys.exit(1)  # the exit code after logging out means nothing
    if mode == "hangs":
        time.sleep(60)
    if mode == "drops" and typed == "show interfaces trunk":
        out(typed + "\r\nPort  ")
        sys.exit(255)
    lines = replies.get(typed, [])
    if mode == "rejects" and typed == "show mac address-table":
        lines = ["     ^", "% Invalid input detected at '^' marker.", ""]
    if mode == "blank" and typed == "show vlan brief":
        lines = []
    echo = "" if mode == "no echo" else typed
    out(echo + "\r\n" + "".join(l + "\r\n" for l in lines) + "sw1#")
'''

DEVICES = ("--switch", "admin@sw", "--proxmox", "root@pve", "--vm", "101", "--opnsense", "root@fw")
FILES = {"switch.txt", "interfaces.txt", "vm.txt", "opnsense.txt"}


class CaptureCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.folder = self.home / "saved"
        fake = self.home / "bin" / "ssh"
        fake.parent.mkdir()
        fake.write_text(f"#!{sys.executable}\n{FAKE_SSH}")
        fake.chmod(0o755)
        self.modes()
        settings = {"PATH": str(fake.parent), "FAKE_SSH": str(self.home), "FAKE_EXAMPLES": str(EXAMPLES)}
        patch = mock.patch.dict(os.environ, settings)
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.home)

    def modes(self, **modes):
        (self.home / "modes.json").write_text(json.dumps(modes))

    def calls(self):
        log = self.home / "log"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = main(list(args))
            except SystemExit as stopped:  # argparse exits by itself
                code = stopped.code
        return code, out.getvalue(), err.getvalue()

    def capture(self, *args):
        return self.run_cli("capture", str(self.folder), *(args or DEVICES))

    def saved(self):
        return {file.name for file in self.folder.iterdir()}


class SuccessTests(CaptureCase):
    def test_captured_files_pass_the_check(self):
        code, out, err = self.capture()
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.saved(), FILES)
        self.assertIn("Now run", out)
        self.assertEqual(self.run_cli(str(self.folder))[0], 0)
        self.assertIn("sw1#show vlan brief\n", (self.folder / "switch.txt").read_text())

    def test_only_the_fixed_commands_are_typed_on_the_switch(self):
        self.capture()
        typed = (self.home / "typed").read_text().splitlines()
        shown = ["show vlan brief", "show interfaces trunk", "show mac address-table"]
        self.assertEqual(typed, ["terminal length 0", *shown, "exit"])

    def test_one_login_per_device_and_each_is_announced(self):
        out = self.capture()[1]
        self.assertEqual([call[call.index("--") + 1] for call in self.calls()], ["root@fw", "root@pve", "admin@sw"])
        for line in ("OPNsense: connecting to root@fw", "Proxmox: connecting to root@pve", "Switch: connecting to"):
            self.assertIn(line, out)

    def test_files_are_private_even_if_the_old_one_was_not(self):
        self.folder.mkdir()
        (self.folder / "switch.txt").write_text("old")
        (self.folder / "switch.txt").chmod(0o644)
        self.capture()
        for file in self.folder.iterdir():
            self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600, file.name)

    def test_other_vm_settings_are_never_saved(self):
        self.modes(pve="unfiltered")
        self.assertEqual(self.capture()[0], 0)
        lines = (self.folder / "vm.txt").read_text().splitlines()
        self.assertTrue(lines and all(line.startswith("net") for line in lines))

    def test_weak_encryption_is_opt_in_and_switch_only(self):
        self.capture()
        self.assertNotIn("sha1", str(self.calls()))
        (self.home / "log").unlink()
        self.capture(*DEVICES, "--legacy-switch")
        for call in self.calls():
            self.assertEqual("sha1" in str(call), "admin@sw" in call, call)

    def test_host_key_checking_is_left_alone(self):
        self.capture(*DEVICES, "--legacy-switch")
        self.assertNotIn("HostKeyChecking", str(self.calls()))
        self.assertNotIn("KnownHosts", str(self.calls()))

    def test_one_device_can_be_captured_alone(self):
        self.assertEqual(self.capture("--opnsense", "root@fw")[0], 0)
        self.assertEqual(self.saved(), {"opnsense.txt"})


class FailureTests(CaptureCase):
    def assert_fails(self, label, files, **modes):
        """The failed device keeps its old files; the others are still updated."""
        self.folder.mkdir(exist_ok=True)
        for name in FILES:
            (self.folder / name).write_text("old")
        self.modes(**modes)
        code, out, err = self.capture()
        self.assertEqual(code, 1)
        self.assertIn(f"{label}: FAILED", err)
        self.assertIn(f"Failed: {label}\n", err)
        self.assertNotIn("Done", out)
        self.assertEqual(self.saved(), FILES)  # no temporary files left behind
        kept = {name for name in FILES if (self.folder / name).read_text() == "old"}
        self.assertEqual(kept, files)
        return err

    def test_login_fails(self):
        for mode in ("login fails", "login fails 255"):
            with self.subTest(mode):
                self.assert_fails("Switch", {"switch.txt"}, sw=mode)
                self.assert_fails("Proxmox", {"interfaces.txt", "vm.txt"}, pve=mode)
                self.assert_fails("OPNsense", {"opnsense.txt"}, fw=mode)

    def test_empty_output(self):
        self.assert_fails("Switch", {"switch.txt"}, sw="empty")
        self.assert_fails("Proxmox", {"interfaces.txt", "vm.txt"}, pve="empty")
        self.assert_fails("OPNsense", {"opnsense.txt"}, fw="empty")

    def test_connection_drops_halfway(self):
        self.assert_fails("Switch", {"switch.txt"}, sw="drops")
        self.assert_fails("OPNsense", {"opnsense.txt"}, fw="drops")

    def test_wrong_vm_id(self):
        self.assertIn("Check the VM ID", self.assert_fails("Proxmox", {"interfaces.txt", "vm.txt"}, pve="no vm"))

    def test_unusable_switch_output(self):
        for mode, reason in {
            "rejects": "rejected 'show mac address-table'",
            "blank": "'show vlan brief' returned nothing",
            "no echo": "did not repeat",
        }.items():
            with self.subTest(mode):
                self.assertIn(reason, self.assert_fails("Switch", {"switch.txt"}, sw=mode))

    def test_silent_switch_does_not_hang(self):
        with mock.patch.object(capture, "REPLY_TIMEOUT", 0.2):
            self.assertIn("no prompt", self.assert_fails("Switch", {"switch.txt"}, sw="hangs"))

    def test_failed_first_capture_saves_nothing(self):
        self.modes(sw="login fails", pve="login fails", fw="login fails")
        self.assertEqual(self.capture()[0], 1)
        self.assertEqual(self.saved(), set())

    def test_ssh_not_installed(self):
        with mock.patch.dict(os.environ, {"PATH": ""}):
            code, _, err = self.capture()
        self.assertEqual(code, 2)
        self.assertIn("ssh program was not found", err)


class RejectedInputTests(CaptureCase):
    def assert_rejected(self, *args):
        self.assertEqual(self.capture(*args)[0], 2, args)
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.folder.exists())

    def test_addresses_and_user_names(self):
        bad = ("-oProxyCommand=id@sw", "root@-oProxyCommand=id", "sw", "@sw", "root@", "root@a@b", "root@sw;id")
        bad += ("root@$(id)", "root@sw id", "root@sw\n", "ro ot@sw", "root@fe80::1%;id", "root@sw:22", "")
        for value in bad:
            for option in ("--switch", "--opnsense"):
                with self.subTest(value, option=option):
                    self.assert_rejected(f"{option}={value}")
            self.assert_rejected("--vm=101", f"--proxmox={value}")

    def test_vm_ids(self):
        for value in ("101;id", "$(id)", "-1", "1 01", "101\n", "99", "١٠١", ""):
            with self.subTest(value):
                self.assert_rejected("--proxmox", "root@pve", f"--vm={value}")

    def test_good_addresses(self):
        for value in ("admin@192.0.2.2", "net_admin@sw-1.example.com", "root@2001:db8::1"):
            self.assertEqual(capture.target(value), value)

    def test_incomplete_or_unknown_options(self):
        self.assert_rejected("--proxmox", "root@pve")
        self.assert_rejected("--vm", "101")
        self.assert_rejected("--legacy-switch", "--opnsense", "root@fw")
        self.assert_rejected("--switch", "admin@sw", "--password", "x")
        self.assert_rejected("--switch", "admin@sw", "reload")


class FolderCalledCaptureTests(CaptureCase):
    def test_it_can_still_be_checked(self):
        (self.home / "capture").symlink_to(EXAMPLES)
        for args in (["capture"], ["capture", "--vlan", "20"], ["--vlan", "20", "capture"], ["./capture"]):
            with self.subTest(args):
                code, out, _ = self.run_cli(*args)
                self.assertEqual(code, 0)
                self.assertIn("reaches OPNsense", out)

    def test_capture_still_works_next_to_it(self):
        (self.home / "capture").mkdir()
        self.assertEqual(self.capture()[0], 0)
        self.assertIn("vlanpath capture", self.run_cli("capture", "--help")[1])

    def test_without_that_folder_it_shows_how_to_use_capture(self):
        code, _, err = self.run_cli("capture")
        self.assertEqual(code, 2)
        self.assertIn("usage: vlanpath capture", err)


if __name__ == "__main__":
    unittest.main()
