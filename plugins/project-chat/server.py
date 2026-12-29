"""One page-only MCP service for the shared folder supplied by the workbench."""

import asyncio
import contextlib
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import subprocess
import sys
import threading
import uuid


PROFILE = Path.home() / ".claude-cage"
DATA = PROFILE / "project-chat"
TOOL = {
    "name": "project_chat",
    "description": "Manage conversations in the open project.",
    "inputSchema": {
        "type": "object", "additionalProperties": False, "required": ["action"],
        "properties": {
            "action": {"type": "string", "enum": ["open", "read", "send", "watch", "stop", "delete"]},
            "context": {"type": "string"}, "account": {"type": "string"},
            "previousProject": {"type": "string"},
            "chat": {"type": "string"}, "turn": {"type": "integer"},
            "prompt": {"type": "string", "maxLength": 32768},
        },
    },
    "_meta": {"ui": {"visibility": ["app"]}},
}


class Problem(Exception):
    """Only public status codes cross the page boundary, never raw diagnostics."""


def executable(project):
    names = {"darwin": "cage", "win32": "cage.exe", "linux": "claude-cage"}
    # Resolve before changing cwd. Do not search the project or run package installers.
    for folder in os.get_exec_path():
        path = Path(folder) / names[sys.platform]
        if path.is_absolute() and path.is_file() and os.access(path, os.X_OK):
            path = path.resolve()
            if path.suffix != ".mjs" and project not in path.parents:
                return path
    raise Problem("cli")


