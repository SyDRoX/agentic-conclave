"""Command line of conclave. Run from the repo root: python -m conclave --help"""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

from . import benchmark, server
from .agents import DEFAULT_TIMEOUT_SECONDS, AgentError, AgentSpec
from .config import lineup_specs, read_config
from .control import DEFAULT_CONFIG, DEFAULT_ROUNDS, create_run, default_runs_dir
from .loop import (
    FINAL_FILE,
    STATE_FILE,
    STATUS_BRIEF,
    STATUS_CONSENSUS,
    load_state,
    run_loop,
    supporters,
)

EXIT_NO_CONSENSUS = 2
EXIT_AGENT_FAILED = 3


def load_participants(config_path: Path, names: str, overrides: list[str]) -> list[AgentSpec]:
    settings = read_config(config_path)
    # Agents of the participants file, in order; one may come several times
    # (claude,claude,codex gives the participants claude, claude-2 and codex).
    wanted = [name.strip() for name in names.split(",") if name.strip()] or settings.lineup
    try:
        specs = lineup_specs(settings, wanted)
    except ValueError as error:
        raise SystemExit(str(error)) from error
    for override in overrides:
        # name.field=value, for example codex.model=gpt-6-astra or claude.effort=high
        match = re.fullmatch(r"(\w[\w-]*)\.(model|effort)=(.*)", override)
        target = next((spec for spec in specs if match and spec.name == match.group(1)), None)
        if not target:
            raise SystemExit(f"bad --set '{override}' (expected name.model=value or name.effort=value)")
        setattr(target, match.group(2), match.group(3))
    return specs


def resolve_run_dir(value: str, runs_dir: Path) -> Path:
    if value == "latest":
        runs = sorted((p for p in runs_dir.glob("*") if (p / STATE_FILE).is_file()), key=lambda p: p.name)
        if not runs:
            raise SystemExit(f"no runs in {runs_dir}")
        return runs[-1]
    path = Path(value)
    if not (path / STATE_FILE).is_file():
        path = runs_dir / value
    if not (path / STATE_FILE).is_file():
        raise SystemExit(f"no {STATE_FILE} in '{value}'")
    return path


def read_task(arguments: argparse.Namespace, is_optional: bool) -> str:
    if arguments.task_file:
        return Path(arguments.task_file).read_text(encoding="utf-8")
    if arguments.task:
        return arguments.task
    if not sys.stdin.isatty():
        return sys.stdin.read()
    if is_optional:
        return ""
    raise SystemExit("give the task with --task, --task-file or stdin")


def ask_owner_on_console(state: dict) -> str | None:
    print()
    for draft_id, names in supporters(state).items():
        print(f"--- {draft_id} (backed by {', '.join(names)}) ---\n{state['drafts'][draft_id]['text']}\n")
    answer = input("Note for the next round (Enter = none, 'stop' = end here): ").strip()
    return None if answer.lower() == "stop" else answer


def finish(state: dict, run_dir: Path) -> int:
    print()
    print((run_dir / FINAL_FILE).read_text(encoding="utf-8"))
    print(f"run: {run_dir}")
    return 0 if state["status"] == STATUS_CONSENSUS else EXIT_NO_CONSENSUS


def execute(state: dict, run_dir: Path, arguments: argparse.Namespace) -> int:
    try:
        run_loop(
            state,
            run_dir,
            max_rounds=arguments.rounds,
            note=arguments.note or "",
            timeout_seconds=arguments.timeout,
            ask_owner=ask_owner_on_console if arguments.steer else None,
            is_runoff_enabled=not arguments.no_runoff,
        )
    except AgentError as error:
        print(f"stopped: {error}", file=sys.stderr)
        print(f"state is saved; retry with: python -m conclave continue \"{run_dir}\"", file=sys.stderr)
        return EXIT_AGENT_FAILED
    return finish(state, run_dir)


def command_run(arguments: argparse.Namespace) -> int:
    sessions = {}
    for entry in arguments.session or []:
        name, separator, value = entry.partition("=")
        if not separator or not name.strip() or not value.strip():
            raise SystemExit(f"bad --session '{entry}' (expected name=session, e.g. claude=3f2a9c1e)")
        sessions[name.strip()] = value.strip()
    # Without a task the run continues the work of the given sessions; create_run
    # refuses that unless every participant has one.
    task = read_task(arguments, is_optional=bool(sessions))
    workspace = Path(arguments.workspace or os.getcwd()).resolve()
    specs = load_participants(Path(arguments.config), arguments.agents, arguments.set or [])
    try:
        state, run_dir = create_run(task, workspace, specs, Path(arguments.runs_dir), sessions)
    except (ValueError, OSError) as error:
        raise SystemExit(str(error)) from error
    print(f"run: {run_dir}")
    labels = [f"{spec.name} ({spec.model or 'CLI default model'})" for spec in specs]
    print(f"participants: {', '.join(labels)}")
    for participant in state["participants"]:
        if participant["adopted_from"]:
            print(f"{participant['name']} continues a duplicate of session {participant['adopted_from']}")
    if not task.strip():
        print(f"no task given: {state['task']}")
    print("opening round: the participants are writing their drafts. This takes minutes; "
          "a line is printed after every round.", flush=True)
    return execute(state, run_dir, arguments)


