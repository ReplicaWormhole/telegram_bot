#!/usr/bin/env python3
"""Telegram bridge for talking to the local Codex CLI."""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


DEFAULT_CONFIG = Path("/home/lev/.config/codex-telegram.env")
DEFAULT_STATE = Path(".telegram-bot-state.json")
DEFAULT_UPLOAD_ROOT = Path("telegram_uploads")
MAX_TELEGRAM_MESSAGE = 3900
VALID_SANDBOXES = {"read-only", "workspace-write", "danger-full-access"}


class BotError(RuntimeError):
    pass


def load_env_file(path: Path) -> dict[str, str]:
    if not path.exists():
        raise BotError(f"Missing config file: {path}")
    if path.stat().st_mode & 0o077:
        raise BotError(f"Config file must not be readable by group/others: {path}")

    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        values[key.strip()] = value
    return values


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


@dataclass
class ChatState:
    session_id: str | None = None
    cwd: str = field(default_factory=os.getcwd)
    inbox_dir: str | None = None
    pending_uploads: list[str] = field(default_factory=list)
    model: str | None = None
    profile: str | None = None
    sandbox: str = "workspace-write"
    search: bool = False

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ChatState":
        state = cls()
        state.session_id = data.get("session_id") or None
        state.cwd = str(data.get("cwd") or state.cwd)
        state.inbox_dir = data.get("inbox_dir") or None
        pending_uploads = data.get("pending_uploads", [])
        if isinstance(pending_uploads, list):
            state.pending_uploads = [str(path) for path in pending_uploads if str(path)]
        state.model = data.get("model") or None
        state.profile = data.get("profile") or None
        state.sandbox = data.get("sandbox") if data.get("sandbox") in VALID_SANDBOXES else state.sandbox
        state.search = bool(data.get("search", False))
        return state

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "cwd": self.cwd,
            "inbox_dir": self.inbox_dir,
            "pending_uploads": self.pending_uploads,
            "model": self.model,
            "profile": self.profile,
            "sandbox": self.sandbox,
            "search": self.search,
        }


class StateStore:
    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.Lock()
        self.is_new = not path.exists()
        self.data = self._load()

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"offset": 0, "chats": {}}
        return json.loads(self.path.read_text(encoding="utf-8"))

    def save(self) -> None:
        with self.lock:
            atomic_write_json(self.path, self.data)

    def get_offset(self) -> int:
        return int(self.data.get("offset", 0))

    def set_offset(self, offset: int) -> None:
        with self.lock:
            self.data["offset"] = offset
            atomic_write_json(self.path, self.data)

    def get_chat(self, chat_id: int) -> ChatState:
        with self.lock:
            chats = self.data.setdefault("chats", {})
            return ChatState.from_dict(chats.get(str(chat_id), {}))

    def set_chat(self, chat_id: int, state: ChatState) -> None:
        with self.lock:
            chats = self.data.setdefault("chats", {})
            chats[str(chat_id)] = state.to_dict()
            atomic_write_json(self.path, self.data)


class TelegramClient:
    def __init__(self, token: str):
        self.token = token
        self.base_url = f"https://api.telegram.org/bot{token}"
        self.file_base_url = f"https://api.telegram.org/file/bot{token}"

    def api(self, method: str, params: dict[str, Any] | None = None, timeout: int = 65) -> dict[str, Any]:
        data = urllib.parse.urlencode(params or {}).encode("utf-8")
        request = urllib.request.Request(f"{self.base_url}/{method}", data=data)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise BotError(f"Telegram HTTP {exc.code}: {body}") from exc
        except urllib.error.URLError as exc:
            raise BotError(f"Telegram request failed: {exc}") from exc
        if not payload.get("ok"):
            raise BotError(f"Telegram API error: {payload}")
        return payload

    def get_updates(self, offset: int, poll_timeout: int = 30) -> list[dict[str, Any]]:
        payload = self.api("getUpdates", {"offset": offset, "timeout": poll_timeout}, timeout=poll_timeout + 5)
        return list(payload.get("result", []))

    def send_message(self, chat_id: int, text: str) -> None:
        for part in split_message(text):
            self.api("sendMessage", {"chat_id": chat_id, "text": part}, timeout=20)

    def send_chat_action(self, chat_id: int, action: str = "typing") -> None:
        try:
            self.api("sendChatAction", {"chat_id": chat_id, "action": action}, timeout=10)
        except BotError:
            pass

    def get_file_path(self, file_id: str) -> str:
        payload = self.api("getFile", {"file_id": file_id}, timeout=20)
        result = payload.get("result") or {}
        file_path = result.get("file_path")
        if not file_path:
            raise BotError("Telegram API did not return a downloadable file path")
        return str(file_path)

    def download_file(self, file_path: str, destination: Path) -> None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        request = urllib.request.Request(f"{self.file_base_url}/{file_path}")
        try:
            with urllib.request.urlopen(request, timeout=120) as response, destination.open("wb") as handle:
                while True:
                    chunk = response.read(1024 * 256)
                    if not chunk:
                        break
                    handle.write(chunk)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise BotError(f"Telegram file download failed with HTTP {exc.code}: {body}") from exc
        except urllib.error.URLError as exc:
            raise BotError(f"Telegram file download failed: {exc}") from exc


