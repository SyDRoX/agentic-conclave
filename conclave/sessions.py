"""Let a run continue conversations the owner already had with the CLIs by hand.

A run never writes into such a conversation. Claude and Codex branch it on their first
turn (`--fork-session`, `exec fork`). Cursor Agent has no such command, so its chat is
copied on disk under a new id before the first turn. The original stays as it was.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import uuid
from dataclasses import dataclass
from pathlib import Path

from . import transcripts
from .agents import AgentSpec


@dataclass
class SavedSession:
    kind: str
    session_id: str
    path: Path
    directory: str  # where the conversation was started; "" when its store does not say


def _first_record(path: Path, is_wanted) -> dict:
    with path.open(encoding="utf-8") as lines:
        for line in lines:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict) and is_wanted(record):
                return record
    return {}


def find(kind: str, value: str) -> SavedSession:
    """A saved conversation by path or by (part of) its id. Raises FileNotFoundError."""
    path = transcripts.locate(kind, value)
    if kind == "claude":
        record = _first_record(path, lambda item: bool(item.get("cwd")))
        return SavedSession(kind, path.stem, path, record.get("cwd", ""))
    if kind == "codex":
        payload = _first_record(path, lambda item: item.get("type") == "session_meta").get("payload", {})
        if not payload.get("id"):
            raise FileNotFoundError(f"{path} has no session id")
        return SavedSession(kind, payload["id"], path, payload.get("cwd", ""))
    if kind == "cursor":
        directory = ""
        try:
            directory = json.loads((path.parent / "meta.json").read_text(encoding="utf-8")).get("cwd", "")
        except (OSError, ValueError):
            pass
        return SavedSession(kind, path.parent.name, path, directory)
    raise ValueError(f"unknown agent kind '{kind}'")


def is_same_directory(left: str | Path, right: str | Path) -> bool:
    def normal(value: str | Path) -> str:
        return os.path.normcase(os.path.normpath(str(value)))

    return normal(left) == normal(right)


def cursor_store_name(workspace: Path) -> str:
    """The directory under `~/.cursor/chats` in which Cursor Agent keeps the chats of a workspace."""
    return hashlib.md5(str(workspace).encode("utf-8")).hexdigest()


def duplicate_cursor_chat(session: SavedSession) -> str:
    """Copy a Cursor chat next to the original under a new id and return that id."""
    original = session.path.parent
    new_id = str(uuid.uuid4())
    copy = original.parent / new_id
    shutil.copytree(original, copy)
    # The chat names itself inside its own store; the copy must carry its new name.
    connection = sqlite3.connect(copy / "store.db")
    try:
        for key, value in connection.execute("select key, value from meta").fetchall():
            try:
                meta = json.loads(bytes.fromhex(value).decode("utf-8"))
            except (ValueError, TypeError):
                continue
            if isinstance(meta, dict) and meta.get("agentId") == session.session_id:
                meta["agentId"] = new_id
                encoded = json.dumps(meta, separators=(",", ":")).encode("utf-8").hex()
                connection.execute("update meta set value = ? where key = ?", (encoded, key))
        connection.commit()
    finally:
        connection.close()
    return new_id


def prepare(specs: list[AgentSpec], wanted: dict[str, str], workspace: Path) -> dict[str, dict]:
    """Resolve the conversations to continue, per participant name.

    `wanted` maps a participant name to a session path or (part of) an id. Every lookup
    and check runs before anything is copied, so a mistake in one entry leaves no stray
    copy of another. Raises ValueError or FileNotFoundError with a reason for the owner.
    """
    kinds = {spec.name: spec.kind for spec in specs}
    unknown = sorted(set(wanted) - set(kinds))
    if unknown:
        raise ValueError(f"cannot continue a session for {unknown}: not among the participants {sorted(kinds)}")
    found = {name: find(kinds[name], value) for name, value in wanted.items()}
    for name, session in found.items():
        # The CLIs look a conversation up by the directory it was started in, and the
        # agent's memory of file paths belongs to that directory.
        if session.directory and not is_same_directory(session.directory, workspace):
            raise ValueError(
                f"the {name} session {session.session_id} was started in {session.directory}; "
                f"use that directory as the workspace")
        if session.kind == "cursor" and session.path.parent.parent.name != cursor_store_name(workspace):
            raise ValueError(
                f"the {name} chat {session.session_id} belongs to another workspace than {workspace}; "
                f"give the workspace exactly as it was written when the chat was started")
    result = {}
    for name, session in found.items():
        if session.kind == "cursor":
            result[name] = {"session_id": duplicate_cursor_chat(session), "is_fork_pending": False, "source": session.session_id}
        else:
            result[name] = {"session_id": session.session_id, "is_fork_pending": True, "source": session.session_id}
    return result
