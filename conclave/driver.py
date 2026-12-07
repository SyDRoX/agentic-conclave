"""The driver: one more CLI conversation that helps the owner. It is not a participant.

Before a run it turns what the owner says into a task the participants can settle (the
brief). At a pause it reads the drafts and tells the owner what divides them. It writes
no draft and casts no vote, and nothing it says reaches the participants unless the
owner sends it.

Its data lives in driver.json, apart from state.json: while a run is going the worker
thread of the loop owns state.json, and advice is asked at a pause of that very thread.
"""

from __future__ import annotations

import json
import re
import threading
import time
import traceback
from dataclasses import asdict
from pathlib import Path

from . import config
from .agents import DEFAULT_TIMEOUT_SECONDS, AgentAborted, AgentError, AgentSpec, Cancellation, run_turn
from .loop import OPENING, RUNOFF, STYLE_RULE, TurnFunction, load_state, save_json, supporters

DRIVER_FILE = "driver.json"
DRIVER_NAME = config.DRIVER_NAME
KIND_BRIEF = "brief"
KIND_ADVICE = "advice"
OWNER = "owner"

FILE_SUFFIXES = (".md", ".txt")
# The agent CLIs load these as instructions on their own. Text proposed by a model must
# not become one: it would steer every later session in that directory.
INSTRUCTION_FILES = ("claude.md", "agents.md", "gemini.md")
MAX_FILES = 5

FILE_NEW = "new file"
FILE_FILLS_EMPTY = "fills an empty file"
FILE_SAME = "same as the file on disk"
FILE_REPLACES = "replaces a file that is not empty"

ROLE = """\
You are the driver of a conclave run. In a conclave {count} AI participants ({names}) get \
the same task. Each writes a draft, then they criticise the drafts and vote, round by \
round, until all back the same draft. The participants are read-only: a run produces one \
text and changes no file. You are not a participant. You write no draft and cast no vote.
"""

BRIEF_PROMPT = ROLE + """\
Your work now is to turn what the owner says into a task the participants can settle.

A task they can settle:
- names exactly one deliverable and its form: what the text is, for whom, how long;
- names the files in the working directory that the participants must read, by path;
- states the facts and rules the owner has already settled, so that nobody argues about \
them again;
- says what is out of scope;
- holds no question that only the owner can answer.

How to work:
- Read the files the owner names and the files the task depends on. Check what the owner \
says against them. Tell the owner where they disagree: stale wording, a missing file, a \
claim that no file supports.
- When the owner's text holds several deliverables, list them and ask which one this run \
is for. One run settles one deliverable.
- When the owner asks for an action (build, render, send, change a file), say that a run \
cannot do it. Offer the text that the action needs as the deliverable.
- A question that only the owner can answer goes to the owner, not into the task.
- The participants are different tools, and not all of them can read every file type. \
Prefer text files as sources. When a source is a PDF or a DOCX and the working directory \
holds the same content as text, name the text file too.
- Do not create or change any file.

Reply format:
- Plain text for the owner first: what you understood, what you checked, what is wrong. \
Keep it short.
- <questions>...</questions>: numbered questions that only the owner can answer. Leave \
the block out when you have none.
- <brief>...</brief>: the task exactly as the participants will get it. They see only the \
brief and the working directory, so it must be complete without this conversation. Send \
it as soon as one deliverable is clear, even with questions still open, and send the \
whole brief again whenever it changes. The last brief you sent is the one in force.
- <file path="relative/path.md">...</file>: optional. Use it for reference text that is \
too long for the brief, or when the owner asks for a file. Only .md and .txt, only inside \
the working directory. You do not write the file: conclave writes it when the owner \
starts the run, so the brief can name it by the same path. Send the whole file again \
whenever it changes. An empty block withdraws it.
- {style}

Working directory: {workspace}

The owner says:
<owner>
{text}
</owner>
"""

FOLLOW_PROMPT = """\
The owner says:
<owner>
{text}
</owner>

Answer in the same format. Send <brief> and a <file> again only when it changes.
"""

ADVICE_PROMPT = """\
The run has paused after {label}. Help the owner decide the next move.

The task:
<task>
{task}
</task>

{notes}Drafts that still have a backer:

{drafts}

{objections}{question}Tell the owner, in this order:
1. What divides the drafts: the exact words or points, not a summary of each draft.
2. For each point: is it a fact that can be checked, or taste that only the owner can \
decide? Check a fact in the working directory and say which draft is right.
3. The next move. Either a note for the participants inside <note>...</note>, written as \
the owner would send it, or the advice to stop and take one draft, with the reason.

Do not write a draft and do not rewrite one. {style}
"""

FILE_BLOCK = re.compile(r'<file\s+path\s*=\s*"([^"]*)"\s*>(.*?)</file>', re.DOTALL | re.IGNORECASE)


