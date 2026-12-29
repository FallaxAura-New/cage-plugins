"""Test the stdio server against one temporary loopback port. Never run received code."""
import json
import os
from pathlib import Path
import select
import socket
import subprocess
import sys
import unittest


PLUGIN = Path(__file__).resolve().parents[1] / "plugins" / "blender-lab"
SCENE = "blender_lab_scene_summary"
PYTHON = "blender_lab_execute_python"
SOURCE = "import bpy\nresult = {'名称': '立方体', 'sum': 2 + 3}\n"


def message(method, **params):
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}


def call(name, **args):
    return message("tools/call", name=name, arguments=args)


class BlenderLabTest(unittest.TestCase):
    def exchange(self, requests, response=None, listen=True):
        # Queue the requests, serve a single canned response (if any), then
        # check for extra connections and require a clean exit on stdin EOF.
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            port = server.getsockname()[1]
            self.assertNotEqual(port, 9876)
            if listen:
                server.listen()
                server.settimeout(3)
            env = {**os.environ, "BLENDER_LAB_PORT": str(port)}
            with subprocess.Popen([sys.executable, "-I", "-S", "server.py"], cwd=PLUGIN, env=env,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
                try:
                    for request in requests:
                        proc.stdin.write(json.dumps(request, ensure_ascii=False).encode() + b"\n")
                    proc.stdin.flush()
                    sent = None
                    if response is not None:
                        conn, _ = server.accept()
                        with conn:
                            conn.settimeout(3)
                            frame = bytearray()
                            while b"\0" not in frame:
                                chunk = conn.recv(4096)
                                self.assertTrue(chunk)
                                frame.extend(chunk)
                            sent = json.loads(frame[:-1].decode("utf-8"))
                            for part in response:
                                conn.sendall(part)
                    out, err = proc.communicate(timeout=4)
                finally:
                    if proc.poll() is None:
                        proc.kill()
            self.assertEqual(proc.returncode, 0, err)
            self.assertFalse(err)
            if listen:
                self.assertFalse(select.select([server], [], [], 0)[0], "unexpected connection or retry")
        replies = [json.loads(line) for line in out.splitlines()]
        self.assertEqual(len(replies), sum("id" in r for r in requests))
        return sent, [reply["result"] for reply in replies]

    def test_discovery_notifications_and_invalid_calls_do_not_connect(self):
        notification = call(PYTHON, code=SOURCE)
        del notification["id"]
        _, replies = self.exchange([
            message("initialize", protocolVersion="2025-06-18"), message("tools/list"),
            notification, message("ping"), call("unknown"), call(SCENE, code=SOURCE),
            call(PYTHON, code=SOURCE, port=1234), call(PYTHON, code=" "), call(PYTHON, code=7),
            call(PYTHON, code="字" * 1400),
        ])
        self.assertEqual(replies[0]["capabilities"], {"tools": {}})
        self.assertEqual({tool["name"] for tool in replies[1]["tools"]}, {SCENE, PYTHON})
        self.assertEqual(replies[2], {})
        self.assertTrue(all(reply["isError"] for reply in replies[3:]))

    def test_scene(self):
        summary = {"scene": "场景", "frame": 1, "object_count": 0, "objects": [], "truncated": False}
        payload = json.dumps({"status": "ok", "result": summary}, ensure_ascii=False).encode()
        sent, replies = self.exchange([call(SCENE)], [payload[:2], payload[2:], b"\0"])
        self.assertEqual(sent["type"], "execute")
        self.assertTrue(sent["strict_json"])
        self.assertIn("bpy.context.scene", sent["code"])
        self.assertEqual(json.loads(replies[0]["content"][0]["text"]), {"result": summary})

    def test_exact_source_and_output(self):
        output = {"result": {"名称": "立方体", "sum": 5}, "stdout": "你好\n", "stderr": "note\n"}
        payload = json.dumps({"status": "ok", **output}, ensure_ascii=False).encode()
        sent, replies = self.exchange([call(PYTHON, code=SOURCE)], [payload + b"\0"])
        self.assertEqual(sent, {"type": "execute", "code": SOURCE, "strict_json": True})
        self.assertEqual(json.loads(replies[0]["content"][0]["text"]), output)

    def test_offline(self):
        _, replies = self.exchange([call(SCENE)], listen=False)
        self.assertTrue(replies[0]["isError"])
        self.assertIn("Cannot connect", replies[0]["content"][0]["text"])

    def test_extension_error(self):
        _, replies = self.exchange([call(PYTHON, code=SOURCE)], [b'{"status":"error","message":"problem"}\0'])
        self.assertTrue(replies[0]["isError"])
        self.assertIn("problem", replies[0]["content"][0]["text"])

    def test_lost_or_wrong_reply_keeps_session_and_never_resends(self):
        for label, frame in [
            ("disconnect", b""), ("community", b'{"status":"success","result":{}}'),
            ("no delimiter", b'{"status":"ok","result":{}}'), ("bad encoding", b"\xff\0"),
            ("bad result", b'{"status":"ok","result":[]}\0'), ("oversize", b"x" * 262145),
        ]:
            with self.subTest(label=label):
                _, replies = self.exchange([call(PYTHON, code=SOURCE), message("ping")], [frame])
                self.assertTrue(replies[0]["isError"])
                self.assertIn("outcome unknown", replies[0]["content"][0]["text"])
                self.assertEqual(replies[1], {})


if __name__ == "__main__":
    unittest.main()
