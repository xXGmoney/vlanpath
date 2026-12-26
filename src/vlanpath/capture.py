"""Optional: collect the four input files over SSH.

Every command sent to a device is listed just below. They only show settings.
Passwords go straight from the keyboard to ssh; nothing here ever sees one.
"""

import argparse
import ipaddress
import os
import re
import select
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from vlanpath.parse import SWITCH_COMMANDS, parse_ifconfig, parse_switch

# "terminal length 0" turns off paging for this session only. "exit" logs out.
SWITCH_SESSION = ("terminal length 0", *SWITCH_COMMANDS)
SWITCH_LOGOUT = "exit"
# Both Proxmox files come from one login. The filter runs on Proxmox because the
# other lines of a VM's config can hold secrets.
VM_MARKER = "=== vlanpath: VM network cards ==="
PROXMOX_COMMAND = f"cat /etc/network/interfaces && echo '{VM_MARKER}' && qm config {{vm}} | grep '^net[0-9]'"
OPNSENSE_COMMAND = "ifconfig"

# Old and weak, so only used for the switch and only with --legacy-switch.
LEGACY_SSH_OPTIONS = (
    "KexAlgorithms=+diffie-hellman-group14-sha1,diffie-hellman-group1-sha1",
    "HostKeyAlgorithms=+ssh-rsa",
    "Ciphers=+aes128-cbc,3des-cbc",
)

LOGIN_TIMEOUT = 300  # seconds, long enough to check a host key and type a password
REPLY_TIMEOUT = 30  # seconds without any output from the switch

OPTIONS = {"--switch", "--proxmox", "--opnsense", "--vm", "--legacy-switch"}


class CaptureError(Exception):
    """One device could not be captured. The message is shown to the user."""


def target(text: str) -> str:
    """Accept only a plain USER@HOST, so it cannot be read as an ssh option."""
    user, _, host = text.partition("@")
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", user):
        raise argparse.ArgumentTypeError(f"{text!r} is not USER@HOST, for example root@192.0.2.10")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", host):
        try:
            if "%" in host:
                raise ValueError
            ipaddress.IPv6Address(host)
        except ValueError:
            raise argparse.ArgumentTypeError(f"{host!r} is not a plain host name or IP address") from None
    return text


def vm_id(text: str) -> str:
    if not re.fullmatch(r"[1-9][0-9]{2,8}", text):
        raise argparse.ArgumentTypeError(f"{text!r} is not a Proxmox VM ID, for example 101")
    return text


def ssh_command(device: str, *options: str) -> list[str]:
    # Host key checking is left to ssh, which asks before trusting a new device.
    return ["ssh", "-o", "ConnectTimeout=15", *options, "--", device]