def split_message(text: str) -> list[str]:
    if not text:
        return ["(empty response)"]
    chunks: list[str] = []
    current = text
    while len(current) > MAX_TELEGRAM_MESSAGE:
        cut = current.rfind("\n", 0, MAX_TELEGRAM_MESSAGE)
        if cut < 1000:
            cut = MAX_TELEGRAM_MESSAGE
        chunks.append(current[:cut].strip())
        current = current[cut:].strip()
    if current:
        chunks.append(current)
    return chunks


@dataclass
class AttachmentSpec:
    file_id: str
    filename: str
    kind: str


def sanitize_filename(name: str, fallback: str) -> str:
    candidate = Path(name).name.strip()
    if not candidate or candidate in {".", ".."}:
        candidate = fallback
    safe = "".join(ch if ch.isalnum() or ch in {".", "_", "-"} else "_" for ch in candidate)
    return safe or fallback


def default_attachment_name(kind: str, message_id: int, index: int) -> str:
    suffix = {
        "photo": ".jpg",
        "audio": ".mp3",
        "voice": ".ogg",
        "video": ".mp4",
        "animation": ".mp4",
        "sticker": ".webp",
        "video_note": ".mp4",
    }.get(kind, ".bin")
    return f"{kind}_{message_id}_{index}{suffix}"


def choose_largest_photo(photo_sizes: list[dict[str, Any]]) -> dict[str, Any]:
    if not photo_sizes:
        raise BotError("Telegram photo attachment did not contain a downloadable file id")
    return max(
        photo_sizes,
        key=lambda item: int(item.get("file_size") or 0) * int(item.get("width") or 0) * int(item.get("height") or 0),
    )


def extract_attachment_specs(message: dict[str, Any]) -> list[AttachmentSpec]:
    message_id = int(message.get("message_id") or 0)
    specs: list[AttachmentSpec] = []

    document = message.get("document")
    if isinstance(document, dict) and document.get("file_id"):
        filename = document.get("file_name") or default_attachment_name("document", message_id, 0)
        specs.append(AttachmentSpec(str(document["file_id"]), sanitize_filename(str(filename), f"document_{message_id}.bin"), "document"))

    photo = message.get("photo")
    if isinstance(photo, list) and photo:
        photo_candidates = [item for item in photo if isinstance(item, dict) and item.get("file_id")]
        if photo_candidates:
            best = choose_largest_photo(photo_candidates)
            specs.append(
                AttachmentSpec(
                    str(best["file_id"]),
                    default_attachment_name("photo", message_id, len(specs)),
                    "photo",
                )
            )

    for kind, fallback_ext in [
        ("audio", ".mp3"),
        ("voice", ".ogg"),
        ("video", ".mp4"),
        ("animation", ".mp4"),
        ("sticker", ".webp"),
        ("video_note", ".mp4"),
    ]:
        payload = message.get(kind)
        if isinstance(payload, dict) and payload.get("file_id"):
            filename = payload.get("file_name") or default_attachment_name(kind, message_id, len(specs))
            if "file_name" not in payload:
                filename = sanitize_filename(filename, f"{kind}_{message_id}{fallback_ext}")
            else:
                filename = sanitize_filename(str(filename), f"{kind}_{message_id}{fallback_ext}")
            specs.append(AttachmentSpec(str(payload["file_id"]), filename, kind))

    return specs


