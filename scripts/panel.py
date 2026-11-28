"""Telegram's editable owner panel and command menu."""

import json
import re
import threading
import time


COMMANDS = [
    ("panel", "🎛 Open the control panel"),
    ("status", "📊 Check task progress"),
    ("projects", "📁 Switch projects"),
    ("chats", "💬 Browse Codex chats"),
    ("new", "➕ Start a new task"),
    ("continue", "▶ Continue a chat"),
    ("answer", "✍ Reply to a question"),
    ("help", "❔ Show help"),
]
ROOT = [
    [("📊 Status","status"),("📁 Projects","projects")],
    [("💬 Chats","chats"),("➕ New task","new")],
    [("📋 Results","results"),("❔ Help","help")],
]
BACK = [("🏠 Home","home")]
HELP = """❔ How to use the panel

• Choose 📁 Projects to switch workspaces.
• Tap ➕ New task, then type your task.
• Open 💬 Chats and pick a chat to continue it.
• Use 📊 Status to refresh or 📋 Results to view a job.
• Reply to a question in its message, or tap its choice buttons.

Use the Menu beside the input field to open these commands anytime."""


def markup(rows):
    return {"inline_keyboard":[[{"text":label,"callback_data":action} for label,action in row]
                               for row in rows]}


class Panel:
    panel_lock = threading.RLock()

    def preference(self, key, default=None):
        with self.db() as db:
            record = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return record[0] if record else default

    def set_preference(self, key, value):
        with self.db() as db:
            if value is None:
                db.execute("DELETE FROM meta WHERE key=?", (key,))
            else:
                db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)",(key,str(value)))

    def current_project(self):
        project = self.preference("panel_project",self.default)
        return project if project in self.projects else self.default

    def panel(self, body, rows=None, background=False, project=None):
        with self.panel_lock:
            if background and (self.input_mode() or (project and project != self.current_project())):
                return
            text = self.safe("🎛 Codex Control Panel\n\n" + body)[:3800]
            keyboard = markup(ROOT if rows is None else rows)
            previous = self.preference("panel_message")
            if previous:
                try:
                    self.telegram("editMessageText", {"chat_id":self.chat,"message_id":int(previous),
                                  "text":text,"reply_markup":keyboard})
                    return
                except self.error_type as error:
                    detail = str(error).lower()
                    if "message is not modified" in detail:
                        return
                    if "message to edit not found" not in detail and "message can't be edited" not in detail:
                        raise
            sent = self.send(text,reply_markup=keyboard)
            self.set_preference("panel_message",sent["message_id"])

    def install_menu(self):
        self.telegram("setMyCommands",{
            "scope":{"type":"chat","chat_id":self.chat},
            "commands":[{"command":command,"description":label} for command,label in COMMANDS],
        })
        self.telegram("setChatMenuButton",{"chat_id":self.chat,"menu_button":{"type":"commands"}})

    def input_mode(self):
        raw = self.preference("panel_input")
        if raw:
            state = json.loads(raw)
            if state["expires"] > time.time() and state["project"] in self.projects:
                return state
        return None

    def request_input(self, project, thread=None):
        self.set_preference("panel_input",json.dumps({"project":project,"thread":thread,
                                                     "expires":time.time()+600}))
        action = "Continue this chat" if thread else "Start a new task"
        self.panel(f"✍ {action} · {project}\n\nType your instructions in the message field.",
                   [[("✖ Cancel","cancel")],BACK])

    def show_results(self, project, job=None):
        with self.db() as db:
            if job:
                rows = db.execute("SELECT id,state,reply FROM jobs WHERE project=? AND id=?",
                                  (project,job)).fetchall()
            else:
                rows = db.execute("SELECT id,state,reply FROM jobs WHERE project=? AND kind='run' ORDER BY id DESC LIMIT 6",
                                  (project,)).fetchall()
        if not rows:
            self.panel(f"📋 {project}\nNo results yet.",[BACK])
        elif job:
            row = rows[0]
            self.panel(f"📋 #{row['id']} · {project} · {row['state']}\n\n" +
                       (row["reply"] or "The result is not available yet."),
                       [[("🔄 Refresh","job:"+str(job)),("📋 Results","results")],BACK])
        else:
            labels = [[(f"#{row['id']} · {row['state']}",f"job:{row['id']}")] for row in rows]
            self.panel(f"📋 {project}\nSelect a task to view its result.",labels+[BACK])

    def show_chats(self, project, threads):
        keyboard = []
        for thread in threads:
            ident = thread["id"]
            if re.fullmatch(r"[a-fA-F0-9-]{36}",ident):
                name = self.safe(thread.get("name") or thread.get("preview") or "Untitled").split("\n")[0][:34]
                keyboard.append([("💬 "+name,"chat:"+project+":"+ident)])
        body = f"💬 {project}\n" + ("Choose a chat to continue." if keyboard else "No local Codex chats found.")
        self.panel(body,keyboard+[[("🔄 Refresh","chats"),("➕ New task","new")],BACK],
                   background=True,project=project)

    def dispatch_callback(self, callback):
        message_id = callback["message"]["message_id"]
        action = callback["data"]
        callback_id = callback["id"]
        if action.startswith("answer:"):
            _, _, remainder = action.partition(":")
            key, _, value = remainder.partition(":")
            if value not in {"yes","no"} or not re.fullmatch(r"[a-f0-9]{8}",key):
                return
            accepted = self.answer(key,value,reply_to=message_id)
            self.telegram("answerCallbackQuery", {"callback_query_id":callback_id,
                          "text":"Reply recorded." if accepted else "Question already answered or expired."})
            if accepted:
                self.telegram("editMessageReplyMarkup",{"chat_id":self.chat,"message_id":message_id,
                              "reply_markup":markup([])})
            return
        if str(message_id) != self.preference("panel_message"):
            self.telegram("answerCallbackQuery",{"callback_query_id":callback_id,"text":"Open the latest panel."})
            return
        self.telegram("answerCallbackQuery",{"callback_query_id":callback_id})
        project = self.current_project()
        if action.startswith("project:"):
            choice = action.split(":",1)[1]
            if choice in self.projects:
                self.set_preference("panel_project",choice)
                self.set_preference("panel_input",None)
                self.panel(f"📁 Active project · {choice}\nChoose an action below.")
        elif action.startswith("chat:") and action.count(":") == 2:
            _,selected,thread = action.split(":",2)
            if selected in self.projects and re.fullmatch(r"[a-fA-F0-9-]{36}",thread):
                self.request_input(selected,thread)
        elif action.startswith("job:") and action[4:].isdigit():
            self.show_results(project,int(action[4:]))
        elif action in {"home","cancel"}:
            self.set_preference("panel_input",None)
            self.panel(f"📁 Active project · {project}\nChoose an action below.")
        elif action == "projects":
            keys = [[(("✅ " if key==project else "📁 ")+key,"project:"+key)] for key in sorted(self.projects)]
            self.panel("📁 Choose a project.",keys+[BACK])
        elif action == "status":
            self.panel(self.status(project),[[("🔄 Refresh","status"),("📋 Results","results")],BACK])
        elif action == "results":
            self.show_results(project)
        elif action == "new":
            self.request_input(project)
        elif action == "chats":
            self.queue_job("chats",project)
            self.panel(f"💬 Loading chats for {project}…", [BACK])
        elif action == "help":
            self.panel(HELP,[BACK])