def read_driver_spec(config_path: Path, agent: str = "") -> AgentSpec:
    """The driver as `agent` of the participants file, or as the default driver there."""
    return config.driver_spec(config.read_config(config_path), agent)


def new_driver(spec: AgentSpec) -> dict:
    return {
        "version": 1,
        "spec": {key: value for key, value in asdict(spec).items() if key != "is_fork_pending"},
        "session_id": "",
        "messages": [],
        "brief": "",
        "files": {},
        "error": "",
    }


def load_driver(run_dir: Path) -> dict | None:
    """The driver's data, or None when this run has none or the file is being replaced."""
    try:
        return json.loads((run_dir / DRIVER_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def save_driver(run_dir: Path, data: dict) -> None:
    save_json(run_dir / DRIVER_FILE, data)


def _take(text: str, name: str) -> tuple[str, str]:
    """The content of the last <name> block and the text without any such block."""
    pattern = re.compile(rf"<{name}>(.*?)</{name}>", re.DOTALL | re.IGNORECASE)
    found = pattern.findall(text)
    return (found[-1].strip() if found else ""), pattern.sub("", text)


def parse_reply(text: str) -> dict:
    """Split a reply of the driver into its blocks. Nothing is required: it may just talk."""
    files = {}
    for path, content in FILE_BLOCK.findall(text):
        files[path.strip().replace("\\", "/")] = content.strip()
    rest = FILE_BLOCK.sub("", text)
    brief, rest = _take(rest, "brief")
    questions, rest = _take(rest, "questions")
    note, rest = _take(rest, "note")
    return {"text": re.sub(r"\n{3,}", "\n\n", rest).strip(), "brief": brief, "questions": questions,
            "note": note, "files": files}


def file_target(workspace: Path, relative: str) -> Path:
    """Where a file the driver proposed would be written. Raises ValueError when it may not be."""
    path = Path(relative)
    if not relative.strip() or path.is_absolute() or path.drive or ".." in path.parts:
        raise ValueError("the path must be relative and stay inside the workspace")
    if any(part.startswith(".") for part in path.parts):
        raise ValueError("hidden files and directories are not written")
    if path.suffix.lower() not in FILE_SUFFIXES:
        raise ValueError(f"only {' and '.join(FILE_SUFFIXES)} files are written")
    if path.name.lower() in INSTRUCTION_FILES:
        raise ValueError("agent CLIs read this file as instructions; write it yourself")
    root = workspace.resolve()
    target = (root / path).resolve()
    # A link inside the workspace can point out of it.
    if not target.is_relative_to(root):
        raise ValueError("the path leaves the workspace")
    if target.is_dir():
        raise ValueError("the path is a directory")
    return target


def file_status(workspace: Path, relative: str, text: str) -> tuple[str, bool]:
    """(what writing the file would do, whether it would be written without `overwrite`)."""
    try:
        target = file_target(workspace, relative)
    except ValueError as error:
        return f"refused: {error}", False
    try:
        current = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return FILE_NEW, True
    except (OSError, ValueError):
        return FILE_REPLACES, False
    if not current.strip():
        return FILE_FILLS_EMPTY, True
    if current.strip() == text.strip():
        return FILE_SAME, True
    return FILE_REPLACES, False


def write_files(data: dict, workspace: Path, is_overwrite_allowed: bool) -> list[str]:
    """Write the files the driver proposed. Every check runs before the first write."""
    targets = []
    for relative, text in data["files"].items():
        try:
            target = file_target(workspace, relative)
        except ValueError as error:
            raise ValueError(f"{relative}: {error}") from error
        status, is_free = file_status(workspace, relative, text)
        if not is_free and not is_overwrite_allowed:
            raise ValueError(f"{relative} {status}; /go overwrite replaces it")
        if status != FILE_SAME:
            targets.append((target, text))
    for target, text in targets:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text.strip() + "\n", encoding="utf-8")
    return [str(target) for target, _ in targets]


def run_task(data: dict | None, state: dict) -> str:
    """The task a run starts with: the brief in force, else the owner's text as written."""
    if data and data["brief"].strip():
        return data["brief"].strip()
    return state["task"]


def _role(state: dict) -> str:
    names = ", ".join(participant["name"] for participant in state["participants"])
    return ROLE.format(count=len(state["participants"]), names=names)


def brief_prompt(state: dict, text: str, is_first: bool) -> str:
    if not is_first:
        return FOLLOW_PROMPT.format(text=text.strip())
    names = ", ".join(participant["name"] for participant in state["participants"])
    return BRIEF_PROMPT.format(count=len(state["participants"]), names=names, style=STYLE_RULE,
                               workspace=state["workspace"], text=text.strip())


def advice_prompt(state: dict, question: str, is_first: bool) -> str:
    complete = [record for record in state["rounds"] if record["complete"]]
    last = complete[-1]
    label = {OPENING: "the opening round", RUNOFF: "the final vote"}.get(last["kind"], f"round {last['index']}")
    drafts = "\n\n".join(
        f'<draft id="{draft_id}" backers="{", ".join(names)}">\n{state["drafts"][draft_id]["text"]}\n</draft>'
        for draft_id, names in supporters(state).items()
    )
    raised = [
        f'<objections from="{name}">\n{turn["objections"].strip()}\n</objections>'
        for name, turn in last["turns"].items()
        if turn.get("objections", "").strip().lower() not in ("", "none")
    ]
    objections = "Objections of that round:\n\n" + "\n\n".join(raised) + "\n\n" if raised else ""
    sent = [record["note"].strip() for record in state["rounds"] if record["note"].strip()]
    notes = ""
    if sent:
        notes = "Notes the owner sent to the participants so far:\n" + "\n".join(f"- {note}" for note in sent) + "\n\n"
    asked = f"The owner asks:\n<owner>\n{question.strip()}\n</owner>\n\n" if question.strip() else ""
    prompt = ADVICE_PROMPT.format(label=label, task=state["task"].strip(), notes=notes, drafts=drafts,
                                  objections=objections, question=asked, style=STYLE_RULE)
    # A driver that wrote the brief knows its role; one that is asked for the first time does not.
    return (_role(state) + "Your work now is to advise the owner.\n\n" + prompt) if is_first else prompt


class DriverWorker:
    """One turn of the driver on its own thread.

    The owner's message is recorded at once, so a page shows it while the driver works.
    A failure is kept in driver.json: the page is the only place the owner looks.
    """

    def __init__(
        self,
        run_dir: Path,
        kind: str,
        text: str,
        turn: TurnFunction | None = None,
        timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self.run_dir = run_dir
        self.kind = kind
        self.timeout_seconds = timeout_seconds
        self.cancellation = Cancellation()
        self._turn = turn or self._cancellable_turn
        self._thread = threading.Thread(target=self._work, name="conclave-driver", daemon=True)

        state = load_state(run_dir)
        data = load_driver(run_dir)
        if data is None:
            raise ValueError("this run has no driver")
        self._workspace = Path(state["workspace"])
        is_first = not data["session_id"]
        if kind == KIND_BRIEF:
            self._prompt = brief_prompt(state, text, is_first)
        else:
            self._prompt = advice_prompt(state, text, is_first)
        self._position = len(state["rounds"])
        self._index = sum(1 for message in data["messages"] if message["role"] == OWNER) + 1
        self._started = time.time()
        data["messages"].append({"role": OWNER, "kind": kind, "text": text.strip(), "at": self._started,
                                 "position": self._position})
        data["error"] = ""
        save_driver(run_dir, data)
        (run_dir / f"driver-{self._index:02d}.prompt.md").write_text(self._prompt, encoding="utf-8")

    def start(self) -> None:
        self._thread.start()

    @property
    def is_running(self) -> bool:
        return self._thread.is_alive()

    def wait(self, timeout: float | None = None) -> None:
        self._thread.join(timeout)

    def abort(self) -> None:
        self.cancellation.cancel()

    def _cancellable_turn(self, spec: AgentSpec, prompt: str, session_id: str, workspace: Path, timeout_seconds: int):
        return run_turn(spec, prompt, session_id, workspace, timeout_seconds, runner=self.cancellation.run_process)

    def _work(self) -> None:
        data = load_driver(self.run_dir)
        if data is None:
            return
        try:
            spec = AgentSpec(**data["spec"])
            result = self._turn(spec, self._prompt, data["session_id"], self._workspace, self.timeout_seconds)
            (self.run_dir / f"driver-{self._index:02d}.reply.md").write_text(result.text, encoding="utf-8")
            reply = parse_reply(result.text)
            data["session_id"] = result.session_id or data["session_id"]
            if reply["brief"]:
                data["brief"] = reply["brief"]
            for path, text in reply["files"].items():
                if text:
                    data["files"][path] = text
                else:
                    data["files"].pop(path, None)
            if len(data["files"]) > MAX_FILES:
                raise AgentError(f"the driver proposed more than {MAX_FILES} files")
            data["messages"].append({
                "role": DRIVER_NAME, "kind": self.kind, "text": reply["text"], "questions": reply["questions"],
                "note": reply["note"], "is_brief_changed": bool(reply["brief"]), "files": sorted(reply["files"]),
                "seconds": round(time.time() - self._started), "usage": result.usage, "position": self._position,
            })
        except AgentAborted:
            data["error"] = "the driver was stopped before it answered"
        except AgentError as error:
            data["error"] = str(error)
        except Exception:
            data["error"] = traceback.format_exc()
        save_driver(self.run_dir, data)