def attachment_storage_root(state: ChatState) -> Path:
    if state.inbox_dir:
        return Path(state.inbox_dir).expanduser().resolve()
    return Path(state.cwd).expanduser().resolve() / DEFAULT_UPLOAD_ROOT


def attachment_destination(state: ChatState, chat_id: int, message_id: int, spec: AttachmentSpec, index: int) -> Path:
    chat_root = attachment_storage_root(state) / str(chat_id)
    name = sanitize_filename(spec.filename, default_attachment_name(spec.kind, message_id, index))
    return chat_root / f"{message_id}_{index}_{name}"


def attachment_paths_text(paths: list[Path]) -> str:
    if not paths:
        return "(no uploaded files)"
    return "\n".join(f"- {path}" for path in paths)


def build_prompt_with_uploads(prompt: str, uploads: list[Path]) -> str:
    prompt = prompt.strip()
    if not uploads:
        return prompt
    return (
        "The user uploaded these local files:\n"
        f"{attachment_paths_text(uploads)}\n\n"
        f"User message:\n{prompt}\n\n"
        "Use the local file paths above when answering."
    )


def remove_paths(paths: list[str], removals: list[str]) -> list[str]:
    removal_set = set(removals)
    return [path for path in paths if path not in removal_set]


def codex_command(state: ChatState, prompt: str) -> list[str]:
    common = ["--json"]
    if state.model:
        common.extend(["--model", state.model])
    if state.profile:
        common.extend(["--profile", state.profile])
    if state.search:
        common.append("--search")

    if state.session_id:
        return ["codex", "exec", "resume", *common, state.session_id, prompt]

    cmd = [
        "codex",
        "exec",
        *common,
        "--cd",
        state.cwd,
        "--sandbox",
        state.sandbox,
        "--skip-git-repo-check",
        prompt,
    ]
    return cmd


def extract_event_text(event: dict[str, Any]) -> tuple[str | None, str | None]:
    """Return (message_text, session_id) from a Codex JSONL event if present."""
    session_id = event.get("thread_id") or event.get("session_id") or event.get("conversation_id")
    event_type = str(event.get("type", ""))

    if event_type in {"agent_message", "assistant_message", "final_message"}:
        text = event.get("message") or event.get("text") or event.get("content")
        return stringify_content(text), session_id

    item = event.get("item")
    if isinstance(item, dict):
        if item.get("type") in {"message", "agent_message", "assistant_message"}:
            text = item.get("content") or item.get("text")
            return stringify_content(text), session_id

    if event_type in {"error", "turn_error"}:
        return "Codex error: " + stringify_content(event.get("message") or event), session_id

    return None, session_id


def stringify_content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text") or item.get("content")
                if text:
                    parts.append(str(text))
        return "\n".join(parts)
    return str(content)


def run_codex_turn(state: ChatState, prompt: str) -> tuple[str, ChatState]:
    cmd = codex_command(state, prompt)
    process = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )

    messages: list[str] = []
    session_id = state.session_id
    assert process.stdout is not None

    for line in process.stdout:
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        text, event_session_id = extract_event_text(event)
        if event_session_id:
            session_id = str(event_session_id)
        if text:
            messages.append(text)

    stderr = process.stderr.read() if process.stderr else ""
    returncode = process.wait()
    if returncode != 0:
        detail = stderr.strip() or f"codex exited with status {returncode}"
        raise BotError(detail[-3500:])

    state.session_id = session_id
    return (messages[-1].strip() if messages else "Codex finished without a final message."), state


@dataclass
class WorkItem:
    chat_id: int
    text: str
    consumed_uploads: list[str] = field(default_factory=list)


