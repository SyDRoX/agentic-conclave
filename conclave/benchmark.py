"""Turn a manual multi-agent session into a benchmark for conclave.

In a manual session one person runs the same task in several agent CLIs and carries
each agent's answer to the others. This module reads those conversations and sorts the
person's messages by where their words came from:

- relay: mostly text another agent wrote earlier. This is the work the loop removes.
- own: the person's own words (facts, taste, corrections). The loop cannot invent
  these; they are the owner notes a replay has to supply.
- repeat: the person's own earlier words, sent again (usually to the next agent).
"""

from __future__ import annotations

import argparse
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from .transcripts import ASSISTANT, READERS, USER, Turn, locate

SHINGLE_WORDS = 5
RELAY_THRESHOLD = 0.5
MIXED_THRESHOLD = 0.15

RELAY = "relay"
MIXED = "mixed"
REPEAT = "repeat"
OWN = "own"

WORD = re.compile(r"[\w'+#.-]+")


@dataclass
class Classified:
    turn: Turn
    label: str
    relay_share: float
    repeat_share: float
    sources: list[str] = field(default_factory=list)


def shingles(text: str) -> list[tuple[str, ...]]:
    words = [word.lower().strip(".'-") for word in WORD.findall(text)]
    words = [word for word in words if word]
    if len(words) < SHINGLE_WORDS:
        return [tuple(words)] if words else []
    return [tuple(words[i:i + SHINGLE_WORDS]) for i in range(len(words) - SHINGLE_WORDS + 1)]


def classify(turns: list[Turn]) -> list[Classified]:
    """Label every user turn by the first place each run of its words appeared."""
    ordered = sorted(turns, key=lambda turn: (turn.time, turn.sequence))
    first_origin: dict[tuple[str, ...], tuple[str, str]] = {}
    result = []
    for turn in ordered:
        pieces = shingles(turn.text)
        if turn.role == USER and pieces:
            from_other_agent = [first_origin[p][0] for p in pieces
                                if p in first_origin and first_origin[p][1] == ASSISTANT and first_origin[p][0] != turn.agent]
            from_person = sum(1 for p in pieces if p in first_origin and first_origin[p][1] == USER)
            relay_share = len(from_other_agent) / len(pieces)
            repeat_share = from_person / len(pieces)
            if relay_share >= RELAY_THRESHOLD:
                label = RELAY
            elif relay_share >= MIXED_THRESHOLD:
                label = MIXED
            elif repeat_share >= RELAY_THRESHOLD:
                label = REPEAT
            else:
                label = OWN
            result.append(Classified(turn, label, relay_share, repeat_share, sorted(set(from_other_agent))))
        for piece in pieces:
            first_origin.setdefault(piece, (turn.agent, turn.role))
    return result


def summarize(turns: list[Turn], classified: list[Classified]) -> dict:
    agents = sorted({turn.agent for turn in turns})
    summary = {"agents": {}, "total": {label: 0 for label in (RELAY, MIXED, REPEAT, OWN)}}
    for agent in agents:
        own_turns = [turn for turn in turns if turn.agent == agent]
        counts = {label: 0 for label in (RELAY, MIXED, REPEAT, OWN)}
        for item in classified:
            if item.turn.agent == agent:
                counts[item.label] += 1
                summary["total"][item.label] += 1
        times = [turn.time for turn in own_turns]
        summary["agents"][agent] = {
            "human_messages": sum(counts.values()),
            **counts,
            "agent_messages": sum(1 for turn in own_turns if turn.role == ASSISTANT),
            "first": min(times).isoformat() if times else "",
            "last": max(times).isoformat() if times else "",
        }
    total = sum(summary["total"].values())
    summary["total"]["human_messages"] = total
    summary["total"]["relay_share"] = round((summary["total"][RELAY] + summary["total"][MIXED]) / total, 3) if total else 0.0
    return summary


def render_messages(classified: list[Classified]) -> str:
    lines = ["# Human messages, in time order", ""]
    for item in classified:
        turn = item.turn
        source = f" from {', '.join(item.sources)}" if item.sources else ""
        lines.append(
            f"## {turn.time.strftime('%Y-%m-%d %H:%M')}Z to {turn.agent}: {item.label}"
            f" (relay {item.relay_share:.0%}{source}, repeat {item.repeat_share:.0%})"
        )
        lines += ["", turn.text, ""]
    return "\n".join(lines)


def render_transcript(turns: list[Turn]) -> str:
    lines = []
    for turn in sorted(turns, key=lambda t: (t.time, t.sequence)):
        speaker = "OWNER" if turn.role == USER else turn.agent.upper()
        lines += [f"### {speaker} {turn.time.strftime('%Y-%m-%d %H:%M')}Z", "", turn.text, ""]
    return "\n".join(lines)


def command_extract(arguments: argparse.Namespace) -> int:
    turns: list[Turn] = []
    for kind in READERS:
        for value in getattr(arguments, kind) or []:
            path = locate(kind, value)
            session_turns = READERS[kind](path)
            for index, turn in enumerate(session_turns):
                turn.sequence = len(turns) + index
            turns += session_turns
            print(f"{kind}: {len(session_turns)} turns from {path}")
    if len({turn.agent for turn in turns}) < 2:
        raise SystemExit("give transcripts of at least two different agents")

    classified = classify(turns)
    summary = summarize(turns, classified)
    out = Path(arguments.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    (out / "human_messages.md").write_text(render_messages(classified), encoding="utf-8")
    for agent in summary["agents"]:
        (out / f"transcript-{agent}.md").write_text(
            render_transcript([turn for turn in turns if turn.agent == agent]), encoding="utf-8")

    print(f"\n{'agent':<8} {'human':>5} {'relay':>5} {'mixed':>5} {'repeat':>6} {'own':>4}")
    for agent, row in summary["agents"].items():
        print(f"{agent:<8} {row['human_messages']:>5} {row[RELAY]:>5} {row[MIXED]:>5} {row[REPEAT]:>6} {row[OWN]:>4}")
    total = summary["total"]
    print(f"{'total':<8} {total['human_messages']:>5} {total[RELAY]:>5} {total[MIXED]:>5} {total[REPEAT]:>6} {total[OWN]:>4}")
    print(f"\nrelay share (relay + mixed): {total['relay_share']:.0%}")
    print(f"written to {out}")
    return 0


def add_parser(commands: argparse._SubParsersAction) -> None:
    extract = commands.add_parser(
        "bench-extract",
        help="read a manual multi-agent session and measure how much of it was relaying",
    )
    for kind in READERS:
        extract.add_argument(f"--{kind}", action="append", metavar="SESSION",
                             help=f"{kind} transcript: path, or part of the session id (repeatable)")
    extract.add_argument("--out", required=True, help="directory for the extracted benchmark")
    extract.set_defaults(handler=command_extract)
