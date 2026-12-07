"""What a front end needs from the loop, free of any user interface.

RunController runs `run_loop` on a worker thread, pauses it for the owner between rounds
and can abort it. `run_view` turns a run directory into plain data for a page. A front
end reads `state.json` from disk, not the worker's dict: that one changes under it.
"""

from __future__ import annotations

import difflib
import os
import queue
import re
import threading
import time
import traceback
from dataclasses import dataclass
from pathlib import Path

from . import config
from .agents import DEFAULT_TIMEOUT_SECONDS, AgentAborted, AgentError, AgentSpec, Cancellation, TurnResult, run_turn
from .driver import KIND_BRIEF, OWNER, file_status, load_driver
from .loop import (
    CONTINUE_TASK,
    EMPTY_TASK,
    NEW_VOTE,
    OPENING,
    STATUS_BRIEF,
    STATUS_CONSENSUS,
    STATUS_MAJORITY,
    STATUS_NO_CONSENSUS,
    TurnFunction,
    live_draft_ids,
    load_state,
    new_state,
    run_loop,
    save_state,
    supporters,
)
from .sessions import prepare as prepare_sessions

DEFAULT_CONFIG = Path(__file__).resolve().parent / "participants.json"
DEFAULT_ROUNDS = 5

EVENT_REPORT = "report"
EVENT_PAUSED = "paused"
EVENT_FINISHED = "finished"
EVENT_FAILED = "failed"
EVENT_ABORTED = "aborted"

TURN_VOTE = "vote"
TURN_NEW = "new"
TURN_WORKING = "working"
TURN_MISSING = "missing"

RUN_NAME_PATTERN = re.compile(r"^\d{4}(\d{2})(\d{2})-(\d{2})(\d{2})\d{2}-")
OBJECTION_TARGET = re.compile(r"^\W*(D\d+)\b\s*:?\s*", re.IGNORECASE)
INPUT_TOKEN_KEYS = (
    "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens",  # claude; codex counts cached input inside input_tokens
    "inputTokens", "cacheReadTokens", "cacheWriteTokens",  # cursor
)
OUTPUT_TOKEN_KEYS = ("output_tokens", "outputTokens")


def default_runs_dir() -> Path:
    return Path(os.environ.get("CONCLAVE_RUNS_DIR") or Path.home() / ".agentic-conclave" / "runs")


def read_participants(config_path: Path = DEFAULT_CONFIG) -> list[AgentSpec]:
    """The default lineup of the participants file."""
    settings = config.read_config(config_path)
    return config.lineup_specs(settings, settings.lineup)


def create_run(
    task: str,
    workspace: Path,
    specs: list[AgentSpec],
    runs_dir: Path,
    sessions: dict[str, str] | None = None,
    is_brief: bool = False,
) -> tuple[dict, Path]:
    """Make the directory of a new run and its first state. Nothing is asked yet.

    `sessions` maps participant names to conversations to continue (path or part of an
    id). The run works on duplicates; see sessions.py. Raises ValueError or
    FileNotFoundError when one cannot be used. When every participant continues a
    conversation, `task` may be empty: the task is then to continue that work.

    With `is_brief` the run waits for the driver: `task` is what the owner wrote, and
    the task the participants get is set when the owner starts the rounds.
    """
    if len(specs) < 2:
        # Checked here as well, before a chat is copied for a run that cannot start.
        raise ValueError("a consensus needs at least two participants")
    task = task.strip()
    if not task:
        if is_brief or not sessions or any(spec.name not in sessions for spec in specs):
            raise ValueError(EMPTY_TASK)
        task = CONTINUE_TASK
    adopted = prepare_sessions(specs, sessions, workspace) if sessions else None
    state = new_state(task, workspace, specs, adopted)
    if is_brief:
        state["status"] = STATUS_BRIEF
    slug = re.sub(r"[^a-z0-9]+", "-", task.lower())[:40].strip("-") or "task"
    name = f"{time.strftime('%Y%m%d-%H%M%S')}-{slug}"
    run_dir, copy = runs_dir / name, 1
    while run_dir.exists():
        # The same task started twice within one second.
        copy += 1
        run_dir = runs_dir / f"{name}-{copy}"
    run_dir.mkdir(parents=True)
    (run_dir / "task.md").write_text(task + "\n", encoding="utf-8")
    save_state(run_dir, state)
    return state, run_dir