class ChatWorker:
    def __init__(self, chat_id: int, telegram: TelegramClient, state_store: StateStore):
        self.chat_id = chat_id
        self.telegram = telegram
        self.state_store = state_store
        self.queue: queue.Queue[WorkItem] = queue.Queue()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def submit(self, text: str) -> int:
        self.queue.put(WorkItem(self.chat_id, text))
        return self.queue.qsize()

    def submit_with_uploads(self, text: str, consumed_uploads: list[str]) -> int:
        self.queue.put(WorkItem(self.chat_id, text, consumed_uploads))
        return self.queue.qsize()

    def _run(self) -> None:
        while True:
            item = self.queue.get()
            stop_typing = threading.Event()
            typing_thread = threading.Thread(target=self._typing_loop, args=(stop_typing,), daemon=True)
            typing_thread.start()
            try:
                state = self.state_store.get_chat(item.chat_id)
                response, updated_state = run_codex_turn(state, item.text)
                self.state_store.set_chat(item.chat_id, updated_state)
                self.telegram.send_message(item.chat_id, response)
            except Exception as exc:
                if item.consumed_uploads:
                    state = self.state_store.get_chat(item.chat_id)
                    state.pending_uploads = [path for path in item.consumed_uploads if path] + [
                        path for path in state.pending_uploads if path not in set(item.consumed_uploads)
                    ]
                    self.state_store.set_chat(item.chat_id, state)
                self.telegram.send_message(item.chat_id, f"Error while running Codex:\n{exc}")
            finally:
                stop_typing.set()
                self.queue.task_done()

    def _typing_loop(self, stop: threading.Event) -> None:
        while not stop.is_set():
            self.telegram.send_chat_action(self.chat_id)
            stop.wait(4.5)


