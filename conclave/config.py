"""The participants file: which agents exist, the default lineup and the default driver.

`agents` maps a name the owner picks from (claude, codex, grok, ...) to one CLI setup:
the adapter `kind`, `model`, `effort` and `extra_args`. A run may use any agent any
number of times, and any agent can be the driver. `extra_args` come from this file
only, never from a request.

The older form, where `participants` is a list of full entries and `driver` one entry,
is still read: each entry becomes an agent of its own name.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from .agents import AgentSpec

KINDS = ("claude", "codex", "cursor")
DRIVER_NAME = "driver"
AGENT_NAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}")
MAX_PARTICIPANTS = 12
DEFAULT_DRIVER = {"kind": "claude", "extra_args": ["--setting-sources", "project,local"]}


@dataclass
class Config:
    agents: dict[str, AgentSpec]
    lineup: list[str] = field(default_factory=list)
    driver: str = ""


def _spec(name: str, entry: dict) -> AgentSpec:
    if not AGENT_NAME_PATTERN.fullmatch(name):
        raise ValueError(f"agent name '{name}' must be letters, digits, '-' or '_'")
    kind = str(entry.get("kind", ""))
    if kind not in KINDS:
        raise ValueError(f"agent '{name}': kind must be one of {', '.join(KINDS)}")
    return AgentSpec(name, kind, str(entry.get("model", "")), str(entry.get("effort", "")),
                     [str(argument) for argument in entry.get("extra_args", [])])


def read_config(path: Path) -> Config:
    data = json.loads(path.read_text(encoding="utf-8"))
    agents = {name: _spec(name, entry) for name, entry in (data.get("agents") or {}).items()}
    lineup = []
    for entry in data.get("participants", []):
        if isinstance(entry, dict):
            # Older form: a full entry. It becomes an agent of its own name.
            agents.setdefault(entry["name"], _spec(entry["name"], entry))
            entry = entry["name"]
        if entry not in agents:
            raise ValueError(f"participant '{entry}' is not among the agents of {path.name}")
        lineup.append(entry)

    driver = data.get("driver")
    if isinstance(driver, dict) or driver is None:
        # Older form, or none at all: an agent of its own, kept apart from the participants.
        entry = driver or DEFAULT_DRIVER
        match = next((name for name, spec in agents.items()
                      if (spec.kind, spec.model, spec.effort, spec.extra_args)
                      == (entry["kind"], entry.get("model", ""), entry.get("effort", ""),
                          list(entry.get("extra_args", [])))), None)
        if match is None:
            match = entry["kind"] if entry["kind"] not in agents else f"{entry['kind']}-driver"
            agents[match] = _spec(match, entry)
        driver = match
    if driver not in agents:
        raise ValueError(f"driver '{driver}' is not among the agents of {path.name}")
    return Config(agents=agents, lineup=lineup, driver=driver)


def unique_names(agent_names: list[str]) -> list[str]:
    """Participant names for a lineup: an agent used twice becomes claude, claude-2."""
    counts: dict[str, int] = {}
    names = []
    for agent in agent_names:
        counts[agent] = counts.get(agent, 0) + 1
        names.append(agent if counts[agent] == 1 else f"{agent}-{counts[agent]}")
    taken = set()
    for position, name in enumerate(names):
        # An agent may itself be called claude-2; step past any name already given.
        candidate, step = name, 1
        while candidate in taken:
            step += 1
            candidate = f"{name}-{step}"
        names[position] = candidate
        taken.add(candidate)
    return names


def lineup_specs(config: Config, agent_names: list[str]) -> list[AgentSpec]:
    """One spec per entry of `agent_names`, each with its own participant name."""
    unknown = [name for name in agent_names if name not in config.agents]
    if unknown:
        raise ValueError(f"unknown agent(s) {', '.join(unknown)}; known: {', '.join(config.agents)}")
    if len(agent_names) > MAX_PARTICIPANTS:
        raise ValueError(f"at most {MAX_PARTICIPANTS} participants")
    specs = []
    for agent, name in zip(agent_names, unique_names(agent_names)):
        base = config.agents[agent]
        specs.append(AgentSpec(name, base.kind, base.model, base.effort, list(base.extra_args)))
    return specs


def driver_spec(config: Config, agent: str = "") -> AgentSpec:
    agent = agent or config.driver
    if agent not in config.agents:
        raise ValueError(f"unknown agent '{agent}' for the driver; known: {', '.join(config.agents)}")
    base = config.agents[agent]
    return AgentSpec(DRIVER_NAME, base.kind, base.model, base.effort, list(base.extra_args))
