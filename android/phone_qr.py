#!/usr/bin/env python3
"""Show a QR code that sets up the RUSK phone app: run it yourself on the hub, in a real terminal.

    python3 android/phone_qr.py <address the phone can reach> [--ssh-port 22] [--deck-port 8765]

It creates a new SSH key that may only forward to the deck port, adds it to ~/.ssh/authorized_keys and draws a QR code
with the private key and the deck token. The QR code is a secret: don't screenshot it, don't run this inside an agent
session. Needs ssh-keygen and python3-qrcode (sudo apt install python3-qrcode).
"""
import argparse
import base64
import getpass
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HOST_KEY = "/etc/ssh/ssh_host_ed25519_key.pub"
QUIET = 4  # light margin around the code, in modules


def die(msg):
    raise SystemExit("phone_qr: " + msg)


def fingerprint(pub_path):
    try:
        kind, blob = Path(pub_path).read_text().split()[:2]
        digest = hashlib.sha256(base64.b64decode(blob)).digest()
    except (OSError, ValueError):
        die(f"cannot read the SSH server key {pub_path} (is openssh-server installed?)")
    if kind != "ssh-ed25519":
        die(f"{pub_path} is not an ed25519 key")
    return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


def read_token():
    try:
        token = (Path.home() / ".agentdeck" / "token").read_text().strip()
    except OSError:
        die("no ~/.agentdeck/token: start the deck once first")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", token):
        die("~/.agentdeck/token has unexpected characters")
    return token


def new_key(comment):
    """-> (base64 body of the private key, public key line). Nothing stays on disk."""
    base = "/dev/shm" if os.path.isdir("/dev/shm") and os.access("/dev/shm", os.W_OK) else None  # RAM, if there is one
    with tempfile.TemporaryDirectory(prefix="rusk-qr-", dir=base) as tmp:
        path = os.path.join(tmp, "key")
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", comment, "-f", path], check=True)
        private = Path(path).read_text()
        public = Path(path + ".pub").read_text().strip()
    return "".join(line for line in private.splitlines() if not line.startswith("-----")), public


def authorize(public, deck_port):
    ssh = Path.home() / ".ssh"
    ssh.mkdir(mode=0o700, exist_ok=True)
    path = ssh / "authorized_keys"
    options = (f'restrict,port-forwarding,permitopen="127.0.0.1:{deck_port}",'
               'permitlisten="localhost:1",command="/bin/false"')
    fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "r+b") as fh:
        old = fh.read()
        newline = "\n" if old and not old.endswith(b"\n") else ""
        fh.write(f"{newline}{options} {public}\n".encode())


def qr_matrix(data):
    try:
        import qrcode
    except ImportError:
        die("python3-qrcode is missing: sudo apt install python3-qrcode")
    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_L, border=QUIET)
    qr.add_data(data)
    qr.make(fit=True)
    return qr.get_matrix()


def render(matrix):
    """Two modules per character cell; colours are set explicitly, so the terminal theme doesn't matter."""
    colour = {False: 231, True: 16}  # white, black
    lines = []
    for y in range(0, len(matrix), 2):
        top = matrix[y]
        bottom = matrix[y + 1] if y + 1 < len(matrix) else [False] * len(top)
        lines.append("".join(f"\033[38;5;{colour[t]};48;5;{colour[b]}m▀" for t, b in zip(top, bottom)) + "\033[0m")
    return lines


def main(argv=None):
    ap = argparse.ArgumentParser(description="Show the setup QR code for the RUSK phone app.")
    ap.add_argument("address", help="SSH address of this hub as the phone sees it (IP or host name)")
    ap.add_argument("--ssh-port", type=int, default=22)
    ap.add_argument("--deck-port", type=int, default=8765)
    ap.add_argument("--user", default=getpass.getuser(), help="SSH user (default: you)")
    ap.add_argument("--host-key", default=HOST_KEY, help="public host key of the SSH server")
    args = ap.parse_args(argv)

    if not (sys.stdout.isatty() and sys.stdin.isatty()):
        die("run me in a real terminal: the QR code holds a private key and must not end up in a file or a log")
    if os.environ.get("CLAUDECODE"):
        die("this is an agent session; run the script yourself in an ordinary terminal")
    if not all(1 <= p <= 65535 for p in (args.ssh_port, args.deck_port)):
        die("port out of range")
    if not re.fullmatch(r"[A-Za-z0-9._:-]+", args.address):
        die("the address must be a bare IP or host name (user: --user, port: --ssh-port)")

    host_key, token = fingerprint(args.host_key), read_token()
    comment = "rusk-phone-" + time.strftime("%Y%m%d-%H%M%S")
    private, public = new_key(comment)
    data = json.dumps({
        "rusk": 1, "ssh_host": args.address, "ssh_port": args.ssh_port, "ssh_user": args.user,
        "host_key_sha256": host_key, "remote_host": "127.0.0.1", "remote_port": args.deck_port,
        "local_port": args.deck_port, "token": token, "key": private,
    }, separators=(",", ":"))
    matrix = qr_matrix(data)
    lines = render(matrix)

    size = shutil.get_terminal_size()
    need_cols, need_rows = len(matrix), len(lines) + 2
    if size.columns < need_cols or size.lines < need_rows:
        die(f"the terminal is {size.columns}x{size.lines}, the code needs {need_cols}x{need_rows}: "
            "enlarge the window or reduce the font, then run again (nothing was changed)")

    authorize(public, args.deck_port)
    try:
        # alternate screen: the code does not stay in the scrollback
        sys.stdout.write("\033[?1049h\033[2J\033[H" + "\n".join(lines) + "\n")
        sys.stdout.write("Phone: Сканировать QR. Don't screenshot. Press Enter to hide.")
        sys.stdout.flush()
        sys.stdin.readline()
    except KeyboardInterrupt:
        pass
    finally:
        sys.stdout.write("\033[2J\033[?1049l")
        sys.stdout.flush()
    print(f"Added key '{comment}' to ~/.ssh/authorized_keys. Delete that line to revoke it "
          "(do so now if you did not scan the code).")


if __name__ == "__main__":
    main()
