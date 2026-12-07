# conclave

Runs one task through several agentic CLIs (Claude Code, Codex, Cursor Agent) until
they all back the same draft. Windows, Python 3.10+, standard library only. User
documentation: `README.md`.

## Components

| File | Role |
|------|------|
| `Conclave.bat` | Launcher. No arguments: serve the page. Otherwise `python -m conclave <args>`. |
| `conclave/agents.py` | One resumable turn of one CLI: build the command, send the prompt through stdin, parse the reply and the session id. `Cancellation` ends the CLI process trees of a run. |
| `conclave/loop.py` | The protocol: opening round, critique rounds, final vote, statuses, prompts. State is `state.json`, rewritten after every answer. |
| `conclave/sessions.py` | Continue conversations the owner had by hand: find them in the CLI stores, check the directory, copy a Cursor chat. |
| `conclave/driver.py` | The driver: a CLI conversation that shapes the owner's text into a task before the rounds (the brief) and advises the owner at a pause. Its data is `driver.json`. |
| `conclave/control.py` | Front-end support without any user interface: `RunController` (worker thread, pause, resume, stop, abort) and `run_view` (a run as plain data). |
| `conclave/server.py` | `RunManager` (JSON API over the controllers) and the HTTP server for the page. |
| `conclave/web/` | The page: `index.html`, `app.css`, `app.js`. No build step, no dependencies. |
| `conclave/__main__.py` | Command line: `run`, `continue`, `show`, `ui`, `bench-extract`. |
| `conclave/transcripts.py`, `conclave/benchmark.py` | Read saved Claude, Codex and Cursor conversations and measure a manual multi-agent session. |
| `conclave/config.py` | Reads `participants.json`: the agent catalog, the default lineup and driver. Names repeated agents (`claude-2`). |
| `conclave/participants.json` | Agents to pick from (`agents`), default lineup (`participants`), default driver (`driver`). |
| `tests/test_conclave.py` | Unit tests with scripted participants. |

## Invariants (do not break)

- **Prompts go through stdin, never the command line.** A draft with quotes, pipes or
  newlines must not reach a shell, and the Windows 32k argument limit must not apply.
  Cursor Agent is therefore started as `node.exe index.js` from the newest
  `%LOCALAPPDATA%\cursor-agent\versions\*` directory: `agent.cmd` goes through cmd.exe
  and PowerShell, which drop stdin.
- **Child CLIs must not inherit the caller's agent-session environment**
  (`STRIPPED_ENVIRONMENT` in `agents.py`). With it a nested CLI refuses to start or
  stops saving its transcript, which breaks resume.
- **One conversation per participant per run.** Every turn after the first resumes the
  stored session id. Never replace this with a fresh call that carries the history.
- **A run never writes into a conversation the owner had by hand.** An adopted session
  is branched on its first turn (`is_fork_pending`: Claude `--fork-session`, Codex
  `exec fork`); a Cursor chat is copied on disk before the run starts. The flag is
  cleared only when the CLI reported a new session id: resuming with the old id would
  write into the original.
- **A round is applied only when every participant has answered.** Votes of an
  unfinished round stay in `state.json` under that round, and continuing asks only the
  missing participants. Applying them early would show the others a different set of
  drafts than the one they were asked about.
- **A draft written in a round cannot win in that round.** The others have not read it.
- **Participants are read-only.** Claude without write tools, Codex in the `read-only`
  sandbox, Cursor in `ask` mode.
- **The driver is not a participant.** It writes no draft, casts no vote, and nothing
  it says reaches a participant unless the owner sends it (as the task at `/go`, or as
  a note). It never starts a run or a round on its own.
- **The driver writes nothing itself.** Its CLI is read-only like the others. A file
  it proposes is written by conclave when the owner starts the rounds, and only
  through `driver.file_target`: `.md` or `.txt`, inside the workspace, no hidden path,
  no file an agent CLI loads as instructions, and not over a non-empty file without
  the owner's `overwrite`. The driver reads workspace files that may hold injected
  text, so do not widen these rules.
- **`driver.json` is separate from `state.json`.** Advice is asked while the worker
  thread of the loop is paused and still owns `state.json`. Only a `DriverWorker`
  writes `driver.json`, and `RunManager` allows one per run at a time.
- **A front end reads `state.json` from disk**, not the dict of the worker thread: that
  one changes under it. `save_state` retries the replace because a reader may hold the
  file open for a moment.
- **The page treats every draft as text.** `app.js` writes with `textContent` only. The
  server sends a Content-Security-Policy without inline script or style, so keep script
  and style in their own files.
- **Every `/api` request needs the token header and a local `Host`.** Binding to
  `127.0.0.1` does not stop another web site in the same browser from calling a local
  port. Never add a route that works without the token, and never answer CORS
  preflights.
- **The workspace has no default in the page or the API.** The participants can read
  all of it; the owner must choose it. `kind` and `extra_args` of a participant or
  the driver come from `participants.json` only, never from a request: a request names
  an agent of that file, and the server names the participants.
- **A run id from a URL must match `RUN_ID_PATTERN`** and name a directory with a
  `state.json` directly under the runs directory.

## Conventions

- Standard library only, in Python and in the page. No build step.
- No emojis in code, scripts or the page.
- Paths come from the location of the file or from arguments, never hardcoded.
- Tests never call a real CLI. Use `ScriptedAgents` (a fake `turn` function).
- Tests and examples must not contain personal data: the repository is public.

## Common commands

```powershell
# Tests
python -m unittest discover -s tests

# The page, without opening a browser
python -m conclave ui --no-browser

# One run on the console with cheap settings
python -m conclave run --task "Define a mutex in one sentence." --rounds 2
```
