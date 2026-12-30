#!/usr/bin/env python3
"""Run a single rclone config create/update call over a private Unix socket.

Passing secrets (OAuth client_secret, Apple Account passwords, 2FA codes) as
CLI arguments to `rclone config create` or `rclone config update` exposes them
in /proc/<pid>/cmdline. This helper starts an ephemeral `rclone rcd` bound to
a Unix domain socket inside a mode-0700 temporary directory and sends the
parameters as an HTTP POST JSON body read from stdin, so secrets never appear
in process arguments, environment variables, or temporary files.

Usage:
    omarchy-cloud-rclone-rc.py                  # read JSON request from stdin
    omarchy-cloud-rclone-rc.py --kv create NAME TYPE
    omarchy-cloud-rclone-rc.py --kv update NAME
        Reads NUL-delimited entries from stdin:
          param:<key>=<value>
          opt:<key>=<value>
          opt-bool:<key>=true|false
"""

import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, sock_path, timeout=600):
        super().__init__("localhost", timeout=timeout)
        self._sock_path = sock_path

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._sock_path)
        self.sock = sock


def wait_for_socket(sock_path, proc, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return False
        if os.path.exists(sock_path):
            return True
        time.sleep(0.05)
    return os.path.exists(sock_path)


def parse_request(argv, raw_stdin):
    if len(argv) >= 3 and argv[0] == "--kv":
        op = argv[1]
        name = argv[2]
        remote_type = argv[3] if len(argv) >= 4 else ""
        parameters = {}
        opt = {}
        for item in raw_stdin.split("\0"):
            if not item:
                continue
            if item.startswith("param:"):
                rest = item[len("param:"):]
                key, sep, value = rest.partition("=")
                if sep and key:
                    parameters[key] = value
            elif item.startswith("opt:"):
                rest = item[len("opt:"):]
                key, sep, value = rest.partition("=")
                if sep and key:
                    opt[key] = value
            elif item.startswith("opt-bool:"):
                rest = item[len("opt-bool:"):]
                key, sep, value = rest.partition("=")
                if sep and key:
                    opt[key] = value.lower() == "true"
            else:
                raise ValueError(f"unknown kv entry prefix: {item[:16]!r}")
        req = {"op": op, "name": name, "parameters": parameters, "opt": opt}
        if op == "create":
            req["type"] = remote_type
        return req

    if argv:
        raise ValueError(f"unexpected arguments: {argv!r}")
    parsed = json.loads(raw_stdin)
    if not isinstance(parsed, dict):
        raise ValueError("request must be a JSON object")
    return parsed


def main():
    try:
        raw_stdin = sys.stdin.read()
        req = parse_request(sys.argv[1:], raw_stdin)
    except ValueError as exc:
        print(f"omarchy-cloud-rclone-rc: invalid input: {exc}", file=sys.stderr)
        return 1

    op = req.get("op")
    if op not in ("create", "update"):
        print(f"omarchy-cloud-rclone-rc: unsupported op: {op!r}", file=sys.stderr)
        return 1

    name = req.get("name", "")
    if not isinstance(name, str) or not name:
        print("omarchy-cloud-rclone-rc: missing remote name", file=sys.stderr)
        return 1

    payload = {
        "name": name,
        "parameters": req.get("parameters") or {},
        "opt": req.get("opt") or {},
    }
    if op == "create":
        remote_type = req.get("type", "")
        if not isinstance(remote_type, str) or not remote_type:
            print("omarchy-cloud-rclone-rc: missing remote type", file=sys.stderr)
            return 1
        payload["type"] = remote_type

    endpoint = f"/config/{op}"
    body = json.dumps(payload).encode("utf-8")

    # Forward SIGINT cleanly so Ctrl-C exits with 130 after cleanup.
    interrupted = False

    def handle_sigint(_signum, _frame):
        nonlocal interrupted
        interrupted = True
        raise KeyboardInterrupt()

    signal.signal(signal.SIGINT, handle_sigint)

    with tempfile.TemporaryDirectory(prefix="omarchy-cloud-rc-") as tmpdir:
        os.chmod(tmpdir, 0o700)
        sock_path = str(Path(tmpdir) / "rc.sock")

        tty_handle = None
        proc_stdin = subprocess.DEVNULL
        if sys.stderr.isatty():
            try:
                tty_handle = open("/dev/tty", "rb")
                proc_stdin = tty_handle
            except OSError:
                tty_handle = None

        proc = subprocess.Popen(
            [
                "rclone",
                "rcd",
                "--rc-addr",
                f"unix://{sock_path}",
                "--rc-no-auth",
                "--log-level",
                "ERROR",
            ],
            stdin=proc_stdin,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            if not wait_for_socket(sock_path, proc):
                err = ""
                if proc.stderr is not None:
                    proc.terminate()
                    _, err = proc.communicate(timeout=5)
                if err.strip():
                    print(err.strip(), file=sys.stderr)
                else:
                    print(
                        "omarchy-cloud-rclone-rc: rclone rcd did not start",
                        file=sys.stderr,
                    )
                return 1

            conn = UnixHTTPConnection(sock_path, timeout=600)
            try:
                conn.request(
                    "POST",
                    endpoint,
                    body=body,
                    headers={"Content-Type": "application/json"},
                )
                response = conn.getresponse()
                raw = response.read().decode("utf-8", errors="replace")
            finally:
                conn.close()

            if response.status != 200:
                print(raw.strip() or f"HTTP {response.status}", file=sys.stderr)
                return 1

            print(raw)
            return 0
        except KeyboardInterrupt:
            return 130
        except OSError as exc:
            if interrupted:
                return 130
            print(f"omarchy-cloud-rclone-rc: {exc}", file=sys.stderr)
            return 1
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
            if proc.stderr is not None:
                proc.stderr.close()
            if tty_handle is not None:
                tty_handle.close()


if __name__ == "__main__":
    sys.exit(main())
