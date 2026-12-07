"""One resumable turn of an agentic CLI: send a prompt, get the reply and the session id.

Each adapter only builds a command line and parses that CLI's output. Prompts always go
through stdin: a draft with quotes, pipes or newlines never touches a command line, and
the Windows 32k argument limit never applies.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

DEFAULT_TIMEOUT_SECONDS = 1800

# Markers of the calling agent session. A child CLI that inherits them refuses to start
# (CLAUDECODE), stops saving its transcript (CLAUDE_CODE_CHILD_SESSION, which breaks
# resume) or loses color. WT_SESSION is on the list because notification hooks key on
# it: a headless turn must not raise a popup for the terminal tab the run was started from.
STRIPPED_ENVIRONMENT = (
    "CLAUDECODE", "CLAUDE_PID", "NO_COLOR",
    "CLAUDE_CODE_CHILD_SESSION", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_CODE_SESSION_ATTENDED", "CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_MESSAGING_TOKEN",
    "CLAUDE_CODE_SHELL_LAUNCHER_SCRIPT",
    "WT_SESSION",
)

CURSOR_VERSION_PATTERN = re.compile(r"^(\d{4})\.(\d{1,2})\.(\d{1,2})(-\d{2}-\d{2}-\d{2})?-[a-f0-9]+$")


class AgentError(RuntimeError):
    """The CLI failed, timed out or returned output this module cannot read."""


class AgentAborted(AgentError):
    """The owner stopped the run while this CLI was answering. Never retried."""


@dataclass
class TurnResult:
    text: str
    session_id: str
    usage: dict = field(default_factory=dict)


@dataclass
class AgentSpec:
    """One participant. `kind` picks the adapter; `name` is only a label for files and logs."""

    name: str
    kind: str
    model: str = ""
    effort: str = ""
    extra_args: list[str] = field(default_factory=list)
    # The stored session is a conversation the owner had by hand: the next turn must
    # branch it into a new session instead of writing into it. See sessions.py.
    is_fork_pending: bool = False


Runner = Callable[[list[str], str, Path, int], "subprocess.CompletedProcess[str]"]


def child_environment() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key.upper() not in STRIPPED_ENVIRONMENT}


def kill_process_tree(process: "subprocess.Popen[str]") -> None:
    """End a CLI and everything it started.

    The CLIs are launchers (cmd.exe, node) whose real work runs in child processes, and
    on Windows those survive when only the launcher is killed.
    """
    if process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True, check=False)
    else:
        process.kill()


class Cancellation:
    """Lets another thread stop the CLI processes of one run.

    Pass `run_process` of an instance as the `runner` of `run_turn`. After `cancel()`,
    answers in flight end with AgentAborted and no new CLI is started.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._processes: set[subprocess.Popen[str]] = set()
        self._is_cancelled = False

    @property
    def is_cancelled(self) -> bool:
        return self._is_cancelled

    def cancel(self) -> None:
        with self._lock:
            self._is_cancelled = True
            processes = list(self._processes)
        for process in processes:
            kill_process_tree(process)

    def _add(self, process: "subprocess.Popen[str]") -> None:
        with self._lock:
            self._processes.add(process)
            is_too_late = self._is_cancelled
        # cancel() may have run between the check in run_process and this registration.
        if is_too_late:
            kill_process_tree(process)

    def _remove(self, process: "subprocess.Popen[str]") -> None:
        with self._lock:
            self._processes.discard(process)

    def run_process(self, command: list[str], prompt: str, workspace: Path, timeout_seconds: int) -> "subprocess.CompletedProcess[str]":
        return run_process(command, prompt, workspace, timeout_seconds, cancellation=self)


