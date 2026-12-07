# conclave

Give one task to several agentic CLIs (Claude Code, Codex, Cursor Agent with Grok) and
let them argue until they all back the same answer. It replaces the manual routine of
pasting each agent's answer into the other two.

Each participant keeps one conversation for the whole run. Every round resumes that
conversation (`claude --resume`, `codex exec resume`, `agent --resume`), so an agent
remembers its own reasoning and everything it has read. This is the difference from a
one-shot `claude -p "..."` fan-out, and from tools that paste the history into a fresh
call each round.

The CLIs run under your own logins, so a run spends your subscriptions, not API keys.

## Requirements

- Windows. The Cursor adapter and the process handling are written for it.
- Python 3.10 or newer. No packages to install.
- The CLIs you want in the room, installed and logged in: `claude`, `codex`, and Cursor
  Agent (`agent`). Two are enough.

## Start

```powershell
.\Conclave.bat
```

This serves the page on `127.0.0.1` and opens it in your browser. The console window
stays open while the server runs; Ctrl+C stops it and any participant still answering.

## The page

A run is a chat. Your first message says what you want. The driver shapes it into a
task, you start the rounds with `/go`, the participants answer round by round, and
every later message of yours is a note to all of them.

- **Left:** your runs. `brief` means a run is still with the driver, `wait` means a run
  is waiting for you.
- **Middle:** the conversation. `raw` under a message shows the exact prompt that was
  sent and the reply that came back.
- **Right:** before the rounds, the brief and the files the driver proposes. After
  that, the drafts that still have a backer. Marked words are the ones a draft does
  not share with its rival; under each draft are the objections raised against it.

### The driver

A run costs a full round of every participant each time the task is unclear: several
deliverables in one text, a request to build something (participants are read-only),
or a question only you can answer. The driver is one more CLI conversation that
catches this before the participants are asked. It is not a participant: it writes no
draft and casts no vote.

| You type | What happens |
|----------|--------------|
| text, Enter | In a new run: the text goes to the driver. It reads the workspace and answers with what it found, questions for you, and a brief: the task as the participants will get it. |
| text, Enter | While the run is with the driver: your answer. The driver revises the brief. |
| `/go` | The brief becomes the task and the rounds start. Without a brief, your first message is the task as you wrote it. |
| `/go overwrite` | The same, and a proposed file may replace a file that is not empty. |
| `/advise` or `/advise question` | At a pause: the driver says what divides the drafts, whether each point is a fact or taste, and proposes a note. |
| `/note` | The proposed note goes into the prompt. Edit it, press Enter to send it. |
| `/driver off` | New runs go straight to the participants. `/driver on` brings the driver back. |

The driver cannot change files either. When reference text is too long for a brief, or
you ask for a file, it proposes one, and conclave writes it at `/go`: only `.md` and
`.txt`, only inside the workspace, never a hidden file or a file the CLIs load as
instructions (`CLAUDE.md`, `AGENTS.md`), and never over a file that is not empty unless
you say `overwrite`. The page shows every proposed file and what writing it would do.

Nothing the driver says reaches the participants unless you send it. The default driver is
set in `conclave/participants.json` (`driver`), and the form for a new run lets you pick
any agent as the driver and change its model and effort. It works on the page only; the `run` command has no driver.

### The rounds

By default the run pauses after every round. At a pause:

| You type | What happens |
|----------|--------------|
| Enter | The next round runs. |
| text, Enter | The text goes to every participant as a binding note, then the next round runs. |
| `/stop` | The run ends with the drafts as they stand. |
| `/abort` | The participants that are answering now are stopped. Answers already received are kept. |
| `/copy` or `/copy D4` | The result, or the draft you name, goes to the clipboard. |
| `/pause off` | The run no longer waits for you. `/pause on` brings the pauses back. |
| `/final off` | No vote-only round when the rounds run out. |
| `/rounds 8` | At most 8 critique rounds. |
| `/new` | The form for another run. |

A finished run is reopened the same way: type a note and press Enter. The participants
continue in the conversations they already have.

## How a run goes

1. **Opening round.** Every participant writes a draft on its own.
2. **Critique rounds** (5 at most by default). Every participant sees the drafts that
   still have a backer, without author names, plus the objections the others raised.
   It either votes for a draft as written or writes a new one to fix a defect it names.
   A participant that votes for another draft drops its own.
3. **Consensus** is every participant voting for the same draft in the same round. A
   draft written in a round cannot win in that round: the others have not read it yet.
4. **Final vote.** If the rounds run out with several drafts still backed, one more
   round takes votes only. Models tend to keep rewriting near-identical drafts; this
   forces a decision. The result is then a consensus, a majority (shown with the
   dissenting objections) or a split.

The prompts ask for objections that can be checked and tell the participants that
wording they would merely phrase differently is not a defect. Unanimity between models
is still weak evidence: they agree easily. For code, run the tests. For prose, read the
objections of the minority: in one trial run the single dissenting participant turned
out to be right.

## Your input

The loop cannot know facts that are only in your head. Give them in the task, or as a
note at a pause. A note is shown to every participant as binding.

## Continuing conversations you already had

If you already worked on something with the CLIs by hand, a run can pick those
conversations up, so every participant starts with what it learned there:

```powershell
Conclave.bat run --workspace C:\Repos\project --task "Give your current best version." `
  --session claude=3f2a9c1e --session codex=0199b7d4 --session grok=8c41e0aa
