"""A session's tools never see engine credentials (Part 1 of the Dec 2026
security fix): herald-mcp's subprocesses get an allowlisted environment, and
the guard blocks reading process environments, the secrets overlay and
secrets.json, by shell, read, grep and glob alike.
"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from herald import config, mcpserver, safety  # noqa: E402

LEAKY = {
    "OPENCODE_SERVER_PASSWORD": "oc-pw-123",
    "HERALD_MCP_TOKEN": "mcp-tok",
    "HERALD_MCP_PRIVATE_TOKEN": "mcp-priv",
    "HERALD_MATRIX_ACCESS_TOKEN": "mx-tok",
    "HERALD_MATRIX_PASSWORD": "mx-pw",
    "SOME_API_KEY": "zz-api-key-zz",
    "GITHUB_TOKEN": "zz-gh-token-zz",
    "AWS_SECRET_ACCESS_KEY": "zz-aws-zz",
    "DB_PASSWORD": "zz-db-pw-zz",
    "HERALD_OPENCODE_URL": "http://zz-opencode-zz",
    "KUBERNETES_SERVICE_HOST": "10.99.99.99",
    "SSH_AUTH_SOCK": "/tmp/zz-agent-zz",
}
SAFE = {"TZ": "America/New_York", "LANG": "C.UTF-8", "HERALD_SECRETS_OVERLAY": "/etc/herald-secrets/s.json",
        "HERALD_CONTAINER": "1", "LC_ALL": "C.UTF-8"}


def call(name, args, private=False):
    reply = mcpserver.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                              "params": {"name": name, "arguments": args}}, private=private)
    return reply["result"]["isError"], reply["result"]["content"][0].get("text", "")


class ToolEnvironment(unittest.TestCase):
    def test_the_allowlist(self):
        env = config.tool_env({**LEAKY, **SAFE, "PATH": "/bin"})
        for name in LEAKY:
            self.assertNotIn(name, env)
        for name in SAFE:
            self.assertIn(name, env)
        kept = config.tool_env({**LEAKY}, keep={"HERALD_MCP_TOKEN"})
        self.assertEqual(set(kept), {"HERALD_MCP_TOKEN"})

    def test_a_shell_call_cannot_see_them(self):
        with mock.patch.dict(os.environ, {**LEAKY, **SAFE}):
            err, text = call("shell", {"command": "env; echo DONE"})
        self.assertFalse(err, text)
        self.assertIn("DONE", text)
        for name, value in LEAKY.items():
            self.assertNotIn(name + "=", text)
            self.assertNotIn(value, text)
        self.assertIn("TZ=America/New_York", text)
        self.assertIn("HERALD_HOME=", text)

    def test_herald_mcp_drops_secrets_from_its_own_process(self):
        import importlib.machinery
        import importlib.util
        loader = importlib.machinery.SourceFileLoader("herald_mcp_bin", str(ROOT / "bin" / "herald-mcp"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        with mock.patch.dict(os.environ, {**LEAKY, **SAFE}), \
                mock.patch("os.execve", side_effect=SystemExit(0)) as execve:
            with self.assertRaises(SystemExit):
                mod.clean_start()
        env = execve.call_args.args[2]
        self.assertNotIn("OPENCODE_SERVER_PASSWORD", env)
        self.assertNotIn("HERALD_MATRIX_ACCESS_TOKEN", env)
        self.assertEqual(env["HERALD_MCP_TOKEN"], "mcp-tok")      # its own listening token
        # Already clean: no second exec.
        with mock.patch.dict(os.environ, env, clear=True), mock.patch("os.execve") as again:
            mod.clean_start()
        again.assert_not_called()


class CredentialPaths(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = pathlib.Path(self.tmp.name)
        (self.home / "secrets.json").write_text(json.dumps({"opencode": {"password": "x"}}))
        (self.home / "ledger").mkdir()
        (self.home / "ledger" / "note.md").write_text("findme in the ledger")
        (self.home / "secrets.json").write_text('{"x": "findme secret"}')
        for p in (mock.patch.object(config, "HOME", self.home),
                  mock.patch.dict(os.environ, {"HERALD_HOME": str(self.home),
                                               "HERALD_SECRETS_OVERLAY": "/etc/herald-secrets/secrets.json"})):
            p.start()
            self.addCleanup(p.stop)

    def blocked_shell(self, command):
        err, text = call("shell", {"command": command})
        return err and "secrets" in text

    def test_shell_reads_are_blocked(self):
        for command in ("cat /proc/1/environ", "cat /proc/self/environ", "tr '\\0' '\\n' < /proc/$PPID/environ",
                        "strings /proc/42/task/43/environ", f"cat {self.home}/secrets.json",
                        "cat /etc/herald-secrets/secrets.json", "ls /etc/herald-secrets && cat /etc/herald-secrets/x",
                        f"grep -r findme {self.home}", f"rg findme {self.home}",
                        "echo $OPENCODE_SERVER_PASSWORD",
                        "python3 -c \"from herald import config; print(config.secret('opencode.password'))\""):
            with self.subTest(command=command):
                self.assertTrue(self.blocked_shell(command), command)

    def test_ordinary_work_is_not_blocked(self):
        for command in (f"grep -r findme {self.home}/ledger", f"cat {self.home}/ledger/note.md", "ls /proc/1",
                        "herald mail accounts --help >/dev/null; echo ok"):
            with self.subTest(command=command):
                err, text = call("shell", {"command": command})
                self.assertNotIn("Blocked by Herald's safety rules", text)

    def test_read_grep_and_glob_tools(self):
        self.assertTrue(call("read", {"path": "/proc/self/environ"})[0])
        self.assertTrue(call("read", {"path": str(self.home / "secrets.json")})[0])
        self.assertTrue(call("read", {"path": "/etc/herald-secrets/secrets.json"})[0])
        err, text = call("grep", {"pattern": "findme", "path": str(self.home)})
        self.assertIn("note.md", text)
        self.assertNotIn("secrets.json", text)
        self.assertNotIn("findme secret", text)
        err, text = call("glob", {"pattern": "*", "path": str(self.home)})
        self.assertNotIn("secrets.json", text)

    def test_a_setting_cannot_remove_them(self):
        s = safety.load(str(ROOT), str(self.home))
        for p in ("/proc/*/environ", "/etc/herald-secrets", str(self.home / "secrets.json")):
            self.assertIn(p, s.secret_paths)


if __name__ == "__main__":
    unittest.main()


class Supervision(unittest.TestCase):
    def test_herald_mcp_can_be_left_to_a_sidecar(self):
        sys.path.insert(0, str(ROOT))
        from setup import services
        with mock.patch.object(config, "enabled_engines", return_value=("opencode",)):
            self.assertTrue(services.mcp_jobs())
            with mock.patch.dict(os.environ, {"HERALD_MCP_SUPERVISE": "0"}):
                self.assertEqual(services.mcp_jobs(), {})
