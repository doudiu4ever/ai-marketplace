#!/usr/bin/env python3
"""Bridge explicitly bound conversations to a compatible Hub. Installation is a separate explicit action."""
import argparse
import ast
from collections import OrderedDict
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import queue
import re
import secrets
from select import PIPE_BUF, POLLIN, POLLOUT, poll
import signal
import shutil
import socket
import stat
import subprocess
import threading
import sys
import tarfile
import tempfile
import time
import urllib.request

VERSION = "0.9.0"
MCP_PROTOCOL = "2025-11-25"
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


class CLIProbes:
    """Own the short-lived compatibility checks, never deployment commands."""

    def __init__(self):
        self.lock = threading.Lock()
        self.active = set()
        self.closed = False

    @staticmethod
    def stop(proc):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()

    def close(self):
        with self.lock:
            self.closed = True
            for proc in self.active:
                self.stop(proc)

    def run(self, args, timeout):
        with self.lock:
            if self.closed:
                raise ValueError("Bridge is shutting down")
            proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, text=True, start_new_session=True)
            self.active.add(proc)
        try:
            output, _ = proc.communicate(timeout=timeout)
            if proc.returncode:
                raise subprocess.CalledProcessError(proc.returncode, args)
            return output
        finally:
            with self.lock:
                if proc.returncode is None:
                    self.stop(proc)
                self.active.remove(proc)
            proc.stdout.close()


def version(path, probes=None):
    return (probes or CLIProbes()).run([str(path), "version"], 5).strip()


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


def release_blocks(path, limit):
    # Match the Hub's release reader. Recheck the open descriptor so a
    # replacement with a FIFO between stat and open cannot block preflight.
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError("Expected a regular release file")
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= limit:
            raise ValueError("Invalid release file type or size")
        remaining = info.st_size
        while remaining:
            block = stream.read(min(remaining, 1 << 20))
            if not block:
                raise ValueError("Release file changed during verification")
            remaining -= len(block)
            yield block
        if stream.read(1):
            raise ValueError("Release file changed during verification")


def digest(path, limit=2 * MAX + (1 << 20)):
    h = hashlib.sha256()
    for block in release_blocks(path, limit):
        h.update(block)
    return h.hexdigest()


@dataclass
class Activation:
    hub: tuple
    revision: tuple
    target: str = ""


def require_legacy_confirmation(args):
    if unguarded_installation() and not getattr(args, "confirm_legacy_stopped", False):
        raise ValueError("Verify all Hubs using the legacy installation are stopped, "
                         "then pass --confirm-legacy-stopped to switch the shared CLI.")


def install(args, *, implicit_listener=False, expected_activation=None):
    if platform.system() != "Linux" or not ARCH:
        raise ValueError("requires Linux amd64 or arm64")
    blocker = installation_blocker()
    if blocker:
        raise ValueError(blocker)
    require_legacy_confirmation(args)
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
        # Manager queries can be slow. Lock the target directory last so
        # even a new Hub initialized by a PATH installation is checked.
        expected_hub = expected_activation.hub if expected_activation is not None else None
        with unused_installation() as guard, stopped_hub(expected_hub):
            require_legacy_confirmation(args)
            if implicit_listener and saved_listener() != "off":
                raise ValueError("Listener changed during installation. Review plan and choose --listen explicitly.")
            # Capture the pre-publication revision while neither a running
            # Hub nor a service transition can publish a new configuration.
            previous_service = service_revision()
            if expected_activation is not None:
                if hub_identity() != expected_hub:
                    raise ValueError("Hub directory changed during activation. Review plan before switching.")
                if previous_service != expected_activation.revision:
                    raise ValueError("Hub configuration changed during activation. Review plan before switching.")
            # Every managed Hub shares this inode, including older
            # selections retained for explicit rollback.
            for arch in ("amd64", "arm64"):
                os.link(guard, release / arch / guard.name)
            release.rename(final)
            link = tmp / "current"
            link.symlink_to(final.name)
            if expected_activation is not None:
                # Record the candidate before replace. Rollback verifies
                # that this exact link was published, even on interruption.
                expected_activation.target = final.name
            link.replace(BASE / "current")
        print(BASE / "current" / ARCH / "remote-dev", flush=True)
        return previous_service


# The local envelope can include a conversation, whitespace and escaped
# Unicode. The compact downstream request still has a 64 KiB wire limit.
MAX_INPUT = 512 * 1024


class OversizedFrame:
    """Recover a top-level JSON-RPC ID while draining a rejected frame."""

    def __init__(self):
        self.ident = None
        self.has_method = self.has_id = False
        self.depth = 0
        self.quoted = self.escaped = False
        self.member = bytearray()

    def feed(self, data):
        # Retain at most one bounded top-level scalar member. Nested values
        # and quoted punctuation must not be mistaken for request IDs.
        for char in data:
            if self.quoted:
                if self.escaped:
                    self.escaped = False
                elif char == 92:  # backslash
                    self.escaped = True
                elif char == 34:  # quote
                    self.quoted = False
            elif char == 34:
                self.quoted = True
            elif char in b"{[":
                self.depth += 1
                continue
            elif char in b",}]":
                if self.depth == 1:
                    self.finish_member()
                    self.member.clear()
                if char != 44:
                    self.depth -= 1
                continue
            if self.depth == 1 and len(self.member) <= MAX_INPUT:
                self.member.append(char)

    def finish_member(self):
        if len(self.member) > MAX_INPUT:
            return
        try:
            pair = parse_request(b"{" + self.member + b"}")
        except (ValueError, RecursionError):
            return
        if isinstance(pair.get("method"), str):
            self.has_method = True
        if "id" in pair:
            self.has_id = True
        if type(pair.get("id")) in (str, int):
            self.ident = pair["id"]


def input_frames(failed, stopping):
    fd = sys.stdin.fileno()
    output = sys.stdout.fileno()
    ready = poll()
    ready.register(fd, POLLIN)
    # Errors and hangups are always reported, even with no requested events.
    ready.register(output, 0)
    frame = bytearray()
    oversized = None
    while not failed.is_set() and not stopping():
        events = ready.poll(100)
        if not events:
            continue
        if any(source == output for source, _ in events):
            failed.set()
            return
        try:
            data = os.read(fd, 16384)
        except BlockingIOError:
            continue
        if not data:
            if oversized or frame:
                yield oversized or frame
            return
        parts = data.split(b"\n")
        for index, part in enumerate(parts):
            if oversized is None and len(frame) + len(part) > MAX_INPUT:
                oversized = OversizedFrame()
                oversized.feed(frame)
                frame.clear()
            if oversized is not None:
                oversized.feed(part)
            else:
                frame.extend(part)
            if index < len(parts) - 1:
                yield oversized or frame
                frame = bytearray()
                oversized = None