class Bot:
    def __init__(self, telegram: TelegramClient, state_store: StateStore, authorized_chat_id: int):
        self.telegram = telegram
        self.state_store = state_store
        self.authorized_chat_id = authorized_chat_id
        self.workers: dict[int, ChatWorker] = {}

    def run_forever(self) -> None:
        self.discard_pending_updates_on_first_run()
        print("telegram-codex-bot: polling started", flush=True)
        while True:
            try:
                offset = self.state_store.get_offset()
                for update in self.telegram.get_updates(offset):
                    self.state_store.set_offset(int(update["update_id"]) + 1)
                    self.handle_update(update)
            except Exception as exc:
                print(f"polling error: {exc}", file=sys.stderr, flush=True)
                time.sleep(5)

    def discard_pending_updates_on_first_run(self) -> None:
        replay = os.environ.get("TELEGRAM_CODEX_REPLAY_PENDING", "").lower() in {"1", "true", "yes", "on"}
        if not self.state_store.is_new or replay:
            return
        updates = self.telegram.get_updates(0, poll_timeout=0)
        if updates:
            latest = max(int(update["update_id"]) for update in updates)
            self.state_store.set_offset(latest + 1)

    def handle_update(self, update: dict[str, Any]) -> None:
        message = update.get("message") or update.get("edited_message")
        if not isinstance(message, dict):
            return
        chat = message.get("chat") or {}
        chat_id = int(chat.get("id"))

        if chat_id != self.authorized_chat_id:
            self.telegram.send_message(chat_id, f"Unauthorized chat id: {chat_id}")
            return

        state = self.state_store.get_chat(chat_id)
        attachment_specs = extract_attachment_specs(message)
        attachment_paths: list[Path] = []
        if attachment_specs:
            message_id = int(message.get("message_id") or 0)
            for index, spec in enumerate(attachment_specs):
                destination = attachment_destination(state, chat_id, message_id, spec, index)
                file_path = self.telegram.get_file_path(spec.file_id)
                self.telegram.download_file(file_path, destination)
                attachment_paths.append(destination)
            state.pending_uploads.extend(str(path) for path in attachment_paths)
            self.state_store.set_chat(chat_id, state)

            prompt_text = (message.get("caption") or "").strip()
            if prompt_text:
                self._submit_prompt_with_uploads(chat_id, prompt_text, state.pending_uploads)
                self.telegram.send_message(chat_id, "Saved the uploaded file(s) and queued them for Codex.")
            else:
                self.telegram.send_message(
                    chat_id,
                    "Saved the uploaded file(s) locally.\n"
                    f"Inbox: {attachment_storage_root(state) / str(chat_id)}\n"
                    "Send a text message or a caption to have Codex work on them.",
                )
            return

        text = (message.get("text") or "").strip()
        if not text:
            self.telegram.send_message(chat_id, "Send text messages or upload a file.")
            return

        if text.startswith("/"):
            self.handle_command(chat_id, text)
            return

        uploads = [Path(path) for path in state.pending_uploads]
        consumed_uploads = list(state.pending_uploads)
        prompt = build_prompt_with_uploads(text, uploads)
        if consumed_uploads:
            state.pending_uploads = []
            self.state_store.set_chat(chat_id, state)

        worker = self.workers.setdefault(chat_id, ChatWorker(chat_id, self.telegram, self.state_store))
        position = worker.submit_with_uploads(prompt, consumed_uploads)
        if position > 1:
            self.telegram.send_message(chat_id, f"Queued behind {position - 1} running turn(s).")

    def _submit_prompt_with_uploads(
        self,
        chat_id: int,
        prompt_text: str,
        pending_paths: list[str],
    ) -> None:
        combined_uploads = [Path(path) for path in pending_paths]
        prompt = build_prompt_with_uploads(prompt_text, combined_uploads)
        worker = self.workers.setdefault(chat_id, ChatWorker(chat_id, self.telegram, self.state_store))
        consumed_uploads = [str(path) for path in combined_uploads]
        if consumed_uploads:
            state = self.state_store.get_chat(chat_id)
            state.pending_uploads = remove_paths(state.pending_uploads, consumed_uploads)
            self.state_store.set_chat(chat_id, state)
        position = worker.submit_with_uploads(prompt, consumed_uploads)
        if position > 1:
            self.telegram.send_message(chat_id, f"Queued behind {position - 1} running turn(s).")

    def handle_command(self, chat_id: int, text: str) -> None:
        command, _, arg = text.partition(" ")
        command = command.split("@", 1)[0].lower()
        arg = arg.strip()
        state = self.state_store.get_chat(chat_id)

        if command in {"/start", "/help"}:
            self.telegram.send_message(chat_id, help_text())
            return
        if command == "/chatid":
            self.telegram.send_message(chat_id, str(chat_id))
            return
        if command == "/status":
            self.telegram.send_message(chat_id, status_text(state))
            return
        if command == "/uploads":
            inbox = attachment_storage_root(state) / str(chat_id)
            pending = attachment_paths_text([Path(path) for path in state.pending_uploads])
            self.telegram.send_message(chat_id, f"inbox: {inbox}\n\npending uploads:\n{pending}")
            return
        if command == "/inbox":
            if not arg:
                inbox = attachment_storage_root(state) / str(chat_id)
                self.telegram.send_message(chat_id, f"Current inbox: {inbox}")
                return
            path = Path(arg).expanduser().resolve()
            path.mkdir(parents=True, exist_ok=True)
            state.inbox_dir = str(path)
            self.state_store.set_chat(chat_id, state)
            self.telegram.send_message(chat_id, f"Set upload inbox to {path}")
            return
        if command == "/clearuploads":
            state.pending_uploads = []
            self.state_store.set_chat(chat_id, state)
            self.telegram.send_message(chat_id, "Cleared pending uploads.")
            return
        if command == "/reset":
            state.session_id = None
            state.pending_uploads = []
            self.state_store.set_chat(chat_id, state)
            self.telegram.send_message(chat_id, "Forgot the saved Codex session for this chat.")
            return
        if command == "/cwd":
            if not arg:
                self.telegram.send_message(chat_id, f"Current cwd: {state.cwd}")
                return
            path = Path(arg).expanduser().resolve()
            if not path.is_dir():
                self.telegram.send_message(chat_id, f"Not a directory: {path}")
                return
            state.cwd = str(path)
            state.session_id = None
            self.state_store.set_chat(chat_id, state)
            self.telegram.send_message(chat_id, f"Set cwd to {path}. Started a fresh session.")
            return
        if command == "/model":
            state.model = arg or None
            self.state_store.set_chat(chat_id, state)
            self.telegram.send_message(chat_id, f"Model override: {state.model or '(default)'}")
            return
        if command == "/profile":
            state.profile = arg or None
            self.state_store.set_chat(chat_id, state)
            self.telegram.send_message(chat_id, f"Profile: {state.profile or '(default)'}")
            return
        if command == "/sandbox":
            if arg not in VALID_SANDBOXES:
                self.telegram.send_message(chat_id, "Use one of: " + ", ".join(sorted(VALID_SANDBOXES)))
                return
            state.sandbox = arg
            state.session_id = None
            self.state_store.set_chat(chat_id, state)
            self.telegram.send_message(chat_id, f"Sandbox set to {arg}. Started a fresh session.")
            return
        if command == "/search":
            if arg.lower() not in {"on", "off"}:
                self.telegram.send_message(chat_id, "Use /search on or /search off.")
                return
            state.search = arg.lower() == "on"
            self.state_store.set_chat(chat_id, state)
            self.telegram.send_message(chat_id, f"Search is {'on' if state.search else 'off'}.")
            return

        self.telegram.send_message(chat_id, "Unknown command. Use /help.")


