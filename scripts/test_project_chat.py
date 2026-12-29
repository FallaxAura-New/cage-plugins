"""Exercise the packaged stdio entry point with an isolated CLI and profile."""

import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest


PLUGIN = Path(__file__).resolve().parents[1] / "plugins" / "project-chat"
PRIMARY, SECONDARY = "a" * 24, "b" * 24
STUB = r'''#!/usr/bin/env python3
import json, os, pathlib, sys, time, uuid
home = pathlib.Path.home()
args = sys.argv[1:]
profile = home / ".claude-cage"
state = json.loads((home / "status").read_text())
if args == ["agent", "call", "status"]:
    print(json.dumps({"config_path": str(profile / "config.json"), "data": state}))
elif args == ["account", "list"]:
    if (home / "pause").exists():
        (home / "checking").write_text(str(os.getpid()))
        while (home / "pause").exists():
            time.sleep(0.02)
    print((home / "accounts").read_text())
else:
    prompt = sys.stdin.read()
    with (home / "calls").open("a") as log:
        print(json.dumps([os.getpid(), os.getcwd(), args, prompt]), file=log)
    if prompt == "wait":
        time.sleep(30)
    if prompt == "denied":
        sys.exit("permission denied: private diagnostic")
    if prompt == "bad":
        sys.exit("No conversation found with session ID")
    sid = args[-1] if "--resume" in args and prompt != "mismatch" else str(uuid.uuid4())
    (home / "last-session").write_text(sid)
    print(json.dumps({"session_id": sid, "result": "ok " + prompt, "is_error": prompt == "fail",
                      "permission_denials": [{"tool_name": "Write"}] if prompt == "partial" else []}))
'''