def parse_request(line):
    def unique(pairs):
        result = dict(pairs)
        if len(pairs) != len(result):
            raise ValueError("duplicate key")
        return result

    def invalid(_):
        raise ValueError("invalid number")

    return json.loads(line, object_pairs_hook=unique, parse_constant=invalid)


def setup_reply(request):
    reply = {"jsonrpc": "2.0", "id": None}

    def error(code, message):
        return {**reply, "error": {"code": code, "message": message}}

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
        # 2025-03-26 requires batch reception. This bridge speaks the
        # single-message revisions and offers its preferred one otherwise.
        if protocol not in ("2025-06-18", MCP_PROTOCOL):
            protocol = MCP_PROTOCOL
        result = {"protocolVersion": protocol, "capabilities": {"tools": {}},
                  "serverInfo": {"name": "remote-dev-bridge", "version": VERSION}}
    elif method == "tools/call":
        return error(-32602, "invalid tool name or arguments")
    elif method == "ping":
        result = {}
    else:
        return error(-32601, "unknown method")
    return {**reply, "result": result}


# The offline catalogue contains only public input schemas and descriptions.
# It is generated from tools/list; verify it against the live Hub on upgrades.
CATALOG = Path(__file__).with_name("remote_dev_tools.json")
SETUP = {
    "name": "remote_dev_setup",
    "description": ("Check local setup. Call with action=begin ONCE for a new conversation. "
                    "Retain its conversation ID in this chat only. Never adopt another chat's ID. "
                    "No install, download, service startup or authorization is performed."),
    "inputSchema": {"type": "object", "properties": {
        "action": {"type": "string", "enum": ["status", "begin"]},
        "conversation": {"type": "string"}}, "additionalProperties": False},
}


def catalogue():
    tools = json.loads(CATALOG.read_text(encoding="utf-8"))
    for tool in tools:
        schema = tool["inputSchema"]
        schema["properties"]["conversation"] = {
            "type": "string", "description": "Current conversation ID from remote_dev_setup(action=begin)"}
        schema.setdefault("required", []).append("conversation")
    return [SETUP, *tools]


def hub_dir():
    return Path(os.getenv("REMOTE_DEV_DIR") or HOME / ".remote-dev-hub")


def hub_socket_dir():
    hub = hub_dir()
    clean = Path(os.path.normpath(hub))
    if not hub.is_absolute() or (clean != hub and not os.path.samestat(hub.lstat(), clean.lstat())):
        raise ValueError("Use an unambiguous absolute Hub directory")
    if len(os.fsencode(clean / "agent.sock")) >= 108:
        physical = clean.resolve(strict=True)
        if not os.path.samestat(clean.lstat(), physical.lstat()):
            raise ValueError("Use the private Hub directory itself")
        if len(os.fsencode(physical / "agent.sock")) < 108:
            return physical
    return clean


def check(probes=None):
    return checked_build(probes)[0]


def checked_build(probes=None):
    probes = probes or CLIProbes()
    binary = select()
    if not binary or version(binary, probes) != VERSION:
        raise ValueError(f"remote-dev {VERSION} required. Use the remote-dev skill to configure it.")
    hub = hub_socket_dir()
    if not all((hub / name).is_socket() for name in ("agent.sock", "chat.sock")):
        raise ValueError("Verify REMOTE_DEV_DIR and start the Hub.")
    try:
        probes.run([str(binary), "mcp", "--dir", str(hub), "--check"], 8)
    except subprocess.CalledProcessError as error:
        raise ValueError(f"Cannot reach a compatible remote-dev {VERSION} Hub. Check REMOTE_DEV_DIR.") from error
    state = json.loads(probes.run([str(binary), "status", "--dir", str(hub)], 6))
    if state.get("version") != VERSION or state.get("sha256") != digest(binary):
        raise ValueError("Hub and selected CLI are different builds. Review plan before restarting.")
    return binary, state["sha256"]


def revision(path):
    st = path.stat()
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


# Share verified builds, never a request's subprocess ownership. Do not
# hold this lock during probes, since cancellation must remain independent.
_builds = OrderedDict()
_build_lock = threading.Lock()


def cli_digest(path, expected, probes):
    key = path, expected
    with _build_lock:
        if key in _builds:
            _builds.move_to_end(key)
            return _builds[key]
    if version(path, probes) != VERSION:
        raise ValueError("Check the selected CLI version")
    result = digest(path)
    if revision(path) != expected:
        raise ValueError("CLI changed during verification")
    with _build_lock:
        _builds[key] = result
        _builds.move_to_end(key)
        if len(_builds) > 4:
            _builds.popitem(last=False)
    return result


def selected_build(probes=None):
    binary = select()
    if not binary or not os.access(binary, os.X_OK) or not (hub_dir() / "agent.sock").is_socket():
        raise ValueError("Check CLI installation and Hub sockets")
    return cli_digest(binary, revision(binary), probes)