async def invoke(command, *, cwd=None, prompt=None):
    options = ({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt"
               else {"start_new_session": True})
    try:
        child = subprocess.Popen(command, cwd=cwd, stdin=subprocess.PIPE if prompt else subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options)
    except OSError:
        raise Problem("cli")
    try:
        stdout, stderr = await asyncio.get_running_loop().run_in_executor(
            None, child.communicate, prompt.encode() if prompt else None)
        return child.returncode, stdout, stderr
    finally:
        # Cancelling the connection also stops the non-interactive command it owns.
        if child.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                if os.name == "nt":
                    child.kill()
                else:
                    os.killpg(child.pid, signal.SIGKILL)
            child.wait()


def accounts(output):
    # account list is tabwriter output. NAME can be empty. Keep only ready
    # account IDs and command names, never email addresses or row numbers as IDs.
    roster, default = [], ""
    for line in output.decode().splitlines():
        row, marker, _ = line.partition("[CLI]")
        fields = row.split()
        if len(fields) < 3 or not re.fullmatch(r"#\d+", fields[0]) or not re.fullmatch(r"[0-9a-f]{24}", fields[1]):
            continue
        if marker:
            default = fields[1]
        if fields[-1] == "ready":
            name = fields[2] if len(fields) > 3 and "@" not in fields[2] else fields[0]
            roster.append({"id": fields[1], "name": name})
    return roster, default


def answer(code, output, diagnostics, expected):
    try:
        result = json.loads(output)
    except ValueError:
        result = None
    if not isinstance(result, dict):
        result = {}
    text = result.get("result")
    if code or result.get("is_error") or result.get("subtype", "success") != "success":
        reason = (str(text) + diagnostics.decode(errors="replace")).lower()
        if "no conversation found" in reason or "session not found" in reason:
            raise Problem("missing")
        if "login" in reason or "登录" in reason or "logged in" in reason or "401" in reason:
            raise Problem("login")
        if result.get("permission_denials") or any(s in reason for s in ("permission", "denied", "授权", "权限")):
            raise Problem("denied")
        raise Problem("failed")
    session = result.get("session_id")
    if not isinstance(session, str) or not isinstance(text, str):
        raise Problem("invalid")
    try:
        if str(uuid.UUID(session)) != session or (expected and expected != session):
            raise Problem("invalid")
    except ValueError:
        raise Problem("invalid")
    if not text.strip() and not result.get("permission_denials"):
        raise Problem("invalid")
    return session, text, "denied" if result.get("permission_denials") else "done"


def history():
    DATA.mkdir(mode=0o700, exist_ok=True)
    db = sqlite3.connect(DATA / "history.sqlite3")
    db.row_factory = sqlite3.Row
    db.executescript("""
        PRAGMA foreign_keys = ON;
        PRAGMA secure_delete = ON;
        CREATE TABLE IF NOT EXISTS chats (
            id TEXT PRIMARY KEY, project TEXT NOT NULL, account TEXT NOT NULL,
            title TEXT NOT NULL, session TEXT UNIQUE
        );
        CREATE TABLE IF NOT EXISTS turns (
            id INTEGER PRIMARY KEY AUTOINCREMENT, chat TEXT REFERENCES chats(id) ON DELETE CASCADE,
            prompt TEXT NOT NULL, reply TEXT NOT NULL DEFAULT '', state TEXT NOT NULL DEFAULT 'interrupted',
            created INTEGER NOT NULL DEFAULT (strftime('%s','now'))
        );
        CREATE INDEX IF NOT EXISTS chat_turns ON turns(chat);
    """)
    return db


class Chat:
    def __init__(self, project):
        self.project = project
        self.instance = uuid.uuid4().hex
        self.db = self.task = None
        self.running = 0

    async def check(self):
        # Host programs do not inherit an alternative profile's config path.
        # A bare CLI there would talk to a different controller.
        if Path(__file__).resolve().parent != (PROFILE / "plugins" / "project-chat").resolve():
            raise Problem("profile")
        project = Path(self.project)
        cli = executable(project)
        code, output, _ = await invoke([cli, "account", "list"])
        if code:
            raise Problem("offline")
        roster, default = accounts(output)
        # Check the active project last, immediately before a possible send.
        code, output, _ = await invoke([cli, "agent", "call", "status"])
        status = json.loads(output)
        data = status.get("data") or {}
        if code or data.get("account_locked") or not data.get("ready"):
            raise Problem("offline")
        if Path(status["config_path"]).resolve() != (PROFILE / "config.json").resolve():
            raise Problem("profile")
        # A removed project may leave the previous server alive. The CLI would
        # otherwise treat cwd as a request to share that directory again.
        if (data.get("workspace") != self.project or self.project not in data.get("projects", [])
                or not project.is_dir() or project.resolve() != project):
            raise Problem("stale")
        return cli, roster, self.instance + default, default

    def snapshot(self, account, chat):
        chats = self.db.execute("""
            SELECT c.id, title, session IS NOT NULL AS saved, max(t.created) AS updated FROM chats c JOIN turns t ON t.chat = c.id
            WHERE project = ? AND account = ? GROUP BY c.id ORDER BY max(t.id) DESC
        """, (self.project, account)).fetchall()
        if chat is None or (chat and not any(row["id"] == chat for row in chats)):
            chat = chats[0]["id"] if chats else ""
        turns = [dict(row) for row in self.db.execute(
            "SELECT id, prompt, reply, state FROM turns WHERE chat = ? ORDER BY id", (chat,))]
        running = self.running if turns and self.running == turns[-1]["id"] else 0
        if running:
            turns[-1]["state"] = "running"
        return {"project": self.project, "context": self.context, "account": account, "accounts": self.roster,
                "chats": [dict(row) for row in chats], "chat": chat, "turns": turns,
                "running": running, "busy": bool(self.running and not running)}

    async def run(self, cli, account, chat, session, turn, prompt):
        command = [cli, "account", "run", account, "--", "-p", "--output-format", "json"]
        if session:
            command.extend(["--resume", session])
        try:
            result = await invoke(command, cwd=self.project, prompt=prompt)
            actual, text, state = answer(*result, session)
            with self.db:
                self.db.execute("UPDATE chats SET session = ? WHERE id = ?", (actual, chat))
                self.db.execute("UPDATE turns SET reply = ?, state = ? WHERE id = ?", (text, state, turn))
        except (Problem, sqlite3.Error) as error:
            state = "invalid" if isinstance(error, sqlite3.IntegrityError) else "storage"
            # A failed write still leaves the previously committed interrupted turn.
            with contextlib.suppress(sqlite3.Error), self.db:
                self.db.execute("UPDATE turns SET state = ? WHERE id = ?",
                                (str(error) if isinstance(error, Problem) else state, turn))
        finally:
            self.running = 0

    async def stop(self):
        if self.task:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.task
            self.task = None
            self.running = 0

    async def call(self, args):
        action, account = args.get("action"), args.get("account", "")
        chat, turn = args.get("chat", ""), args.get("turn", 0)
        if action == "open":
            _, self.roster, self.context, default = await asyncio.wait_for(self.check(), 15)
            if self.db is None:
                self.db = history()
            # This hint can restore a selection, never change the service's cwd.
            previous = args.get("previousProject")
            if previous is not None and previous != self.project:
                account = ""
            if not account:
                account = default or (self.roster[0]["id"] if len(self.roster) == 1 else "")
            if account and account not in {a["id"] for a in self.roster}:
                account = ""
            restore = previous == self.project or args.get("context") == self.context
            return self.snapshot(account, args.get("chat") if restore else None)

        # A request can be replayed by the host after a service restart. Its
        # previous context must never launch a turn on the replacement server.
        if self.db is None or args.get("context") != self.context:
            raise Problem("stale")
        # The workbench keeps the page across project changes. An idle page
        # checks just this service instance, even before an account is chosen.
        if action == "watch" and not turn:
            return {"running": 0}
        if account not in {a["id"] for a in self.roster} or not isinstance(chat, str):
            raise Problem("stale")
        row = self.db.execute("SELECT session FROM chats WHERE project = ? AND account = ? AND id = ?",
                              (self.project, account, chat)).fetchone()
        if chat and row is None:
            raise Problem("stale")
        if action == "read":
            return self.snapshot(account, chat)

        last = self.db.execute("SELECT max(id) FROM turns WHERE chat = ?", (chat,)).fetchone()[0] or 0
        if turn != last:
            raise Problem("stale")
        if action == "watch":
            if turn and self.running == turn:
                return {"running": turn}
        elif action == "stop":
            if turn and self.running == turn:
                await self.stop()
                with self.db:
                    self.db.execute("UPDATE turns SET state = 'stopped' WHERE id = ?", (turn,))
        elif self.running:
            raise Problem("busy")
        elif action == "delete" and chat:
            with self.db:
                self.db.execute("DELETE FROM chats WHERE id = ?", (chat,))
            chat = None
        elif action == "send":
            prompt = args.get("prompt")
            if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 32768:
                raise Problem("invalid")
            cli, roster, context, _ = await asyncio.wait_for(self.check(), 15)
            selected = next(a for a in self.roster if a["id"] == account)
            if context != self.context or selected not in roster:
                raise Problem("stale")
            if row and not row["session"]:
                raise Problem("missing")
            with self.db:
                if not chat:
                    chat = uuid.uuid4().hex
                    self.db.execute("INSERT INTO chats(id, project, account, title) VALUES(?, ?, ?, ?)",
                                    (chat, self.project, account, " ".join(prompt.split())[:64]))
                # The durable default is also the recovery state after a crash.
                turn = self.db.execute("INSERT INTO turns(chat, prompt) VALUES(?, ?)", (chat, prompt)).lastrowid
            self.running = turn
            self.task = asyncio.create_task(self.run(cli, account, chat, row and row["session"], turn, prompt))
        else:
            raise Problem("invalid")
        return self.snapshot(account, chat)


async def dispatch(service, request):
    method, params = request.get("method"), request.get("params") or {}
    if method == "initialize":
        return {"protocolVersion": params["protocolVersion"], "capabilities": {"tools": {}},
                "serverInfo": {"name": "project-chat", "version": "0.1.0"}}
    if method == "tools/list":
        return {"tools": [TOOL]}
    if method == "ping":
        return {}
    if method == "tools/call" and params.get("name") == TOOL["name"]:
        try:
            data = await service.call(params.get("arguments") or {})
        except Problem as error:
            data = {"error": str(error)}
        except (OSError, sqlite3.Error):
            data = {"error": "storage"}
        except (asyncio.TimeoutError, KeyError, ValueError, TypeError, AttributeError):
            data = {"error": "offline"}
        return {"content": [], "structuredContent": data, "isError": "error" in data}


async def serve():
    service = Chat(sys.argv[1])
    loop, main = asyncio.get_running_loop(), asyncio.current_task()
    inbox = asyncio.Queue()

    def read():
        # Stdin is a pipe on all three platforms. EOF cancels even a preflight
        # check so disabling the plugin cannot dispatch a delayed message.
        with open(0, "rb", closefd=False) as stream:
            for line in stream:
                loop.call_soon_threadsafe(inbox.put_nowait, line)
        loop.call_soon_threadsafe(main.cancel)

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: loop.call_soon_threadsafe(main.cancel))
    threading.Thread(target=read, daemon=True).start()
    try:
        while True:
            request = json.loads(await inbox.get())
            if "id" not in request:
                continue
            result = await dispatch(service, request)
            reply = {"jsonrpc": "2.0", "id": request["id"]}
            if result is None:
                reply["error"] = {"code": -32601, "message": "Method not found"}
            else:
                reply["result"] = result
            print(json.dumps(reply, ensure_ascii=False), flush=True)
    finally:
        await service.stop()
        if service.db:
            service.db.close()


if __name__ == "__main__":
    os.umask(0o077)
    with contextlib.suppress(asyncio.CancelledError, BrokenPipeError):
        asyncio.run(serve())