@unittest.skipIf(os.name == "nt", "CLI stand-in uses a Unix shebang")
class ProjectChat(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.a, self.b = self.home / "A", self.home / "B 项目"
        self.a.mkdir()
        self.b.mkdir()
        self.plugin = self.home / ".claude-cage/plugins/project-chat"
        shutil.copytree(PLUGIN, self.plugin)
        (self.home / "python3").symlink_to(sys.executable)
        self.cli = self.home / ("claude-cage" if sys.platform == "linux" else "cage")
        self.cli.write_text(STUB)
        self.cli.chmod(0o700)
        self.set_default(PRIMARY)
        self.process = None
        self.addCleanup(self.close)
        self.start(self.b)

    def set_default(self, account):
        (self.home / "accounts").write_text("#  ID  NAME  EMAIL  STATUS\n" + "".join(
            f"#{i}  {key}  {name}  demo{i}@example.org  ready" +
            (" [CLI] 默认账号" if account == key else "") + "\n"
            for i, key, name in [(1, PRIMARY, "demo"), (2, SECONDARY, "")]))

    def activate(self, project):
        (self.home / "status").write_text(json.dumps(
            {"ready": True, "workspace": str(project), "projects": [str(project)]}))

    def start(self, project):
        self.close()
        self.activate(project)
        args = json.loads((self.plugin / "plugin.json").read_text())["contributes"]["mcpServers"][0]["command"]
        self.process = subprocess.Popen([sys.executable, *args[1:-1], str(project)], cwd=self.plugin,
                                        env={"HOME": str(self.home), "PATH": str(self.home)},
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.rpc("initialize", {"protocolVersion": "2025-11-25"})
        tools = self.rpc("tools/list", {})["tools"]
        self.assertEqual([t["_meta"]["ui"]["visibility"] for t in tools], [["app"]])

    def close(self):
        if self.process:
            p, self.process = self.process, None
            p.stdin.close()
            try:
                self.assertEqual(p.wait(timeout=2), 0)
                self.assertEqual(p.stderr.read(), b"")
            finally:
                if p.poll() is None:
                    p.kill()
                    p.wait()
                p.stdout.close()
                p.stderr.close()

    def rpc(self, method, params):
        self.process.stdin.write((json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}) + "\n").encode())
        self.process.stdin.flush()
        return json.loads(self.process.stdout.readline())["result"]

    def call(self, action, state=None, **kwargs):
        args = {"action": action}
        if state:
            args.update({k: state[k] for k in ("context", "account", "chat")})
            if state["turns"]:
                args["turn"] = state["turns"][-1]["id"]
        args.update(kwargs)
        return self.rpc("tools/call", {"name": "project_chat", "arguments": args})["structuredContent"]

    def finish(self, state, prompt):
        job = self.call("send", state, prompt=prompt)
        self.assertTrue(job["running"])
        for _ in range(100):
            result = self.call("watch", job)
            if not result.get("running"):
                return result
            time.sleep(0.03)
        self.fail("CLI did not finish")

    def calls(self):
        log = self.home / "calls"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def test_scope_and_resume(self):
        state = self.call("open")
        self.assertNotIn("@", json.dumps(state))
        prompt = "--add-dir /tmp\n你好 ' $HOME"
        first = self.finish(state, prompt)
        sid = (self.home / "last-session").read_text()
        self.assertEqual(first["turns"][-1]["reply"], "ok " + prompt)
        self.assertEqual(self.calls()[0][1:], [str(self.b), ["account", "run", PRIMARY, "--", "-p", "--output-format", "json"], prompt])
        self.activate(self.a)
        self.assertEqual(self.call("send", first, prompt="removed"), {"error": "stale"})
        self.start(self.a)
        self.assertEqual(self.call("open")["chats"], [])
        self.assertEqual(self.call("send", first, prompt="stale"), {"error": "stale"})
        self.start(self.b)
        state = self.call("open")
        self.assertEqual(state["chat"], first["chat"])
        second = self.finish(state, "next")
        self.assertEqual(len(second["turns"]), 2)
        self.assertEqual(self.calls()[1][2][-2:], ["--resume", sid])
        self.assertEqual(self.call("send", state, prompt="duplicate"), {"error": "stale"})
        self.set_default(SECONDARY)
        self.assertEqual(self.call("send", second, prompt="wrong"), {"error": "stale"})
        other = self.call("open")
        self.assertEqual(other["chats"], [])
        self.assertEqual(other["account"], SECONDARY)
        self.assertEqual(other["accounts"][1]["name"], "#2")
        self.assertEqual(self.call("open", other, chat=first["chat"])["turns"], [])
        self.assertEqual(self.call("read", other, chat=first["chat"]), {"error": "stale"})
        self.assertEqual(self.call("delete", other, chat=first["chat"], turn=2), {"error": "stale"})
        self.assertEqual(len(self.calls()), 2)
        self.assertEqual(list(self.b.iterdir()), [])
        old = self.call("open", account=PRIMARY)
        self.assertEqual(self.call("delete", old)["chats"], [])
        self.assertEqual(self.call("open", account=PRIMARY)["chats"], [])

    def test_visible_page_across_restarts(self):
        previous = self.finish(self.call("open"), "private to B")
        # No command or conversation data is needed to verify the page's binding.
        self.cli.chmod(0o600)
        self.assertEqual(self.call("watch", previous, turn=0), {"running": 0})
        self.cli.chmod(0o700)
        self.start(self.a)
        self.assertEqual(self.call("watch", previous, turn=0), {"error": "stale"})
        opened = self.call("open")
        self.assertEqual(opened["turns"], [])
        self.assertEqual(self.call("send", previous, prompt="old draft"), {"error": "stale"})
        self.start(self.b)
        self.assertEqual(self.call("watch", opened), {"error": "stale"})
        self.assertEqual(self.call("open")["turns"], previous["turns"])
        self.assertEqual(len(self.calls()), 1)

    def test_reopen_selected_card_and_thread_only_in_previous_project(self):
        card = self.call("open", account=SECONDARY)
        earlier = self.finish(card, "B earlier")
        self.finish(card, "B latest")
        self.start(self.b)
        restored = self.call("open", earlier, previousProject=str(self.b))
        self.assertEqual(restored["account"], SECONDARY)
        self.assertEqual(restored["turns"], earlier["turns"])
        self.assertEqual(self.call("open", earlier, previousProject=str(self.b), chat="")["turns"], [])
        self.start(self.a)
        new = self.call("open", earlier, previousProject=str(self.b))
        self.assertEqual((new["project"], new["account"], new["turns"]), (str(self.a), PRIMARY, []))
        self.assertEqual(len(self.calls()), 2)

    def test_unavailable_and_unselected(self):
        self.set_default("")
        state = self.call("open")
        self.assertEqual(state["account"], "")
        self.assertEqual(self.call("watch", state), {"running": 0})
        self.assertEqual(self.call("send", state, prompt="unselected"), {"error": "stale"})
        other = self.call("open", account=SECONDARY)
        (self.home / "status").write_text(json.dumps({"ready": True, "account_locked": True}))
        self.assertEqual(self.call("send", other, prompt="locked"), {"error": "offline"})
        self.activate(self.b)
        (self.home / "accounts").write_text("#2  " + SECONDARY + "  x@example.org  需授权\n")
        self.assertEqual(self.call("send", other, prompt="unlinked"), {"error": "stale"})
        self.assertEqual(self.call("open")["accounts"], [])
        self.assertEqual(self.calls(), [])

    def test_nondefault_profile(self):
        self.plugin = self.home / "other/plugins/project-chat"
        shutil.copytree(PLUGIN, self.plugin)
        self.start(self.a)
        self.assertEqual(self.call("open"), {"error": "profile"})
        self.assertFalse((self.home / ".claude-cage/project-chat").exists())
        self.assertEqual(self.calls(), [])

    def test_disconnect_during_preflight(self):
        state = self.call("open")
        (self.home / "pause").touch()
        request = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "project_chat",
                   "arguments": {"action": "send", "account": PRIMARY, "context": state["context"], "prompt": "late"}}}
        self.process.stdin.write((json.dumps(request) + "\n").encode())
        self.process.stdin.flush()
        checking = self.home / "checking"
        for _ in range(100):
            if checking.exists():
                break
            time.sleep(0.02)
        pid = int(checking.read_text())
        self.close()
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        self.assertEqual(self.calls(), [])

    def test_failures_and_denials(self):
        state = self.call("open")
        for prompt, expected in [("denied", "denied"), ("fail", "failed"), ("bad", "missing")]:
            failed = self.finish(state, prompt)
            self.assertNotIn("private diagnostic", json.dumps(failed))
            self.assertEqual(failed["turns"][-1]["state"], expected)
            self.assertEqual(self.call("send", failed, prompt="fallback"), {"error": "missing"})
        partial = self.finish(state, "partial")
        self.assertEqual(partial["turns"][-1]["state"], "denied")
        broken = self.finish(partial, "mismatch")
        self.assertEqual(broken["turns"][-1]["state"], "invalid")
        self.assertNotIn("ok mismatch", json.dumps(broken))
        self.assertEqual(len(self.calls()), 5)
        self.cli.unlink()
        self.assertEqual(self.call("open"), {"error": "cli"})

    def test_stop_and_disconnect(self):
        for n, action in enumerate(("stop", "eof", "signal"), 1):
            state = self.call("open")
            task = self.call("send", state, chat="", turn=0, prompt="wait")
            for _ in range(100):
                if len(self.calls()) == n:
                    break
                time.sleep(0.02)
            self.assertEqual(len(self.calls()), n)
            pid = self.calls()[-1][0]
            self.assertEqual(self.call("send", task, prompt="racing"), {"error": "busy"})
            self.assertEqual(self.call("stop", task, turn=0), {"error": "stale"})
            os.kill(pid, 0)
            if action == "stop":
                self.assertEqual(self.call("stop", task)["turns"][-1]["state"], "stopped")
            else:
                if action == "signal":
                    self.process.send_signal(signal.SIGTERM)
                    self.process.wait(timeout=2)
                self.start(self.b)
                self.assertEqual(self.call("open")["turns"][-1]["state"], "interrupted")
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)


if __name__ == "__main__":
    unittest.main()
