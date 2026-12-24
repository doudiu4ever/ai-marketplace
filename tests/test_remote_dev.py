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

    def package(self, corrupt=False, escape=False, label=None, newline=b"\n"):
        data = f"#!/bin/sh\necho {rd.VERSION}\n".encode()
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
        replies = [json.loads(line)["result"] for line in out.stdout.splitlines()]
        self.assertEqual([tool["name"] for tool in replies[1]["tools"]], ["remote_dev_setup"])
        self.assertIn(rd.VERSION, replies[2]["content"][0]["text"])
        self.assertEqual(list(self.root.iterdir()), [self.root / "bin"])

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
