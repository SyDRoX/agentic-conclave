"""Read saved conversations of Claude Code, Codex and Cursor Agent as plain turns.

Read-only. Tool calls, reasoning and harness-injected context are dropped: a turn is
what the person typed or what the agent said back.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

USER = "user"
ASSISTANT = "assistant"

STORE_ROOTS = {
    "claude": Path.home() / ".claude" / "projects",
    "codex": Path.home() / ".codex" / "sessions",
    "cursor": Path.home() / ".cursor" / "chats",
}

# Openings of user-role records the harness wrote, not the person.
INJECTED_PREFIXES = (
    "<environment_context", "<user_info", "<user_instructions", "<permissions", "<system",
    "<turn_aborted", "<agent_skills", "<rules", "<command-name>", "<local-command",
    "<task-notification>", "# AGENTS.md instructions", "[Request interrupted",
    "This session is being continued from a previous conversation", "Caveat:",
)

PASTE_TAG = re.compile(r"</?pasted_content[^>]*>")
SYSTEM_REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL)
CURSOR_QUERY = re.compile(r"<user_query>(.*?)</user_query>", re.DOTALL)
CURSOR_TIMESTAMP = re.compile(r"<timestamp>\w+, (\w+ \d+, \d{4}, \d+:\d+ [AP]M) \(UTC([+-]\d+)(?::(\d+))?\)</timestamp>")


@dataclass
class Turn:
    agent: str
    role: str
    text: str
    time: datetime
    sequence: int = 0
    has_paste: bool = False


def _parts_text(content: object, wanted_types: tuple[str, ...]) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            part.get("text", "") for part in content
            if isinstance(part, dict) and part.get("type") in wanted_types and part.get("text")
        )
    return ""


def _is_injected(text: str) -> bool:
    return text.lstrip().startswith(INJECTED_PREFIXES)


def _iso(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def _user_turn(agent: str, text: str, time: datetime) -> Turn | None:
    text = SYSTEM_REMINDER.sub("", text)
    if not text.strip() or _is_injected(text):
        return None
    cleaned = PASTE_TAG.sub("", text).strip()
    return Turn(agent=agent, role=USER, text=cleaned, time=time, has_paste=cleaned != text.strip())


def read_claude(path: Path, agent: str = "claude") -> list[Turn]:
    turns = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            role = record.get("type")
            if role not in (USER, ASSISTANT) or record.get("isMeta") or record.get("isSidechain"):
                continue
            text = _parts_text(record.get("message", {}).get("content"), ("text",))
            time = _iso(record["timestamp"])
            turn = _user_turn(agent, text, time) if role == USER else (
                Turn(agent=agent, role=ASSISTANT, text=text.strip(), time=time) if text.strip() else None
            )
            if turn:
                turns.append(turn)
    return turns


def read_codex(path: Path, agent: str = "codex") -> list[Turn]:
    turns = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            payload = record.get("payload") or {}
            if record.get("type") != "response_item" or payload.get("type") != "message":
                continue
            role = payload.get("role")
            if role not in (USER, ASSISTANT):
                continue
            text = _parts_text(payload.get("content"), ("input_text", "output_text", "text"))
            time = _iso(record["timestamp"])
            turn = _user_turn(agent, text, time) if role == USER else (
                Turn(agent=agent, role=ASSISTANT, text=text.strip(), time=time) if text.strip() else None
            )
            if turn:
                turns.append(turn)
    return turns


def _cursor_time(text: str) -> datetime | None:
    match = CURSOR_TIMESTAMP.search(text)
    if not match:
        return None
    local = datetime.strptime(match.group(1), "%b %d, %Y, %I:%M %p")
    hours = int(match.group(2))
    minutes = int(match.group(3) or 0) * (1 if hours >= 0 else -1)
    return (local - timedelta(hours=hours, minutes=minutes)).replace(tzinfo=timezone.utc)


def read_cursor(path: Path, agent: str = "cursor") -> list[Turn]:
    """`path` is a chat's store.db. Only user messages carry a time (to the minute);
    answers take the time of the message they follow.
    """
    connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        rows = connection.execute("select data from blobs order by rowid").fetchall()
    finally:
        connection.close()
    turns = []
    current = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    is_time_known = False
    for (data,) in rows:
        try:
            message = json.loads(data)
        except (ValueError, UnicodeDecodeError, TypeError):
            continue
        if not isinstance(message, dict) or message.get("role") not in (USER, ASSISTANT):
            continue
        text = _parts_text(message.get("content"), ("text",))
        if message["role"] == USER:
            stamp = _cursor_time(text)
            if stamp:
                current, is_time_known = stamp, True
            query = CURSOR_QUERY.search(text)
            turn = _user_turn(agent, query.group(1) if query else text, current)
        else:
            turn = Turn(agent=agent, role=ASSISTANT, text=text.strip(), time=current) if text.strip() else None
        if turn and is_time_known:
            turns.append(turn)
    return turns


READERS = {"claude": read_claude, "codex": read_codex, "cursor": read_cursor}


def locate(kind: str, value: str) -> Path:
    """A transcript by path, or by (part of) its session id under that CLI's store."""
    path = Path(value)
    if path.is_dir() and (path / "store.db").is_file():
        return path / "store.db"
    if path.is_file():
        return path
    root = STORE_ROOTS[kind]
    pattern = f"*{value}*/store.db" if kind == "cursor" else f"*{value}*.jsonl"
    matches = [p for p in root.rglob(pattern) if "subagents" not in p.parts]
    if len(matches) != 1:
        raise FileNotFoundError(f"{len(matches)} {kind} transcripts match '{value}' under {root}")
    return matches[0]
