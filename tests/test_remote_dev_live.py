"""Set REMOTE_DEV_TEST_ARCHIVE to a trusted local release tar.gz with its .sha256."""
import base64
import hashlib
import json
import os
from pathlib import Path
import selectors
import subprocess
import sys
import tempfile
import unittest


PLUGIN = Path(__file__).resolve().parents[1] / "plugins/dev-tool"
ARCHIVE = os.getenv("REMOTE_DEV_TEST_ARCHIVE")


@unittest.skipUnless(ARCHIVE, "requires a local remote-dev release")
class LiveTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        tools = self.home / "bin"
        tools.mkdir()
        (tools / "python3").symlink_to(sys.executable)
        self.env = {"PATH": str(tools) + os.pathsep + os.defpath, "HOME": folder.name, "REMOTE_DEV_DIR": str(self.home / "hub"),
                    "DBUS_SESSION_BUS_ADDRESS": "unix:path=" + str(self.home / "no-user-manager")}
        self.python = [sys.executable, "-I", str(PLUGIN / "scripts/remote_dev.py")]
        # Activation can fail its final check after spawning a live Hub.
        self.addCleanup(self.stop_hub)

    def stop_hub(self):
        arch = {"x86_64": "amd64", "aarch64": "arm64"}[os.uname().machine]
        cli = self.home / ".local/share/remote-dev/current" / arch / "remote-dev"
        if cli.exists() and (Path(self.env["REMOTE_DEV_DIR"]) / "devices.json").exists():
            self.run_command(cli, "stop", "--force")

    def run_command(self, *cmd):
        task = subprocess.run(cmd, env=self.env, text=True, stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=60)
        self.assertEqual(task.returncode, 0, task.stderr)
        return task.stdout.strip()

    @staticmethod
    def stop_process(proc):
        try:
            proc.terminate()
            proc.wait(8)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        finally:
            for pipe in (proc.stdin, proc.stdout):
                if pipe:
                    pipe.close()

    def bridge(self, client):
        env = self.env.copy()
        filename = "mcp_config.json" if client == "agy" else ".mcp.json"
        config = json.loads((PLUGIN / filename).read_text())["mcpServers"]["remote_dev"]
        if client == "codex":
            manifest = json.loads((PLUGIN / ".codex-plugin/plugin.json").read_text())
            cache = self.home / ".codex/plugins/cache/ai-marketplace/dev-tool" / manifest["version"]
            cache.parent.mkdir(parents=True)
            cache.symlink_to(PLUGIN)
        if client == "claude":
            long_parent = self.home / ("parent" * 20)
            long_parent.mkdir(exist_ok=True)
            env["REMOTE_DEV_DIR"] = str(long_parent / ".." / "hub")
            env["CLAUDE_PLUGIN_ROOT"] = str(PLUGIN)
        args = [arg.replace("${PLUGIN_ROOT}", str(PLUGIN)) for arg in config["args"]]
        proc = subprocess.Popen([config["command"], *args], env=env, text=True,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.addCleanup(self.stop_process, proc)
        selector = selectors.DefaultSelector()
        self.addCleanup(selector.close)
        selector.register(proc.stdout, selectors.EVENT_READ)

        request_id = 0

        def send(method, params, reply=True):
            nonlocal request_id
            msg = {"jsonrpc": "2.0", "method": method, "params": params}
            if reply:
                request_id += 1
                msg["id"] = request_id
            proc.stdin.write(json.dumps(msg) + "\n")
            proc.stdin.flush()
            if reply:
                self.assertTrue(selector.select(20), client)
                response = json.loads(proc.stdout.readline())
                self.assertEqual(response["id"], request_id)
                return response["result"]

        send("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                            "clientInfo": {"name": "test", "version": "1"}})
        send("notifications/initialized", {}, False)
        self.assertEqual(len(send("tools/list", {})["tools"]), 24)

        def call(name, fail=False, **args):
            result = send("tools/call", {"name": name, "arguments": args})
            self.assertEqual(result.get("isError", False), fail, result)
            if fail:
                return result["content"][0]["text"]
            if "structuredContent" in result:
                return result["structuredContent"]
            return json.loads(result["content"][0]["text"])
        return call

    def test_install_during_another_hub_preflight(self):
        import time
        install = [*self.python, "install", "--archive", ARCHIVE]
        cli = Path(self.run_command(*install))
        selected = cli.resolve()
        self.run_command(cli, "init", "--dir", self.env["REMOTE_DEV_DIR"])
        probe = self.home / "bin/systemctl"
        probe.write_text('#!/bin/sh\nif test "$3" = --property=Version; then\n'
                         '  : > "$HOME/probing"\n  exec /bin/sleep 20\nfi\nexit 0\n')
        probe.chmod(0o700)
        with subprocess.Popen([cli, "start", "--mode", "auto"], env=self.env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
            try:
                deadline = time.monotonic() + 5
                while not (self.home / "probing").exists():
                    self.assertIsNone(proc.poll())
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.01)
                env = dict(self.env, REMOTE_DEV_DIR=str(self.home / "second"))
                result = subprocess.run(install, env=env, capture_output=True, text=True, timeout=15)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Managed CLI in use", result.stderr)
                self.assertEqual(cli.resolve(), selected)
            finally:
                proc.terminate()
                proc.communicate(timeout=8)
        self.run_command(*install)
        self.assertNotEqual(cli.resolve(), selected)

    def test_explicit_ssh_config_reset(self):
        config = self.home / "custom-ssh"
        config.write_text("# temporary configuration\n")
        activate = [*self.python, "activate", "--confirm", "--archive", ARCHIVE, "--listen", "off"]
        self.run_command(*activate, "--ssh-config", config)
        arch = {"x86_64": "amd64", "aarch64": "arm64"}[os.uname().machine]
        cli = self.home / ".local/share/remote-dev/current" / arch / "remote-dev"
        settings = self.home / "hub/service.json"
        original = json.loads(settings.read_text())
        self.assertEqual(original["ssh_config"], str(config))
        pid = json.loads(self.run_command(cli, "status"))["pid"]
        config.unlink()
        for args in ([cli, "restart"], [cli, "restart", "--ssh-config", ""],
                     [*activate, "--ssh-config", config, "--reset-ssh-config"]):
            failed = subprocess.run(args, env=self.env, stdin=subprocess.DEVNULL, text=True,
                                    capture_output=True, timeout=30)
            self.assertNotEqual(failed.returncode, 0)
            self.assertEqual(original, json.loads(settings.read_text()))
            self.assertEqual(pid, json.loads(self.run_command(cli, "status"))["pid"])
        self.run_command(cli, "stop")
        self.run_command(*activate, "--reset-ssh-config")
        self.assertNotIn("ssh_config", json.loads(settings.read_text()))
        self.run_command(*self.python, "check")

    def test_first_activation_creates_shared_parent(self):
        parent = self.home / ".local/share/remote-dev"
        self.assertFalse(parent.exists())
        self.env["REMOTE_DEV_DIR"] = str(parent / "hub")
        self.run_command(*self.python, "activate", "--confirm", "--archive", ARCHIVE,
                         "--mode", "background", "--listen", "off")
        self.run_command(*self.python, "check")
        self.assertTrue((parent / "hub/devices.json").is_file())

    def test_long_alias_short_physical_directory(self):
        alias = self.home / ("alias" * 25)
        alias.symlink_to(self.home, target_is_directory=True)
        self.env["REMOTE_DEV_DIR"] = str(alias / "hub")
        self.run_command(*self.python, "activate", "--confirm", "--archive", ARCHIVE, "--listen", "off")
        self.run_command(*self.python, "check")
        plan = json.loads(self.run_command(*self.python, "plan"))
        self.assertTrue(plan["same_build"])
        call = self.bridge("agy")
        key = call("remote_dev_setup", action="begin")
        self.assertTrue(key["ready"])
        self.assertFalse(call("list_hosts", conversation=key["conversation"])["hosts"])

    def test_managed_cli_in_use_from_another_hub(self):
        self.run_command(*self.python, "activate", "--confirm", "--archive", ARCHIVE,
                         "--listen", "off", "--mode", "background")
        plan = json.loads(self.run_command(*self.python, "plan"))
        self.assertEqual(plan["saved_mode"], "background")
        self.assertIn("Managed CLI in use", plan["installation_blocker"])
        self.assertNotIn("another Hub", plan["installation_blocker"])
        current = self.home / ".local/share/remote-dev/current"
        selected = current.resolve()
        other = dict(self.env, REMOTE_DEV_DIR=str(self.home / "other"))
        result = subprocess.run([*self.python, "install", "--archive", ARCHIVE, "--confirm-legacy-stopped"],
                                env=other, stdin=subprocess.DEVNULL, text=True, capture_output=True, timeout=60)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Managed CLI in use", result.stderr)
        self.assertEqual(current.resolve(), selected)
        self.run_command(*self.python, "check")
        self.stop_hub()
        subprocess.run([*self.python, "install", "--archive", ARCHIVE], env=other, check=True,
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
        self.assertNotEqual(current.resolve(), selected)

    def test_install_and_bind(self):
        clients = [self.bridge(client) for client in ("codex", "claude", "agy")]
        keys = [call("remote_dev_setup", action="begin") for call in clients]
        self.assertFalse(any(key["ready"] for key in keys))
        binary = self.home / ".local/share/remote-dev/current"
        arch = {"x86_64": "amd64", "aarch64": "arm64"}[os.uname().machine]
        cli = binary / arch / "remote-dev"

        self.run_command(*self.python, "activate", "--confirm", "--archive", ARCHIVE,
                         "--listen", "127.0.0.1:0")
        self.assertTrue(json.loads(self.run_command(cli, "status"))["listener"].startswith("127.0.0.1:"))
        # Exercise a definite pre-launch failure with a pre-existing
        # service.json. It must keep the last known release selected.
        self.env["REMOTE_DEV_BIN"] = str(cli)
        previous = os.readlink(binary)
        self.run_command(cli, "stop")
        plan = json.loads(self.run_command(*self.python, "plan"))
        self.assertIsNone(plan["devices"])
        self.assertEqual(plan["saved_listener"], "127.0.0.1:0")
        missing = subprocess.run([*self.python, "activate", "--confirm", "--archive", ARCHIVE],
                                 env=self.env, capture_output=True, text=True,
                                 stdin=subprocess.DEVNULL, timeout=30)
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("--listen off", missing.stderr)
        self.assertEqual(os.readlink(binary), previous)
        failed = subprocess.run([*self.python, "activate", "--confirm", "--archive", ARCHIVE,
                                 "--listen", "invalid"], env=self.env, capture_output=True,
                                stdin=subprocess.DEVNULL, text=True, timeout=60)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("Previous CLI selection restored", failed.stderr)
        self.assertEqual(os.readlink(binary), previous)
        self.run_command(cli, "start", "--mode", "background")
        invite, worker = self.home / "edge.invite", self.home / "node"
        project = self.home / "example"
        project.mkdir()
        (project / "marker").write_text("remote data")
        docs = self.home / "docs"
        docs.mkdir()
        self.run_command(cli, "device", "invite", "edge", "--out", invite,
                         "--root", f"api={project}", "--root", f"docs={docs}")
        worker.mkdir(mode=0o700)
        self.run_command(cli, "enroll", "--dir", worker, "--invite", invite)
        # A locally rebuilt Worker with the same version must be diagnosed.
        alternate_worker = worker / "alternate"
        alternate_worker.write_bytes((worker / "remote-dev").read_bytes() + b"local revision")
        alternate_worker.chmod(0o700)
        alternate_worker.replace(worker / "remote-dev")
        proc = subprocess.Popen([worker / "remote-dev", "reverse", "--dir", worker],
                                env=self.env, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.stop_process, proc)
        for call, key in zip(clients, keys):
            conversation = key["conversation"]
            self.assertTrue(call("remote_dev_setup", conversation=conversation)["ready"])
            self.assertFalse(call("list_hosts", conversation=conversation)["hosts"])
            session = json.loads(self.run_command(cli, "session", "open", "edge",
                                                  "--conversation", key["binding"]))
            self.run_command(cli, "session", "wait", session["id"])
            ref = call("open_workspace", conversation=conversation, host="edge", root="api")
            self.assertEqual(ref["access"], "read")
            result = call("read_file", conversation=conversation, workspace=ref["workspace"], path="marker")
            self.assertEqual(result["data"]["content"], "remote data")
            key["workspace"] = ref["workspace"]
            key["session"] = session["id"]
        for args, failure in ((["doctor", "--host", "edge"], "Worker build differs"),
                              (["device", "upgrade", "edge", "--hub-sha256", "0" * 64], "Hub build changed"),
                              (["device", "upgrade", "edge", "--worker-sha256", "0" * 64], "Worker release changed")):
            result = subprocess.run([cli, *args], env=self.env, text=True, capture_output=True,
                                    timeout=20, stdin=subprocess.DEVNULL)
            self.assertNotEqual(result.returncode, 0, (args, result.stdout))
            self.assertIn(failure, result.stderr)
        clients[1]("read_file", conversation=keys[1]["conversation"], workspace=keys[0]["workspace"],
                   path="marker", fail=True)
        clients[2]("list_hosts", conversation=keys[0]["conversation"], fail=True)

        # Only api is approved for writing. Narrow this dialogue first.
        key = keys[0]
        call = clients[0]

        def check_scope(access, projects):
            info = json.loads(self.run_command(cli, "session", "show", key["session"]))
            self.assertEqual(info["conversation"], key["binding"])
            self.assertEqual(info["host"], "edge")
            self.assertEqual(info["access"], access)
            self.assertEqual(info["projects"], projects)
            return info["generation"]

        before = check_scope("read", {"api": str(project), "docs": str(docs)})
        self.run_command(cli, "session", "roots", "edge", "--root", f"api={project}",
                         "--conversation", key["binding"], "--session", key["session"], "--generation", str(before))
        narrowed = check_scope("read", {"api": str(project)})
        self.assertNotEqual(before, narrowed)
        access = [cli, "session", "access", "edge", "--access", "write", "--conversation", key["binding"]]
        for approval in ([], ["--session", key["session"], "--generation", str(before)]):
            rejected = subprocess.run([*access, *approval], env=self.env, stdin=subprocess.DEVNULL,
                                      text=True, capture_output=True, timeout=10)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn("session show", rejected.stderr)
            self.assertEqual(check_scope("read", {"api": str(project)}), narrowed)
        self.run_command(*access, "--session", key["session"], "--generation", str(narrowed))
        self.assertNotEqual(narrowed, check_scope("write", {"api": str(project)}))
        call("open_workspace", conversation=key["conversation"], host="edge", root="docs", fail=True)
        other = clients[1]("open_workspace", conversation=keys[1]["conversation"], host="edge", root="docs")
        self.assertEqual(other["access"], "read")

        # The original dialogue must recover after a failed local build check.
        ref = call("open_workspace", conversation=key["conversation"], host="edge", root="api")
        outer = {"conversation": key["conversation"], "workspace": ref["workspace"], "op_id": "large"}
        original = os.readlink(binary)
        alternate = self.home / "other"
        (alternate / arch).mkdir(parents=True)
        changed = alternate / arch / "remote-dev"
        changed.write_bytes(cli.read_bytes() + b"same version, changed digest")
        changed.chmod(0o700)
        binary.unlink()
        binary.symlink_to(alternate)
        try:
            self.assertFalse(call("remote_dev_setup", conversation=key["conversation"])["ready"])
            self.assertIn("Not sent", call("write_file", **outer, path="bad", content="wrong", fail=True))
            self.assertFalse((project / "bad").exists())
        finally:
            binary.unlink()
            binary.symlink_to(original)
        mutation = {"path": "large", "content": "x" * 73000}
        message = call("write_file", **outer, **mutation, fail=True)
        self.assertIn("Not sent", message)
        self.assertIn("upload_edit", message)
        self.assertFalse((project / "large").exists())
        data = json.dumps(mutation).encode()
        for offset in range(0, len(data), 24000):
            call("upload_edit", **outer, tool="write_file", sha256=hashlib.sha256(data).hexdigest(),
                 offset=offset, size=len(data), data=base64.b64encode(data[offset:offset + 24000]).decode())
        self.assertEqual((project / "large").read_text(), mutation["content"])