def command_continue(arguments: argparse.Namespace) -> int:
    run_dir = resolve_run_dir(arguments.run, Path(arguments.runs_dir))
    state = load_state(run_dir)
    if state["status"] == STATUS_BRIEF:
        raise SystemExit("this run is still being shaped with the driver; start its rounds on the page with /go")
    if state["status"] == STATUS_CONSENSUS and not arguments.note:
        print("this run already has a consensus; pass --note to reopen it with new guidance")
        return finish(state, run_dir)
    return execute(state, run_dir, arguments)


def command_show(arguments: argparse.Namespace) -> int:
    run_dir = resolve_run_dir(arguments.run, Path(arguments.runs_dir))
    state = load_state(run_dir)
    print(f"run: {run_dir}\nstatus: {state['status']}\nworkspace: {state['workspace']}")
    for participant in state["participants"]:
        print(f"  {participant['name']}: holds {participant['held'] or '-'}, session {participant['session_id'] or '-'}")
    for round_record in state["rounds"]:
        votes = ", ".join(f"{name} -> {turn.get('draft_id', turn['vote'])}" for name, turn in round_record["turns"].items())
        note = f"  [owner note: {round_record['note'][:80]}]" if round_record["note"] else ""
        print(f"  round {round_record['index']}: {votes}{note}")
    final = run_dir / FINAL_FILE
    if final.is_file():
        print("\n" + final.read_text(encoding="utf-8"))
    return 0


def command_ui(arguments: argparse.Namespace) -> int:
    return server.serve(Path(arguments.runs_dir), arguments.port, is_browser_opened=not arguments.no_browser)


def add_loop_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--rounds", type=int, default=DEFAULT_ROUNDS,
                        help=f"critique rounds to run at most (default {DEFAULT_ROUNDS})")
    parser.add_argument("--note", help="guidance from you, shown to every participant in the next round")
    parser.add_argument("--steer", action="store_true",
                        help="after each round without consensus, show the drafts and ask you for a note")
    parser.add_argument("--no-runoff", action="store_true",
                        help="skip the vote-only final round when the rounds run out without consensus")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_SECONDS,
                        help=f"seconds one participant may take per answer (default {DEFAULT_TIMEOUT_SECONDS})")


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        # Drafts carry characters the Windows console code page cannot encode.
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(prog="conclave", description=__doc__)
    parser.add_argument("--runs-dir", default=str(default_runs_dir()),
                        help="where runs are stored (default ~/.agentic-conclave/runs, or CONCLAVE_RUNS_DIR)")
    commands = parser.add_subparsers(dest="command", required=True)

    run = commands.add_parser("run", help="start a new consensus run")
    run.add_argument("--task", help="the task text; may be left out when every participant has a --session")
    run.add_argument("--task-file", help="file holding the task text")
    run.add_argument("--workspace", help="directory the participants may read (default: current directory)")
    run.add_argument("--config", default=str(DEFAULT_CONFIG), help="participants file")
    run.add_argument("--agents", default="",
                     help="comma-separated agents of the participants file, repeats allowed, e.g. "
                          "claude,claude,codex (default: its participants list)")
    run.add_argument("--set", action="append", metavar="NAME.FIELD=VALUE",
                     help="override a participant's model or effort, e.g. codex.model=gpt-6-astra; a repeated "
                          "agent is named claude-2, claude-3")
    run.add_argument("--session", action="append", metavar="NAME=SESSION",
                     help="let a participant continue a conversation you already had with its CLI, given by "
                          "path or part of its id; the run works on a duplicate. The workspace must be the "
                          "directory that conversation was started in")
    add_loop_options(run)
    run.set_defaults(handler=command_run)

    resume = commands.add_parser("continue", help="continue a run, usually with --note")
    resume.add_argument("run", nargs="?", default="latest", help="run directory, run name or 'latest'")
    add_loop_options(resume)
    resume.set_defaults(handler=command_continue)

    show = commands.add_parser("show", help="print the state and result of a run")
    show.add_argument("run", nargs="?", default="latest")
    show.set_defaults(handler=command_show)

    page = commands.add_parser("ui", help="serve the chat page on 127.0.0.1 and open it in the browser")
    page.add_argument("--port", type=int, default=server.DEFAULT_PORT,
                      help=f"port to listen on (default {server.DEFAULT_PORT}; a free one is taken when it is in use)")
    page.add_argument("--no-browser", action="store_true", help="print the address instead of opening it")
    page.set_defaults(handler=command_ui)

    benchmark.add_parser(commands)

    arguments = parser.parse_args(argv)
    return arguments.handler(arguments)


if __name__ == "__main__":
    sys.exit(main())
