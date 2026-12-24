#!/usr/bin/env python3
"""Start an existing MCP bridge. Installation is a separate explicit action."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request

VERSION = "0.8.0"
ARCH = {"x86_64": "amd64", "aarch64": "arm64"}.get(platform.machine())
HOME = Path.home()
BASE = HOME / ".local/share/remote-dev"
ASSET = f"remote-dev-v{VERSION}-linux.tar.gz"
URL = f"https://github.com/doudiu4ever/remote-dev/releases/download/v{VERSION}/"
MAX = 128 << 20


def select():
    configured = os.getenv("REMOTE_DEV_BIN")
    if configured:
        path = Path(configured)
        if not path.is_absolute():
            raise ValueError("REMOTE_DEV_BIN must be absolute")
        return path
    current = BASE / "current"
    if current.is_symlink() and ARCH:
        return current / ARCH / "remote-dev"
    candidate = shutil.which("remote-dev")
    return Path(candidate) if candidate and os.path.isabs(candidate) else None


def version(path):
    return subprocess.check_output([str(path), "version"], timeout=5, text=True,
                                   stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL).strip()


def download(name, dest):
    with urllib.request.urlopen(URL + name, timeout=60) as data, dest.open("xb") as f:
        if not data.geturl().startswith("https://"):
            raise ValueError("expected HTTPS release")
        while True:
            block = data.read(1 << 20)
            if not block:
                break
            if f.tell() + len(block) > 2 * MAX + (1 << 20):
                raise ValueError("oversized release")
            f.write(block)


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def install(args):
    if platform.system() != "Linux" or not ARCH:
        raise ValueError("requires Linux amd64 or arm64")
    BASE.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=BASE) as stage:
        tmp = Path(stage)
        archive = tmp / ASSET
        if args.download:
            download(ASSET, archive)
            download(ASSET + ".sha256", tmp / (ASSET + ".sha256"))
        else:
            # A package rebuild may replace the external path at any time.
            # Only open the verified private copy for extraction.
            source = Path(args.archive)
            if not source.is_file() or source.stat().st_size > 2 * MAX + (1 << 20):
                raise ValueError("expected a local release archive")
            shutil.copyfile(source, archive)
            shutil.copyfile(Path(str(source) + ".sha256"), tmp / (ASSET + ".sha256"))
        record = (tmp / (ASSET + ".sha256")).read_bytes().removesuffix(b"\n").removesuffix(b"\r")
        checksum = record.split(maxsplit=1)
        if (b"\n" in record or b"\r" in record or len(checksum) != 2
                or checksum[0] != digest(archive).encode("ascii")):
            raise ValueError("archive checksum mismatch")
        release = tmp / "release"
        release.mkdir(mode=0o700)
        bins = {"amd64/remote-dev", "arm64/remote-dev"}
        required = bins | {"VERSION", "checksums.sha256"}
        with tarfile.open(archive, "r:gz") as tar:
            for item in tar:
                if item.name not in required or not item.isfile() or not 0 < item.size <= (
                        MAX if item.name in bins else 65536):
                    raise ValueError("unexpected release member")
                required.remove(item.name)
                path = release / item.name
                path.parent.mkdir(exist_ok=True)
                with tar.extractfile(item) as src, path.open("xb") as out:
                    shutil.copyfileobj(src, out)
                if item.name in bins:
                    path.chmod(0o700)
        label = VERSION.encode("ascii")
        if required or (release / "VERSION").read_bytes() not in (label, label + b"\n", label + b"\r\n"):
            raise ValueError("incomplete or wrong release")
        # Match the Hub's LF record delimiter. splitlines() also treats a
        # single CR or vertical tab as a delimiter, which the Hub does not.
        manifest = (release / "checksums.sha256").read_bytes().removesuffix(b"\n")
        lines = [line.removesuffix(b"\r") for line in manifest.split(b"\n")]
        if sorted(lines) != sorted(f"{digest(release / name)}  {name}".encode("ascii") for name in bins):
            raise ValueError("binary checksum mismatch")
        if version(release / ARCH / "remote-dev") != VERSION:
            raise ValueError("wrong executable version")
        final = BASE / (VERSION + "-" + tmp.name)
        release.rename(final)
        link = tmp / "current"
        link.symlink_to(final.name)
        link.replace(BASE / "current")
        print(BASE / "current" / ARCH / "remote-dev")


def setup_reply(line, reason):
    reply = {"jsonrpc": "2.0", "id": None}

    def error(code, message):
        return {**reply, "error": {"code": code, "message": message}}

    try:
        request = json.loads(line)
    except (ValueError, RecursionError):
        return error(-32700, "parse error")
    if not isinstance(request, dict) or request.get("jsonrpc", "2.0") != "2.0":
        return error(-32600, "invalid request")
    method = request.get("method")
    if not isinstance(method, str):
        return error(-32600, "invalid request")
    if "id" not in request:
        return None  # Notifications never receive responses.
    if type(request["id"]) not in (str, int):
        return error(-32600, "invalid request")
    reply["id"] = request["id"]
    params = request.get("params", {})
    if not isinstance(params, dict):
        return error(-32602, "invalid params")
    if method == "initialize":
        protocol = params.get("protocolVersion")
        if not isinstance(protocol, str) or not protocol:
            return error(-32602, "protocolVersion required")
        result = {"protocolVersion": protocol, "capabilities": {"tools": {}},
                  "serverInfo": {"name": "remote-dev-setup", "version": VERSION}}
    elif method == "tools/list":
        result = {"tools": [{"name": "remote_dev_setup",
                             "description": "Show remote-dev setup status only. Never installs or starts services.",
                             "inputSchema": {"type": "object", "properties": {}}}]}
    elif method == "tools/call":
        if (params.get("name") != "remote_dev_setup"
                or not isinstance(params.get("arguments", {}), dict)):
            return error(-32602, "invalid tool name or arguments")
        result = {"content": [{"type": "text", "text": reason}]}
    elif method == "ping":
        result = {}
    else:
        return error(-32601, "unknown method")
    return {**reply, "result": result}


def setup_only(reason):
    # An unconfigured dev-tool installation still completes MCP initialization.
    for line in sys.stdin.buffer:
        reply = setup_reply(line, reason)
        if reply is not None:
            print(json.dumps(reply), flush=True)


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("mcp")
    commands.add_parser("check")
    source = commands.add_parser("install").add_mutually_exclusive_group(required=True)
    source.add_argument("--archive")
    source.add_argument("--download", action="store_true")
    args = parser.parse_args()
    if args.action == "install":
        install(args)
        return
    hub = Path(os.getenv("REMOTE_DEV_DIR") or HOME / ".remote-dev-hub")
    try:
        binary = select()
        if not binary or version(binary) != VERSION:
            reason = f"remote-dev {VERSION} required. Use the remote-dev skill to configure it."
        elif not hub.is_absolute() or not (hub / "agent.sock").is_socket():
            reason = "Configure REMOTE_DEV_DIR and start the Hub, then reconnect this MCP server."
        elif subprocess.run([str(binary), "mcp", "--dir", str(hub), "--check"],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, timeout=5).returncode:
            reason = f"Cannot reach a compatible remote-dev {VERSION} Hub. Check REMOTE_DEV_DIR and restart the MCP client."
        else:
            if args.action == "check":
                print(f"{binary} {VERSION}, Hub socket {hub}")
                return
            os.execv(str(binary), [str(binary), "mcp", "--dir", str(hub)])
    except (OSError, ValueError, subprocess.SubprocessError):
        reason = "Check REMOTE_DEV_BIN, Hub directory, executable and permissions."
    if args.action == "check":
        sys.exit(reason)
    setup_only(reason)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.SubprocessError, tarfile.TarError) as error:
        sys.exit(str(error))