class RunController:
    """One `run_loop` call on a worker thread, steered from another thread.

    The worker reports through `events`, a queue of (kind, text) pairs. With
    `is_pause_enabled` it stops after every round without consensus until `resume`,
    `stop` or `abort` is called; the flag can be changed while the run is going.
    """

    def __init__(
        self,
        state: dict,
        run_dir: Path,
        max_rounds: int = DEFAULT_ROUNDS,
        note: str = "",
        is_pause_enabled: bool = True,
        is_runoff_enabled: bool = True,
        timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
        turn: TurnFunction | None = None,
    ) -> None:
        self.state = state
        self.run_dir = run_dir
        self.max_rounds = max_rounds
        self.note = note
        self.is_pause_enabled = is_pause_enabled
        self.is_runoff_enabled = is_runoff_enabled
        self.timeout_seconds = timeout_seconds
        self.events: queue.Queue[tuple[str, str]] = queue.Queue()
        self.cancellation = Cancellation()
        self.is_paused = False
        self._turn = turn or self._cancellable_turn
        self._lock = threading.Lock()
        self._decision = threading.Event()
        self._answer: str | None = None
        self._thread = threading.Thread(target=self._work, name="conclave-run", daemon=True)

    def start(self) -> None:
        self._thread.start()

    @property
    def is_running(self) -> bool:
        return self._thread.is_alive()

    def wait(self, timeout: float | None = None) -> None:
        self._thread.join(timeout)

    def resume(self, note: str = "") -> bool:
        """Leave a pause and run the next round, with `note` shown to every participant.

        False when the run is not paused: nothing happens then, so a second click cannot
        replace the note of the first.
        """
        return self._decide(note)

    def stop(self) -> bool:
        """Leave a pause and end the run with the drafts as they stand."""
        return self._decide(None)

    def abort(self) -> None:
        """End the CLIs that are answering now. The round stays open and can be continued."""
        self.cancellation.cancel()
        self._decide(None)

    def _decide(self, answer: str | None) -> bool:
        with self._lock:
            if not self.is_paused:
                return False
            self.is_paused = False
            self._answer = answer
        self._decision.set()
        return True

    def _cancellable_turn(self, spec: AgentSpec, prompt: str, session_id: str, workspace: Path, timeout_seconds: int) -> TurnResult:
        return run_turn(spec, prompt, session_id, workspace, timeout_seconds, runner=self.cancellation.run_process)

    def _ask_owner(self, state: dict) -> str | None:
        if self.cancellation.is_cancelled:
            return None
        if not self.is_pause_enabled:
            return ""
        with self._lock:
            self._decision.clear()
            self.is_paused = True
        self.events.put((EVENT_PAUSED, ""))
        self._decision.wait()
        return self._answer

    def _work(self) -> None:
        try:
            run_loop(
                self.state,
                self.run_dir,
                self.max_rounds,
                self.note,
                turn=self._turn,
                timeout_seconds=self.timeout_seconds,
                report=lambda line: self.events.put((EVENT_REPORT, line)),
                ask_owner=self._ask_owner,
                is_runoff_enabled=self.is_runoff_enabled,
            )
        except AgentAborted as error:
            self.events.put((EVENT_ABORTED, str(error)))
        except AgentError as error:
            self.events.put((EVENT_FAILED, str(error)))
        except Exception:
            # The thread has no console of its own; the queue is its only voice.
            self.events.put((EVENT_FAILED, traceback.format_exc()))
        else:
            self.events.put((EVENT_FINISHED, self.state["status"]))


@dataclass
class RunSummary:
    path: Path
    status: str
    task: str
    started: str
    workspace: str


def list_runs(runs_dir: Path) -> list[RunSummary]:
    """Runs in `runs_dir`, newest first. A directory whose state cannot be read is skipped."""
    result = []
    if not runs_dir.is_dir():
        return result
    for path in sorted(runs_dir.iterdir(), key=lambda entry: entry.name, reverse=True):
        try:
            state = load_state(path)
            task = " ".join(state["task"].split())
            status, workspace = state["status"], state["workspace"]
        except (OSError, ValueError, KeyError):
            continue
        match = RUN_NAME_PATTERN.match(path.name)
        started = "{}-{} {}:{}".format(*match.groups()) if match else ""
        result.append(RunSummary(path=path, status=status, task=task, started=started, workspace=workspace))
    return result


def read_state(run_dir: Path) -> dict | None:
    """The state on disk, or None while the file is being replaced or is unreadable."""
    try:
        return load_state(run_dir)
    except (OSError, ValueError):
        return None