def encode(message):
    return (json.dumps(message, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode(errors="backslashreplace")


class OutcomeUnknown(Exception):
    pass


def exchange(conn, reader, message, wire=None):
    if wire is None:
        wire = encode(message)
    conn.sendall(wire)
    for _ in range(16):
        data = reader.readline(65537)
        if not data.endswith(b"\n") or len(data) > 65536:
            raise ValueError("lost or oversized response")
        reply = json.loads(data)
        if "id" in reply:
            if reply["id"] != message["id"] or reply.get("jsonrpc") != "2.0":
                raise ValueError("unexpected response")
            return reply
    raise ValueError("missing response")


def forward(conn, secret, request, args, cancelled, probes):
    # Never attach to the CLI's unscoped socket. Check the running Hub on
    # this very connection before passing arguments. Never retry a call.
    hub = hub_socket_dir()
    st = hub.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_mode & 0o077 or st.st_uid != os.geteuid():
        raise ValueError("check Hub directory")
    conn.settimeout(5)
    conn.connect(str(hub / "chat.sock"))
    conn.sendall(secret)
    with conn.makefile("rb") as reader:
        handshake = exchange(conn, reader, {
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": MCP_PROTOCOL, "capabilities": {},
                       "clientInfo": {"name": "dev-tool", "version": VERSION}}})
        info = handshake["result"]["serverInfo"]
        if info.get("name") != "remote-dev-gateway" or info.get("version") != VERSION:
            raise ValueError("incompatible Hub")
        conn.sendall(encode({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        message = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                   "params": {"name": request["params"]["name"], "arguments": args}}
        wire = encode(message)
        if len(wire) > 65536:
            return {"id": request["id"], "jsonrpc": "2.0", "result": message_text(
                "Not sent: request exceeds 65536 bytes. Split it or use upload_edit for large file edits.", True)}
        # Verify this exact connection. A new Hub cannot receive a call
        # on the old socket, even if it replaces the pathname afterwards.
        capabilities = handshake["result"].get("capabilities", {})
        build = capabilities.get("experimental", {}).get("remote-dev/sha256")
        if not isinstance(build, dict) or build.get("value") != selected_build(probes):
            raise ValueError("Hub and selected CLI are different builds. Review plan before restarting.")
        if cancelled.is_set():
            raise ValueError("request cancelled before dispatch")
        conn.settimeout(80)
        try:
            reply = exchange(conn, reader, message, wire)
        except (OSError, ValueError, TypeError, AttributeError, KeyError, RecursionError) as exc:
            raise OutcomeUnknown from exc
        reply["id"] = request["id"]
        return reply


def message_text(value, failed=False):
    return {"content": [{"type": "text", "text": value}], "isError": failed}


class BridgeRequest(threading.Event):
    """Cancel only this request's probes and track an unacknowledged begin."""

    def __init__(self):
        super().__init__()
        self.probes = CLIProbes()
        self.owner = None

    def set(self):
        super().set()
        self.probes.close()


class Bridge:
    def __init__(self):
        self.tools = catalogue()
        self.allowed = {tool["name"] for tool in self.tools[1:]}
        self.dialogs = {}
        self.pending = {}
        self.lock = threading.Lock()
        self.completed = threading.Condition(self.lock)
        self.output = threading.Lock()
        self.failed = threading.Event()
        self.terminating = False

    def terminate(self, _signum, _frame):
        # A handler may interrupt code holding our locks. Leave cleanup
        # to the main loop, which polls for shutdown every 100 ms.
        self.terminating = True

    def send(self, message, cancelled=None):
        # A daemon blocked in BufferedWriter.write would hold the stream
        # lock needed at interpreter shutdown. Keep protocol output raw.
        data = memoryview(encode(message))
        fd = sys.stdout.fileno()
        while not self.output.acquire(timeout=0.1):
            if self.failed.is_set() or cancelled is not None and cancelled.is_set():
                return False
        try:
            ready = poll()
            ready.register(fd, POLLOUT)
            while data and not self.failed.is_set():
                if cancelled is not None:
                    # A blocking pipe may have no room for the first byte.
                    # POLLOUT guarantees a PIPE_BUF write for our sole writer.
                    if cancelled.is_set():
                        return
                    if not ready.poll(100):
                        continue
                    if cancelled.is_set():
                        return
                try:
                    written = os.write(fd, data if cancelled is None else data[:PIPE_BUF])
                    if written:
                        # Once any bytes are visible, complete the frame.
                        cancelled = None
                        data = data[written:]
                except BlockingIOError:
                    # Launchers may supply a nonblocking pipe. Never change
                    # the shared file description or drop a partial frame.
                    if cancelled is None:
                        ready.poll()
                except OSError:
                    with self.lock:
                        self.failed.set()
                        for pending in self.pending.values():
                            self.cancel(pending)
                    return

            return not data
        finally:
            self.output.release()

    def setup(self, args, request=None):
        action = args.get("action", "status")
        owner = args.get("conversation", "")
        if args.keys() - {"action", "conversation"} or action == "begin" and "conversation" in args:
            raise ValueError("begin takes no conversation; use status to check an existing one")
        if action == "begin":
            secret = secrets.token_bytes(32)
            owner = secrets.token_hex(16)
            if request is not None:
                request.owner = owner
            with self.lock:
                self.dialogs[owner] = secret
        elif action != "status" or not isinstance(owner, str):
            raise ValueError("expected status or begin")
        result = {"required": VERSION, "ready": False}
        if owner:
            with self.lock:
                secret = self.dialogs.get(owner)
            if secret is None:
                return message_text("Conversation unavailable. Begin a new binding and ask for authorization.", True)
            result["conversation"] = owner
            # Only the public binding goes to the management CLI. Never accept
            # a binding from session list as a data-plane conversation handle.
            result["binding"] = hashlib.sha256(secret).hexdigest()
        try:
            check(request.probes if request is not None else None)
            result["ready"] = True
        except ValueError as error:
            result["hint"] = str(error)
        except (OSError, subprocess.SubprocessError):
            result["hint"] = "Check REMOTE_DEV_BIN, Hub directory and service status."
        return message_text(json.dumps(result))

    @staticmethod
    def cancel(pending):
        conn, cancelled = pending
        cancelled.set()
        if conn is not None:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                conn.close()

    def invoke(self, request, args, secret, conn, cancelled):
        # Output can block behind a slow client. The request still owns its
        # admission slot until the reply has been written or discarded.
        delivered = False
        try:
            reply = self.dispatch(request, args, secret, conn, cancelled)
            if not cancelled.is_set():
                sent = self.send(reply, cancelled)
                if conn is None:
                    delivered = sent and "result" in reply and not reply["result"].get("isError")
        finally:
            with self.completed:
                if isinstance(cancelled, BridgeRequest) and cancelled.owner and not delivered:
                    self.dialogs.pop(cancelled.owner, None)
                self.pending.pop(request["id"], None)
                self.completed.notify_all()

    def dispatch(self, request, args, secret, conn, cancelled):
        ident = request["id"]
        try:
            if conn is None:
                reply = {"id": ident, "jsonrpc": "2.0"}
                try:
                    reply["result"] = self.setup(args, cancelled)
                except ValueError as exc:
                    reply["error"] = {"code": -32602, "message": str(exc)}
            else:
                with conn:
                    reply = forward(conn, secret, request, args, cancelled, cancelled.probes)
        except (OSError, ValueError, TypeError, AttributeError, KeyError, RecursionError, subprocess.SubprocessError):
            reply = {"id": ident, "jsonrpc": "2.0", "result": message_text(
                "Not sent. Check remote_dev_setup, CLI and Hub compatibility. Do not use local files.", True)}
        except OutcomeUnknown:
            op = args.get("op_id")
            suffix = f" op_id={op}" if isinstance(op, str) and len(op) <= 64 else ""
            reply = {"id": ident, "jsonrpc": "2.0", "result": message_text(
                "outcome_unknown" + suffix + ". Check remote_dev_setup, connection, authorization "
                "and remote status. Do not replay; do not use local files.", True)}
        return reply

    def handle(self, line):
        try:
            request = parse_request(line)
        except (ValueError, RecursionError):
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        if not isinstance(request, dict) or request.get("jsonrpc", "2.0") != "2.0":
            return setup_reply(request)
        method = request.get("method")
        params = request.get("params", {})
        if not isinstance(params, dict):
            return setup_reply(request)
        if method == "notifications/cancelled" and "id" not in request:
            key = params.get("requestId")
            with self.lock:
                if type(key) in (int, str) and key in self.pending:
                    self.cancel(self.pending[key])
            return
        ident = request.get("id")
        if type(ident) not in (str, int):
            return setup_reply(request)
        reply = {"jsonrpc": "2.0", "id": ident}
        if method == "tools/list":
            return {**reply, "result": {"tools": self.tools}}
        if method != "tools/call":
            return setup_reply(request)
        name, args = params.get("name"), params.get("arguments", {})
        if not isinstance(args, dict) or not isinstance(name, str):
            return setup_reply(request)
        setup = name == SETUP["name"]
        if not setup and name not in self.allowed:
            return setup_reply(request)
        secret = None
        with self.lock:
            if self.failed.is_set():
                return
            if not setup:
                owner = args.pop("conversation", None)
                secret = self.dialogs.get(owner) if isinstance(owner, str) else None
                if not secret:
                    return {**reply, "result": message_text("Unverified conversation. Use remote_dev_setup.", True)}
            # Ordinary long polls must not consume the last two slots
            # reserved for cancelling a job or closing a terminal.
            stopping = name == "cancel_task" or (name == "terminal" and args.get("action") == "close")
            if ident in self.pending or len(self.pending) >= (18 if stopping else 16):
                return {**reply, "error": {"code": -32603, "message": "busy or duplicate request id"}}
            conn = None if setup else socket.socket(socket.AF_UNIX)
            cancelled = BridgeRequest()
            self.pending[ident] = (conn, cancelled)
        threading.Thread(target=self.invoke, args=(request, args, secret, conn, cancelled),
                         daemon=True).start()

    def run(self):
        # Keep reading cancellation notifications and EOF while a slow
        # client is draining tool listings, pings or protocol errors.
        replies = queue.Queue(maxsize=32)

        def write_replies():
            while True:
                response = replies.get()
                if response is None:
                    return
                self.send(response)

        writer = threading.Thread(target=write_replies, daemon=True)
        writer.start()
        try:
            for line in input_frames(self.failed, lambda: self.terminating):
                if self.terminating or self.failed.is_set():
                    break
                if isinstance(line, OversizedFrame):
                    if line.has_method and not line.has_id:
                        continue
                    response = {"jsonrpc": "2.0", "id": line.ident, "error": {
                        "code": -32600, "message": "Not sent. Input exceeds 512 KiB. Split edits with upload_edit."}}
                else:
                    response = self.handle(line)
                if response is not None:
                    try:
                        # Give the writer a scheduling opportunity even
                        # when stdin delivers a full burst in one read.
                        replies.put(response, timeout=0.5)
                    except queue.Full:
                        raise ValueError("MCP output queue full. Reconnect and verify pending operations.") from None
        finally:
            if self.terminating:
                self.failed.set()
            # Cancel remote work at EOF. A partially written response
            # still owns its slot until the frame has been sent.
            with self.lock:
                for pending in self.pending.values():
                    if (self.failed.is_set() or pending[0] is not None) and not pending[1].is_set():
                        self.cancel(pending)
            # Share one drain deadline across all writers.
            # A client may close input without ever reading its output.
            timeout = 0 if self.failed.is_set() else 2
            deadline = time.monotonic() + timeout
            try:
                replies.put(None, timeout=timeout)
            except queue.Full:
                pass
            else:
                writer.join(timeout=max(0, deadline - time.monotonic()))
            with self.completed:
                self.completed.wait_for(
                    lambda: not self.pending,
                    timeout=max(0, deadline - time.monotonic()))
                for _, cancelled in self.pending.values():
                    if isinstance(cancelled, BridgeRequest):
                        cancelled.set()


class LaunchError(OSError):
    """No activation process was started."""


def activation_command(command, timeout):
    # Ctrl+C normally reaches the whole process group. Forward it once to
    # the CLI alone, then keep the installation lock through its rollback.
    interrupted = []
    handlers = {}
    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            handlers[sig] = signal.signal(sig, lambda number, frame: interrupted.append(number))
        try:
            child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     start_new_session=True)
        except OSError as error:
            raise LaunchError(str(error)) from error
        with child as proc:
            forwarded = False
            deadline = None if timeout is None else time.monotonic() + timeout
            while True:
                if interrupted and not forwarded:
                    proc.send_signal(interrupted[0])
                    forwarded = True
                try:
                    code = proc.wait(timeout=0.1)
                    break
                except subprocess.TimeoutExpired:
                    if deadline is not None and time.monotonic() >= deadline:
                        # Only init has an outer limit. Reap it before
                        # considering restoration of the previous selection.
                        proc.kill()
                        proc.wait()
                        raise subprocess.TimeoutExpired(command, timeout) from None
        if code:
            raise subprocess.CalledProcessError(code, command)
        if interrupted:
            raise ValueError("Activation interrupted. Verify service status before proceeding.")
        return ""
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)


def managed_run(binary, *args, timeout=45):
    command = [str(binary), *args, "--dir", str(hub_dir())]
    if args[0] in ("init", "start"):
        return activation_command(command, timeout)
    return subprocess.run(command,
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True,
                          check=True, timeout=timeout).stdout


@contextmanager
def locked(path, flags, message, *, dir_fd=None):
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=dir_fd)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError(message) from None
        yield fd
    finally:
        os.close(fd)