def run(device: str, command: str) -> tuple[int, str]:
    """Run one command. ssh talks to the terminal itself for passwords and errors."""
    ssh = ssh_command(device, "-T", "-o", "ServerAliveInterval=15")
    result = subprocess.run([*ssh, command], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
    if result.returncode == 255:  # ssh's own errors, rather than the command's
        raise CaptureError("ssh could not log in, or the connection dropped")
    return result.returncode, result.stdout.decode("utf-8", "replace")


def capture_opnsense(device: str) -> dict[str, str]:
    code, text = run(device, OPNSENSE_COMMAND)
    if code != 0:
        raise CaptureError(f"ifconfig failed with exit code {code}")
    if not parse_ifconfig(text):
        raise CaptureError("ifconfig returned no interfaces")
    return {"opnsense.txt": text}


def capture_proxmox(device: str, vm: str) -> dict[str, str]:
    code, text = run(device, PROXMOX_COMMAND.format(vm=vm))
    interfaces, marker, vm_text = text.partition(VM_MARKER + "\n")
    if not marker or not interfaces.strip():
        raise CaptureError("/etc/network/interfaces could not be read, or is empty")
    # Proxmox already filtered these. Filter again so nothing else can be saved.
    nets = [line for line in vm_text.splitlines() if re.match(r"net\d+:", line)]
    if code != 0 or not nets:
        raise CaptureError(f"VM {vm} has no network cards, or does not exist. Check the VM ID")
    return {"interfaces.txt": interfaces, "vm.txt": "\n".join(nets) + "\n"}


def capture_switch(device: str, legacy: bool) -> dict[str, str]:
    """Type each command at the prompt, as a person would, and save the session.

    vlanpath needs the prompt lines, and old IOS may drop input that arrives
    before it is ready, so wait for the prompt before sending each command.
    """
    options = ["-tt", "-e", "none"]  # ask for a terminal, even though stdin is a pipe
    if legacy:
        options += [word for option in LEGACY_SSH_OPTIONS for word in ("-o", option)]
    with subprocess.Popen(
        ssh_command(device, *options), stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0
    ) as ssh:
        try:
            session = _read_until(ssh, r"(?:^|[\r\n])[\w.-]+[#>] ?\Z", LOGIN_TIMEOUT)
            prompt = re.split(r"[\r\n]", session)[-1].strip()
            for command in SWITCH_SESSION:
                _type(ssh, command)
                reply = _read_until(ssh, rf"[\r\n]{re.escape(prompt)} ?\Z", REPLY_TIMEOUT)
                _check_reply(command, reply, prompt)
                session += reply
            _log_out(ssh)
        finally:
            ssh.kill()  # does nothing if ssh has already finished
    text = session.replace("\r", "")
    if parse_switch(text).vlans is None:
        raise CaptureError("'show vlan brief' returned no VLANs")
    return {"switch.txt": text + "\n"}


def _type(ssh: subprocess.Popen, command: str) -> None:
    try:
        ssh.stdin.write(command.encode() + b"\r")  # what the Enter key sends
    except BrokenPipeError:
        raise CaptureError(f"the connection closed before '{command}'") from None


def _read_until(ssh: subprocess.Popen, prompt: str, timeout: float) -> str:
    data = b""
    while True:
        if not select.select([ssh.stdout], [], [], timeout)[0]:
            raise CaptureError(f"no prompt such as 'sw1#' after waiting {timeout:g} seconds")
        chunk = os.read(ssh.stdout.fileno(), 65536)
        if not chunk:
            raise CaptureError("ssh could not log in, or the connection closed early")
        data += chunk
        text = data.decode("utf-8", "replace")
        if re.search(prompt, text):
            return text


def _check_reply(command: str, reply: str, prompt: str) -> None:
    lines = reply.replace("\r", "").split("\n")
    if lines[0].strip() != command:
        raise CaptureError(f"the switch did not repeat '{command}' after its prompt, so the output is unusable")
    output = [line for line in lines[1:] if line.strip() and line.strip() != prompt]
    if any(line.startswith("%") for line in output):
        raise CaptureError(f"the switch rejected '{command}'")
    # A switch with no trunks really does print nothing for that command.
    if not output and command in ("show vlan brief", "show mac address-table"):
        raise CaptureError(f"'{command}' returned nothing")


def _log_out(ssh: subprocess.Popen) -> None:
    """Everything is collected by now, so a messy goodbye is not a failure."""
    try:
        _type(ssh, SWITCH_LOGOUT)
        ssh.wait(timeout=5)
    except (CaptureError, subprocess.TimeoutExpired):
        pass


def save(folder: Path, name: str, text: str) -> None:
    """Replace the file in one step. mkstemp makes it readable by the owner only."""
    handle, temporary = tempfile.mkstemp(dir=folder, prefix=f".{name}.")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            file.write(text)
        os.replace(temporary, folder / name)
    except BaseException:
        os.unlink(temporary)
        raise


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vlanpath capture",
        allow_abbrev=False,
        description="Collect the input files over SSH. Runs a fixed list of commands that only show settings. "
        "ssh asks for any passwords itself; vlanpath never sees them.",
        epilog="Leave a device out to keep the files you already have for it. "
        "Exit codes: 0 everything asked for was saved, 1 a device failed, 2 the command line was wrong.",
    )
    parser.add_argument("folder", type=Path, help="where to save the files; created if needed")
    parser.add_argument("--switch", metavar="USER@HOST", type=target, help="saves switch.txt")
    parser.add_argument("--proxmox", metavar="USER@HOST", type=target, help="saves interfaces.txt and vm.txt")
    parser.add_argument("--vm", metavar="ID", type=vm_id, help="OPNsense's VM ID, needed with --proxmox")
    parser.add_argument("--opnsense", metavar="USER@HOST", type=target, help="saves opnsense.txt")
    parser.add_argument(
        "--legacy-switch",
        action="store_true",
        help="allow old, weak encryption, for the switch only. Needed by old models such as the Catalyst 2960",
    )
    return parser


def main(argv: list[str]) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not (args.switch or args.proxmox or args.opnsense):
        parser.error("give at least one of --switch, --proxmox and --opnsense")
    if bool(args.proxmox) != bool(args.vm):
        parser.error("--proxmox and --vm go together")
    if args.legacy_switch and not args.switch:
        parser.error("--legacy-switch needs --switch")
    if not shutil.which("ssh"):
        parser.error("the ssh program was not found. Install OpenSSH first")
    try:
        args.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as error:
        parser.error(f"cannot use that folder: {error}")

    # The switch goes last: logging in to the others helps it learn their MAC addresses.
    jobs = []
    if args.opnsense:
        jobs.append(("OPNsense", args.opnsense, ["opnsense.txt"], lambda: capture_opnsense(args.opnsense)))
    if args.proxmox:
        files = ["interfaces.txt", "vm.txt"]
        jobs.append(("Proxmox", args.proxmox, files, lambda: capture_proxmox(args.proxmox, args.vm)))
    if args.switch:
        jobs.append(("Switch", args.switch, ["switch.txt"], lambda: capture_switch(args.switch, args.legacy_switch)))

    print(f"Saving to {args.folder.resolve()}")
    failed = []
    for label, device, files, collect in jobs:
        print(f"\n{label}: connecting to {device}. If ssh asks for a password, it is for this device.", flush=True)
        try:
            for name, text in collect().items():
                save(args.folder, name, text)
                print(f"{label}: saved {name}", flush=True)
        except (CaptureError, OSError) as error:
            failed.append(label)
            print(f"{label}: FAILED: {error}", file=sys.stderr)
            print(f"{label}: do not treat {' or '.join(files)} as new", file=sys.stderr)
            if label == "Switch" and not args.legacy_switch:
                print("Switch: if ssh said 'no matching ...', try adding --legacy-switch", file=sys.stderr)
        except KeyboardInterrupt:
            print(f"\nvlanpath: stopped during {label}. Only files listed as saved are new.", file=sys.stderr)
            return 130

    if failed:
        print(f"\nvlanpath: capture is incomplete. Failed: {', '.join(failed)}", file=sys.stderr)
        return 1
    print(f"\nDone. Now run: vlanpath {shlex.quote(str(args.folder))}")
    return 0