def _modified(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def turn_files(run_dir: Path, round_index: int, name: str) -> tuple[Path, list[Path]]:
    """The prompt file of one turn and its reply files, oldest first."""
    stem = f"round-{round_index:02d}-{name}"
    replies = sorted(run_dir.glob(f"{stem}.reply*.md"), key=lambda path: _modified(path) or 0)
    return run_dir / f"{stem}.prompt.md", replies


def turn_view(record: dict, name: str, run_dir: Path, is_active: bool) -> dict:
    """One participant's part in one round.

    Times come from the prompt and reply files, so they survive a restart. `is_active`
    says whether somebody is running this run now: without it, a missing answer of an
    unfinished round is a failure, not work in progress.
    """
    prompt_file, reply_files = turn_files(run_dir, record["index"], name)
    asked = _modified(prompt_file)
    answer = record["turns"].get(name)
    if answer is None:
        is_working = is_active and not record["complete"]
        return {"name": name, "state": TURN_WORKING if is_working else TURN_MISSING,
                "asked_at": asked if is_working else None}
    answered = _modified(reply_files[-1]) if reply_files else None
    is_new = answer["vote"] == NEW_VOTE
    objections = answer.get("objections", "").strip()
    return {
        "name": name,
        "state": TURN_NEW if is_new else TURN_VOTE,
        # draft_id exists once the round is applied; before that only the vote is known.
        "draft_id": answer.get("draft_id") or ("" if is_new else answer["vote"]),
        "draft": answer["draft"] if is_new else "",
        "objections": "" if objections.lower() == "none" else objections,
        "seconds": round(answered - asked) if asked and answered and answered >= asked else None,
    }


def objections_by_draft(state: dict) -> dict[str, list[tuple[str, str]]]:
    """Objections of the last finished critique round, grouped by the draft they attack.

    Each entry is (participant, text). The key "" holds what names no draft still in play.
    """
    critiques = [record for record in state["rounds"] if record["complete"] and record["kind"] != OPENING]
    if not critiques:
        return {}
    live = set(live_draft_ids(state))
    result: dict[str, list[tuple[str, str]]] = {}
    for name, turn in critiques[-1]["turns"].items():
        text = turn.get("objections", "").strip()
        if text.lower() in ("", "none"):
            continue
        target, lines = "", []
        for line in [part.strip() for part in text.splitlines()] + [None]:
            match = OBJECTION_TARGET.match(line) if line else None
            if (line is None or match) and lines:
                result.setdefault(target, []).append((name, " ".join(lines)))
                lines = []
            if not line:
                continue
            if match:
                is_live = match.group(1).upper() in live
                target = match.group(1).upper() if is_live else ""
                line = (line[match.end():] if is_live else line) or line
            lines.append(line)
    return result


def word_diff(base: str, other: str) -> list[tuple[str, bool]]:
    """`other` as (text, is_changed) pieces: changed means the words are not in `base` there."""
    base_words = re.findall(r"\S+|\s+", base)
    other_words = re.findall(r"\S+|\s+", other)
    pieces: list[tuple[str, bool]] = []
    matcher = difflib.SequenceMatcher(None, base_words, other_words, autojunk=False)
    for operation, _, _, start, end in matcher.get_opcodes():
        text = "".join(other_words[start:end])
        if not text:
            continue
        is_changed = operation != "equal" and not text.isspace()
        if pieces and pieces[-1][1] == is_changed:
            pieces[-1] = (pieces[-1][0] + text, is_changed)
        else:
            pieces.append((text, is_changed))
    return pieces


def standing(state: dict) -> list[dict]:
    """The drafts that still have a backer, most backed first, each marked against a rival.

    Every draft is compared with the leading one, and the leader with the runner-up, so
    the reader sees at a glance which words the participants still disagree on.
    """
    backers = supporters(state)
    draft_ids = list(backers)
    objections = objections_by_draft(state)
    result = []
    for position, draft_id in enumerate(draft_ids):
        draft = state["drafts"][draft_id]
        base_id = (draft_ids[1] if position == 0 else draft_ids[0]) if len(draft_ids) > 1 else ""
        pieces = word_diff(state["drafts"][base_id]["text"], draft["text"]) if base_id else [(draft["text"], False)]
        result.append({
            "id": draft_id,
            "backers": backers[draft_id],
            "author": draft["author"],
            "round": draft["round"],
            "is_winner": state["winner"] == draft_id,
            "base_id": base_id,
            "text": draft["text"],
            "pieces": [list(piece) for piece in pieces],
            "objections": [list(entry) for entry in objections.get(draft_id, [])],
        })
    return result


def token_totals(state: dict) -> dict[str, tuple[int, int]]:
    """(input, output) tokens per participant over all rounds. Retried answers count once."""
    totals = {participant["name"]: (0, 0) for participant in state["participants"]}
    for record in state["rounds"]:
        for name, turn in record["turns"].items():
            tokens_in, tokens_out = usage_tokens(turn.get("usage"))
            totals[name] = (totals[name][0] + tokens_in, totals[name][1] + tokens_out)
    return totals


def result_draft_id(state: dict) -> str:
    """The draft the owner would take now: the winner, else the one with most backers."""
    return state["winner"] or next(iter(supporters(state)), "")


def describe(state: dict, is_active: bool, is_paused: bool) -> str:
    """One line on where the run stands."""
    rounds = state["rounds"]
    count = len(state["participants"])
    if state["status"] == STATUS_BRIEF:
        return "shaping the task with the driver; /go starts the rounds"
    if is_active and is_paused:
        return "waiting for you"
    if is_active:
        if not rounds or rounds[-1]["complete"]:
            return "starting the next round"
        return f"{len(rounds[-1]['turns'])} of {count} answered"
    if rounds and not rounds[-1]["complete"]:
        missing = [p["name"] for p in state["participants"] if p["name"] not in rounds[-1]["turns"]]
        return f"stopped with no answer from {', '.join(missing)}; continuing asks only them"
    backers = supporters(state)
    if state["status"] == STATUS_CONSENSUS:
        return f"consensus on {state['winner']}"
    if state["status"] == STATUS_MAJORITY:
        return f"majority: {len(backers[state['winner']])} of {count} for {state['winner']}"
    if state["status"] == STATUS_NO_CONSENSUS:
        return f"no consensus: {len(backers)} drafts still backed"
    return "not started" if not rounds else "stopped between rounds"


def usage_tokens(usage: dict | None) -> tuple[int, int]:
    """(input, output) tokens of one answer, whichever CLI reported them."""
    usage = usage or {}
    return (sum(int(usage.get(key) or 0) for key in INPUT_TOKEN_KEYS),
            sum(int(usage.get(key) or 0) for key in OUTPUT_TOKEN_KEYS))


def driver_view(state: dict, run_dir: Path, is_busy: bool) -> dict | None:
    """The owner's conversation with the driver, or None when this run has none.

    `position` of a message is the number of rounds that existed when it was sent: a
    page shows it before the round with that index.
    """
    data = load_driver(run_dir)
    if data is None:
        return None
    workspace = Path(state["workspace"])
    messages = [
        {key: message.get(key) for key in ("role", "kind", "text", "questions", "note", "is_brief_changed",
                                           "files", "seconds", "position")}
        for message in data["messages"]
    ]
    asked = [message["at"] for message in data["messages"] if message["role"] == OWNER]
    notes = [message["note"] for message in data["messages"] if message.get("note")]
    tokens = [usage_tokens(message.get("usage")) for message in data["messages"]]
    is_brief_open = state["status"] == STATUS_BRIEF
    return {
        "model": data["spec"].get("model", ""),
        "effort": data["spec"].get("effort", ""),
        "is_busy": is_busy,
        "asked_at": asked[-1] if is_busy and asked else None,
        "error": data.get("error", ""),
        "messages": messages,
        # After the start the brief is the task and the files are on disk.
        "brief": data["brief"] if is_brief_open else "",
        "files": [
            {"path": path, "text": text, "status": file_status(workspace, path, text)[0]}
            for path, text in data["files"].items()
        ] if is_brief_open else [],
        "note": notes[-1] if notes else "",
        "tokens": [sum(pair[0] for pair in tokens), sum(pair[1] for pair in tokens)],
        "has_brief_talk": any(message["kind"] == KIND_BRIEF for message in data["messages"]),
    }


def run_view(state: dict, run_dir: Path, is_active: bool, is_paused: bool, is_driver_busy: bool = False) -> dict:
    """Everything a page shows about one run, as plain data."""
    names = [participant["name"] for participant in state["participants"]]
    return {
        "driver": driver_view(state, run_dir, is_driver_busy),
        "id": run_dir.name,
        "task": state["task"],
        "workspace": state["workspace"],
        "status": state["status"],
        "is_active": is_active,
        "is_paused": is_paused,
        "hint": describe(state, is_active, is_paused),
        "participants": [
            {key: participant.get(key, "") for key in ("name", "kind", "model", "effort", "held", "adopted_from")}
            for participant in state["participants"]
        ],
        "rounds": [
            {
                "index": record["index"],
                "kind": record["kind"],
                "note": record["note"],
                "complete": record["complete"],
                "turns": [turn_view(record, name, run_dir, is_active) for name in names],
            }
            for record in state["rounds"]
        ],
        "standing": standing(state),
        "other_objections": [list(entry) for entry in objections_by_draft(state).get("", [])],
        "tokens": {name: list(used) for name, used in token_totals(state).items()},
        "result_id": result_draft_id(state),
    }
