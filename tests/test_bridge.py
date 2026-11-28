import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from bridge import Bridge, BridgeError


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        home = Path(self.directory.name)
        config = home / "config.json"
        config.write_text(json.dumps({
            "bot_token": "123456789:" + "x" * 32, "chat_id": 111, "user_id": 111,
            "webhook_secret": "y" * 32, "default_project": "test", "projects": {"test": str(home)},
        }))
        config.chmod(0o600)
        self.bridge = Bridge(home)
        self.bridge.telegram = Mock(return_value={"message_id": 10})

    def test_sender_chat_and_replay(self):
        message = {"text": "/status", "chat": {"id": 111, "type": "private"}, "from": {"id": 111}}
        self.bridge.receive({"update_id": 1, "message": {**message, "from": {"id": 222}}})
        self.bridge.receive({"update_id": 2, "message": {**message, "chat": {"id": 111, "type": "group"}}})
        self.bridge.receive({"update_id": 3, "message": message})
        self.bridge.receive({"update_id": 3, "message": message})
        with self.bridge.db() as db:
            self.assertEqual([row[0] for row in db.execute("SELECT update_id FROM inbox")], [3])

    def test_reply_is_single_use_and_not_queued_as_a_task(self):
        question = self.bridge.ask("Run remaining tests?", 30)
        message = {"text":"हाँ, कर दो","reply_to_message":{"message_id":10,"text":f"Question {question}\n"}}
        self.bridge.dispatch(message)
        self.bridge.dispatch({**message,"text":"no"})
        with self.bridge.db() as db:
            self.assertEqual(db.execute("SELECT answer FROM questions").fetchone()[0],"हाँ, कर दो")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0],0)

    def test_job_question_queues_one_continuation(self):
        question = self.bridge.ask("Proceed?", 30, "test", "some-thread")
        self.assertTrue(self.bridge.answer(question,"yes"))
        self.assertFalse(self.bridge.answer(question,"no"))
        with self.bridge.db() as db:
            job = db.execute("SELECT project,thread,prompt FROM jobs").fetchone()
            self.assertEqual(tuple(job),("test","some-thread","Owner reply to your pending question: yes"))

    def test_approval_question_does_not_resume_after_expiry(self):
        question = self.bridge.ask("Proceed?", -1)
        self.assertFalse(self.bridge.answer(question,"yes"))

    def test_default_and_explicit_project_guard(self):
        self.bridge.dispatch({"text":"/new other touch anything"})
        self.bridge.dispatch({"text":"/new test check the README"})
        self.bridge.dispatch({"text":"update the status button"})
        with self.bridge.db() as db:
            jobs = db.execute("SELECT project,prompt FROM jobs ORDER BY id").fetchall()
            self.assertEqual([tuple(row) for row in jobs],[("test","check the README"),("test","update the status button")])

    def test_stable_event_and_secret_redaction(self):
        self.assertTrue(self.bridge.notify("event","Do not leak " + self.bridge.token))
        self.assertFalse(self.bridge.notify("event","duplicate"))
        self.bridge.telegram.assert_called_once()
        self.assertNotIn(self.bridge.token,self.bridge.telegram.call_args.args[1]["text"])

    def test_panel_edits_one_message_for_commands(self):
        self.bridge.dispatch({"text":"/panel"})
        self.bridge.dispatch({"text":"/status"})
        self.bridge.dispatch({"text":"/projects"})
        calls = self.bridge.telegram.call_args_list
        self.assertEqual([call.args[0] for call in calls], ["sendMessage","editMessageText","editMessageText"])
        self.assertEqual(calls[1].args[1]["message_id"],10)
        self.assertIn("inline_keyboard",calls[2].args[1]["reply_markup"])

    def test_menu_targets_only_private_owner_chat(self):
        self.bridge.install_menu()
        commands,menu = self.bridge.telegram.call_args_list
        self.assertEqual(commands.args[1]["scope"],{"type":"chat","chat_id":111})
        self.assertEqual(menu.args[1],{"chat_id":111,"menu_button":{"type":"commands"}})

    def test_callback_owner_and_prompt_state(self):
        self.bridge.dispatch({"text":"/panel"})
        callback={"id":"click","data":"new","from":{"id":111},
                  "message":{"message_id":10,"chat":{"type":"private","id":111}}}
        self.bridge.receive({"update_id":10,"callback_query":{**callback,"from":{"id":222}}})
        self.bridge.receive({"update_id":11,"callback_query":callback})
        with self.bridge.db() as db:
            queued=db.execute("SELECT content FROM inbox").fetchall()
        self.assertEqual(len(queued),1)
        self.bridge.dispatch(json.loads(queued[0][0]))
        self.assertEqual(self.bridge.input_mode()["project"],"test")
        self.bridge.dispatch({"text":"Review the README"})
        with self.bridge.db() as db:
            self.assertEqual(db.execute("SELECT prompt FROM jobs").fetchone()[0],"Review the README")
        self.assertIsNone(self.bridge.input_mode())

    def test_question_button_requires_matching_question_and_message(self):
        key = self.bridge.ask("Proceed?",30,"test","thread",choices=True)
        callback={"id":"click","data":f"answer:{key}:yes","message":{"message_id":200}}
        self.bridge.dispatch_callback(callback)
        callback["message"]["message_id"]=10
        self.bridge.dispatch_callback(callback)
        self.bridge.dispatch_callback(callback)
        with self.bridge.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0],1)
            self.assertEqual(db.execute("SELECT answer FROM questions").fetchone()[0],"yes")

    def test_unrelated_webhook_is_preserved(self):
        self.bridge.telegram.return_value = {"url":"https://existing.example/receive"}
        with self.assertRaises(BridgeError):
            self.bridge.register("https://new.example")
        self.bridge.telegram.assert_called_once_with("getWebhookInfo")


if __name__ == "__main__":
    unittest.main()
