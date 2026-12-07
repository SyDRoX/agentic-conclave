"""The consensus loop: opening drafts, then critique rounds until every participant votes
for the same draft.

State is one JSON file per run, rewritten after every answer, so a run can be continued
later with a note from the owner: the CLI sessions keep their full context.
"""

from __future__ import annotations

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

from .agents import DEFAULT_TIMEOUT_SECONDS, AgentAborted, AgentError, AgentSpec, TurnResult, run_turn

STATE_FILE = "state.json"
FINAL_FILE = "final.md"
NEW_VOTE = "NEW"
ATTEMPTS_PER_TURN = 2
REPLACE_ATTEMPTS = 20

# The owner and the driver are still shaping the task; no participant was asked yet.
STATUS_BRIEF = "brief"
STATUS_RUNNING = "running"
STATUS_CONSENSUS = "consensus"
STATUS_MAJORITY = "majority"
STATUS_NO_CONSENSUS = "no_consensus"

OPENING = "opening"
CRITIQUE = "critique"
RUNOFF = "runoff"

OPENING_PROMPT = """\
You are one of {count} participants answering the same task independently. The other \
participants are different AI models. After this round every participant sees all drafts \
without author names, criticises them, and either votes for one or writes a better one. \
The process ends when every participant votes for the same draft, so the goal is the \
single best answer, not a defence of your own.

Task from the owner:
<task>
{task}
</task>
{history}{note}
This is the opening round. Write your best complete answer.

- Put the answer inside <draft> and </draft>. Only the text inside the tags is shown to \
the others and to the owner, so it must be complete and must not refer to anything \
outside the tags.
- Write the draft as the deliverable itself, in the form the owner will use it: no \
title, no introduction, no quote marks around it and no comment on it, unless the task \
asks for them. Two drafts with the same deliverable and different comments count as \
different drafts and delay the agreement. Your reasoning and your comments go outside \
the tags.
- You may read files in the working directory when the task refers to them. Do not \
create or change any file.
- {style} This rule holds in every later round. It does not apply to the draft: write \
the draft in the style the task needs.
"""

ROUND_PROMPT = """\
Round {round}. These are the drafts still in play. Author names are hidden. The draft \
marked yours="true" is the one you currently back.

{drafts}

{objections}{note}Choose one:

1. Vote for a draft as written: <vote>{example_id}</vote>. Do this when you cannot name \
a defect in it that would matter to the owner. Wording you would merely phrase \
differently is not a defect.
2. Write a better complete draft: <vote>NEW</vote> followed by <draft>...</draft>. Do \
this only to fix a defect you name in your objections. Start from whichever draft is \
strongest, which may not be yours, and change only what the defect requires. The draft \
holds the deliverable only: what you changed and why goes into the objections, not into \
the draft.

Then always add <objections>...</objections>: one line per defect, starting with the \
draft id, concrete enough that another participant can check it. Answer the objections \
raised against a draft you still back, either by fixing them in a new draft or by saying \
why they are wrong. Write "none" when you have nothing to raise. {style}

The owner reads only the winning draft, so:

- Agreement counts only when it is earned. Do not vote for a draft to end the \
discussion, and do not hold on to a draft because it is yours.
- Do not blend drafts into a compromise that keeps a little of each. Keep the strongest \
specific choices and drop the rest.
- A copied draft with any change is a new draft: use NEW.
"""

RUNOFF_PROMPT = """\
Final round. The discussion has used its rounds without everyone backing one draft, so \
new drafts are no longer accepted. These are the drafts still in play. The draft marked \
yours="true" is the one you currently back.

{drafts}

{objections}{note}Vote for the single draft the owner should use, exactly as written: \
<vote>{example_id}</vote>. Judge by the defects that would matter to the owner, not by \
who wrote the draft or by which one you backed before.

Then add <objections>...</objections>: for each draft you did not vote for, the one \
defect that decided against it, starting with the draft id. {style}
"""

# Every participant writes its objections and reasoning the same way, whatever its own
# settings say: the other participants and the owner read them, every round.
STYLE_RULE = (
    "Outside a draft, write in Simplified Technical English (ASD-STE100): short "
    "sentences with one idea each, active voice, the same word for the same thing, no filler."
)

