import unittest
from pathlib import Path

from telegram_codex_bot import (
    AttachmentSpec,
    ChatState,
    attachment_destination,
    attachment_storage_root,
    build_prompt_with_uploads,
    codex_command,
    extract_attachment_specs,
    extract_event_text,
)


class CodexParsingTests(unittest.TestCase):
    def test_extracts_codex_exec_agent_message_and_thread_id(self):
        event = {
            "type": "item.completed",
            "thread_id": "019e9e59-72de-7c31-9e20-b4debfee551e",
            "item": {"id": "item_0", "type": "agent_message", "text": "OK"},
        }

        text, session_id = extract_event_text(event)

        self.assertEqual(text, "OK")
        self.assertEqual(session_id, "019e9e59-72de-7c31-9e20-b4debfee551e")

    def test_new_codex_command_uses_supported_exec_options(self):
        state = ChatState(cwd="/tmp", sandbox="read-only")

        cmd = codex_command(state, "hello")

        self.assertEqual(cmd[:3], ["codex", "exec", "--json"])
        self.assertIn("--cd", cmd)
        self.assertIn("--sandbox", cmd)
        self.assertNotIn("--ask-for-approval", cmd)

    def test_resume_command_uses_saved_thread_id(self):
        state = ChatState(session_id="thread-1")

        cmd = codex_command(state, "continue")

        self.assertEqual(cmd, ["codex", "exec", "resume", "--json", "thread-1", "continue"])


class AttachmentHandlingTests(unittest.TestCase):
    def test_extracts_document_and_photo_attachment_specs(self):
        message = {
            "message_id": 17,
            "document": {
                "file_id": "doc-file-id",
                "file_name": "../../report final.pdf",
            },
            "photo": [
                {"file_id": "photo-small", "width": 20, "height": 20, "file_size": 20},
                {"file_id": "photo-large", "width": 200, "height": 200, "file_size": 200},
            ],
        }

        specs = extract_attachment_specs(message)

        self.assertEqual([spec.file_id for spec in specs], ["doc-file-id", "photo-large"])
        self.assertEqual(specs[0].filename, "report_final.pdf")
        self.assertEqual(specs[1].filename, "photo_17_1.jpg")

    def test_attachment_destination_uses_chat_inbox_and_sanitized_filename(self):
        state = ChatState(cwd="/tmp/telegram-bot")
        spec = AttachmentSpec("file-id", "../bad name?.txt", "document")

        destination = attachment_destination(state, 42, 7, spec, 0)

        self.assertEqual(destination.parent, Path("/tmp/telegram-bot/telegram_uploads/42"))
        self.assertEqual(destination.name, "7_0_bad_name_.txt")

    def test_build_prompt_with_uploads_includes_path_list(self):
        prompt = build_prompt_with_uploads("Please inspect these files", [Path("/tmp/a.txt"), Path("/tmp/b.pdf")])

        self.assertIn("The user uploaded these local files:", prompt)
        self.assertIn("- /tmp/a.txt", prompt)
        self.assertIn("- /tmp/b.pdf", prompt)
        self.assertIn("User message:", prompt)

    def test_chat_state_round_trip_keeps_upload_settings(self):
        state = ChatState(
            session_id="thread-1",
            cwd="/tmp/work",
            inbox_dir="/tmp/inbox",
            pending_uploads=["/tmp/inbox/1.txt"],
            model="gpt-4.1",
            profile="default",
            sandbox="danger-full-access",
            search=True,
        )

        round_tripped = ChatState.from_dict(state.to_dict())

        self.assertEqual(round_tripped.inbox_dir, "/tmp/inbox")
        self.assertEqual(round_tripped.pending_uploads, ["/tmp/inbox/1.txt"])
        self.assertEqual(round_tripped.sandbox, "danger-full-access")

    def test_attachment_storage_root_uses_explicit_inbox_when_set(self):
        state = ChatState(cwd="/tmp/work", inbox_dir="/tmp/custom-inbox")

        self.assertEqual(attachment_storage_root(state), Path("/tmp/custom-inbox"))


if __name__ == "__main__":
    unittest.main()
