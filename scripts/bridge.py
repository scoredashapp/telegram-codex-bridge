#!/usr/bin/env python3
"""Owner-only Telegram webhook, notifications and local Codex work queue."""

import argparse
from contextlib import contextmanager
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from codex_rpc import Codex, CodexError
from panel import HELP, Panel, markup

HOME = Path(os.environ.get("TELEGRAM_CODEX_HOME", "~/.config/telegram-codex-bridge")).expanduser()
ENDPOINT = "/telegram/webhook"
TOKEN = re.compile(r"\b[0-9]{6,16}:[A-Za-z0-9_-]{30,}\b")
class BridgeError(Exception):
    pass


class Bridge(Panel):
    error_type = BridgeError

    def __init__(self, home=HOME):
        self.home = home
        path = home / "config.json"
        if path.stat().st_mode & 0o077:
            raise BridgeError("Protect config.json with chmod 600.")
        self.config = json.loads(path.read_text())
        self.projects = {key: Path(value).expanduser().resolve()
                         for key, value in self.config["projects"].items()}
        self.default = self.config["default_project"]
        self.token = self.config["bot_token"]
        self.chat = int(self.config["chat_id"])
        self.user = int(self.config.get("user_id", self.chat))
        self.secret = self.config["webhook_secret"]
        if self.chat <= 0 or self.chat != self.user or not re.fullmatch(r"[A-Za-z0-9_-]{24,256}", self.secret):
            raise BridgeError("Configure a private owner chat and a random webhook secret.")
        if (self.default not in self.projects or not TOKEN.fullmatch(self.token)
                or any(not re.fullmatch(r"[a-zA-Z0-9_-]{1,20}", key) for key in self.projects)):
            raise BridgeError("Configure the bot token and default project.")
        with self.db() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS inbox (
                    update_id INTEGER PRIMARY KEY, content TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'queued'
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, project TEXT NOT NULL, prompt TEXT NOT NULL,
                    thread TEXT, state TEXT NOT NULL DEFAULT 'queued', progress TEXT, reply TEXT,
                    created INTEGER NOT NULL DEFAULT (unixepoch())
                );
                CREATE TABLE IF NOT EXISTS questions (
                    id TEXT PRIMARY KEY, message_id INTEGER UNIQUE, expires INTEGER NOT NULL, answer TEXT,
                    project TEXT, thread TEXT
                );
                CREATE TABLE IF NOT EXISTS sent (id TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            """)
            db.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(questions)")}
            for column in ("project","thread"):
                if column not in columns:
                    db.execute(f"ALTER TABLE questions ADD COLUMN {column} TEXT")

    @contextmanager
    def db(self):
        conn = sqlite3.connect(self.home / "bridge.sqlite", timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def safe(self, value):
        value = str(value).replace(self.token, "[redacted]").replace(self.secret, "[redacted]")
        return TOKEN.sub("[redacted]",value)

    def telegram(self, method, data=None):
        request = urllib.request.Request(
            "https://api.telegram.org/bot" + self.token + "/" + method,
            data=json.dumps(data or {}).encode(), headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                packet = json.load(response)
        except urllib.error.HTTPError as error:
            try:
                description = json.load(error).get("description", "")
            except (ValueError, OSError):
                description = ""
            raise BridgeError(f"Telegram {method} returned HTTP {error.code}: {self.safe(description)}") from None
        except (OSError, ValueError):
            raise BridgeError(f"Telegram {method} could not be reached.") from None
        if not packet.get("ok"):
            raise BridgeError(f"Telegram {method} rejected the request.")
        return packet["result"]

    def send(self, text, **extra):
        return self.telegram("sendMessage", {"chat_id": self.chat, "text": self.safe(text)[:3900], **extra})

    def notify(self, event, text):
        key = hashlib.sha256(event.encode()).hexdigest()
        with self.db() as db:
            if not db.execute("INSERT OR IGNORE INTO sent VALUES (?)", (key,)).rowcount:
                return False
        self.send(text)
        return True

    def ask(self, text, minutes, project=None, thread=None, choices=False):
        question = secrets.token_hex(4)
        with self.db() as db:
            db.execute("INSERT INTO questions (id,expires,project,thread) VALUES (?,?,?,?)",
                       (question,time.time()+minutes*60,project,thread))
        try:
            buttons = markup([[("✅ Yes",f"answer:{question}:yes"),("❌ No",f"answer:{question}:no")]])
            directions = "Tap Yes or No, or reply to this message." if choices else "Reply to this message."
            message = self.send(f"Question {question}\n\n{text}\n\n{directions}",
                                reply_markup=buttons if choices else {"force_reply":True})
        except BridgeError:
            with self.db() as db:
                db.execute("DELETE FROM questions WHERE id=?", (question,))
            raise
        with self.db() as db:
            db.execute("UPDATE questions SET message_id=? WHERE id=?", (message["message_id"],question))
        return question

    def answer(self, key, value, reply_to=None):
        field, identifier = ("message_id", reply_to) if reply_to is not None else ("id", key)
        where = " AND id=?" if reply_to is not None and key else ""
        criteria = (key,) if where else ()
        with self.db() as db:
            row = db.execute(
                f"UPDATE questions SET answer=? WHERE {field}=? AND answer IS NULL AND expires>?{where} RETURNING project,thread",
                (value,identifier,time.time(),*criteria)).fetchone()
            if row and row["project"] and row["thread"]:
                db.execute("UPDATE jobs SET state='answered' WHERE thread=? AND state='awaiting reply'", (row["thread"],))
                db.execute("INSERT INTO jobs (kind,project,prompt,thread) VALUES ('run',?,?,?)",
                           (row["project"],"Owner reply to your pending question: "+value,row["thread"]))
            return row is not None

    def receive(self, update):
        if not isinstance(update, dict):
            return
        ident = update.get("update_id")
        callback = update.get("callback_query")
        if isinstance(callback,dict):
            message = callback.get("message")
            sender = callback.get("from")
            action = callback.get("data")
            if (not isinstance(action,str) or not 0<len(action.encode())<=64
                    or not isinstance(callback.get("id"),str)
                    or not isinstance(message,dict) or type(message.get("message_id")) is not int):
                return
            entry = {"callback":callback}
        else:
            message = update.get("message")
            if not isinstance(message,dict):
                return
            sender = message.get("from")
            text = message.get("text")
            if not isinstance(text,str) or not text.strip() or len(text)>4096:
                return
            entry = message
        chat = message.get("chat")
        if type(ident) is not int or not isinstance(chat,dict) or not isinstance(sender,dict):
            return
        if chat.get("type") != "private" or chat.get("id") != self.chat or sender.get("id") != self.user or sender.get("is_bot"):
            return
        with self.db() as db:
            db.execute("INSERT OR IGNORE INTO inbox (update_id,content) VALUES (?,?)", (ident,json.dumps(entry)))

    def status(self, project):
        with self.db() as db:
            rows = db.execute("SELECT * FROM jobs WHERE project=? ORDER BY id DESC LIMIT 5", (project,)).fetchall()
        if not rows:
            return f"{project}: no Telegram tasks yet. Use /chats {project} for local Codex chats."
        labels = {"commandExecution":"running a command","fileChange":"editing files","plan":"planning",
                  "agentMessage":"writing a response"}
        return f"{project} — recent work\n" + "\n".join(
            f"#{row['id']} · {row['state']} · {labels.get(row['progress'], row['kind'])}"
            + (f" · {row['thread']}" if row['thread'] else "") for row in rows)

    def queue_job(self, kind, project, prompt="", thread=None):
        with self.db() as db:
            return db.execute("INSERT INTO jobs (kind,project,prompt,thread) VALUES (?,?,?,?)",
                              (kind,project,prompt,thread)).lastrowid

    def dispatch(self, message):
        if "callback" in message:
            self.dispatch_callback(message["callback"])
            return
        text = message["text"].strip()
        project = self.current_project()
        reply = message.get("reply_to_message")
        if isinstance(reply,dict) and type(reply.get("message_id")) is int:
            if self.answer(None,text,reply["message_id"]):
                self.panel("✅ Reply recorded. The task can continue.")
                return
            if re.match(r"^Question [a-f0-9]{8}\n", str(reply.get("text",""))):
                self.panel("That question has expired or already has a reply.")
                return
        command, _, rest = text.partition(" ")
        command = command.split("@",1)[0].lower()
        if command in {"/start","/panel"}:
            self.set_preference("panel_input",None)
            self.panel(f"📁 Active project · {project}\nChoose an action below.")
            return
        if command == "/help":
            self.panel(HELP)
            return
        if command == "/projects":
            choices = [[(("✅ " if key==project else "📁 ")+key,"project:"+key)] for key in sorted(self.projects)]
            self.panel("📁 Choose a project.",choices+[[("🏠 Home","home")]])
            return
        if command == "/answer":
            key, _, value = rest.strip().partition(" ")
            ok = bool(value.strip()) and self.answer(key,value.strip())
            self.panel("✅ Reply recorded." if ok else "Reply to the question or use /answer followed by its ID and your reply.")
            return
        progress_question = re.search(r"^(?:status|progress)(?:\s+update)?\s*\??$|what are you (?:working|doing)|कितना काम बाकी|कहाँ काम|क्या काम कर", text, re.I)
        if command == "/status" or (progress_question and not text.startswith("/")):
            project = (rest.strip() if command == "/status" else "") or project
            self.panel(self.status(project) if project in self.projects else "Unknown project. See /projects.")
            return
        if command in {"/chats","/continue"} and (command == "/chats" or not rest.strip()):
            project = rest.strip() or project
            kind,prompt,thread = "chats","",None
        elif command == "/new" and not rest.strip():
            self.request_input(project)
            return
        elif command in {"/new","/continue"}:
            project, _, prompt = rest.strip().partition(" ")
            kind,thread = "run",None
            if command == "/continue":
                thread, _, prompt = prompt.strip().partition(" ")
                if not re.fullmatch(r"[a-fA-F0-9-]{36}",thread):
                    self.panel("Use /continue project chat-id task or pick a chat from 💬 Chats.")
                    return
            if not prompt.strip():
                self.panel("Provide a project and task or use ➕ New task.")
                return
        elif text.startswith("/"):
            self.panel(HELP)
            return
        else:
            mode = self.input_mode()
            project,thread = (mode["project"],mode["thread"]) if mode else (project,None)
            kind,prompt = "run",text
        if project not in self.projects:
            self.panel("Unknown project. See /projects.")
            return
        self.set_preference("panel_project",project)
        self.set_preference("panel_input",None)
        job = self.queue_job(kind,project,prompt,thread)
        self.panel(f"💬 Loading chats for {project}…" if kind=="chats" else
                   f"⏳ Task #{job} queued · {project}\nTap 📊 Status for progress.")

    def take(self, table, kind):
        key = "update_id" if table == "inbox" else "id"
        where = " AND kind=?" if kind else ""
        params = (kind,) if kind else ()
        with self.db() as db:
            return db.execute(
                f"UPDATE {table} SET state='running' WHERE {key}=(SELECT {key} FROM {table} "
                f"WHERE state='queued'{where} ORDER BY {key} LIMIT 1) RETURNING *",params).fetchone()

    def work(self, table, kind=None):
        while True:
            row = self.take(table,kind)
            if not row:
                time.sleep(.35)
                continue
            key = "update_id" if table == "inbox" else "id"
            if table == "inbox":
                try:
                    self.dispatch(json.loads(row["content"]))
                except BridgeError as error:
                    print(self.safe(error),file=sys.stderr,flush=True)
                finally:
                    with self.db() as db:
                        # Keep only the update ID for retry deduplication.
                        db.execute("UPDATE inbox SET state='done',content='' WHERE update_id=?", (row[key],))
                continue
            job = row[key]
            success = False
            threads = []
            try:
                project = self.projects[row["project"]]
                if not project.is_dir():
                    raise BridgeError("The project directory is unavailable.")
                with Codex(self.config.get("codex","codex")) as codex:
                    if kind == "chats":
                        threads = codex.list_chats(project)
                        output = "\n".join(
                            f"{thread.get('name') or thread.get('preview') or 'Untitled'}\n{thread['id']}"
                            for thread in threads) or "No local Codex chats found for this project."
                    else:
                        def update(field, value):
                            with self.db() as db:
                                db.execute(f"UPDATE jobs SET {field}=? WHERE id=?", (value,job))
                        output = codex.run(project,row["prompt"],row["thread"],
                                           lambda value:update("thread",value),
                                           lambda value:update("progress",value),
                                           int(self.config.get("task_timeout",900)))
                success = True
            except (CodexError, BridgeError, OSError) as error:
                output = self.safe(error)
            except Exception:
                output = "The bridge could not process this Codex task."
            output = self.safe(output)[:3500]
            with self.db() as db:
                db.execute("UPDATE jobs SET state=?,reply=? WHERE id=?",
                           ("done" if success else "failed",output,job))
                thread = db.execute("SELECT thread FROM jobs WHERE id=?", (job,)).fetchone()[0]
            try:
                if success and thread and output.startswith(("TELEGRAM_QUESTION:","TELEGRAM_CONFIRM:")):
                    question = output.partition(":")[2].strip()
                    if question:
                        self.ask(question,120,row["project"],thread,output.startswith("TELEGRAM_CONFIRM:"))
                        with self.db() as db:
                            db.execute("UPDATE jobs SET state='awaiting reply' WHERE id=?",(job,))
                        continue
                if success and kind == "chats":
                    self.show_chats(row["project"],threads)
                else:
                    icon = "✅" if success else "⚠️"
                    self.panel(f"{icon} #{job} {'finished' if success else 'failed'} · {row['project']}\n\n" + output,
                               background=True,project=row["project"])
            except BridgeError as error:
                print(self.safe(error),file=sys.stderr,flush=True)

    def serve(self):
        bridge = self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def finish_code(self, code):
                self.send_response(code)
                self.send_header("Content-Length","0")
                self.end_headers()

            def do_GET(self):
                self.finish_code(204 if self.path == "/health" else 404)

            def do_POST(self):
                if self.path != ENDPOINT:
                    self.finish_code(404)
                    return
                secret = self.headers.get("X-Telegram-Bot-Api-Secret-Token","")
                if not hmac.compare_digest(secret.encode(), bridge.secret.encode()):
                    self.finish_code(403)
                    return
                try:
                    size = int(self.headers.get("Content-Length","0"))
                    if not 0<size<=65536:
                        self.finish_code(413)
                        return
                    update = json.loads(self.rfile.read(size))
                    bridge.receive(update)
                except (ValueError, UnicodeError):
                    self.finish_code(400)
                    return
                self.finish_code(204)

        class Server(HTTPServer):
            def get_request(self):
                sock,address = super().get_request()
                sock.settimeout(5)
                return sock,address

        with Server(("127.0.0.1",int(self.config.get("port",8894))),Handler) as server:
            with self.db() as db:
                # Do not re-run an interrupted external operation automatically.
                db.execute("UPDATE jobs SET state='interrupted' WHERE state='running'")
                db.execute("UPDATE inbox SET state='done',content='' WHERE state='running'")
            for table,kind in [("inbox",None),("jobs","run"),("jobs","chats")]:
                threading.Thread(target=self.work,args=(table,kind),daemon=True).start()
            server.serve_forever()

    def register(self, url):
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise BridgeError("Provide a public HTTPS endpoint.")
        url = url.rstrip("/")
        if not url.endswith(ENDPOINT):
            url += ENDPOINT
        current = self.telegram("getWebhookInfo").get("url","")
        with self.db() as db:
            previous = db.execute("SELECT value FROM meta WHERE key='webhook'").fetchone()
        if current and current != url and (not previous or current != previous[0]):
            raise BridgeError("The bot already has an unrelated webhook. Remove it explicitly before connecting this bridge.")
        self.telegram("setWebhook",{"url":url,"secret_token":self.secret,"allowed_updates":["message","callback_query"],
                                    "max_connections":4})
        with self.db() as db:
            db.execute("INSERT OR REPLACE INTO meta VALUES ('webhook',?)",(url,))
        return url

    def quick_tunnel(self):
        command = [self.config.get("cloudflared","cloudflared"),"tunnel","--no-autoupdate",
                   "--protocol", "http2", "--url",f"http://127.0.0.1:{int(self.config.get('port',8894))}"]
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) as proc:
            try:
                url = None
                for line in proc.stdout:
                    url = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com",line)
                    if url:
                        break
                if not url:
                    raise BridgeError("Cloudflare did not provide a tunnel URL.")
                print("Checking temporary tunnel "+url[0],flush=True)
                def drain():
                    try:
                        for line in proc.stdout:
                            if "Registered tunnel connection" in line or " ERR " in line:
                                print(line.strip(),file=sys.stderr,flush=True)
                    except ValueError:
                        pass
                threading.Thread(target=drain,daemon=True).start()
                last_code = "unreachable"
                for _ in range(12):
                    try:
                        with urllib.request.urlopen(url[0]+"/health",timeout=8) as response:
                            if response.status == 204:
                                print("Webhook registered at "+self.register(url[0]),flush=True)
                                break
                    except urllib.error.HTTPError as error:
                        last_code = str(error.code)
                    except OSError:
                        pass
                    time.sleep(3)
                else:
                    raise BridgeError("The tunnel endpoint is not ready ("+last_code+").")
                proc.wait()
                raise BridgeError("The temporary tunnel stopped.")
            finally:
                if proc.poll() is None:
                    proc.terminate()


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="action",required=True)
    sub.add_parser("serve")
    sub.add_parser("quick-tunnel")
    sub.add_parser("webhook-info")
    sub.add_parser("install-menu")
    sub.add_parser("panel")
    register = sub.add_parser("register")
    register.add_argument("url")
    notify = sub.add_parser("notify")
    notify.add_argument("--event",required=True)
    notify.add_argument("--text",required=True)
    ask = sub.add_parser("ask")
    ask.add_argument("--text",required=True)
    ask.add_argument("--minutes",type=int,default=30,choices=range(1,121),metavar="1–120")
    ask.add_argument("--yes-no",action="store_true")
    answer = sub.add_parser("reply")
    answer.add_argument("question_id")
    args = parser.parse_args()
    try:
        bridge = Bridge()
        if args.action == "serve":
            bridge.serve()
        elif args.action == "quick-tunnel":
            bridge.quick_tunnel()
        elif args.action == "install-menu":
            bridge.install_menu()
            print("Private command menu installed.")
        elif args.action == "panel":
            bridge.panel(f"📁 Active project · {bridge.current_project()}\nChoose an action below.")
            print("Control panel updated.")
        elif args.action == "webhook-info":
            info = bridge.telegram("getWebhookInfo")
            print(json.dumps({k:info.get(k) for k in ("url","pending_update_count","last_error_message")}))
        elif args.action == "register":
            print(bridge.register(args.url))
        elif args.action == "notify":
            print("Accepted by Telegram." if bridge.notify(args.event,args.text) else "Event already attempted.")
        elif args.action == "ask":
            print(bridge.ask(args.text,args.minutes,choices=args.yes_no))
        else:
            with bridge.db() as db:
                saved = db.execute("SELECT answer,expires FROM questions WHERE id=?", (args.question_id,)).fetchone()
            if saved and saved["answer"] is not None:
                print(saved["answer"])
            else:
                print("Pending" if saved and saved["expires"]>time.time() else "Expired or unknown")
                return 2
    except BridgeError as error:
        print(error,file=sys.stderr)
        return 1
    except (OSError,ValueError,KeyError,sqlite3.Error):
        print("Bridge configuration or local service is unavailable.",file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