# The task of a run in which every participant continues a conversation and the owner
# gave no new task.
CONTINUE_TASK = (
    "Continue the work of the conversation you already had with the owner. Give your "
    "current best version of the result the owner asked for there."
)
EMPTY_TASK = "the task is empty: it can be left out only when every participant continues a session"

ADOPTED_BLOCK = """\
This run continues a conversation you already had with the owner. What was settled \
there still holds: the facts, the decisions and the owner's preferences. The other \
participants had conversations of their own and may know things you do not.
"""

NOTE_BLOCK = """\
Note from the owner of the task. It is binding and overrides any draft or earlier \
instruction it conflicts with:
<owner_note>
{note}
</owner_note>

"""

REPAIR_PROMPT = """\
Your last reply could not be used: {problem}

Send the whole reply again in the required format, with nothing left out. {reminder}
"""

OPENING_REMINDER = "Put the complete answer inside <draft> and </draft>."
ROUND_REMINDER = (
    "Use <vote>ID</vote> with one of these ids: {ids}; or <vote>NEW</vote> followed by "
    "<draft>...</draft>. Then <objections>...</objections>."
)
RUNOFF_REMINDER = "Use <vote>ID</vote> with one of these ids: {ids}. Then <objections>...</objections>."

TurnFunction = Callable[[AgentSpec, str, str, Path, int], TurnResult]
Reporter = Callable[[str], None]


class ReplyFormatError(ValueError):
    """The reply lacks a tag the protocol needs. The message is sent back to the agent."""


@dataclass
class Reply:
    vote: str
    draft: str
    objections: str


def _tag(text: str, name: str) -> str | None:
    # Greedy on purpose: a draft may quote a closing tag, the last one ends the block.
    match = re.search(rf"<{name}>(.*)</{name}>", text, re.DOTALL | re.IGNORECASE)
    return match.group(1).strip() if match else None


def parse_reply(text: str, kind: str, known_ids: list[str]) -> Reply:
    draft = _tag(text, "draft")
    if kind == OPENING:
        if not draft:
            raise ReplyFormatError("it has no <draft>...</draft> block.")
        return Reply(vote=NEW_VOTE, draft=draft, objections="")

    vote = (_tag(text, "vote") or "").upper()
    objections = _tag(text, "objections") or ""
    if vote == NEW_VOTE:
        if kind == RUNOFF:
            raise ReplyFormatError("new drafts are not accepted in the final round.")
        if not draft:
            raise ReplyFormatError("the vote is NEW but there is no <draft>...</draft> block.")
        return Reply(vote=NEW_VOTE, draft=draft, objections=objections)
    if vote in known_ids:
        return Reply(vote=vote, draft="", objections=objections)
    if not vote:
        raise ReplyFormatError("it has no <vote>...</vote> tag.")
    raise ReplyFormatError(f"the vote '{vote}' is not a draft id.")


def normalized(text: str) -> str:
    return " ".join(text.split())


def new_state(task: str, workspace: Path, specs: list[AgentSpec], adopted: dict[str, dict] | None = None) -> dict:
    """`adopted` gives, per participant name, a conversation to continue: see sessions.prepare."""
    if len(specs) < 2:
        raise ValueError("a consensus needs at least two participants")
    if len({spec.name for spec in specs}) != len(specs):
        raise ValueError("participant names must be unique")
    participants = []
    for spec in specs:
        session = (adopted or {}).get(spec.name, {})
        participants.append(dict(
            asdict(spec),
            session_id=session.get("session_id", ""),
            is_fork_pending=session.get("is_fork_pending", False),
            adopted_from=session.get("source", ""),
            held="",
        ))
    return {
        "version": 1,
        "task": task,
        "workspace": str(workspace),
        "status": STATUS_RUNNING,
        "winner": "",
        "participants": participants,
        "drafts": {},
        "rounds": [],
    }


def load_state(run_dir: Path) -> dict:
    return json.loads((run_dir / STATE_FILE).read_text(encoding="utf-8"))


def save_state(run_dir: Path, state: dict) -> None:
    save_json(run_dir / STATE_FILE, state)


def save_json(target: Path, data: dict) -> None:
    """Replace `target` in one step, so a reader never sees half a file."""
    temporary = target.with_name(target.name + ".tmp")
    temporary.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    for attempt in range(REPLACE_ATTEMPTS):
        try:
            temporary.replace(target)
            return
        except PermissionError:
            # Windows refuses to replace a file another process has open: the window
            # polling this file, an indexer, a virus scanner. They hold it for moments.
            if attempt == REPLACE_ATTEMPTS - 1:
                raise
            time.sleep(0.05)