def run_process(
    command: list[str],
    prompt: str,
    workspace: Path,
    timeout_seconds: int,
    cancellation: Cancellation | None = None,
) -> "subprocess.CompletedProcess[str]":
    if cancellation and cancellation.is_cancelled:
        raise AgentAborted("stopped by the owner")
    process = subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(workspace),
        env=child_environment(),
    )
    if cancellation:
        cancellation._add(process)
    try:
        stdout, stderr = process.communicate(prompt, timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        kill_process_tree(process)
        process.communicate()
        raise
    finally:
        if cancellation:
            cancellation._remove(process)
    if cancellation and cancellation.is_cancelled:
        raise AgentAborted("stopped by the owner")
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def resolve_executable(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise AgentError(f"'{name}' is not on PATH")
    return path


def cursor_entry_point(install_dir: Path | None = None) -> list[str]:
    """node.exe + index.js of the newest installed Cursor Agent version.

    `agent.cmd` goes through cmd.exe and a PowerShell wrapper, which drop stdin, so the
    prompt would have to ride on the command line. Calling node directly keeps stdin.
    """
    root = install_dir or Path(os.environ.get("LOCALAPPDATA", "")) / "cursor-agent"
    versions = root / "versions"
    candidates = []
    if versions.is_dir():
        for entry in versions.iterdir():
            match = CURSOR_VERSION_PATTERN.match(entry.name)
            if match and entry.is_dir():
                date_key = tuple(int(part) for part in match.groups()[:3])
                candidates.append((date_key, entry.name, entry))
    if not candidates:
        raise AgentError(f"no Cursor Agent version found under {versions}")
    newest = max(candidates)[2]
    return [str(newest / "node.exe"), str(newest / "index.js")]


def build_command(spec: AgentSpec, session_id: str, workspace: Path) -> list[str]:
    """Command for one read-only turn. An empty `session_id` starts a new conversation."""
    is_fork = bool(session_id) and spec.is_fork_pending
    if spec.kind == "claude":
        command = [resolve_executable("claude"), "-p", "--output-format", "json"]
        if session_id:
            command += ["--resume", session_id]
        if is_fork:
            command += ["--fork-session"]
        if spec.model:
            command += ["--model", spec.model]
        if spec.effort:
            command += ["--effort", spec.effort]
        # Nobody answers permission prompts in print mode, so shell and edits are refused
        # anyway; naming the write tools makes that hold under any settings file.
        command += ["--disallowed-tools", "Edit", "Write", "NotebookEdit"]
        return command + spec.extra_args

    if spec.kind == "codex":
        command = [resolve_executable("codex"), "exec"]
        if session_id:
            command += ["fork" if is_fork else "resume", session_id]
        command += ["--json", "--skip-git-repo-check", "-c", 'sandbox_mode="read-only"']
        if spec.model:
            command += ["-m", spec.model]
        if spec.effort:
            command += ["-c", f'model_reasoning_effort="{spec.effort}"']
        # "-" makes codex read the prompt from stdin.
        return command + spec.extra_args + ["-"]

    if spec.kind == "cursor":
        if is_fork:
            # Cursor Agent cannot branch a chat; sessions.py copies it before the run starts.
            raise AgentError(f"{spec.name}: a Cursor chat must be copied before it is continued")
        command = cursor_entry_point() + ["-p", "--output-format", "json", "--mode", "ask", "--trust",
                                          "--workspace", str(workspace)]
        if session_id:
            command += ["--resume", session_id]
        if spec.model:
            command += ["--model", spec.model]
        # Cursor has no effort flag: effort is part of the model id (grok-4.7-high).
        return command + spec.extra_args

    raise AgentError(f"unknown agent kind '{spec.kind}' (expected claude, codex or cursor)")


def _last_json_object(output: str) -> dict:
    for line in reversed(output.strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                continue
    raise AgentError("no JSON object in output")


def parse_output(kind: str, output: str, previous_session_id: str = "") -> TurnResult:
    if kind in ("claude", "cursor"):
        payload = _last_json_object(output)
        if payload.get("is_error") or "result" not in payload:
            raise AgentError(f"{kind} reported an error: {str(payload.get('result', payload))[:400]}")
        return TurnResult(
            text=str(payload["result"]),
            session_id=payload.get("session_id") or previous_session_id,
            usage=payload.get("usage") or {},
        )

    if kind == "codex":
        session_id, messages, usage = previous_session_id, [], {}
        for line in output.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            event_type = event.get("type")
            if event_type == "thread.started":
                session_id = event.get("thread_id") or session_id
            elif event_type == "item.completed" and event.get("item", {}).get("type") == "agent_message":
                messages.append(event["item"].get("text", ""))
            elif event_type == "turn.completed":
                usage = event.get("usage") or {}
            elif event_type in ("error", "turn.failed"):
                raise AgentError(f"codex reported an error: {json.dumps(event)[:400]}")
        if not messages:
            raise AgentError("codex returned no agent message")
        # Earlier messages are progress notes; the last one is the answer.
        return TurnResult(text=messages[-1], session_id=session_id, usage=usage)

    raise AgentError(f"unknown agent kind '{kind}'")


def run_turn(
    spec: AgentSpec,
    prompt: str,
    session_id: str,
    workspace: Path,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    runner: Runner = run_process,
) -> TurnResult:
    command = build_command(spec, session_id, workspace)
    try:
        completed = runner(command, prompt, workspace, timeout_seconds)
    except subprocess.TimeoutExpired as error:
        raise AgentError(f"{spec.name} gave no answer within {timeout_seconds}s") from error
    try:
        return parse_output(spec.kind, completed.stdout, session_id)
    except AgentError as error:
        detail = (completed.stderr or completed.stdout or "").strip()[-600:]
        raise AgentError(f"{spec.name} (exit {completed.returncode}): {error}. Output tail: {detail}") from error
