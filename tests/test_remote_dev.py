"""Run with python3 -B -m unittest discover -s tests."""
import hashlib
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

PLUGIN = Path(__file__).resolve().parents[1] / "plugins/dev-tool"
sys.path.insert(0, str(PLUGIN / "scripts"))
import remote_dev as rd


class InstallerTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        tools = self.root / "bin"
        tools.mkdir()
        (tools / "python3").symlink_to(sys.executable)
        self.env = {"HOME": str(self.root), "PATH": str(tools)}
        self.archive = self.root / rd.ASSET
        # Use the same private search path in-process as in the CLI tests.
        # Manager-specific tests supply their own systemctl responses.
        home = patch.multiple(rd, HOME=self.root, BASE=self.root / ".local/share/remote-dev")
        home.start()
        self.addCleanup(home.stop)
        env = patch.dict(os.environ, self.env, REMOTE_DEV_DIR=str(self.root / "hub"), REMOTE_DEV_BIN="",
                         XDG_CONFIG_HOME=str(self.root / "config"), XDG_RUNTIME_DIR=str(self.root / "run"),
                         DBUS_SESSION_BUS_ADDRESS="unix:path=" + str(self.root / "no-manager"))
        env.start()
        self.addCleanup(env.stop)

    def package(self, corrupt=False, escape=False, label=None, newline=b"\n", executable=None):
        data = executable or f"#!/bin/sh\necho {rd.VERSION}\n".encode()
        members = {f"{arch}/remote-dev": data for arch in ("amd64", "arm64")}
        checksum = "".join(f"{hashlib.sha256(data).hexdigest()}  {name}\n"
                           for name in members)
        if corrupt:
            members["arm64/remote-dev"] = b"corrupt"
        members["checksums.sha256"] = checksum.encode().replace(b"\n", newline)
        members["VERSION"] = rd.VERSION.encode() if label is None else label
        if escape:
            members["../outside"] = b"unexpected"
        with tarfile.open(self.archive, "w:gz") as tar:
            for name, body in members.items():
                item = tarfile.TarInfo(name)
                item.size = len(body)
                tar.addfile(item, io.BytesIO(body))
        Path(str(self.archive) + ".sha256").write_text(rd.digest(self.archive) + "  " + rd.ASSET)

    def cli(self, *args, stdin=""):
        return subprocess.run([sys.executable, str(PLUGIN / "scripts/remote_dev.py"), *args],
                              input=stdin, env=self.env, capture_output=True, text=True)

    def test_agy_loads_complete_remote_workflow(self):
        for name in ("remote-dev", "requirements-to-review"):
            with self.subTest(skill=name):
                source = (PLUGIN / "skills" / name / "SKILL.md").read_bytes()
                header, separator, body = source.partition(b"\n---\n")
                self.assertTrue(header.startswith(b"---\n") and separator)
                self.assertLessEqual(len(body), 24000)

    def test_unconfigured(self):
        self.env["PATH"] = str(self.root / "empty")
        events = [{"method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
                  {"method": "tools/list"}, {"method": "tools/call", "params": {"name": "remote_dev_setup"}}]
        out = self.cli("mcp", stdin="".join(json.dumps(dict(x, id=i)) + "\n" for i, x in enumerate(events)))
        self.assertEqual(out.returncode, 0, out.stderr)
        replies = {item["id"]: item["result"] for item in map(json.loads, out.stdout.splitlines())}
        self.assertEqual(replies[1]["tools"][0]["name"], "remote_dev_setup")
        self.assertEqual(len(replies[1]["tools"]), 24)
        for tool in replies[1]["tools"][1:]:
            self.assertIn("conversation", tool["inputSchema"]["required"])
        self.assertIn(rd.VERSION, replies[2]["content"][0]["text"])
        self.assertEqual(list(self.root.iterdir()), [self.root / "bin"])

    def test_protocol_burst_with_active_reader(self):
        calls = [{"id": 0, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}}]
        calls.extend({"id": i, "method": "ping"} for i in range(1, 257))
        out = self.cli("mcp", stdin="".join(json.dumps(call) + "\n" for call in calls))
        self.assertEqual(out.returncode, 0, out.stderr)
        replies = list(map(json.loads, out.stdout.splitlines()))
        self.assertEqual([reply["id"] for reply in replies], list(range(len(calls))))
        self.assertTrue(all(reply["result"] == {} for reply in replies[1:]))

    def test_eof_with_undrained_pipe_and_setup(self):
        # Fill the pipe before launching the bridge, without depending
        # on platform pipe capacities or Python 3.10's F_SETPIPE_SZ.
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, "rb"), os.fdopen(write_fd, "wb", buffering=0) as output:
            os.set_blocking(write_fd, False)
            with self.assertRaises(BlockingIOError):
                while True:
                    os.write(write_fd, b"x" * 4096)
            os.set_blocking(write_fd, True)
            command = [sys.executable, str(PLUGIN / "scripts/remote_dev.py"), "mcp"]
            with subprocess.Popen(command, env=self.env, stdin=subprocess.PIPE,
                                  stdout=output, stderr=subprocess.PIPE) as proc:
                try:
                    proc.stdin.write(rd.encode({"id": 1, "method": "tools/list"}))
                    proc.stdin.write(rd.encode({"id": 2, "method": "tools/call",
                                                "params": {"name": "remote_dev_setup"}}))
                    proc.stdin.close()
                    self.assertEqual(proc.wait(timeout=5), 0)
                    self.assertEqual(proc.stderr.read(), b"")
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait()

    def test_nonblocking_input_keeps_partial_frames_and_binding(self):
        import select
        import time
        command = [sys.executable, str(PLUGIN / "scripts/remote_dev.py"), "mcp"]
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, "rb") as reader, os.fdopen(write_fd, "wb", buffering=0) as writer:
            os.set_blocking(read_fd, False)
            with subprocess.Popen(command, env=self.env, stdin=reader, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE) as proc:
                try:
                    def setup(ident, args):
                        data = rd.encode({"id": ident, "method": "tools/call",
                                          "params": {"name": "remote_dev_setup", "arguments": args}})
                        writer.write(data[:12])
                        time.sleep(0.1)
                        writer.write(data[12:])
                        self.assertTrue(select.select([proc.stdout], [], [], 3)[0])
                        reply = json.loads(proc.stdout.readline())
                        self.assertEqual(reply["id"], ident)
                        return json.loads(reply["result"]["content"][0]["text"])

                    first = setup(1, {"action": "begin"})
                    time.sleep(0.1)
                    second = setup(2, {"conversation": first["conversation"]})
                    self.assertEqual(first["binding"], second["binding"])
                    writer.close()
                    self.assertEqual(proc.wait(timeout=4), 0)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait()

    def test_oversized_input_is_drained_before_next_frame(self):
        line = json.dumps({"id": 1, "method": "ping", "extra": "x" * (rd.MAX_INPUT * 3)})
        out = self.cli("mcp", stdin=line + '\n{"id":2,"method":"ping"}\n')
        self.assertEqual(out.returncode, 0, out.stderr)
        error, ping = map(json.loads, out.stdout.splitlines())
        self.assertIn("upload_edit", error["error"]["message"])
        self.assertEqual(error["id"], 1)
        self.assertEqual((ping["id"], ping["result"]), (2, {}))

    def test_oversized_notification_has_no_reply(self):
        params = {"id": 7, "message": "x" * (rd.MAX_INPUT + 1)}
        for message in ({"method": "notifications/progress", "params": params},
                        {"params": params, "method": "notifications/progress"}):
            out = self.cli("mcp", stdin=json.dumps(message) + '\n{"id":2,"method":"ping"}\n')
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertEqual(json.loads(out.stdout), {"jsonrpc": "2.0", "id": 2, "result": {}})

    def test_oversized_request_id_after_nested_arguments(self):
        ident = 'request,"}\\end'
        line = json.dumps({"method": "tools/call", "params": {"name": "write_file",
                           "arguments": {"id": "nested", "content": ('"},"id":12,' * 60000)}}, "id": ident})
        out = self.cli("mcp", stdin=line + "\n")
        self.assertEqual(out.returncode, 0, out.stderr)
        error = json.loads(out.stdout)
        self.assertEqual(error["id"], ident)
        self.assertIn("Not sent", error["error"]["message"])

    def test_output_hangup_ends_bridge_with_input_open(self):
        cmd = [sys.executable, str(PLUGIN / "scripts/remote_dev.py"), "mcp"]
        with subprocess.Popen(cmd, env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as proc:
            try:
                proc.stdin.write(rd.encode({"id": 1, "method": "ping"}))
                proc.stdin.flush()
                self.assertEqual(json.loads(proc.stdout.readline())["id"], 1)
                proc.stdout.close()
                self.assertEqual(proc.wait(timeout=3), 0)
                self.assertFalse(proc.stdin.closed)
                self.assertEqual(proc.stderr.read(), b"")
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()

    def test_output_write_failure_cancels_before_new_calls(self):
        import threading
        from unittest.mock import MagicMock
        bridge = rd.Bridge()
        conn, cancelled = MagicMock(), threading.Event()
        bridge.pending[1] = (conn, cancelled)
        with patch.object(rd.os, "write", side_effect=BrokenPipeError()):
            bridge.send({"id": 2})
        self.assertTrue(cancelled.is_set())
        conn.shutdown.assert_called_once()
        with patch.object(rd.threading, "Thread") as worker:
            bridge.handle(rd.encode({"id": 3, "method": "tools/call", "params": {"name": "remote_dev_setup"}}))
        worker.assert_not_called()

    def test_activation_uses_cli_transition_deadlines(self):
        args = type("Local", (), {"listen": "off", "ssh_config": None})
        rd.hub_dir().mkdir(mode=0o700)
        with patch.object(rd, "install"), patch.object(rd, "check"), patch.object(
                rd, "select", return_value=self.root / "amd64/remote-dev"), patch.object(rd, "managed_run") as run:
            rd.activate(args)
        self.assertEqual(run.call_args.args[1], "start")
        self.assertEqual(run.call_args.kwargs, {"timeout": None})

    def test_nonblocking_protocol_output(self):
        import threading
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, "rb") as reader, os.fdopen(write_fd, "wb", buffering=0) as writer:
            os.set_blocking(write_fd, False)
            # Force partial writes, independently of the default pipe size.
            with self.assertRaises(BlockingIOError):
                while True:
                    os.write(write_fd, b" " * 4096)
            command = [sys.executable, str(PLUGIN / "scripts/remote_dev.py"), "mcp"]
            with subprocess.Popen(command, env=self.env, stdin=subprocess.PIPE,
                                  stdout=writer, stderr=subprocess.PIPE) as proc:
                writer.close()
                frames = []
                drain = threading.Thread(target=lambda: frames.extend(reader))
                try:
                    for i in range(16):
                        proc.stdin.write(rd.encode({"id": i, "method": "tools/list"}))
                    proc.stdin.write(rd.encode({"id": 16, "method": "ping"}))
                    proc.stdin.close()
                    drain.start()
                    self.assertEqual(proc.wait(timeout=6), 0)
                    drain.join(2)
                    self.assertFalse(drain.is_alive())
                    self.assertEqual(proc.stderr.read(), b"")
                    replies = list(map(json.loads, frames))
                    self.assertEqual([r["id"] for r in replies], list(range(17)))
                    self.assertEqual(len(replies[0]["result"]["tools"]), 24)
                    self.assertEqual(replies[-1]["result"], {})
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait()

    def test_eof_reaps_slow_probe(self):
        self.check_slow_probe(False)

    def test_sigterm_reaps_slow_probe(self):
        self.check_slow_probe(True)

    def check_slow_probe(self, terminate):
        import time
        binary = self.root / "slow-cli"
        marker = self.root / "pid"
        binary.write_text('#!/bin/sh\necho $$ > "$MARKER"\nexec /bin/sleep 20\n')
        binary.chmod(0o700)
        env = dict(self.env, REMOTE_DEV_BIN=str(binary), MARKER=str(marker))
        cmd = [sys.executable, str(PLUGIN / "scripts/remote_dev.py"), "mcp"]
        with subprocess.Popen(cmd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as proc:
            try:
                proc.stdin.write(rd.encode({"id": 2, "method": "tools/call",
                                            "params": {"name": "remote_dev_setup"}}))
                proc.stdin.flush()
                end = time.monotonic() + 3
                while (not marker.exists() or not marker.stat().st_size) and time.monotonic() < end:
                    time.sleep(0.01)
                pid = int(marker.read_text())
                if terminate:
                    proc.terminate()
                else:
                    proc.stdin.close()
                self.assertEqual(proc.wait(timeout=4), 0)
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()

    def test_version_probe_cannot_consume_initialization(self):
        binary = self.root / "wrong-binary"
        binary.write_text("#!/bin/sh\nwhile read -r line; do :; done\nexit 1\n")
        binary.chmod(0o700)
        self.env["REMOTE_DEV_BIN"] = str(binary)
        messages = [{"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
                    {"id": 2, "method": "tools/list"}]
        out = self.cli("mcp", stdin="".join(json.dumps(x) + "\n" for x in messages))
        self.assertEqual(out.returncode, 0, out.stderr)
        replies = [json.loads(line) for line in out.stdout.splitlines()]
        self.assertEqual([r["id"] for r in replies], [1, 2])
        self.assertEqual(replies[0]["result"]["protocolVersion"], "2025-11-25")
        self.assertEqual(replies[1]["result"]["tools"][0]["name"], "remote_dev_setup")

    def test_bridge_negotiates_single_message_protocols(self):
        for requested, expected in (("2025-03-26", "2025-11-25"), ("unknown", "2025-11-25"),
                                    ("2025-06-18", "2025-06-18"), ("2025-11-25", "2025-11-25")):
            with self.subTest(requested=requested):
                message = {"id": 1, "method": "initialize", "params": {"protocolVersion": requested}}
                result = self.cli("mcp", stdin=json.dumps(message) + "\n")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout)["result"]["protocolVersion"], expected)

    def test_setup_recovers_after_bad_requests(self):
        self.env["PATH"] = str(self.root / "empty")
        calls = [
            {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
            {"method": "notifications/initialized"},
            {"id": 2, "method": "tools/call", "params": {}},
            {"id": 3, "method": "ping"},
            {"id": 4, "method": "initialize"},
            {"id": 5, "method": "tools/call", "params": {"name": "remote_dev_setup", "arguments": []}},
            {"id": 6, "method": "tools/call", "params": None},
            {"id": 7, "method": "not-a-method"},
            {"id": 8, "method": "tools/call", "params": {"name": "remote_dev_setup"}},
        ]
        lines = [json.dumps(dict(call, jsonrpc="2.0")) for call in calls]
        lines[8:8] = ["{", "null"]
        out = self.cli("mcp", stdin="\n".join(lines) + "\n")
        self.assertEqual(out.returncode, 0, out.stderr)
        replies = [json.loads(line) for line in out.stdout.splitlines()]
        # Setup runs independently of the protocol reply queue.
        replies.sort(key=lambda r: r["id"] == 8)
        self.assertEqual([r["id"] for r in replies], [1, 2, 3, 4, 5, 6, 7, None, None, 8])
        self.assertEqual([r["error"]["code"] for r in replies if "error" in r],
                         [-32602, -32602, -32602, -32602, -32601, -32700, -32600])
        self.assertEqual(replies[2]["result"], {})
        self.assertIn(rd.VERSION, replies[-1]["result"]["content"][0]["text"])

    def test_codex_bootstrap_and_stale_hub(self):
        config = json.loads((PLUGIN / ".mcp.json").read_text())["mcpServers"]["remote_dev"]
        version = json.loads((PLUGIN / ".codex-plugin/plugin.json").read_text())["version"]
        install = self.root / ".codex/plugins/cache/ai-marketplace/dev-tool" / version
        install.parent.mkdir(parents=True)
        install.symlink_to(PLUGIN)
        (self.root / "json.py").write_text("raise RuntimeError('workspace module imported')")
        binary = self.root / "remote-dev"
        binary.write_text(f'#!/bin/sh\n[ "$1" = version ] || exit 1\necho {rd.VERSION}\n')
        binary.chmod(0o700)
        self.env["REMOTE_DEV_BIN"] = str(binary)
        hub = self.root / ".remote-dev-hub"
        hub.mkdir(mode=0o700)
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(hub / "agent.sock"))
        self.assertNotEqual(self.cli("check").returncode, 0)
        out = subprocess.run([config["command"], *config["args"]], cwd=self.root,
                             env=self.env, text=True, capture_output=True, timeout=10,
                             input='{"id":1,"method":"tools/list"}\n')
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout)["result"]["tools"][0]["name"], "remote_dev_setup")

    def test_legacy_selection_requires_stopped_confirmation(self):
        self.package()
        current = self.root / ".local/share/remote-dev/current"
        legacy = current.parent / "old"
        (legacy / rd.ARCH).mkdir(parents=True)
        current.symlink_to(legacy.name)
        binary = legacy / rd.ARCH / "remote-dev"
        binary.write_text("#!/bin/sh\necho 0.8.0\n")
        binary.chmod(0o700)
        with patch.object(rd, "download") as download:
            args = type("Download", (), {"download": True})
            for upgrade in (rd.install, rd.activate):
                with self.assertRaisesRegex(ValueError, "--confirm-legacy-stopped"):
                    upgrade(args)
            download.assert_not_called()
        for mode in ("install", "activate"):
            self.assertTrue(json.loads(self.cli("plan").stdout)["legacy_stop_confirmation_required"])
            cmd = [mode, "--archive", self.archive]
            if mode == "activate":
                cmd.append("--confirm")
            failed = self.cli(*cmd)
            self.assertNotEqual(failed.returncode, 0)
            self.assertIn("--confirm-legacy-stopped", failed.stderr)
            self.assertEqual(current.resolve(), legacy)
        # A marker with the right name but a different inode is not shared.
        (binary.parent / ".remote-dev-use").touch()
        self.assertTrue(json.loads(self.cli("plan").stdout)["legacy_stop_confirmation_required"])
        result = self.cli("install", "--archive", self.archive, "--confirm-legacy-stopped")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotEqual(current.resolve(), legacy)
        self.assertFalse(json.loads(self.cli("plan").stdout)["legacy_stop_confirmation_required"])

    def test_install_upgrade_and_reject(self):
        self.package()
        cmd = ["install", "--archive", str(self.archive)]
        result = self.cli(*cmd)
        self.assertEqual(result.returncode, 0, result.stderr)
        link = Path(result.stdout.strip())
        self.assertEqual(subprocess.check_output([link], text=True).strip(), rd.VERSION)
        initial = link.resolve()
        for change in [{"corrupt": True}, {"escape": True}]:
            self.package(**change)
            self.assertNotEqual(self.cli(*cmd).returncode, 0)
            self.assertEqual(initial, link.resolve())
        self.assertFalse((self.root / "outside").exists())
        self.package()
        self.assertEqual(self.cli(*cmd).returncode, 0)
        self.assertNotEqual(initial, link.resolve())
        self.assertTrue(initial.exists())

    def test_version_file_matches_hub(self):
        label = rd.VERSION.encode()
        command = ["install", "--archive", str(self.archive)]
        for suffix in (b"", b"\n", b"\r\n"):
            self.package(label=label + suffix)
            result = self.cli(*command)
            self.assertEqual(result.returncode, 0, result.stderr)
        link = Path(result.stdout.strip())
        current = link.resolve()
        for invalid in (b" " + label, label + b"\n\n", label + b"\r", label + b" \n"):
            self.package(label=invalid)
            self.assertNotEqual(self.cli(*command).returncode, 0)
            self.assertEqual(link.resolve(), current)

    def test_checksum_delimiters(self):
        self.archive = self.root / "file with spaces.tar.gz"
        cmd = ["install", "--archive", str(self.archive)]
        checksum = Path(str(self.archive) + ".sha256")
        for ending in (b"\n", b"\r\n"):
            self.package(newline=ending)
            checksum.write_text(f"{rd.digest(self.archive)}  {self.archive}\n")
            result = self.cli(*cmd)
            self.assertEqual(result.returncode, 0, result.stderr)
        link = Path(result.stdout.strip())
        previous = link.resolve()
        checksum.write_text(checksum.read_text() * 2)
        self.assertNotEqual(self.cli(*cmd).returncode, 0)
        self.assertEqual(link.resolve(), previous)
        for ending in (b"\r", b"\v"):
            self.package(newline=ending)
            self.assertNotEqual(self.cli(*cmd).returncode, 0)
            self.assertEqual(link.resolve(), previous)

    def test_offline_install_uses_verified_copy(self):
        self.package()
        digest = rd.digest

        def replace_source(verified):
            value = digest(verified)
            if verified.name == rd.ASSET:
                self.archive.write_bytes(b"replacement")
            return value

        with patch.object(rd, "BASE", self.root / "managed"), patch.object(
                rd, "digest", side_effect=replace_source):
            rd.install(type("Local", (), {"download": False, "archive": str(self.archive)})())
            self.assertTrue((rd.BASE / "current" / rd.ARCH / "remote-dev").exists())
        self.assertEqual(self.archive.read_bytes(), b"replacement")

    def test_download_url_and_integrity(self):
        self.package()
        def fetch(url, timeout):
            self.assertEqual(timeout, 60)
            self.assertTrue(url.startswith(rd.URL))
            body = io.BytesIO((self.root / url.rsplit("/", 1)[-1]).read_bytes())
            body.geturl = lambda: url
            return body
        with patch.object(rd, "BASE", self.root / "managed"), patch.object(
                rd.urllib.request, "urlopen", side_effect=fetch) as requests:
            rd.install(type("Download", (), {"download": True})())
            self.assertEqual(requests.call_count, 2)
            self.assertTrue((rd.BASE / "current" / rd.ARCH / "remote-dev").exists())

    def test_manifests(self):
        versions = []
        for platform in ["codex", "claude", "antigravity"]:
            cfg = json.loads((PLUGIN / f".{platform}-plugin/plugin.json").read_text())
            versions.append(cfg["version"])
            self.assertEqual(cfg["name"], "dev-tool")
        self.assertEqual(len(set(versions)), 1)
        self.assertIn("dev-tool/" + versions[0], (PLUGIN / ".mcp.json").read_text())

    def test_conversation_handles_are_private_and_ephemeral(self):
        a, b = rd.Bridge(), rd.Bridge()
        with patch.object(rd, "check", side_effect=ValueError("offline")):
            def begin():
                return json.loads(a.setup({"action": "begin"})["content"][0]["text"])
            first, second = begin(), begin()
            self.assertFalse(first["ready"])
            self.assertNotEqual(first["conversation"], second["conversation"])
            self.assertNotEqual(first["conversation"], first["binding"])
            self.assertEqual(first["binding"], hashlib.sha256(a.dialogs[first["conversation"]]).hexdigest())
            for bridge, key in ((b, first["conversation"]), (a, first["binding"])):
                self.assertTrue(bridge.setup({"conversation": key})["isError"])
                request = {"method": "tools/call", "id": 1,
                           "params": {"name": "list_hosts", "arguments": {"conversation": key}}}
                self.assertTrue(bridge.handle(json.dumps(request))["result"]["isError"])
        with patch.object(rd, "check", return_value="ok"):
            current = json.loads(a.setup({"conversation": first["conversation"]})["content"][0]["text"])
            self.assertTrue(current["ready"])
            self.assertEqual(current["conversation"], first["conversation"])
            self.assertEqual(current["binding"], first["binding"])
            self.assertNotIn("hint", current)

    def test_ambiguous_message_rejected(self):
        for line in ('{"id":1,"id":2,"method":"ping"}', '{"id":NaN,"method":"ping"}'):
            self.assertEqual(rd.Bridge().handle(line)["error"]["code"], -32700)

    def test_worker_confirmation_cannot_be_abbreviated(self):
        for option in ([], ["--c"], ["--confir"]):
            result = self.cli("upgrade-workers", *option, "edge=registration")
            self.assertEqual(result.returncode, 2)
            self.assertIn("--confirm", result.stderr)
        with patch.object(sys, "argv", ["bridge", "upgrade-workers", "--confirm", "edge=registration"]), patch.object(
                rd, "upgrade_workers") as upgrade:
            rd.main()
            upgrade.assert_called_once_with(["edge=registration"])

    def test_interrupted_background_switch_blocks_installation(self):
        rd.hub_dir().mkdir(mode=0o700)
        config = rd.hub_dir() / "service.json"
        settings = {"mode": "background", "listen": "off", "pending_disable": True}
        config.write_text(json.dumps(settings))
        plan = rd.plan()
        self.assertEqual(plan["hub"], "interrupted switch to background")
        self.assertTrue(plan["pending_disable"])
        with self.assertRaisesRegex(ValueError, "interrupted switch"), rd.installation_lock():
            self.fail("accepted unconfirmed background selection")
        self.assertFalse(rd.BASE.exists())
        del settings["pending_disable"]
        config.write_text(json.dumps(settings))
        with rd.installation_lock():
            self.assertEqual(rd.plan()["hub"], "not running")

    def test_pending_restart_blocks_installation_at_publication(self):
        self.package()
        base = self.root / ".local/share/remote-dev"
        rd.hub_dir().mkdir(mode=0o700)
        (rd.hub_dir() / "service.json").write_text(json.dumps({"mode": "systemd", "listen": "off"}))
        with patch.object(rd, "BASE", base), patch.dict(os.environ, XDG_CONFIG_HOME=str(self.root / "config")):
            unit = rd.service_unit()
            unit.parent.mkdir(parents=True)
            unit.write_text("test")
            idle = f"LoadState=loaded\nFragmentPath={unit}\nActiveState=inactive\nSubState=dead\n"
            pending = idle.replace("inactive", "activating").replace("dead", "auto-restart")
            response = subprocess.CompletedProcess([], 0, stdout=idle)
            with patch.object(rd.subprocess, "run", return_value=response), patch.object(rd, "select", return_value=None):
                self.assertEqual(rd.plan()["hub"], "not running")
                rd.require_stopped()
                response.stdout = pending
                self.assertEqual(rd.plan()["hub"], "pending restart")
                args = type("Local", (), {"archive": str(self.archive), "download": False})
                with self.assertRaisesRegex(ValueError, "pending restart"):
                    rd.install(args)
                self.assertFalse((base / "current").is_symlink())
                response.stdout = ""
                self.assertIn("unverified", rd.plan()["hub"])
                with self.assertRaisesRegex(ValueError, "unverified"):
                    rd.require_stopped()

    def test_shared_installer_checks_other_service_restarts(self):
        self.package()
        base = self.root / 'managed "CLI" 100%'
        args = type("Local", (), {"archive": str(self.archive), "download": False})
        with patch.object(rd, "BASE", base), patch.dict(os.environ, XDG_CONFIG_HOME=str(self.root / "config")):
            rd.install(args)
            selected = (base / "current").resolve()
            with patch.dict(os.environ, REMOTE_DEV_DIR=str(self.root / "other")):
                unit = rd.service_unit()
            unit.parent.mkdir(parents=True)
            binary = selected / rd.ARCH / "remote-dev"
            unit.write_text("# managed by remote-dev\n[Service]\nExecStart=:" +
                            json.dumps(str(binary).replace("%", "%%")) + ' "hub"\n')
            idle = f"LoadState=loaded\nFragmentPath={unit}\nActiveState=inactive\nSubState=dead\n"
            pending = idle.replace("inactive", "activating").replace("dead", "auto-restart")
            response = subprocess.CompletedProcess([], 0, stdout=pending)
            def show(command, **kwargs):
                if "list-unit-files" in command:
                    return subprocess.CompletedProcess([], 0, stdout=f"{unit.name} enabled enabled\n")
                if command[-1] == "remote-dev-hub-*.service" and unit.name not in command:
                    return subprocess.CompletedProcess([], 0, stdout="")
                if command[-1] == "remote-dev-hub-*.service":
                    start = f"ExecStart={{ path={binary} ; argv[]={binary} hub ; }}\n"
                    return subprocess.CompletedProcess([], 0, stdout=response.stdout + start)
                return response

            with patch.object(rd.subprocess, "run", side_effect=show), patch.object(rd, "select", return_value=None):
                self.assertIn("pending restart", rd.plan()["installation_blocker"])
                with self.assertRaisesRegex(ValueError, "pending restart"):
                    rd.install(args)
                self.assertEqual(selected, (base / "current").resolve())
                response.stdout = idle
                other = self.root / "other"
                other.mkdir()
                unit.write_text(unit.read_text().rstrip() + ' "--dir" ' + json.dumps(str(other)) + '\n')
                config = other / "service.json"
                journal = other / "service.pending.json"
                config.write_text(json.dumps({"mode": "background", "listen": "off", "pending_disable": True}))
                self.assertIn("interrupted switch", rd.plan()["installation_blocker"])
                with patch.dict(os.environ, XDG_CONFIG_HOME=str(self.root / "other-config")):
                    self.assertIn("interrupted switch", rd.plan()["installation_blocker"])
                with self.assertRaisesRegex(ValueError, "interrupted switch"):
                    rd.install(args)
                with self.assertRaisesRegex(ValueError, "interrupted switch"), rd.unused_installation():
                    self.fail("permitted rollback while another Hub is still switching")
                config.write_text(json.dumps({"mode": "systemd", "listen": "off"}))
                journal.write_text("{}")
                self.assertIn("interrupted user unit", rd.installation_blocker())
                self.assertEqual(selected, (base / "current").resolve())
                journal.unlink()
                rd.install(args)
                self.assertNotEqual(selected, (base / "current").resolve())
                response.stdout = pending
                with self.assertRaisesRegex(ValueError, "pending restart"), rd.unused_installation():
                    self.fail("permitted rollback during another service's pending restart")
                with patch.object(rd, "BASE", self.root / "independent"):
                    rd.install(args)

    def test_offline_installer_checks_default_and_recorded_unit_paths(self):
        self.package()
        args = type("Local", (), {"download": False, "archive": str(self.archive)})()
        rd.install(args)
        selected = (rd.BASE / "current").resolve()
        binary = selected / rd.ARCH / "remote-dev"
        other = self.root / "other"
        other.mkdir()
        with patch.dict(os.environ, REMOTE_DEV_DIR=str(other)):
            name = rd.service_unit().name
        config = other / "service.json"
        missing = subprocess.CalledProcessError(1, "systemctl", stderr="Failed to connect to bus: No medium found")
        for root in (self.root / ".config", self.root / "earlier config"):
            unit = root / "systemd/user" / name
            unit.parent.mkdir(parents=True)
            unit.write_text("# managed by remote-dev\nExecStart=:" + json.dumps(str(binary)) +
                            ' "hub" "--dir" ' + json.dumps(str(other)) + '\n')
            if root != self.root / ".config":
                path = os.fsencode(unit)
                (rd.BASE / (".remote-dev-unit-" + hashlib.sha256(path).hexdigest())).write_bytes(path)
            config.write_text(json.dumps({"mode": "background", "listen": "off", "pending_disable": True}))
            with patch.object(rd.subprocess, "run", side_effect=missing), patch.object(rd, "select", return_value=None):
                self.assertIn("interrupted switch", rd.plan()["installation_blocker"])
                with self.assertRaisesRegex(ValueError, "interrupted switch"):
                    rd.install(args)
                config.write_text(json.dumps({"mode": "systemd", "listen": "off"}))
                journal = other / "service.pending.json"
                journal.write_text("{}")
                with self.assertRaisesRegex(ValueError, "interrupted user unit"), rd.unused_installation():
                    self.fail("permitted rollback while another user service was switching")
                self.assertEqual((rd.BASE / "current").resolve(), selected)
                journal.unlink()
                unit.unlink()
                self.assertIsNone(rd.installation_blocker())

    def test_interrupted_standalone_switch_to_managed_release(self):
        self.package()
        args = type("Local", (), {"download": False, "archive": str(self.archive)})()
        rd.install(args)
        other = self.root / "other Hub 100%"
        other.mkdir()
        with patch.dict(os.environ, REMOTE_DEV_DIR=str(other)):
            unit = rd.service_unit()
        unit.parent.mkdir(parents=True)
        unit.write_text('# managed by remote-dev\nExecStart=:"/opt/standalone" "hub" "--dir" ' +
                        json.dumps(str(other).replace("%", "%%")) + ' "--bin-dir" "/opt/release"\n')
        selection = rd.BASE / "current"
        old = selection.resolve()
        settings = {"mode": "background", "listen": "off", "pending_disable": True, "bin_dir": str(selection)}
        config = other / "service.json"
        config.write_text(json.dumps(settings))
        self.assertIn("interrupted switch", rd.plan()["installation_blocker"])
        with self.assertRaisesRegex(ValueError, "interrupted switch"):
            rd.install(args)
        with self.assertRaisesRegex(ValueError, "interrupted switch"), rd.unused_installation():
            self.fail("permitted rollback of a pending release")
        self.assertEqual(selection.resolve(), old)
        settings["bin_dir"] = str(self.root / "standalone")
        config.write_text(json.dumps(settings))
        self.assertIsNone(rd.installation_blocker())
        # Unit replacement journals the requested settings before either
        # the unit file or service.json points at the managed release.
        config.write_text(json.dumps({"mode": "systemd", "listen": "off", "bin_dir": "/opt/release"}))
        journal = other / "service.pending.json"
        journal.write_text(json.dumps({"Settings": {"bin_dir": str(selection)}}))
        self.assertIn("interrupted user unit", rd.plan()["installation_blocker"])
        with self.assertRaisesRegex(ValueError, "interrupted user unit"):
            rd.install(args)
        with self.assertRaisesRegex(ValueError, "interrupted user unit"), rd.unused_installation():
            self.fail("permitted rollback during unit replacement")
        self.assertEqual(selection.resolve(), old)
        journal.write_text(json.dumps({"Settings": {"bin_dir": "/opt/independent"}}))
        self.assertIsNone(rd.installation_blocker())

    def test_standalone_service_with_managed_release(self):
        self.package()
        rd.install(type("Local", (), {"download": False, "archive": str(self.archive)})())
        guard = rd.BASE / ".remote-dev-use"
        binary = self.root / "standalone"
        binary.touch()
        release = self.root / "release link 100%"
        release.symlink_to(rd.BASE / "current")
        unit = rd.service_unit()
        unit.parent.mkdir(parents=True)
        fields = {"Id": unit.name, "ActiveState": "activating", "SubState": "auto-restart",
                  "ExecStart": f"{{ path={binary} ; argv[]={binary} hub --bin-dir {release} --service-log ; }}"}
        for flag in ("--bin-dir ", "--bin-dir=", "-bin-dir ", "-bin-dir="):
            for suffix in (" --service-log", ""):
                command = f"{{ path={binary} ; argv[]={binary} hub {flag}{release}{suffix} ; }}"
                self.assertIn("pending restart", rd.loaded_service_blocker(guard, dict(fields, ExecStart=command)))
        repeated = f"{{ path={binary} ; argv[]={binary} hub --bin-dir /tmp -bin-dir={release} --service-log ; }}"
        self.assertIn("pending restart", rd.loaded_service_blocker(guard, dict(fields, ExecStart=repeated)))
        alias = self.root / "bin/remote-dev"
        alias.symlink_to(release / rd.ARCH / "remote-dev")
        command = f"{{ path={alias} ; argv[]={alias} hub ; }}"
        self.assertIn("pending restart", rd.loaded_service_blocker(guard, dict(fields, ExecStart=command)))
        alias.unlink()
        alias.symlink_to(binary)
        self.assertIsNone(rd.loaded_service_blocker(guard, dict(fields, ExecStart=command)))
        unit.write_text("# managed by remote-dev\nExecStart=:" + json.dumps(str(binary)) +
                        ' "hub" "--bin-dir" ' + json.dumps(str(release).replace("%", "%%")) + ' "--service-log"\n')
        with patch.object(rd, "unit_blocker", return_value="pending restart"):
            self.assertIn("pending restart", rd.shared_service_blocker(guard))
            release.unlink()
            release.mkdir()
            self.assertIsNone(rd.shared_service_blocker(guard))
            self.assertIsNone(rd.loaded_service_blocker(guard, fields))
            cached = (f"{{ path={binary} ; argv[]={binary} hub --bin-dir {release}"
                      " --service-log --ssh-config /tmp/ssh config ; ignore_errors=no ; pid=1234 ; }")
            self.assertIsNone(rd.loaded_service_blocker(guard, dict(fields, ExecStart=cached)))
        # The manager flattens the path and following flags. A real
        # independent prefix cannot establish that the full path is safe.
        for suffix in (" --service-log backup", " --service-log", " ; backup"):
            managed = Path(str(release) + suffix)
            managed.symlink_to(rd.BASE / "current")
            for log_flag in ("", " --service-log"):
                command = f"{{ path={binary} ; argv[]={binary} hub --bin-dir {managed}{log_flag} ; }}"
                self.assertIn("pending restart", rd.loaded_service_blocker(guard, dict(fields, ExecStart=command)))
            managed.unlink()

    def test_loaded_service_without_unit_file(self):
        base = self.root / "managed"
        base.mkdir()
        guard = base / ".remote-dev-use"
        guard.touch()
        binary = base / "remote-dev"
        binary.touch()
        unit = "remote-dev-hub-0123456789abcdef.service"
        header = f"Id={unit}\nFragmentPath={self.root}/{unit}\nActiveState=activating\nSubState=auto-restart\n"
        with patch.object(rd, "BASE", base), patch.dict(os.environ, XDG_CONFIG_HOME=str(self.root / "config")):
            response = subprocess.CompletedProcess([], 0, stdout=header)
            with patch.object(rd.subprocess, "run", return_value=response):
                with self.assertRaisesRegex(ValueError, "pending restart"), rd.unused_installation():
                    self.fail("unverified pending restart")
                response.stdout += f"ExecStart={{ path={binary} ; argv[]={binary} hub ; }}\n"
                self.assertIn("pending restart", rd.shared_service_blocker(guard))
                other = self.root / "remote-dev"
                other.touch()
                response.stdout = response.stdout.replace(str(binary), str(other))
                self.assertIsNone(rd.shared_service_blocker(guard))
                response.stdout += "\n" + header
                self.assertIn("pending restart", rd.shared_service_blocker(guard))
                response.stdout = header.replace("activating", "inactive").replace("auto-restart", "dead")
                self.assertIsNone(rd.shared_service_blocker(guard))

    def test_gateway_requires_object_build_capability(self):
        from unittest.mock import MagicMock
        rd.hub_dir().mkdir(mode=0o700)
        args = {"id": 3, "params": {"name": "list_hosts"}}
        for capability in (None, "selected", {}, {"value": "other"}, {"value": "selected"}):
            result = {"serverInfo": {"name": "remote-dev-gateway", "version": rd.VERSION},
                      "capabilities": {"experimental": {"remote-dev/sha256": capability}}}
            conn = MagicMock()
            cancelled = rd.threading.Event()
            with patch.object(rd, "selected_build", return_value="selected"), patch.object(
                    rd, "exchange", side_effect=[{"result": result}, {"id": 2}]) as exchange:
                if capability == {"value": "selected"}:
                    self.assertEqual(rd.forward(conn, b"proof", args, {}, cancelled, None)["id"], 3)
                    self.assertEqual(exchange.call_count, 2)
                else:
                    with self.assertRaisesRegex(ValueError, "different builds"):
                        rd.forward(conn, b"proof", args, {}, cancelled, None)
                    self.assertEqual(exchange.call_count, 1)

    def test_first_install_reports_manager_failure_without_writes(self):
        args = type("Download", (), {"download": True})
        base = self.root / "empty"
        with patch.object(rd, "BASE", base), patch.object(rd, "select", return_value=None), patch.object(
                rd, "download") as download:
            for failure in (subprocess.TimeoutExpired("systemctl", 10), PermissionError("manager")):
                with patch.object(rd.subprocess, "run", side_effect=failure):
                    self.assertIn("unverified", rd.plan()["installation_blocker"])
                    with self.assertRaisesRegex(ValueError, "unverified"):
                        rd.install(args)
                    download.assert_not_called()
                    self.assertFalse(base.exists())

    def test_new_hub_during_publication_and_rollback(self):
        import fcntl
        self.package()
        args = type("Local", (), {"download": False, "archive": str(self.archive),
                                  "listen": "off", "ssh_config": None})()
        base = self.root / "managed"
        with patch.object(rd, "BASE", base), patch.dict(os.environ, self.env):
            rd.install(args)
            prior = (base / "current").resolve()
            for stage in ("publish", "rollback"):
                hub = rd.hub_dir()
                locks = []
                def inspect(guard):
                    # After preflight, create the Hub while the installer is
                    # querying the manager inside the final installation lock.
                    if (stage == "publish" and checks.call_count == 2 or
                            stage == "rollback" and checks.call_count == 3):
                        hub.mkdir(mode=0o700)
                        fd = os.open(hub, os.O_RDONLY)
                        locks.append(fd)
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    with patch.object(rd, "shared_service_blocker", side_effect=inspect) as checks:
                        if stage == "publish":
                            with self.assertRaisesRegex(ValueError, "stop the Hub"):
                                rd.install(args)
                            self.assertEqual((base / "current").resolve(), prior)
                        else:
                            with patch.object(rd, "managed_run", side_effect=subprocess.CalledProcessError(1, "init")):
                                with self.assertRaises(subprocess.CalledProcessError):
                                    rd.activate(args)
                            self.assertNotEqual((base / "current").resolve(), prior)
                        self.assertTrue(locks)
                finally:
                    for fd in locks:
                        os.close(fd)
                    (hub / "service.lock").unlink(missing_ok=True)
                    if hub.exists():
                        hub.rmdir()

    def test_install_preflight_checks_existing_guard_before_download(self):
        import fcntl
        base = self.root / "managed"
        args = type("Download", (), {"download": True})
        with patch.object(rd, "BASE", base), patch.object(rd, "select", return_value=None):
            self.assertNotIn("installation_blocker", rd.plan())
            self.assertFalse(base.exists())
            base.mkdir()
            with (base / ".remote-dev-use").open("w") as guard, patch.object(rd, "download") as download:
                fcntl.flock(guard, fcntl.LOCK_SH)
                self.assertIn("in use", rd.plan()["installation_blocker"])
                with self.assertRaisesRegex(ValueError, "in use"):
                    rd.install(args)
                download.assert_not_called()

    def test_missing_bus_with_systemd_hint(self):
        hint = " (consider using --machine=<user>@.host --user to connect to bus of other user)"
        missing = "$DBUS_SESSION_BUS_ADDRESS and $XDG_RUNTIME_DIR not defined"
        for prefix in ("Failed to connect to bus: ", "Failed to set bus address: "):
            for suffix in ("", hint):
                for reason in (missing, "Operation not permitted"):
                    failure = subprocess.CalledProcessError(1, "systemctl", stderr=prefix + reason + suffix + "\n")
                    with patch.object(rd.subprocess, "run", side_effect=failure):
                        self.assertEqual("installation_blocker" in rd.plan(), reason != missing)
        self.assertFalse(rd.BASE.exists())

    def test_unverified_manager_enumeration_blocks_install_and_rollback(self):
        base = self.root / "managed"
        base.mkdir()
        (base / ".remote-dev-use").touch()
        with patch.object(rd, "BASE", base), patch.object(rd, "select", return_value=None), patch.dict(
                os.environ, XDG_CONFIG_HOME=str(self.root / "other")):
            for failure in (subprocess.TimeoutExpired("systemctl", 10),
                            subprocess.CalledProcessError(1, "systemctl", stderr="query failed"),
                            PermissionError("denied")):
                with patch.object(rd.subprocess, "run", side_effect=failure):
                    self.assertIn("unverified", rd.plan()["installation_blocker"])
                    with self.assertRaisesRegex(ValueError, "unverified"), rd.unused_installation():
                        self.fail("unverified publication")
            missing = subprocess.CalledProcessError(1, "systemctl", stderr="Failed to connect to bus: No medium found")
            for error in (missing, FileNotFoundError()):
                with patch.object(rd.subprocess, "run", side_effect=error):
                    self.assertNotIn("installation_blocker", rd.plan())
                    with rd.unused_installation():
                        pass

    def test_interrupted_init_restores_prior_cli(self):
        self.check_interrupted_activation("init")

    def test_interrupted_activation_keeps_lock_through_cleanup(self):
        self.check_interrupted_activation("start")

    def check_interrupted_activation(self, stage):
        import signal
        import time
        executable = r"""#!/usr/bin/env python3
import fcntl, os, signal, sys, time
from pathlib import Path
home = Path.home()
if sys.argv[1] == "version":
    print("VERSION")
elif sys.argv[1] == "STAGE":
    def cleanup(sig, frame):
        time.sleep(0.45)
        fd = os.open(home / ".local/share/remote-dev", os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            (home / "cleaned").touch()
        sys.exit(1)
    signal.signal(signal.SIGINT, cleanup)
    (home / "started").touch()
    time.sleep(5)
elif sys.argv[1] == "init":
    (home / ".remote-dev-hub").mkdir(mode=0o700)
"""
        self.package()
        link = Path(self.cli("install", "--archive", self.archive).stdout.strip())
        prior = link.resolve()
        self.package(executable=executable.replace("VERSION", rd.VERSION).replace("STAGE", stage).encode())
        with subprocess.Popen([sys.executable, str(PLUGIN / "scripts/remote_dev.py"),
                               "activate", "--confirm", "--archive", str(self.archive)],
                              env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              start_new_session=True) as proc:
            try:
                deadline = time.monotonic() + 5
                while not (self.root / "started").exists():
                    self.assertIsNone(proc.poll())
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.01)
                os.killpg(proc.pid, signal.SIGINT)
                _, errors = proc.communicate(timeout=5)
                self.assertNotEqual(proc.returncode, 0)
                self.assertTrue((self.root / "cleaned").exists(), errors)
                self.assertEqual(link.resolve(), prior)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()

    def test_activation_requires_confirmation_and_stopped_hub(self):
        import fcntl
        self.package()
        cmd = ["activate", "--archive", str(self.archive)]
        self.assertNotEqual(self.cli(*cmd).returncode, 0)
        hub = self.root / ".remote-dev-hub"
        hub.mkdir(mode=0o700)
        fd = os.open(hub, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.assertIn("stop the Hub", self.cli(*cmd, "--confirm").stderr)
        finally:
            os.close(fd)
        self.assertFalse((self.root / ".local/share/remote-dev/current").exists())

    def test_activation_failure_restores_previous_selection(self):
        self.package()
        link = Path(self.cli("install", "--archive", self.archive).stdout.strip())
        previous = link.resolve()
        # The stub fails init, before service submission.
        initial = previous.read_text()
        def fail_init(*args):
            if args[1] == "init":
                raise subprocess.CalledProcessError(1, "init")
        with patch.object(rd, "managed_run", side_effect=fail_init), patch.object(
                rd, "BASE", self.root / ".local/share/remote-dev"), patch.dict(os.environ, self.env, clear=True):
            args = type("Local", (), {"download": False, "archive": str(self.archive)})
            with self.assertRaises(subprocess.CalledProcessError):
                rd.activate(args)
            self.assertEqual(previous, link.resolve())
            self.assertEqual(previous.read_text(), initial)
        # Test an unconfirmed start separately with an existing Hub.
        (self.root / ".remote-dev-hub").mkdir(mode=0o700)
        result = self.cli("activate", "--confirm", "--archive", self.archive)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Startup unconfirmed", result.stderr)
        self.assertNotEqual(previous, link.resolve())

    def test_activation_refuses_rollback_at_missing_or_redirected_hub(self):
        self.package()
        args = type("Local", (), {"download": False, "archive": str(self.archive)})()
        rd.install(args)
        for existing in (True, False):
            current = rd.BASE / "current"
            previous = current.resolve()
            parent = self.root / str(existing)
            parent.mkdir()
            hub = parent / "hub"
            if existing:
                hub.mkdir(mode=0o700)

            def move(_, command, *argv, **kwargs):
                self.assertEqual(command, "start" if existing else "init")
                parent.rename(self.root / ("moved-" + str(existing)))
                parent.mkdir()
                raise subprocess.CalledProcessError(1, command)

            with patch.dict(os.environ, REMOTE_DEV_DIR=str(hub)), patch.object(rd, "managed_run", side_effect=move):
                with self.assertRaises(subprocess.CalledProcessError):
                    rd.activate(args)
            self.assertNotEqual(previous, current.resolve())
            self.assertFalse(hub.exists())

    def test_activation_restores_selection_on_spawn_failure(self):
        self.package()
        args = type("Local", (), {"download": False, "archive": str(self.archive)})()
        rd.hub_dir().mkdir(mode=0o700)
        rd.install(args)
        previous = rd.select().resolve()
        spawn = subprocess.Popen

        def fail_start(command, **kwargs):
            if command[1] == "start":
                raise OSError("process limit")
            return spawn(command, **kwargs)

        with patch.object(subprocess, "Popen", side_effect=fail_start):
            with self.assertRaisesRegex(OSError, "process limit"):
                rd.activate(args)
        self.assertEqual(previous, rd.select().resolve())
        with patch.object(rd, "managed_run", side_effect=OSError("after launch")):
            with self.assertRaisesRegex(OSError, "after launch"):
                rd.activate(args)
        self.assertNotEqual(previous, rd.select().resolve())

    def test_activation_restores_selection_on_publication_error(self):
        self.package()
        args = type("Local", (), {"download": False, "archive": str(self.archive)})()
        rd.hub_dir().mkdir(mode=0o700)
        rd.install(args)
        previous = rd.select().resolve()
        cleanup = tempfile.TemporaryDirectory.cleanup

        def fail_cleanup(stage):
            cleanup(stage)
            if rd.select().resolve() != previous:
                raise OSError("cleanup failed")

        for fault in (patch.object(sys.stdout, "write", side_effect=BrokenPipeError()),
                      patch.object(tempfile.TemporaryDirectory, "cleanup", fail_cleanup)):
            with self.subTest(fault=fault), fault, patch.object(rd, "managed_run") as run:
                with self.assertRaises(OSError):
                    rd.activate(args)
                run.assert_not_called()
                self.assertEqual(previous, rd.select().resolve())

    def test_offline_worker_is_not_upgraded(self):
        with patch.object(rd, "checked_build", return_value=(self.root, "approved")), patch.object(
                rd, "plan", return_value={"same_build": True, "devices": [{"host": "edge", "id": "old", "route": "reverse-mtls",
                                                      "online": False, "state": "registered"}]}), patch.object(
                rd, "managed_run") as run:
            rd.upgrade_workers(["edge=old"])
            run.assert_not_called()
            with self.assertRaises(ValueError):
                rd.upgrade_workers(["unknown"])

    def test_plan_incompatible_hub(self):
        hub = rd.hub_dir()
        hub.mkdir(mode=0o700)
        with socket.socket(socket.AF_UNIX) as sock, patch.object(
                rd, "select", return_value=self.root / "remote-dev"), patch.object(
                rd, "version", return_value=rd.VERSION), patch.object(
                rd, "hub_running", return_value=True), patch.object(
                rd, "managed_run", side_effect=subprocess.CalledProcessError(1, "list")):
            sock.bind(str(hub / "admin.sock"))
            report = rd.plan()
        self.assertEqual(report["installed"], rd.VERSION)
        self.assertEqual(report["hub"], "running")
        self.assertIsNone(report["devices"])
        self.assertIsNone(report["sessions"])
        self.assertIn("original", report["inventory_hint"])

    def test_plan_missing_managed_selection(self):
        self.env["REMOTE_DEV_BIN"] = str(self.root / ".local/share/remote-dev/current" / rd.ARCH / "remote-dev")
        result = self.cli("plan")
        self.assertEqual(result.returncode, 0, result.stderr)
        plan = json.loads(result.stdout)
        self.assertIsNone(plan["installed"])
        self.assertIn("unavailable", plan["hint"])
        self.assertEqual(plan["hub"], "not running")

    def test_build_cache_follows_binary_revision(self):
        binary = self.root / "local"
        binary.write_bytes(b"build-a")
        binary.chmod(0o700)
        with patch.object(rd, "select", return_value=binary), patch.object(
                Path, "is_socket", return_value=True), patch.object(
                rd, "version", return_value=rd.VERSION) as probe, patch.object(
                rd, "digest", wraps=rd.digest) as hashed:
            expected = rd.selected_build()
            for _ in range(128):
                self.assertEqual(rd.selected_build(rd.CLIProbes()), expected)
            self.assertEqual((probe.call_count, hashed.call_count), (1, 1))
            changed = self.root / "changed"
            changed.write_bytes(b"build-b")
            changed.chmod(0o700)
            changed.replace(binary)
            self.assertNotEqual(rd.selected_build(), expected)
            self.assertEqual((probe.call_count, hashed.call_count), (2, 2))

    def test_unit_replacement_changes_service_revision(self):
        config = self.root / "config"
        with patch.dict(os.environ, XDG_CONFIG_HOME=str(config)):
            suffix = hashlib.sha256(os.fsencode(rd.hub_dir().resolve())).hexdigest()[:16]
            unit = config / "systemd/user" / f"remote-dev-hub-{suffix}.service"
            unit.parent.mkdir(parents=True)
            unit.write_text("original")
            previous = rd.service_revision()
            new = self.root / "new"
            new.write_text("replacement")
            new.replace(unit)
            self.assertNotEqual(previous, rd.service_revision())

    def test_plan_ignores_stale_socket(self):
        hub = self.root / "hub"
        hub.mkdir(mode=0o700)
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(hub / "admin.sock"))
        self.env["REMOTE_DEV_DIR"] = str(hub)
        out = self.cli("plan")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout)["hub"], "not running")

    def test_concurrent_start_interrupts_publication(self):
        import fcntl
        self.package()
        hub = self.root / "hub"
        hub.mkdir(mode=0o700)
        fd = os.open(hub, os.O_RDONLY)

        def start_during_verification(_):
            fcntl.flock(fd, fcntl.LOCK_EX)
            return rd.VERSION

        try:
            with patch.object(rd, "BASE", self.root / "managed"), patch.object(
                    rd, "version", side_effect=start_during_verification):
                rd.require_stopped()
                with self.assertRaisesRegex(ValueError, "stop the Hub"):
                    rd.install(type("Local", (), {"download": False, "archive": str(self.archive)})())
                self.assertFalse((rd.BASE / "current").is_symlink())
        finally:
            os.close(fd)

    def test_upgrade_keeps_confirmed_identity_before_refresh(self):
        replacement = {"host": "edge", "id": "new", "route": "reverse-mtls", "online": True, "state": "registered"}
        with patch.object(rd, "checked_build", return_value=(self.root, "approved")), patch.object(
                rd, "plan", return_value={"same_build": True, "devices": [replacement]}), patch.object(rd, "managed_run") as run:
            for args in (["edge"], ["edge=old"], ["edge=new", "edge=old"]):
                with self.assertRaisesRegex(ValueError, "approved HOST=ID"):
                    rd.upgrade_workers(args)
            run.assert_not_called()

    def test_upgrade_pins_hub_build(self):
        device = {"id": "same", "host": "edge", "route": "reverse-mtls", "online": True, "state": "registered"}
        state = {"same_build": False, "devices": [device]}
        with patch.object(rd, "checked_build", return_value=(self.root, "approved")), patch.object(
                rd, "plan", return_value=state), patch.object(rd, "managed_run") as run:
            with self.assertRaisesRegex(ValueError, "review a new plan"):
                rd.upgrade_workers(["edge=same"])
            run.assert_not_called()
            state["same_build"] = True
            run.return_value = json.dumps({"sha256": "other", "version": rd.VERSION})
            with self.assertRaisesRegex(ValueError, "Hub build changed"):
                rd.upgrade_workers(["edge=same"])
            run.assert_called_once_with(self.root, "status")

    def test_batch_fixes_other_architecture_before_first_upgrade(self):
        other = "arm64" if rd.ARCH == "amd64" else "amd64"
        (self.root / "VERSION").write_text(rd.VERSION)
        for arch in (rd.ARCH, other):
            (self.root / arch).mkdir()
            (self.root / arch / "remote-dev").write_text("original")
        approved = rd.digest(self.root / rd.ARCH / "remote-dev")
        devices = [dict(host=host, id=host, online=True, state="registered", route="reverse-mtls",
                        arch=other, version=rd.VERSION, build_sha256=approved) for host in ("a", "b")]
        deployed = []

        def command(binary, *args, **kwargs):
            if args[0] == "status":
                return json.dumps(dict(version=rd.VERSION, bin_dir=str(self.root), sha256=approved))
            if args[1] == "upgrade":
                self.assertIsNone(kwargs["timeout"])
                deployed.append(args[2])
                (self.root / other / "remote-dev").write_text("changed")
                return ""
            return json.dumps(next(d for d in devices if d["host"] == args[2]))

        with patch.object(rd, "checked_build", return_value=(self.root, approved)), patch.object(
                rd, "plan", return_value={"devices": devices, "same_build": True}), patch.object(
                rd, "managed_run", side_effect=command):
            with self.assertRaisesRegex(ValueError, "release changed"):
                rd.upgrade_workers(["a=a", "b=b"])
        self.assertEqual(deployed, ["a"])

    def test_release_file_bounds(self):
        fifo = self.root / "invalid"
        os.mkfifo(fifo)
        with self.assertRaisesRegex(ValueError, "regular"):
            rd.digest(fifo, rd.MAX)
        label = self.root / "VERSION"
        label.write_bytes(b"v" * 65537)
        with self.assertRaisesRegex(ValueError, "size"):
            list(rd.release_blocks(label, 65536))
        # A valid initial stat alone cannot guard against a changed path.
        with patch.object(Path, "stat", return_value=label.stat()):
            with self.assertRaisesRegex(ValueError, "type"):
                rd.digest(fifo, rd.MAX)

    def test_first_activation_checks_parent(self):
        self.package()
        original = self.root / "first"
        other = self.root / "other"
        for parent in (original, other):
            parent.mkdir()
        alias = self.root / "alias"
        alias.symlink_to(original)

        def redirect(_):
            alias.unlink()
            alias.symlink_to(other)
            return rd.VERSION

        with patch.dict(os.environ, REMOTE_DEV_DIR=str(alias / "hub")), patch.object(
                rd, "version", side_effect=redirect), patch.object(rd, "managed_run") as run:
            with self.assertRaisesRegex(ValueError, "Hub directory changed"):
                rd.activate(type("Local", (), {"download": False, "archive": str(self.archive)})())
            run.assert_not_called()
        self.assertFalse((rd.BASE / "current").is_symlink())
        self.assertFalse((other / "hub").exists())

    def test_first_activation_keeps_parent_after_init(self):
        self.package()
        original = self.root / "original"
        original.mkdir()
        other = self.root / "other"
        (other / "hub").mkdir(mode=0o700, parents=True)
        alias = self.root / "alias"
        alias.symlink_to(original)

        def initialize(_, action, *args, **kwargs):
            self.assertEqual(action, "init")
            rd.hub_dir().mkdir(mode=0o700)
            alias.unlink()
            alias.symlink_to(other)

        with patch.dict(os.environ, REMOTE_DEV_DIR=str(alias / "hub")), patch.object(
                rd, "managed_run", side_effect=initialize) as run:
            with self.assertRaisesRegex(ValueError, "changed during initialization"):
                rd.activate(type("Local", (), {"download": False, "archive": str(self.archive)})())
            self.assertEqual(run.call_count, 1)
        self.assertEqual(list((other / "hub").iterdir()), [])

    def test_activation_checks_legacy_hub_identity(self):
        self.package()
        link = Path(self.cli("install", "--archive", self.archive).stdout.strip())
        previous = link.resolve()
        hub = rd.hub_dir()
        hub.mkdir(mode=0o700)
        (hub / "devices.json").write_text("{}")
        moved = self.root / "previous-hub"
        for replace in (False, True):
            def change(_):
                hub.rename(moved)
                if replace:
                    hub.mkdir(mode=0o700)
                return rd.VERSION

            with patch.object(rd, "version", side_effect=change), patch.object(rd, "managed_run") as run:
                with self.assertRaisesRegex(ValueError, "Hub directory changed"):
                    rd.activate(type("Local", (), {"download": False, "archive": str(self.archive)})())
                run.assert_not_called()
            self.assertEqual(link.resolve(), previous)
            if replace:
                self.assertEqual(list(hub.iterdir()), [])
                hub.rmdir()
            self.assertFalse(hub.exists())
            moved.rename(hub)

    def test_activation_pins_deleted_hub_or_parent(self):
        self.package()
        args = type("Local", (), {"download": False, "archive": str(self.archive)})()
        for existing in (True, False):
            hub = self.root / str(existing) / "hub"
            directory = hub if existing else hub.parent
            directory.mkdir(mode=0o700, parents=True)
            original = directory.stat()

            def pinned():
                for fd in Path("/proc/self/fd").iterdir():
                    try:
                        if os.path.samestat(fd.stat(), original):
                            return True
                    except FileNotFoundError:
                        continue
                return False

            def replace(_):
                directory.rmdir()
                self.assertTrue(pinned(), "deleted directory can be recycled during activation")
                directory.mkdir(mode=0o700)
                return rd.VERSION

            with patch.dict(os.environ, REMOTE_DEV_DIR=str(hub)), patch.object(
                    rd, "version", side_effect=replace), patch.object(rd, "managed_run") as run:
                with self.assertRaisesRegex(ValueError, "Hub directory changed"):
                    rd.activate(args)
                run.assert_not_called()
            self.assertFalse(pinned(), "descriptor leaked on failure")
            self.assertFalse((rd.BASE / "current").is_symlink())
            self.assertEqual(list(directory.iterdir()), [])

    def test_activation_rejects_mode_change_before_switch(self):
        self.package()
        link = Path(self.cli("install", "--archive", self.archive).stdout.strip())
        previous = link.resolve()
        rd.hub_dir().mkdir(mode=0o700)
        config = rd.hub_dir() / "service.json"
        config.write_text('{"listen":"off","mode":"background"}')

        def change(_):
            config.write_text('{"listen":"off","mode":"systemd"}')
            return rd.VERSION

        with patch.object(rd, "version", side_effect=change), patch.object(
                rd, "manager_blocker", return_value=None), patch.object(rd, "managed_run") as run:
            with self.assertRaisesRegex(ValueError, "configuration changed"):
                rd.activate(type("Local", (), {"download": False, "archive": str(self.archive), "listen": "off"})())
            run.assert_not_called()
        self.assertEqual(link.resolve(), previous)

    def test_activation_pins_settings_through_start(self):
        rd.hub_dir().mkdir(mode=0o700)
        config = rd.hub_dir() / "service.json"

        def publish(*args, **kwargs):
            config.write_text('{"listen":"off","mode":"systemd","ssh_config":"/changed"}')

        for saved in (None, "/original"):
            settings = {"listen": "off", "mode": "background"}
            if saved:
                settings["ssh_config"] = saved
            config.write_text(json.dumps(settings))
            with patch.object(rd, "install", side_effect=publish), patch.object(rd, "check"), patch.object(
                    rd, "select", return_value=self.root / "amd64/remote-dev"), patch.object(rd, "managed_run") as run:
                rd.activate(type("Local", (), {"listen": "off", "ssh_config": None})())
            args = run.call_args.args
            self.assertEqual(args[args.index("--mode") + 1], "background")
            if saved:
                self.assertEqual(args[args.index("--ssh-config") + 1], saved)
                self.assertNotIn("--reset-ssh-config", args)
            else:
                self.assertIn("--reset-ssh-config", args)
                self.assertNotIn("--ssh-config", args)

    def test_implicit_listener_rechecked_under_lock(self):
        self.package()
        hub = rd.hub_dir()
        hub.mkdir(mode=0o700)

        def change(_):
            (hub / "service.json").write_text(json.dumps({"listen": "127.0.0.1:9443"}))
            return rd.VERSION

        with patch.object(rd, "BASE", self.root / "managed"), patch.object(rd, "version", side_effect=change):
            with self.assertRaisesRegex(ValueError, "Listener changed"):
                rd.activate(type("Local", (), {"download": False, "archive": str(self.archive), "listen": None})())
            self.assertFalse((rd.BASE / "current").is_symlink())

    def test_blocked_response_keeps_admission_slot(self):
        import threading
        bridge = rd.Bridge()
        entered, release = threading.Event(), threading.Event()

        def send(_, cancelled=None):
            entered.set()
            release.wait(5)

        request = {"id": 11, "method": "tools/call", "params": {"name": "remote_dev_setup", "arguments": {}}}
        cancelled = threading.Event()
        bridge.pending[11] = (None, cancelled)
        with patch.object(bridge, "send", side_effect=send), patch.object(bridge, "setup", return_value={}):
            thread = threading.Thread(target=bridge.invoke, args=(request, {}, None, None, cancelled))
            thread.start()
            try:
                self.assertTrue(entered.wait(2))
                self.assertIn(11, bridge.pending)
                self.assertIn("error", bridge.handle(json.dumps(request)))
            finally:
                release.set()
                thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertFalse(bridge.pending)

    def test_cancellation_while_protocol_output_is_blocked(self):
        import threading
        from unittest.mock import MagicMock
        bridge = rd.Bridge()
        entered, release, cancelled = threading.Event(), threading.Event(), threading.Event()
        conn = MagicMock()
        bridge.pending[7] = (conn, cancelled)

        def send(_):
            entered.set()
            release.wait(5)

        def lines():
            yield '{"id":2,"method":"tools/list"}'
            self.assertTrue(entered.wait(2))
            yield '{"method":"notifications/cancelled","params":{"requestId":7}}'
            try:
                self.assertTrue(cancelled.is_set())
                self.assertFalse(release.is_set())
            finally:
                release.set()

        with patch.object(rd, "input_frames", return_value=lines()), patch.object(bridge, "send", side_effect=send):
            bridge.run()
        self.assertTrue(conn.shutdown.called)

    def test_cancel_before_writing_to_full_pipe(self):
        import threading
        ready = rd.poll()
        waiting, cancelled = threading.Event(), threading.Event()

        class WatchedPoll:
            register = ready.register

            def poll(self, timeout=None):
                waiting.set()
                return ready.poll(timeout)

        bridge = rd.Bridge()
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, "rb", buffering=0) as reader, os.fdopen(write_fd, "wb", buffering=0) as writer:
            os.set_blocking(write_fd, False)
            with self.assertRaises(BlockingIOError):
                while True:
                    os.write(write_fd, b"x" * rd.PIPE_BUF)
            os.set_blocking(write_fd, True)
            with patch.object(rd, "poll", WatchedPoll), patch.object(sys, "stdout", writer):
                task = threading.Thread(target=bridge.send, args=({"id": 1}, cancelled), daemon=True)
                task.start()
                self.assertTrue(waiting.wait(2))
                cancelled.set()
                task.join(2)
                self.assertFalse(task.is_alive())
            writer.close()
            self.assertEqual(reader.read().strip(b"x"), b"")

    def test_eof_finishes_started_remote_reply(self):
        import time
        # Only replace the remote dispatch. Drive the bridge through
        # actual pipes, closing input with a large reply mid-frame.
        program = """
import sys
sys.path.insert(0, sys.argv[1])
import remote_dev as rd
bridge = rd.Bridge()
bridge.dialogs["test"] = b"x" * 32
def dispatch(request, args, secret, conn, cancelled):
    conn.close()
    return {"id": request["id"], "result": "r" * 262144}
bridge.dispatch = dispatch
bridge.run()
"""
        command = [sys.executable, "-B", "-c", program, str(PLUGIN / "scripts")]
        with subprocess.Popen(command, env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as proc:
            try:
                proc.stdin.write(rd.encode({"id": 3, "method": "tools/call", "params": {
                    "name": "list_hosts", "arguments": {"conversation": "test"}}}))
                proc.stdin.flush()
                ready = rd.poll()
                ready.register(proc.stdout, rd.POLLIN)
                self.assertTrue(ready.poll(3000))
                first = os.read(proc.stdout.fileno(), 1)
                proc.stdin.close()
                proc.stdin = None
                time.sleep(0.1)
                rest, errors = proc.communicate(timeout=5)
                self.assertEqual(proc.returncode, 0, errors)
                self.assertEqual(first + rest, rd.encode({"id": 3, "result": "r" * 262144}))
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()

    def test_cancel_at_response_lock(self):
        import threading
        bridge = rd.Bridge()
        entered, cancelled = threading.Event(), threading.Event()
        encode = rd.encode

        def ready(message):
            entered.set()
            return encode(message)

        with patch.object(rd, "encode", side_effect=ready), patch.object(rd.os, "write") as write:
            with bridge.output:
                thread = threading.Thread(target=bridge.send, args=({"id": 1}, cancelled))
                thread.start()
                self.assertTrue(entered.wait(2))
                cancelled.set()
            thread.join(3)
            self.assertFalse(thread.is_alive())
            write.assert_not_called()

    def test_cancel_after_partial_output(self):
        import threading
        bridge = rd.Bridge()
        frame = {"id": 2, "result": "data"}
        output = bytearray()
        cancelled = threading.Event()

        def write(_, data):
            if not output:
                data = data[:1]
                cancelled.set()
            output.extend(data)
            return len(data)

        with patch.object(rd.os, "write", side_effect=write):
            bridge.send(frame, cancelled)
        self.assertEqual(output, rd.encode(frame))

    def test_hub_parent_symlink_ambiguity(self):
        hub = rd.hub_dir()
        hub.mkdir(mode=0o700)
        elsewhere = self.root / "elsewhere"
        (elsewhere / "child").mkdir(parents=True)
        (elsewhere / "hub").mkdir(mode=0o700)
        alias = self.root / "alias"
        alias.symlink_to(elsewhere / "child")
        with patch.dict(os.environ, REMOTE_DEV_DIR=str(alias / ".." / "hub")):
            with self.assertRaisesRegex(ValueError, "unambiguous"):
                rd.hub_socket_dir()

    def test_activation_failure_restores_path_selection(self):
        self.package()
        binary = self.root / "bin/remote-dev"
        binary.write_text("#!/bin/sh\nexit 0\n")
        binary.chmod(0o700)
        base = self.root / ".local/share/remote-dev"
        args = type("Local", (), {"download": False, "archive": str(self.archive),
                                  "listen": "off", "ssh_config": None})()
        with patch.object(rd, "BASE", base), patch.dict(os.environ, self.env):
            for stage in ("init", "start"):
                self.assertEqual(rd.select(), binary)
                if stage == "start":
                    rd.hub_dir().mkdir(mode=0o700)
                failure = subprocess.CalledProcessError(1, stage)
                with patch.object(rd, "managed_run", side_effect=failure) as run:
                    with self.assertRaises(subprocess.CalledProcessError):
                        rd.activate(args)
                self.assertEqual(run.call_args.args[1], stage)
                self.assertFalse((base / "current").is_symlink())
                self.assertEqual(rd.select(), binary)

    def test_cancel_setup_reaps_only_its_probes(self):
        import time
        bridge = rd.Bridge()
        binary = self.root / "slow-cli"
        marker = self.root / "probes"
        binary.write_text('#!/bin/sh\necho $$ >> "$MARKER"\nexec /bin/sleep 20\n')
        binary.chmod(0o700)

        def begin(ident):
            return bridge.handle(json.dumps({"method": "tools/call", "id": ident, "params": {
                "name": "remote_dev_setup", "arguments": {"action": "begin"}}}))

        def cancel(ident):
            bridge.handle(json.dumps({"method": "notifications/cancelled", "params": {"requestId": ident}}))

        with patch.dict(os.environ, REMOTE_DEV_BIN=str(binary), MARKER=str(marker)), patch.object(
                bridge, "send", return_value=True) as send:
            try:
                for ident in range(16):
                    self.assertIsNone(begin(ident))
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    if marker.exists() and len(marker.read_text().splitlines()) == 16:
                        break
                    time.sleep(0.01)
                pids = [int(line) for line in marker.read_text().splitlines()]
                self.assertEqual(len(pids), 16)
                for ident in range(15):
                    cancel(ident)
                with bridge.completed:
                    self.assertTrue(bridge.completed.wait_for(lambda: len(bridge.pending) == 1, 2))
                    self.assertIn(15, bridge.pending)
                    self.assertEqual(len(bridge.dialogs), 1)
                cancel(15)
                with bridge.completed:
                    self.assertTrue(bridge.completed.wait_for(lambda: not bridge.pending, 2))
                    self.assertFalse(bridge.dialogs)
                send.assert_not_called()
                for pid in pids:
                    with self.assertRaises(ProcessLookupError):
                        os.kill(pid, 0)
                with patch.object(rd, "check"):
                    self.assertIsNone(begin(16))
                    with bridge.completed:
                        self.assertTrue(bridge.completed.wait_for(lambda: not bridge.pending, 2))
                        self.assertEqual(len(bridge.dialogs), 1)
                send.assert_called_once()
            finally:
                for ident in range(17):
                    cancel(ident)

    @staticmethod
    def gateway_handshake():
        return {"result": {"serverInfo": {"name": "remote-dev-gateway", "version": rd.VERSION},
                           "capabilities": {"experimental": {"remote-dev/sha256": {"value": "selected"}}}}}

    def test_cancel_tool_during_version_probe(self):
        import time
        from unittest.mock import MagicMock
        bridge = rd.Bridge()
        bridge.dialogs["known"] = b"x" * 32
        binary = self.root / "probe-cli"
        marker = self.root / "probe-pid"
        binary.write_text('#!/bin/sh\necho $$ > "$MARKER"\nexec /bin/sleep 20\n')
        binary.chmod(0o700)
        rd.hub_dir().mkdir(mode=0o700)
        conn = MagicMock()
        conn.__enter__.return_value = conn
        handshake = self.gateway_handshake()
        with patch.dict(os.environ, REMOTE_DEV_BIN=str(binary), MARKER=str(marker)), patch.object(
                Path, "is_socket", return_value=True), patch.object(rd, "exchange", return_value=handshake) as sent, patch.object(
                rd.socket, "socket", return_value=conn), patch.object(bridge, "send") as reply:
            try:
                bridge.handle(json.dumps({"method": "tools/call", "id": 1, "params": {
                    "name": "list_hosts", "arguments": {"conversation": "known"}}}))
                deadline = time.monotonic() + 3
                while (not marker.exists() or not marker.stat().st_size) and time.monotonic() < deadline:
                    time.sleep(0.01)
                pid = int(marker.read_text())
            finally:
                bridge.handle('{"method":"notifications/cancelled","params":{"requestId":1}}')
            with bridge.completed:
                self.assertTrue(bridge.completed.wait_for(lambda: not bridge.pending, 2))
                self.assertIn("known", bridge.dialogs)
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)
            sent.assert_called_once()
            reply.assert_not_called()

    def test_cancel_begin_waiting_to_send(self):
        import threading
        bridge = rd.Bridge()
        ready = threading.Event()
        with patch.object(rd, "check", side_effect=lambda _: ready.set()), bridge.output:
            bridge.handle(json.dumps({"method": "tools/call", "id": 1, "params": {
                "name": "remote_dev_setup", "arguments": {"action": "begin"}}}))
            self.assertTrue(ready.wait(2))
            bridge.handle('{"method":"notifications/cancelled","params":{"requestId":1}}')
            with bridge.completed:
                self.assertTrue(bridge.completed.wait_for(lambda: not bridge.pending, 2))
                self.assertFalse(bridge.dialogs)

    def test_activation_preserves_failure(self):
        rd.hub_dir().mkdir(mode=0o700)
        current = self.root / "current"
        current.symlink_to("previous")
        args = type("Local", (), {"listen": "off", "ssh_config": None})()
        def publish(*args, expected_activation, **kwargs):
            expected_activation.target = "candidate"
            current.unlink()
            current.symlink_to(expected_activation.target)

        for command in ("status", "start"):
            failure = subprocess.CalledProcessError(1, command)
            with patch.object(rd, "BASE", self.root), patch.object(rd, "install", side_effect=publish), patch.object(
                    rd, "select", return_value=self.root / "amd64/remote-dev"), patch.object(
                    rd, "managed_run", side_effect=failure if command == "start" else None), patch.object(
                    rd, "check", side_effect=failure), patch.object(
                    rd, "stopped_hub", side_effect=ValueError("busy")) as rollback, patch.object(
                    sys, "stderr", new_callable=io.StringIO) as stderr:
                with self.assertRaises(subprocess.CalledProcessError) as caught:
                    rd.activate(args)
                self.assertIs(caught.exception, failure)
                self.assertEqual(rollback.call_count, int(command == "start"))
                self.assertIn("Startup unconfirmed", stderr.getvalue())

    def test_activation_respects_revision_at_publication(self):
        self.package()
        link = Path(self.cli("install", "--archive", self.archive).stdout.strip())
        previous = link.resolve()
        install = rd.install
        rd.hub_dir().mkdir(mode=0o700)

        def publish(*args, **kwargs):
            revision = install(*args, **kwargs)
            (rd.hub_dir() / "service.json").write_text('{"listen":"off"}')
            return revision

        with patch.object(rd, "install", side_effect=publish), patch.object(
                rd, "BASE", self.root / ".local/share/remote-dev"), patch.object(
                rd, "managed_run", side_effect=subprocess.CalledProcessError(1, "start")):
            args = type("Local", (), {"download": False, "archive": str(self.archive),
                                       "listen": "off", "ssh_config": None})
            with self.assertRaises(subprocess.CalledProcessError):
                rd.activate(args)
            self.assertNotEqual(previous, link.resolve())

    def test_stop_capacity_reserved(self):
        bridge = rd.Bridge()
        bridge.dialogs["c"] = b"x" * 32

        def submit(ident, name, **args):
            return bridge.handle(json.dumps(dict(id=ident, method="tools/call",
                                params=dict(name=name, arguments=dict(conversation="c", **args)))))

        with patch.object(rd.threading, "Thread"), patch.object(rd.socket, "socket"):
            for i in range(16):
                self.assertIsNone(submit(i, "task_status"))
            self.assertIn("error", submit(16, "task_status"))
            self.assertIsNone(submit(17, "cancel_task"))
            self.assertIsNone(submit(18, "terminal", action="close"))
            self.assertIn("error", submit(19, "cancel_task"))

    def test_upgrade_rechecks_snapshot(self):
        original = {"id": "old", "host": "edge", "route": "direct-ssh", "online": True, "state": "registered"}
        with patch.object(rd, "checked_build", return_value=(self.root, "approved")), patch.object(
                rd, "plan", return_value={"same_build": True, "devices": [original]}), patch.object(rd, "managed_run") as run:
            for replacement in (dict(original, id="replacement"), dict(original, online=False)):
                run.reset_mock()
                run.side_effect = [json.dumps({"bin_dir": str(self.root), "version": rd.VERSION, "sha256": "approved"}), json.dumps(replacement)]
                if replacement["online"]:
                    with self.assertRaisesRegex(ValueError, "device changed"):
                        rd.upgrade_workers(["edge=old"])
                else:
                    rd.upgrade_workers(["edge=old"])
                self.assertEqual(run.call_count, 2)
                self.assertTrue(all("upgrade" not in call.args for call in run.call_args_list))

    def test_bridge_disconnect_and_cancel_during_checks(self):
        import threading
        import time
        from unittest.mock import MagicMock
        hub = rd.hub_dir()
        hub.mkdir(mode=0o700)
        for disconnect in (False, True):
            bridge = rd.Bridge()
            bridge.dialogs["test"] = b"x" * 32
            blocked = threading.Event()
            release = threading.Event()
            conn = MagicMock()
            conn.__enter__.return_value = conn
            handshake = self.gateway_handshake()

            def slow(_probes):
                blocked.set()
                release.wait(5)
                return "selected"

            def call(number, name, args):
                return bridge.handle(json.dumps({"id": number, "method": "tools/call",
                                                 "params": {"name": name, "arguments": args}}))

            with patch.object(rd, "exchange", return_value=handshake) as sent, patch.object(
                    rd.socket, "socket", return_value=conn), patch.object(
                    rd, "selected_build", side_effect=slow), patch.object(
                    rd, "check", side_effect=slow), patch.object(bridge, "send"):
                try:
                    call(1, "write_file", {"conversation": "test"})
                    self.assertTrue(blocked.wait(2))
                    if disconnect:
                        with patch.object(rd, "input_frames", return_value=iter(())):
                            bridge.run()
                    else:
                        blocked.clear()
                        call(2, "remote_dev_setup", {})
                        self.assertTrue(blocked.wait(2))
                        self.assertEqual(bridge.handle('{"id":3,"method":"ping"}')["result"], {})
                        bridge.handle('{"method":"notifications/cancelled","params":{"requestId":1}}')
                finally:
                    release.set()
                end = time.monotonic() + 2
                while time.monotonic() < end:
                    with bridge.lock:
                        if not bridge.pending:
                            break
                    time.sleep(0.01)
                self.assertFalse(bridge.pending)
                conn.shutdown.assert_called_once()
                sent.assert_called_once()  # only the handshake