def spec_of(participant: dict) -> AgentSpec:
    return AgentSpec(
        name=participant["name"],
        kind=participant["kind"],
        model=participant.get("model", ""),
        effort=participant.get("effort", ""),
        extra_args=list(participant.get("extra_args", [])),
        is_fork_pending=participant.get("is_fork_pending", False),
    )


def live_draft_ids(state: dict) -> list[str]:
    held = {p["held"] for p in state["participants"] if p["held"]}
    return sorted(held, key=lambda draft_id: int(draft_id[1:]))


def _alias(index: int) -> str:
    return f"P{index + 1}"


def build_prompt(state: dict, participant_index: int, note: str, kind: str = CRITIQUE) -> str:
    participant = state["participants"][participant_index]
    note_block = NOTE_BLOCK.format(note=note.strip()) if note.strip() else ""
    if kind == OPENING:
        opening_note = "\n" + note_block if note_block else ""
        history = "\n" + ADOPTED_BLOCK if participant.get("adopted_from") else ""
        return OPENING_PROMPT.format(count=len(state["participants"]), task=state["task"].strip(),
                                     history=history, note=opening_note, style=STYLE_RULE)

    ids = live_draft_ids(state)
    draft_blocks = []
    for draft_id in ids:
        yours = "true" if participant["held"] == draft_id else "false"
        draft_blocks.append(f'<draft id="{draft_id}" yours="{yours}">\n{state["drafts"][draft_id]["text"]}\n</draft>')

    objection_blocks = []
    previous = state["rounds"][-2] if len(state["rounds"]) >= 2 else None
    if previous:
        for index, other in enumerate(state["participants"]):
            text = previous["turns"].get(other["name"], {}).get("objections", "").strip()
            if index != participant_index and text and text.lower() != "none":
                objection_blocks.append(f'<objections from="{_alias(index)}">\n{text}\n</objections>')
    objections = ""
    if objection_blocks:
        objections = "Objections the other participants raised in the previous round:\n\n" + "\n\n".join(objection_blocks) + "\n\n"

    template = RUNOFF_PROMPT if kind == RUNOFF else ROUND_PROMPT
    return template.format(
        round=len(state["rounds"]) - 1,
        drafts="\n\n".join(draft_blocks),
        objections=objections,
        note=note_block,
        example_id=ids[0],
        style=STYLE_RULE,
    )


def _ask(
    state: dict,
    participant_index: int,
    prompt: str,
    run_dir: Path,
    round_index: int,
    kind: str,
    known_ids: list[str],
    turn: TurnFunction,
    timeout_seconds: int,
) -> dict:
    """One participant's answer for the round, with one retry and one format repair."""
    participant = state["participants"][participant_index]
    spec = spec_of(participant)
    workspace = Path(state["workspace"])
    stem = f"round-{round_index:02d}-{spec.name}"
    (run_dir / f"{stem}.prompt.md").write_text(prompt, encoding="utf-8")

    session_id = participant["session_id"]
    message, last_error = prompt, None
    for attempt in range(ATTEMPTS_PER_TURN):
        try:
            result = turn(spec, message, session_id, workspace, timeout_seconds)
        except AgentAborted:
            participant["session_id"] = session_id
            raise
        except AgentError as error:
            last_error = error
            continue
        if spec.is_fork_pending:
            if not result.session_id or result.session_id == session_id:
                # Without the id of the branch the next turn would resume the owner's own
                # conversation and write into it.
                raise AgentError(f"{spec.name} did not report the id of the session it branched off {session_id}")
            spec.is_fork_pending = False
            participant["is_fork_pending"] = False
            participant["session_id"] = result.session_id
        session_id = result.session_id or session_id
        suffix = "" if attempt == 0 else f".retry{attempt}"
        (run_dir / f"{stem}.reply{suffix}.md").write_text(result.text, encoding="utf-8")
        try:
            reply = parse_reply(result.text, kind, known_ids)
        except ReplyFormatError as error:
            last_error = error
            reminders = {OPENING: OPENING_REMINDER, CRITIQUE: ROUND_REMINDER, RUNOFF: RUNOFF_REMINDER}
            message = REPAIR_PROMPT.format(problem=str(error), reminder=reminders[kind].format(ids=", ".join(known_ids)))
            continue
        return {
            "session_id": session_id,
            "vote": reply.vote,
            "draft": reply.draft,
            "objections": reply.objections,
            "usage": result.usage,
        }
    # Keep the session id even on failure: the conversation exists and can be resumed.
    participant["session_id"] = session_id
    raise AgentError(f"{spec.name} gave no usable answer in round {round_index}: {last_error}")