def hub_running():
    hub = hub_dir()
    if not hub.is_absolute():
        raise ValueError("REMOTE_DEV_DIR must be absolute")
    if not hub.exists():
        return False
    try:
        with locked(hub, os.O_RDONLY | os.O_DIRECTORY, "busy"):
            return False
    except ValueError:
        return True


def require_stopped():
    if hub_running():
        raise ValueError("Review plan and stop the Hub before replacing the installation")
    require_manager_stopped()


def unguarded_installation():
    # 0.8 Hubs hold only their own directory lock. Creating a new lock
    # during migration is not evidence that they have stopped.
    current = BASE / "current"
    if not current.is_symlink():
        return False
    guard = BASE / ".remote-dev-use"
    try:
        shared = guard.lstat()
        return not stat.S_ISREG(shared.st_mode) or any(
            not os.path.samestat(shared, (current / arch / guard.name).lstat())
            for arch in ("amd64", "arm64"))
    except FileNotFoundError:
        return True


INSTALLATION_BUSY = "Managed CLI in use. Check Hub services and installation operations before switching."


def installation_blocker():
    # Plan and download preflight must not create a lock or keep one
    # across network I/O. Publication takes the exclusive lock again.
    guard = BASE / ".remote-dev-use"
    try:
        with locked(guard, os.O_RDONLY, INSTALLATION_BUSY):
            pass
    except FileNotFoundError:
        pass  # First installation still needs the same manager preflight.
    except ValueError:
        return INSTALLATION_BUSY
    return shared_service_blocker(guard)