```

On the page, the form for a new run has a session field per participant. A session is
given by part of its id or by the path of its file. You can give one for some
participants and let the others start fresh.

When every participant continues a session, the task can be left out (no `--task`, or
Enter on an empty line on the page). The task is then to continue that work and give
the current best version of its result.

- **Your conversations are not touched.** The run works on duplicates: Claude and Codex
  branch the conversation (`--fork-session`, `codex exec fork`), and a Cursor chat,
  which has no such command, is copied on disk under a new id.
- **The workspace must be the directory the conversation was started in.** The CLIs
  look a conversation up by that directory. conclave tells you the directory when it
  differs.
- **Long conversations cost more.** In every round a model reads its whole
  conversation again. Most of that is billed as cached input, but it counts.

## Command line

Everything the page does is also a command:

```powershell
# The current directory is what the participants may read.
Conclave.bat run --task "Write the release note for the change in CHANGES.md. One paragraph."

# Long task from a file, another directory, at most 4 critique rounds
Conclave.bat run --task-file task.md --workspace C:\Repos\project --rounds 4

# Add your own input after it stops (consensus or not), in the same conversations
Conclave.bat continue latest --note "The limit is 50 requests, not 500."

# Be asked for a note after every round, on the console
Conclave.bat run --task-file task.md --steer

Conclave.bat show latest
```

Exit code 0 means consensus, 2 means the rounds ran out (majority or split), 3 means a
CLI failed. After a failure, `continue` asks only the participants whose answer is
missing.

## Participants

`conclave/participants.json` has three parts:

- `agents`: every CLI setup you can pick, by name. `kind` selects the adapter
  (`claude`, `codex`, `cursor`). Empty `model` or `effort` means the CLI default.
  Cursor has no effort flag: effort is part of the model id (`grok-4.7-high`).
- `participants`: the default lineup, as agent names.
- `driver`: the agent that drives by default.

Any agent can take any seat, as often as you like: three Claudes, two Codex and a
Grok, or any other mix of two to 12 participants. An agent that sits more than once
gets numbered names (`claude`, `claude-2`, `claude-3`). Any agent can also be the
driver. The page lets you add, remove and change seats, pick the driver, and change
model and effort per run; on the command line:

```powershell
Conclave.bat run --task "..." --agents claude,codex --set claude.effort=high
Conclave.bat run --task "..." --agents claude,claude,claude --set claude-2.model=opus
Conclave.bat run --task "..." --config my-participants.json
```

To add a setup, add an entry under `agents`, for example a second Cursor model:
`"gpt": {"kind": "cursor", "model": "gpt-6", "effort": "", "extra_args": []}`.

Claude runs with `--setting-sources project,local`. User-level hooks and plugins
(output styles, notification hooks) would otherwise shape its drafts; remove the two
arguments from `participants.json` to load them again.

How the participants write does not depend on your settings of each CLI. The prompts
ask all of them for Simplified Technical English (ASD-STE100) in objections and
reasoning: short sentences, active voice, no filler. A draft is exempt, because it is
the deliverable. The rule is `STYLE_RULE` in `conclave/loop.py`.

All participants are read-only: Claude without its write tools, Codex in the
`read-only` sandbox, Cursor in `ask` mode. They can read everything in the workspace
you choose, and a CLI may read beyond it, so choose the directory with that in mind.
A run produces text. To have an agent change files, take the winning draft to one of
them afterwards.

## Files

Runs live in `~/.agentic-conclave/runs/<time>-<task>/` (`--runs-dir` or
`CONCLAVE_RUNS_DIR` to change):

| File | Content |
|------|---------|
| `state.json` | Task, session ids, every draft, every vote. Rewritten after each answer. |
| `round-NN-<name>.prompt.md` / `.reply.md` | Exactly what was sent and what came back. |
| `driver.json` | Your conversation with the driver, its brief and the files it proposed. |
| `driver-NN.prompt.md` / `.reply.md` | Exactly what the driver was sent and what came back. |
| `final.md` | The winning draft, or the drafts still backed and the open objections. |

## How the page is protected

The server listens on `127.0.0.1` only. That alone is not enough: any web site open in
your browser can send requests to a local port. So:

- Every request to the API must carry a token that is made new at each start. The
  address printed at start contains it; the page keeps it for the tab and removes it
  from the address bar.
- Requests with a `Host` other than `127.0.0.1` or `localhost` are refused.
- The page loads nothing from the network and allows no inline script. Drafts are
  shown as text, never as HTML.

## Measuring against a manual session

`bench-extract` reads the saved conversations of a manual multi-agent session (the same
task given to each tool by hand) and sorts your messages by where their words first
appeared:

```powershell
Conclave.bat bench-extract --claude <session> --codex <session> --cursor <session> --out C:\temp\bench
```

- `relay` / `mixed`: text another agent wrote earlier. conclave removes this work.
- `repeat`: your own earlier words sent to the next agent. Also removed.
- `own`: your facts, taste and corrections. A replay has to supply these as the task
  or as notes; `human_messages.md` lists them in order.

A session is given by path or by part of its id. Cursor timestamps are to the minute,
so the order of messages sent within the same minute to different agents can be wrong.

To replay a manual session, copy only the files that existed before that session into
an empty directory and use it as the workspace. In the real directory the participants
would read the answer.

## Tests

```powershell
python -m unittest discover -s tests
```

The tests use scripted participants; no agent CLI is called and nothing is spent.