def _apply_round(state: dict, round_record: dict) -> None:
    """Turn the collected answers into held drafts. Runs only once every answer is in."""
    is_new_draft_submitted = False
    for participant in state["participants"]:
        answer = round_record["turns"][participant["name"]]
        if answer["vote"] != NEW_VOTE:
            participant["held"] = answer["vote"]
            answer["draft_id"] = answer["vote"]
            continue
        # A "new" draft that repeats an existing one word for word is a vote for it.
        match = next(
            (draft_id for draft_id, draft in state["drafts"].items()
             if normalized(draft["text"]) == normalized(answer["draft"])),
            None,
        )
        if match:
            draft_id = match
            if match in round_record["live_before"]:
                answer["vote"] = match
            else:
                is_new_draft_submitted = True
        else:
            draft_id = f"D{len(state['drafts']) + 1}"
            state["drafts"][draft_id] = {
                "text": answer["draft"],
                "author": participant["name"],
                "round": round_record["index"],
            }
            is_new_draft_submitted = True
        participant["held"] = draft_id
        answer["draft_id"] = draft_id

    round_record["complete"] = True
    held = {p["held"] for p in state["participants"]}
    # A draft nobody else has read yet cannot be a consensus, even if all texts match.
    if round_record["index"] > 0 and len(held) == 1 and not is_new_draft_submitted:
        state["status"] = STATUS_CONSENSUS
        state["winner"] = held.pop()


def run_round(
    state: dict,
    run_dir: Path,
    note: str = "",
    turn: TurnFunction = run_turn,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    report: Reporter = print,
    is_runoff: bool = False,
) -> dict:
    """Run one round, or finish the last one if a participant failed in it."""
    rounds = state["rounds"]
    if rounds and not rounds[-1]["complete"]:
        round_record = rounds[-1]
    else:
        round_record = {
            "index": len(rounds),
            "kind": OPENING if not state["drafts"] else (RUNOFF if is_runoff else CRITIQUE),
            "note": note,
            "complete": False,
            "live_before": live_draft_ids(state),
            "turns": {},
        }
        rounds.append(round_record)
    kind, note = round_record["kind"], round_record["note"]
    state["status"] = STATUS_RUNNING
    state["winner"] = ""
    save_state(run_dir, state)

    known_ids = live_draft_ids(state)
    pending = [i for i, p in enumerate(state["participants"]) if p["name"] not in round_record["turns"]]
    prompts = {i: build_prompt(state, i, note, kind) for i in pending}

    failures = []
    is_aborted = False
    with ThreadPoolExecutor(max_workers=max(1, len(pending))) as pool:
        futures = {
            i: pool.submit(_ask, state, i, prompts[i], run_dir, round_record["index"], kind, known_ids,
                           turn, timeout_seconds)
            for i in pending
        }
        for i, future in futures.items():
            participant = state["participants"][i]
            try:
                answer = future.result()
            except AgentError as error:
                is_aborted = is_aborted or isinstance(error, AgentAborted)
                failures.append(str(error))
                continue
            participant["session_id"] = answer.pop("session_id")
            round_record["turns"][participant["name"]] = answer
            save_state(run_dir, state)

    if failures:
        save_state(run_dir, state)
        if is_aborted:
            raise AgentAborted("stopped by the owner; the answers already received are kept")
        raise AgentError("; ".join(failures))

    _apply_round(state, round_record)
    save_state(run_dir, state)
    votes = ", ".join(
        f"{p['name']} -> {round_record['turns'][p['name']]['draft_id']}"
        + (" (new)" if round_record["turns"][p["name"]]["vote"] == NEW_VOTE else "")
        for p in state["participants"]
    )
    label = "final round" if kind == RUNOFF else f"round {round_record['index']}"
    report(f"{label}: {votes}")
    return round_record