@contextmanager
def unused_installation():
    guard = BASE / ".remote-dev-use"
    with locked(guard, os.O_RDWR | os.O_CREAT, INSTALLATION_BUSY):
        blocker = shared_service_blocker(guard)
        if blocker:
            raise ValueError(f"{blocker}. Check all Hub services before switching.")
        yield guard


@contextmanager
def stopped_hub(expected=None):
    hub = hub_dir()
    if not hub.is_absolute():
        raise ValueError("REMOTE_DEV_DIR must be absolute")
    if not hub.exists():
        if expected is not None and hub_identity() != expected:
            raise ValueError("Hub directory changed during activation. Review plan before switching.")
        yield
        return
    with locked(hub, os.O_RDONLY | os.O_DIRECTORY, "Review plan and stop the Hub before switching") as directory:
        st = os.fstat(directory)
        if expected is not None and (st.st_dev, st.st_ino) != expected:
            raise ValueError("Hub directory changed during activation. Review plan before switching.")
        if st.st_mode & 0o077 or st.st_uid != os.geteuid():
            raise ValueError("Check Hub directory")
        # Open relative to the verified directory even if a parent link moves.
        # Both locks are non-blocking, including during a service transition.
        with locked("service.lock", os.O_RDWR | os.O_CREAT, "Hub service transition in progress", dir_fd=directory):
            require_manager_stopped()
            if expected is not None and hub_identity() != expected:
                raise ValueError("Hub directory changed during activation. Review plan before switching.")
            yield


