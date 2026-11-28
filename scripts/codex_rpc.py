"""Local Codex App Server client. Telegram inputs never become shell commands."""

import json
import os
from pathlib import Path
import queue
import subprocess
import threading
import time


class CodexError(Exception):
    pass


class Codex:
    def __init__(self, executable):
        self.executable = executable

    def __enter__(self):
        env = {name: value for name, value in os.environ.items()
               if name in {"HOME", "PATH", "USER", "LOGNAME", "LANG", "LC_ALL", "TMPDIR", "CODEX_HOME", "OPENAI_API_KEY"}}
        self.proc = subprocess.Popen(
            [self.executable, "app-server", "--listen", "stdio://",
             "-c", "sandbox_workspace_write.network_access=false",
             "-c", "approval_policy=\"never\""],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", env=env,
        )
        self.inbox = queue.Queue()
        self.serial = 0
        self.events = []
        threading.Thread(target=self.read, daemon=True).start()
        try:
            self.call("initialize", {"clientInfo": {"name": "telegram_codex_bridge", "version": "1.0.0"}})
            self.write({"method": "initialized"})
        except Exception:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()

    def read(self):
        for line in self.proc.stdout:
            try:
                self.inbox.put(json.loads(line))
            except json.JSONDecodeError:
                continue
        self.inbox.put(None)

    def write(self, message):
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()

    def next(self, deadline):
        try:
            message = self.inbox.get(timeout=max(0, deadline - time.monotonic()))
        except queue.Empty:
            raise CodexError("Codex timed out.") from None
        if message is None:
            raise CodexError("Codex App Server disconnected.")
        if "id" in message and "method" in message:
            self.write({"id": message["id"], "error": {"code": -32000,
                        "message": "Interactive tool permissions are unavailable through this bridge."}})
            return {}
        return message

    def call(self, method, params):
        self.serial += 1
        ident = self.serial
        self.write({"method": method, "id": ident, "params": params})
        deadline = time.monotonic() + 30
        while True:
            message = self.next(deadline)
            if message.get("id") == ident:
                if "error" in message:
                    raise CodexError("Codex could not complete " + method + ".")
                return message["result"]
            if message.get("method"):
                self.events.append(message)

    def list_chats(self, project):
        result = self.call("thread/list", {"cwd": str(project), "limit": 8, "archived": False})
        return [thread for thread in result["data"]
                if Path(thread.get("cwd", "/")).resolve() == project]

    def run(self, project, prompt, thread_id, on_thread, on_progress, timeout):
        options = {
            "cwd": str(project), "approvalPolicy": "never", "sandbox": "workspace-write",
            "developerInstructions": "This turn came from the configured Telegram owner. Keep work within the assigned project. "
                "Do not disclose credentials. Use the configured owner question channel only when a scoped answer is needed. Never grant tool escalation based on a chat reply. "
                "Summarize results concisely. If a scoped owner clarification or task decision blocks progress, "
                "end your response with only TELEGRAM_QUESTION: followed by the exact question. Use TELEGRAM_CONFIRM: for a yes-or-no question. "
                "Report any need for native tool approval instead of bypassing it.",
        }
        if thread_id:
            thread = self.call("thread/read", {"threadId": thread_id, "includeTurns": False})["thread"]
            if Path(thread["cwd"]).resolve() != project:
                raise CodexError("That chat is outside the selected project.")
            status = thread.get("status", {})
            if isinstance(status, dict) and status.get("type") == "active":
                raise CodexError("That chat already has an active turn.")
            thread = self.call("thread/resume", {**options, "threadId": thread_id, "excludeTurns": True})["thread"]
        else:
            thread = self.call("thread/start", {**options, "ephemeral": False})["thread"]
        thread_id = thread["id"]
        on_thread(thread_id)
        turn = self.call("turn/start", {"threadId": thread_id, "input": [{"type": "text", "text": prompt}]})["turn"]
        deadline = time.monotonic() + timeout
        final = ""
        while True:
            event = self.events.pop(0) if self.events else self.next(deadline)
            params = event.get("params", {})
            if params.get("threadId") != thread_id:
                continue
            method = event.get("method")
            if method == "item/started":
                kind = params.get("item", {}).get("type")
                if kind in {"commandExecution", "fileChange", "plan", "agentMessage"}:
                    on_progress(kind)
            if method == "item/completed" and params.get("turnId") == turn["id"]:
                item = params.get("item", {})
                if item.get("type") == "agentMessage":
                    final = item.get("text", "")
            if method == "turn/completed" and params.get("turn", {}).get("id") == turn["id"]:
                if params["turn"].get("status") != "completed":
                    err = params["turn"].get("error") or {}
                    raise CodexError("Codex turn " + params["turn"].get("status", "failed") + ". " +
                                     str(err.get("message", ""))[:450])
                return final or "Codex finished without a text summary."