def run_loop(
    state: dict,
    run_dir: Path,
    max_rounds: int,
    note: str = "",
    turn: TurnFunction = run_turn,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    report: Reporter = print,
    ask_owner: Callable[[dict], str | None] | None = None,
    is_runoff_enabled: bool = True,
) -> dict:
    """Run up to `max_rounds` critique rounds (the opening round is extra).

    `note` goes into the first new round run here. `ask_owner`, when given, is called
    after every round without consensus, the opening round included: it returns a note
    for the next round, "" for none, or None to stop. A run that already has a consensus
    only continues with a note.

    When the rounds run out with several drafts still backed, one final round takes
    votes only, so a discussion that keeps producing near-identical rewrites still ends
    in a decision.
    """
    if state["rounds"] and not state["rounds"][-1]["complete"]:
        # A participant failed last time. The round keeps the note it started with.
        run_round(state, run_dir, "", turn, timeout_seconds, report)
    is_stopped_by_owner = False
    if not state["drafts"]:
        run_round(state, run_dir, note, turn, timeout_seconds, report)
        note = ""
        if ask_owner:
            # The owner reads the opening drafts before anyone criticises them.
            answer = ask_owner(state)
            is_stopped_by_owner = answer is None
            note = answer or ""

    for _ in range(max_rounds):
        if is_stopped_by_owner or (state["status"] == STATUS_CONSENSUS and not note):
            break
        run_round(state, run_dir, note, turn, timeout_seconds, report)
        note = ""
        if state["status"] == STATUS_CONSENSUS:
            break
        if ask_owner:
            answer = ask_owner(state)
            if answer is None:
                is_stopped_by_owner = True
                break
            note = answer

    is_split = state["status"] != STATUS_CONSENSUS and len(live_draft_ids(state)) > 1
    if is_split and is_runoff_enabled and not is_stopped_by_owner:
        run_round(state, run_dir, note, turn, timeout_seconds, report, is_runoff=True)

    if state["status"] != STATUS_CONSENSUS:
        top_id, top_names = next(iter(supporters(state).items()))
        if len(top_names) == len(state["participants"]):
            # Everyone wrote the same text in the last round: nothing is left to vote on.
            state["status"], state["winner"] = STATUS_CONSENSUS, top_id
        elif len(top_names) * 2 > len(state["participants"]):
            state["status"], state["winner"] = STATUS_MAJORITY, top_id
        else:
            state["status"], state["winner"] = STATUS_NO_CONSENSUS, ""
    save_state(run_dir, state)
    (run_dir / FINAL_FILE).write_text(render_final(state), encoding="utf-8")
    return state


def supporters(state: dict) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for participant in state["participants"]:
        if participant["held"]:
            result.setdefault(participant["held"], []).append(participant["name"])
    return dict(sorted(result.items(), key=lambda item: (-len(item[1]), int(item[0][1:]))))


def render_final(state: dict) -> str:
    complete = [r for r in state["rounds"] if r["complete"]]
    critique_rounds = max(0, len(complete) - 1)
    if state["status"] == STATUS_CONSENSUS:
        draft = state["drafts"][state["winner"]]
        return (
            f"# Consensus after {critique_rounds} critique round(s)\n\n"
            f"Draft {state['winner']}, written by {draft['author']} in round {draft['round']}, "
            f"backed by all {len(state['participants'])} participants.\n\n---\n\n{draft['text']}\n"
        )

    title = "Majority, not unanimous," if state["status"] == STATUS_MAJORITY else "No consensus"
    parts = [f"# {title} after {critique_rounds} critique round(s)\n"]
    for draft_id, names in supporters(state).items():
        draft = state["drafts"][draft_id]
        parts.append(
            f"## {draft_id}: backed by {', '.join(names)} "
            f"(written by {draft['author']} in round {draft['round']})\n\n{draft['text']}\n"
        )
    # The owner settles what the participants could not, so show what still divides them.
    last_turns = complete[-1]["turns"] if complete else {}
    objections = [
        f"### {name}\n\n{turn['objections'].strip()}\n"
        for name, turn in last_turns.items()
        if turn.get("objections", "").strip().lower() not in ("", "none")
    ]
    if objections:
        parts.append("## Open objections from the last round\n")
        parts += objections
    return "\n".join(parts)