def saved_settings(directory=None):
    directory = directory or hub_dir()
    try:
        config = json.loads((directory / "service.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"listen": "off"}
    if not isinstance(config, dict) or not isinstance(config.get("listen"), str) or not config["listen"]:
        raise ValueError("Verify Hub service configuration before activation")
    return config


def saved_listener():
    return saved_settings()["listen"]


def service_unit():
    hub = hub_dir().resolve()
    suffix = hashlib.sha256(os.fsencode(hub)).hexdigest()[:16]
    config = Path(os.getenv("XDG_CONFIG_HOME") or HOME / ".config")
    return config / "systemd/user" / f"remote-dev-hub-{suffix}.service"


def pending_change(directory, settings):
    if (directory / "service.pending.json").exists():
        return "interrupted user unit replacement"
    if settings.get("pending_disable"):
        return "interrupted switch to background"
    return None


def manager_blocker():
    settings = saved_settings()
    pending = pending_change(hub_dir(), settings)
    if pending:
        return pending
    if settings.get("mode") != "systemd":
        return None
    return unit_blocker(service_unit())


def unit_blocker(unit):
    unknown = "systemd state unverified"
    try:
        output = subprocess.run(
            ["systemctl", "--user", "show", "--property=LoadState,ActiveState,SubState,FragmentPath", unit.name],
            stdin=subprocess.DEVNULL, capture_output=True, check=True, text=True, timeout=10).stdout
        fields = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
        if fields.get("SubState", "").startswith("auto-restart"):
            return "pending restart"
        if fields.get("LoadState") != "loaded" or not fields.get("FragmentPath") or not unit.samefile(fields["FragmentPath"]):
            return unknown
        active = fields.get("ActiveState")
        if active in ("inactive", "failed"):
            return None
        return "systemd service active" if active else unknown
    except (OSError, ValueError, subprocess.SubprocessError):
        return unknown


def uses_installation(guard, executable, release):
    # The CLI and --bin-dir can be supplied by different installations.
    # Each managed architecture directory links to the same guard.
    choices = [executable.parent / guard.name, executable.resolve().parent / guard.name]
    if release and ARCH:
        choices.append(Path(release) / ARCH / guard.name)
    return any(marker.exists() and guard.exists() and guard.samefile(marker) for marker in choices)


def loaded_release(tail):
    # systemctl show drops argument boundaries. Only remove the suffix
    # generated by the CLI, and never shorten a possible directory name.
    value, end, _ = tail.rpartition(" ; ignore_errors=")
    if not end and tail.endswith(" ; }"):
        value = tail.removesuffix(" ; }")
    if not os.path.isabs(value) or " ; " in value:
        return None
    path, log, extra = value.partition(" --service-log")
    if log:
        if extra and not extra.startswith(" --ssh-config /"):
            return None
        if " --service-log" in extra or Path(value).is_dir():
            return None
    return path


def loaded_service_blocker(guard, fields):
    # FragmentPath describes the file that was loaded, which can be gone
    # or replaced before daemon-reload. Check the manager's cached command.
    pending = fields.get("SubState", "").startswith("auto-restart")
    if not pending and fields.get("ActiveState") in ("inactive", "failed"):
        return None
    name = fields.get("Id") or Path(fields.get("FragmentPath", "")).name
    if not name:
        return None
    command = fields.get("ExecStart", "")
    path, separator, argv = command.removeprefix("{ path=").partition(" ; argv[]=")
    if separator and os.path.isabs(path):
        executable = Path(path)
        # Go flags accept one or two dashes and either a space or '='.
        # systemctl flattens argv, so only exclude an independent service
        # when we can also identify its release directory unambiguously.
        flags = list(re.finditer(r"(?:^|\s)--?bin-dir(?:=|\s+)", argv))
        try:
            release = loaded_release(argv[flags[0].end():]) if len(flags) == 1 else None
            if executable.is_file() and (not flags or release and Path(release).is_dir()):
                if not uses_installation(guard, executable, release):
                    return None
        except OSError:
            pass
    state = "pending restart" if pending else "active or unverified"
    return f"{name} {state}"


def pending_uses_installation(directory, guard, executable, settings):
    # A background switch publishes service.json first. Unit replacement
    # instead records the proposed release before changing either file.
    if uses_installation(guard, executable, settings.get("bin_dir")):
        return True
    try:
        raw = (directory / "service.pending.json").read_text(encoding="utf-8")
    except FileNotFoundError:
        return False
    change = json.loads(raw)
    proposed = change.get("Settings") if isinstance(change, dict) else None
    if not isinstance(proposed, dict) or not isinstance(proposed.get("bin_dir"), str):
        raise ValueError("Invalid pending user unit settings")
    return uses_installation(guard, executable, proposed["bin_dir"])


def shared_service_blocker(guard):
    # A service waiting for RestartSec has no running process holding the
    # use lock. Include loaded units even when the caller changed XDG_CONFIG_HOME.
    pattern = "remote-dev-hub-*.service"
    units = set(service_unit().parent.glob(pattern))
    units.update((HOME / ".config/systemd/user").glob(pattern))
    try:
        # The CLI records the exact unit paths under the shared lock. The
        # user manager may be offline and the invoking XDG root may differ.
        for record in guard.parent.glob(".remote-dev-unit-*"):
            path = record.read_bytes()
            unit = Path(os.fsdecode(path))
            if (record.name != ".remote-dev-unit-" + hashlib.sha256(path).hexdigest()
                    or not unit.is_absolute() or not unit.match(pattern)):
                return "systemd unit location unverified"
            units.add(unit)
    except (OSError, ValueError):
        return "systemd unit location unverified"
    try:
        # A glob passed to show only finds loaded units. Explicitly name
        # installed units too, including idle ones outside this XDG tree.
        names = []
        if guard.exists():
            listing = subprocess.run(
                ["systemctl", "--user", "list-unit-files", "--no-legend", "--plain", "--type=service"],
                stdin=subprocess.DEVNULL, capture_output=True, check=True, text=True, timeout=10,
                env=dict(os.environ, LC_ALL="C")).stdout
            names = re.findall(r"^(remote-dev-hub-[0-9a-f]{16}\.service)\s", listing, re.MULTILINE)
        output = subprocess.run(
            ["systemctl", "--user", "show", "--property=Id,ActiveState,SubState,FragmentPath,ExecStart", *names, pattern],
            stdin=subprocess.DEVNULL, capture_output=True, check=True, text=True, timeout=10,
            env=dict(os.environ, LC_ALL="C")).stdout
        for record in output.split("\n\n"):
            fields = dict(line.split("=", 1) for line in record.splitlines() if "=" in line)
            blocker = loaded_service_blocker(guard, fields)
            if blocker:
                return blocker
            fragment = Path(fields.get("FragmentPath", ""))
            if fragment.is_absolute() and fragment.match(pattern):
                units.add(fragment)
    except FileNotFoundError:
        # No systemctl on a background-only host. Still check local units.
        pass
    except subprocess.CalledProcessError as error:
        # Only a missing user bus is a normal background-only case.
        # A failed enumeration can hide loaded units outside this XDG tree.
        hint = " (consider using --machine=<user>@.host --user to connect to bus of other user)"
        detail = (error.stderr or "").strip().removesuffix(hint)
        if not (detail.startswith(("Failed to connect to", "Failed to set bus address:")) and
                detail.endswith((": No medium found", ": No such file or directory",
                                 ": $DBUS_SESSION_BUS_ADDRESS and $XDG_RUNTIME_DIR not defined"))):
            return "systemd service enumeration unverified"
    except (OSError, ValueError, subprocess.SubprocessError):
        return "systemd service enumeration unverified"
    for unit in sorted(units):
        try:
            if not unit.is_file():
                continue
            text = unit.read_text(encoding="utf-8")
            if not text.startswith("# managed by remote-dev\n"):
                continue
            # serviceUnit writes a Go-quoted executable and doubles percent.
            match = re.search(r'^ExecStart=:("(?:[^"\\]|\\.)*") ', text, re.MULTILINE)
            if not match:
                continue
            executable = Path(ast.literal_eval(match[1]).replace("%%", "%"))
            match = re.search(r' "--bin-dir" ("(?:[^"\\]|\\.)*")', text)
            release = ast.literal_eval(match[1]).replace("%%", "%") if match else None
            shared = uses_installation(guard, executable, release)
            # A pending switch can select a managed release even when the
            # previous unit used a standalone program and release directory.
            target = re.search(r' "--dir" ("(?:[^"\\]|\\.)*")', text)
            if target:
                directory = Path(ast.literal_eval(target[1]).replace("%%", "%"))
                if not directory.is_absolute():
                    return f"{unit.name} systemd state unverified"
                settings = saved_settings(directory)
                pending = pending_change(directory, settings)
                if pending and (shared or pending_uses_installation(directory, guard, executable, settings)):
                    return f"{unit.name} {pending}"
            if not shared:
                continue
        except FileNotFoundError:
            continue
        except (OSError, ValueError, SyntaxError):
            return f"{unit.name} systemd state unverified"
        blocker = unit_blocker(unit)
        if blocker:
            return f"{unit.name} {blocker}"
    return None


def require_manager_stopped():
    blocker = manager_blocker()
    if blocker:
        raise ValueError(f"Hub {blocker}. Review plan and stop the user service before switching.")


def plan():
    binary = select()
    result = {"required": VERSION, "installed": None, "hub": "not running", "devices": [], "sessions": []}
    if binary:
        try:
            result["installed"] = version(binary)
        except (OSError, subprocess.SubprocessError):
            result["hint"] = "Selected CLI unavailable. Check REMOTE_DEV_BIN or the managed installation."
            binary = None
    result["legacy_stop_confirmation_required"] = unguarded_installation()
    settings = saved_settings()
    result["saved_listener"] = settings["listen"]
    result["saved_mode"] = settings.get("mode", "auto")
    if settings.get("pending_disable"):
        result["pending_disable"] = True
    if (hub_dir() / "service.pending.json").exists():
        result["pending_unit"] = True
    blocker = installation_blocker()
    if blocker:
        result["installation_blocker"] = blocker
    if not hub_running():
        if (hub_dir() / "devices.json").exists():
            result.update(devices=None, inventory_hint="Hub stopped. Check the last live plan for registered devices.")
        blocker = manager_blocker()
        if blocker:
            result.update(hub=blocker, sessions=None, devices=None,
                          inventory_hint="Verify the user service and stop it before changing builds.")
        return result
    result.update(hub="running", sessions=None, devices=None)
    if not binary or not (hub_dir() / "admin.sock").is_socket():
        result["inventory_hint"] = "Check the administration socket and use the original CLI before changing builds."
        return result
    try:
        sessions = json.loads(managed_run(binary, "session", "list"))
        devices = json.loads(managed_run(binary, "device", "list"))
        if not all(isinstance(items, list) and all(isinstance(item, dict) for item in items)
                   for items in (sessions, devices)):
            raise ValueError("Invalid inventory")
        if result["installed"] == VERSION:
            live = json.loads(managed_run(binary, "status"))
            result.update(hub_version=live["version"], listener=live.get("listener"),
                          same_build=live["sha256"] == digest(binary))
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError):
        result["inventory_hint"] = "Administration query failed. Use the original Hub CLI to verify sessions and devices."
        return result
    result["hub"] = "reachable"
    # No identity paths, credentials or project paths in the update report.
    result["sessions"] = [{k: s.get(k) for k in ("id", "host", "state", "access")} for s in sessions]
    result["devices"] = [{k: d.get(k) for k in ("id", "host", "online", "version", "route", "state")}
                         for d in devices]
    return result


def upgrade_workers(hosts):
    binary, approved_build = checked_build()
    state = plan()
    if state.get("same_build") is not True:
        raise ValueError("Hub or CLI changed, review a new plan")
    devices = {d["host"]: d for d in state["devices"]}
    if not hosts:
        raise ValueError("Choose registered devices from plan")
    approved = {}
    for target in hosts:
        host, _, identity = target.partition("=")
        if not identity or host not in devices or devices[host].get("id") != identity:
            raise ValueError("Expected approved HOST=ID from plan. Review the current registrations.")
        approved[host] = identity
    approved_workers = None
    for host in approved:
        dev = devices[host]
        if dev["state"] != "registered":
            raise ValueError(f"{host}: check registration")
        if dev["route"] == "reverse-mtls" and not dev["online"]:
            print(f"{host}: offline, upgrade deferred until reconnect and approval")
            continue
        if dev["route"] == "direct-ssh" and not dev["online"]:
            print(f"{host}: use device upgrade from an interactive terminal for SSH identity checks")
            continue
        # Check the Hub's actual release source before asking it to deploy.
        # A custom CLI can be installed outside the dual-architecture tree.
        status = json.loads(managed_run(binary, "status"))
        if status.get("sha256") != approved_build or status.get("version") != VERSION:
            raise ValueError("Hub build changed, review a new plan")
        release = Path(status["bin_dir"])
        current = json.loads(managed_run(binary, "device", "show", host))
        if (not dev.get("id") or current.get("id") != dev["id"]
                or current.get("state") != "registered" or current.get("route") != dev["route"]):
            raise ValueError(f"{host}: device changed, review a new plan")
        if not current.get("online"):
            print(f"{host}: no longer online, upgrade deferred")
            continue
        arch = current.get("arch")
        label = VERSION.encode("ascii")
        if (not release.is_absolute() or arch not in ("amd64", "arm64")
                or b"".join(release_blocks(release / "VERSION", 65536)) not in (label, label + b"\n", label + b"\r\n")):
            raise ValueError("Check the Hub release directory with doctor before upgrading")
        # Bind both architectures before the first deployment, including
        # the one that is not used to run the Hub on this machine.
        builds = {target: digest(release / target / "remote-dev", MAX) for target in ("amd64", "arm64")}
        if approved_workers is None:
            approved_workers = builds
        if builds[ARCH] != approved_build or builds != approved_workers:
            raise ValueError("Worker release changed during batch, review a new plan")
        expected = approved_workers[arch]
        # The CLI refreshes its idle deadline on upload progress. A fixed
        # wall-clock limit could interrupt a healthy low-bandwidth transfer.
        managed_run(binary, "device", "upgrade", host, "--bin-dir", str(release),
                    "--online-id", dev["id"], "--hub-sha256", approved_build, "--worker-sha256", expected, timeout=None)
        actual = json.loads(managed_run(binary, "device", "show", host))
        if (actual.get("id") != dev["id"] or actual["version"] != VERSION
                or actual.get("build_sha256") != expected or not actual["online"]):
            raise ValueError(f"{host}: check running version; do not retry automatically")
        print(f"{host}: {VERSION} online")


def directory_identity(path, pins, *, follow):
    if pins is None:
        st = os.stat(path, follow_symlinks=follow)
    else:
        # Keep the inode allocated even if the directory is removed
        # during the download. Do not lock out a running Hub here.
        flags = os.O_PATH | os.O_DIRECTORY
        fd = os.open(path, flags if follow else flags | os.O_NOFOLLOW)
        pins.callback(os.close, fd)
        st = os.fstat(fd)
    return st.st_dev, st.st_ino


def hub_parent_identity(pins=None):
    # init creates only the last component. A stable short alias may select
    # its parent, but must not be redirected during installation.
    parent = hub_dir().parent
    try:
        return directory_identity(parent, pins, follow=True)
    except FileNotFoundError:
        return str(parent.resolve())


def hub_identity(pins=None):
    # A stopped foreground Hub may have no service.json or user unit.
    # Opening service.lock can change directory timestamps, not its identity.
    try:
        return directory_identity(hub_dir(), pins, follow=False)
    except FileNotFoundError:
        return None, hub_parent_identity(pins)


def service_revision():
    # systemd can load the unit before service.json has been published.
    # Treat either replacement as a possible submission of a new build.
    hub = hub_dir().resolve()
    unit = service_unit()

    def stamp(path):
        try:
            st = path.lstat()
        except FileNotFoundError:
            return None
        return st.st_dev, st.st_ino, st.st_ctime_ns

    return stamp(hub / "service.json"), stamp(unit)


@contextmanager
def installation_lock():
    require_stopped()
    BASE.mkdir(mode=0o700, parents=True, exist_ok=True)
    with locked(BASE, os.O_RDONLY | os.O_DIRECTORY, "Another installation is in progress"):
        yield


def activate(args):
    with ExitStack() as pins:
        identity, revision = hub_identity(pins), service_revision()
        with installation_lock():
            # Creating BASE can also create the selected parent. Retain
            # its new inode only if the original physical path is unchanged.
            if isinstance(identity[1], str):
                parent = hub_dir().parent.resolve()
                if str(parent) == identity[1] and BASE.resolve().is_relative_to(parent):
                    current = hub_identity(pins)
                    if current[0] is None:
                        identity = current
            activate_locked(args, Activation(identity, revision), pins)


def activate_locked(args, activation, pins):
    # Refuse to stop an earlier foreground Hub or silently replace a custom
    # installation. The operator first reviews plan and closes sessions.
    if os.environ.get("REMOTE_DEV_BIN") and (not ARCH or select() != BASE / "current" / ARCH / "remote-dev"):
        raise ValueError("Explicit REMOTE_DEV_BIN configured; update the custom installation separately")
    expected_hub = activation.hub
    settings = saved_settings()
    mode = getattr(args, "mode", None) or settings.get("mode", "auto")
    if mode not in ("background", "systemd", "auto"):
        raise ValueError("Review the saved startup mode and choose --mode explicitly.")
    ssh_config = getattr(args, "ssh_config", None)
    if getattr(args, "reset_ssh_config", False):
        ssh_config = None
    elif ssh_config is None:
        ssh_config = settings.get("ssh_config")
    if ssh_config is not None and (not isinstance(ssh_config, str) or not ssh_config):
        raise ValueError("Choose --ssh-config or --reset-ssh-config explicitly.")
    require_stopped()
    listener = getattr(args, "listen", None)
    implicit_listener = listener is None
    if implicit_listener:
        if settings["listen"] != "off":
            raise ValueError("Review the saved listener. Explicitly choose --listen off or an approved address.")
        listener = "off"
    if not listener:
        raise ValueError("Choose --listen off or an approved address.")
    old = BASE / "current"
    previous = os.readlink(old) if old.is_symlink() else None
    from_path = previous is None and not os.getenv("REMOTE_DEV_BIN") and select() is not None
    start_attempted = start_completed = False
    try:
        install(args, implicit_listener=implicit_listener, expected_activation=activation)
        binary = select()
        if hub_identity() != expected_hub:
            raise ValueError("Hub directory changed after installation. Verify the selected CLI and Hub.")
        parent = None
        if expected_hub[0] is None:
            parent = expected_hub[1]
            managed_run(binary, "init")
            created = hub_identity(pins)
            if created[0] is None or hub_parent_identity() != parent:
                raise ValueError("Hub directory changed during initialization. Verify the Hub before startup.")
            expected_hub = created
        command = ["start", "--bin-dir", str(binary.resolve().parents[1]), "--listen", listener,
                   "--mode", mode]
        if ssh_config is None:
            command.append("--reset-ssh-config")
        else:
            command.extend(["--ssh-config", ssh_config])
        if hub_identity() != expected_hub or (parent is not None and hub_parent_identity() != parent):
            raise ValueError("Hub directory changed before startup. Verify the selected CLI and Hub.")
        start_attempted = True
        # Each systemd call has its own CLI deadline. Do not kill the
        # transaction between unit replacement and publication or rollback.
        managed_run(binary, *command, timeout=None)
        start_completed = True
        check()
    except (ValueError, OSError, subprocess.SubprocessError, KeyboardInterrupt) as error:
        # A timeout can leave a start queued even when admin.sock is
        # absent. Only undo a definite pre-launch failure under both locks.
        preflight = not start_attempted or not start_completed and (
            isinstance(error, LaunchError) or isinstance(error, subprocess.CalledProcessError) and error.returncode > 0)
        restored = False
        if preflight and activation.target and (previous is not None or from_path):
            try:
                with tempfile.TemporaryDirectory(dir=BASE) as tmp, unused_installation(), stopped_hub(expected_hub):
                    if service_revision() == activation.revision and os.readlink(old) == activation.target:
                        if from_path:
                            # No managed link had precedence over PATH.
                            old.unlink()
                        else:
                            rollback = Path(tmp) / "rollback"
                            rollback.symlink_to(previous)
                            rollback.replace(old)
                        restored = True
            except (ValueError, OSError):
                print("Could not confirm rollback. Check the selected CLI and Hub service.", file=sys.stderr)
        if restored:
            print("Previous CLI selection restored. Verify Hub status and service configuration.",
                  file=sys.stderr)
        elif start_attempted:
            print("Startup unconfirmed. Inspect status, logs and service configuration before rollback.",
                  file=sys.stderr)
        raise
    print(f"Hub {VERSION} ready; review plan before authorizing Worker updates")


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("mcp")
    commands.add_parser("check")
    commands.add_parser("plan")
    workers = commands.add_parser("upgrade-workers", allow_abbrev=False)
    workers.add_argument("--confirm", required=True, action="store_true")
    workers.add_argument("hosts", nargs="+", metavar="HOST=ID")
    for name in ("install", "activate"):
        sub = commands.add_parser(name, allow_abbrev=False)
        sub.add_argument("--confirm-legacy-stopped", action="store_true",
                         help="confirm every Hub using the previous unguarded installation has stopped")
        if name == "activate":
            sub.add_argument("--confirm", required=True, action="store_true")
            sub.add_argument("--listen")
            sub.add_argument("--mode", choices=("background", "systemd", "auto"),
                             help="approved startup mode (systemd and auto can enable login startup)")
            ssh = sub.add_mutually_exclusive_group()
            ssh.add_argument("--ssh-config")
            ssh.add_argument("--reset-ssh-config", action="store_true",
                             help="restore default OpenSSH configuration for aliases")
        source = sub.add_mutually_exclusive_group(required=True)
        source.add_argument("--archive")
        source.add_argument("--download", action="store_true")
    args = parser.parse_args()
    if args.action == "plan":
        print(json.dumps(plan(), indent=2))
        return
    if args.action == "upgrade-workers":
        upgrade_workers(args.hosts)
        return
    if args.action == "activate":
        activate(args)
        return
    if args.action == "install":
        with installation_lock():
            install(args)
        return
    if args.action == "check":
        print(f"{check()} {VERSION}, Hub socket {hub_dir()}")
    else:
        bridge = Bridge()
        signal.signal(signal.SIGTERM, bridge.terminate)
        bridge.run()


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.SubprocessError, tarfile.TarError) as error:
        sys.exit(str(error))