def help_text() -> str:
    return (
        "Send any text to talk to Codex. Upload files and add a caption to hand them to Codex, "
        "or upload them first and send a follow-up message.\n\n"
        "Commands:\n"
        "/status - show session settings\n"
        "/uploads - show inbox and pending uploads\n"
        "/inbox PATH - set the local upload inbox\n"
        "/clearuploads - clear pending uploads\n"
        "/reset - forget the saved Codex session\n"
        "/cwd PATH - set Codex working directory\n"
        "/model MODEL - set model override, or clear with no argument\n"
        "/profile PROFILE - set Codex profile, or clear with no argument\n"
        "/sandbox MODE - read-only, workspace-write, danger-full-access\n"
        "/search on|off - toggle web search\n"
        "/chatid - show this chat id"
    )


def status_text(state: ChatState) -> str:
    return (
        f"session: {state.session_id or '(new)'}\n"
        f"cwd: {state.cwd}\n"
        f"inbox: {state.inbox_dir or '(derived from cwd)'}\n"
        f"pending uploads: {len(state.pending_uploads)}\n"
        f"model: {state.model or '(default)'}\n"
        f"profile: {state.profile or '(default)'}\n"
        f"sandbox: {state.sandbox}\n"
        f"search: {'on' if state.search else 'off'}"
    )


def initial_chat_state() -> ChatState:
    state = ChatState()
    if os.environ.get("TELEGRAM_CODEX_CWD"):
        state.cwd = str(Path(os.environ["TELEGRAM_CODEX_CWD"]).expanduser().resolve())
    if os.environ.get("TELEGRAM_CODEX_INBOX"):
        state.inbox_dir = str(Path(os.environ["TELEGRAM_CODEX_INBOX"]).expanduser().resolve())
    state.model = os.environ.get("TELEGRAM_CODEX_MODEL") or None
    state.profile = os.environ.get("TELEGRAM_CODEX_PROFILE") or None
    if os.environ.get("TELEGRAM_CODEX_SANDBOX") in VALID_SANDBOXES:
        state.sandbox = os.environ["TELEGRAM_CODEX_SANDBOX"]
    state.search = os.environ.get("TELEGRAM_CODEX_SEARCH", "").lower() in {"1", "true", "yes", "on"}
    return state


def main() -> int:
    if len(sys.argv) > 1:
        if sys.argv[1] in {"-h", "--help"}:
            print(
                "Usage: python3 telegram_codex_bot.py [--check-config]\n\n"
                "Runs a Telegram long-polling bot that forwards authorized text "
                "messages and uploaded files to the local Codex CLI.\n\n"
                "Configuration is read from TELEGRAM_CODEX_CONFIG or "
                "/home/lev/.config/codex-telegram.env."
            )
            return 0
        if sys.argv[1] != "--check-config":
            raise BotError(f"Unknown argument: {sys.argv[1]}")

    config_path = Path(os.environ.get("TELEGRAM_CODEX_CONFIG", DEFAULT_CONFIG))
    values = load_env_file(config_path)
    token = values.get("TELEGRAM_BOT_TOKEN")
    chat_id = values.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        raise BotError(f"{config_path} must define TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID")
    if len(sys.argv) > 1 and sys.argv[1] == "--check-config":
        print(f"Config OK: {config_path}")
        print(f"Authorized chat id: {chat_id}")
        return 0

    state_path = Path(os.environ.get("TELEGRAM_CODEX_STATE", DEFAULT_STATE))
    state_store = StateStore(state_path)

    current_state = state_store.get_chat(int(chat_id))
    if current_state.to_dict() == ChatState().to_dict():
        state_store.set_chat(int(chat_id), initial_chat_state())

    bot = Bot(TelegramClient(token), state_store, int(chat_id))
    bot.run_forever()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except BotError as exc:
        print(f"telegram-codex-bot: {exc}", file=sys.stderr)
        raise SystemExit(2)
