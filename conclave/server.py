"""Local web front end: a JSON API over RunController and three static files.

The server listens on 127.0.0.1 only, and that alone does not make it private: any web
page open in the same browser can send requests to a local port. So every /api request
must carry the token made at start in the X-Conclave-Token header. Another site cannot
set a custom header without a CORS preflight, which this server never answers, and the
token keeps out other local programs. The Host check stops DNS rebinding.
"""

from __future__ import annotations

import hmac
import json
import re
import secrets
import threading
import traceback
import webbrowser
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .agents import AgentSpec
from .config import MAX_PARTICIPANTS, lineup_specs, read_config
from .control import (
    DEFAULT_CONFIG,
    DEFAULT_ROUNDS,
    EVENT_ABORTED,
    EVENT_FAILED,
    RunController,
    create_run,
    list_runs,
    read_state,
    run_view,
    turn_files,
)
from .driver import (
    KIND_ADVICE,
    KIND_BRIEF,
    DriverWorker,
    load_driver,
    new_driver,
    read_driver_spec,
    run_task,
    save_driver,
    write_files,
)
from .loop import STATE_FILE, STATUS_BRIEF, STATUS_CONSENSUS, STATUS_RUNNING, TurnFunction, save_state

WEB_DIR = Path(__file__).resolve().parent / "web"
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
}
# No inline script or style and nothing from another origin: drafts are text written by
# models, and this keeps a mistake in the page from turning one into running code.
CONTENT_SECURITY_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
TOKEN_HEADER = "X-Conclave-Token"
# "CONCL" on a phone keypad. 8765 and the other round numbers are the default of too
# many local tools.
DEFAULT_PORT = 26625
MAX_BODY_BYTES = 2_000_000
MAX_ROUNDS = 20
MAX_DIRECTORY_SUGGESTIONS = 30
MAX_RECENT_WORKSPACES = 8
RUN_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
RUN_ROUTE = re.compile(r"/api/runs/([^/]+)(?:/(turn|continue|stop|abort|pause|driver|go))?")


class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class RunManager:
    """The runs of one runs directory and the controllers of those that are going."""

    def __init__(self, runs_dir: Path, config_path: Path = DEFAULT_CONFIG, turn: TurnFunction | None = None) -> None:
        """`turn` replaces the real CLIs; the tests pass a scripted one."""
        self.runs_dir = runs_dir
        self.config_path = config_path
        self._turn = turn
        self._lock = threading.Lock()
        self._controllers: dict[str, RunController] = {}
        self._drivers: dict[str, DriverWorker] = {}
        self._notices: dict[str, dict] = {}

    # --- lookups ---------------------------------------------------------

    def _run_dir(self, run_id: str) -> Path:
        # The id comes from the URL: it must name a run directory and nothing else.
        if not RUN_ID_PATTERN.fullmatch(run_id) or not (self.runs_dir / run_id / STATE_FILE).is_file():
            raise ApiError(404, f"no run '{run_id}'")
        return self.runs_dir / run_id

    def _controller(self, run_id: str) -> RunController | None:
        """The controller of a run that is going. Collects what a finished one last said."""
        with self._lock:
            controller = self._controllers.get(run_id)
            if controller is None:
                return None
            while not controller.events.empty():
                kind, text = controller.events.get_nowait()
                if kind in (EVENT_FAILED, EVENT_ABORTED):
                    self._notices[run_id] = {"kind": kind, "text": text}
            if controller.is_running:
                return controller
            if controller.events.empty():
                del self._controllers[run_id]
            return None

    def _driver(self, run_id: str) -> DriverWorker | None:
        """The driver turn of a run that is still being answered."""
        with self._lock:
            worker = self._drivers.get(run_id)
            if worker is not None and not worker.is_running:
                del self._drivers[run_id]
                worker = None
            return worker

    def _ask_driver(self, run_dir: Path, kind: str, text: str) -> None:
        try:
            worker = DriverWorker(run_dir, kind, text, turn=self._turn)
        except (ValueError, OSError) as error:
            raise ApiError(400, str(error)) from error
        with self._lock:
            self._drivers[run_dir.name] = worker
        worker.start()

    def _driver_spec(self, options: object) -> AgentSpec:
        """The driver as the agent the page chose, with the model and effort it chose.

        The kind and the extra arguments come from the participants file only.
        """
        agent = str(options.get("agent", "")).strip() if isinstance(options, dict) else ""
        try:
            spec = read_driver_spec(self.config_path, agent)
        except ValueError as error:
            raise ApiError(400, str(error)) from error
        if isinstance(options, dict):
            spec.model = str(options.get("model", spec.model)).strip()
            spec.effort = str(options.get("effort", spec.effort)).strip()
        return spec

    def _launch(self, state: dict, run_dir: Path, note: str, options: dict) -> None:
        try:
            max_rounds = int(options.get("rounds", DEFAULT_ROUNDS))
        except (TypeError, ValueError) as error:
            raise ApiError(400, "rounds must be a number") from error
        controller = RunController(
            state,
            run_dir,
            max_rounds=min(MAX_ROUNDS, max(1, max_rounds)),
            note=note,
            is_pause_enabled=bool(options.get("pause", True)),
            is_runoff_enabled=bool(options.get("runoff", True)),
            turn=self._turn,
        )
        with self._lock:
            self._notices.pop(run_dir.name, None)
            self._controllers[run_dir.name] = controller
        controller.start()

    # --- reads -----------------------------------------------------------

    def runs(self) -> list[dict]:
        result = []
        for run in list_runs(self.runs_dir):
            controller = self._controller(run.path.name)
            result.append({
                "id": run.path.name,
                "status": run.status,
                "task": run.task,
                "started": run.started,
                "is_active": controller is not None,
                "is_paused": controller is not None and controller.is_paused,
                "is_driver_busy": self._driver(run.path.name) is not None,
            })
        return result

    def view(self, run_id: str) -> dict:
        run_dir = self._run_dir(run_id)
        controller = self._controller(run_id)
        state = read_state(run_dir)
        if state is None:
            raise ApiError(503, "the state is being written; ask again")
        view = run_view(state, run_dir, controller is not None, controller is not None and controller.is_paused,
                        is_driver_busy=self._driver(run_id) is not None)
        view["notice"] = self._notices.get(run_id)
        return view

    def turn(self, run_id: str, round_index: str, name: str) -> dict:
        """The exact prompt of one turn and every reply to it."""
        run_dir = self._run_dir(run_id)
        state = read_state(run_dir)
        if state is None or name not in [participant["name"] for participant in state["participants"]]:
            raise ApiError(404, f"no participant '{name}' in this run")
        if not round_index.isdigit():
            raise ApiError(400, "round must be a number")
        prompt_file, reply_files = turn_files(run_dir, int(round_index), name)
        try:
            prompt = prompt_file.read_text(encoding="utf-8")
        except OSError as error:
            raise ApiError(404, "this turn was never asked") from error
        return {
            "prompt": prompt,
            "replies": [{"file": path.name, "text": path.read_text(encoding="utf-8")} for path in reply_files],
        }

    def config(self) -> dict:
        """What the page needs to offer a new run."""
        workspaces: list[str] = []
        for run in list_runs(self.runs_dir):
            if run.workspace not in workspaces and Path(run.workspace).is_dir():
                workspaces.append(run.workspace)
        settings = read_config(self.config_path)
        fields = ("name", "kind", "model", "effort")
        return {
            # extra_args stay on the server: the page never sees or sends them.
            "agents": [{key: value for key, value in asdict(spec).items() if key in fields}
                       for spec in settings.agents.values()],
            "lineup": list(settings.lineup),
            "driver": settings.driver,
            "max_participants": MAX_PARTICIPANTS,
            "rounds": DEFAULT_ROUNDS,
            "workspaces": workspaces[:MAX_RECENT_WORKSPACES],
        }

    @staticmethod
    def directories(prefix: str) -> list[str]:
        """Directories that complete a path being typed, as a shell would with Tab."""
        text = prefix.strip()
        if not text:
            return []
        path = Path(text).expanduser()
        parent, stem = (path, "") if text.endswith(("/", "\\")) else (path.parent, path.name.lower())
        try:
            matches = sorted(
                str(entry) for entry in parent.iterdir()
                if entry.name.lower().startswith(stem) and not entry.name.startswith((".", "$")) and entry.is_dir()
            )
        except OSError:
            return []
        return matches[:MAX_DIRECTORY_SUGGESTIONS]

    # --- actions ---------------------------------------------------------

    def start(self, body: dict) -> dict:
        # An empty task is judged by create_run: it is allowed when every participant
        # continues a session.
        task = str(body.get("task", "")).strip()
        workspace_text = str(body.get("workspace", "")).strip()
        if not workspace_text:
            # No fallback to the server's own directory: the participants read all of it.
            raise ApiError(400, "choose the workspace: the directory the participants may read")
        workspace = Path(workspace_text).expanduser().resolve()
        if not workspace.is_dir():
            raise ApiError(400, f"the workspace is not a directory: {workspace}")
        entries = body.get("participants")
        if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
            raise ApiError(400, "participants must be a list of objects")
        # Each entry names an agent of the participants file; the same agent may come
        # several times. The server names the participants: a name ends up in file names.
        agent_names = [str(entry.get("agent", entry.get("name", ""))).strip() for entry in entries]
        try:
            specs = lineup_specs(read_config(self.config_path), agent_names)
        except ValueError as error:
            raise ApiError(400, str(error)) from error
        sessions = {}
        for spec, entry in zip(specs, entries):
            # kind and extra_args come from the participants file only, never from the page.
            if "model" in entry:
                spec.model = str(entry["model"]).strip()
            if "effort" in entry:
                spec.effort = str(entry["effort"]).strip()
            if str(entry.get("session", "")).strip():
                sessions[spec.name] = str(entry["session"]).strip()
        # With a driver the text goes to the driver first and no participant is asked
        # until /go. Without a text there is nothing to shape: the sessions carry the task.
        is_brief = bool(body.get("driver")) and bool(task)
        try:
            state, run_dir = create_run(task, workspace, specs, self.runs_dir, sessions, is_brief=is_brief)
        except (ValueError, OSError) as error:
            raise ApiError(400, str(error)) from error
        if is_brief:
            save_driver(run_dir, new_driver(self._driver_spec(body["driver"])))
            self._ask_driver(run_dir, KIND_BRIEF, task)
        else:
            self._launch(state, run_dir, "", body)
        return {"id": run_dir.name}

    def driver_say(self, run_id: str, body: dict) -> dict:
        """Before the rounds: the owner talks to the driver. After: the owner asks for advice."""
        run_dir = self._run_dir(run_id)
        text = str(body.get("text", "")).strip()
        state = read_state(run_dir)
        if state is None:
            raise ApiError(503, "the state is being written; ask again")
        if self._driver(run_id) is not None:
            raise ApiError(409, "the driver is still answering; wait, or abort")
        if state["status"] == STATUS_BRIEF:
            if not text:
                raise ApiError(400, "write to the driver, or /go to start the rounds")
            self._ask_driver(run_dir, KIND_BRIEF, text)
            return {}
        controller = self._controller(run_id)
        if controller is not None and not controller.is_paused:
            raise ApiError(409, "the participants are answering; ask the driver at the pause")
        if not any(record["complete"] for record in state["rounds"]):
            raise ApiError(409, "there are no drafts to advise on yet")
        if load_driver(run_dir) is None:
            save_driver(run_dir, new_driver(self._driver_spec(body.get("driver"))))
        self._ask_driver(run_dir, KIND_ADVICE, text)
        return {}

    def go(self, run_id: str, body: dict) -> dict:
        """End the talk with the driver: write its files, set the task, start the rounds."""
        run_dir = self._run_dir(run_id)
        state = read_state(run_dir)
        if state is None:
            raise ApiError(503, "the state is being written; ask again")
        if state["status"] != STATUS_BRIEF:
            raise ApiError(409, "this run already has its task")
        if self._driver(run_id) is not None:
            raise ApiError(409, "the driver is still answering; wait, or abort")
        data = load_driver(run_dir)
        try:
            if data is not None:
                write_files(data, Path(state["workspace"]), bool(body.get("overwrite")))
        except (ValueError, OSError) as error:
            raise ApiError(409, str(error)) from error
        state["task"] = run_task(data, state)
        state["status"] = STATUS_RUNNING
        (run_dir / "task.md").write_text(state["task"] + "\n", encoding="utf-8")
        save_state(run_dir, state)
        self._launch(state, run_dir, "", body)
        return {}

    def proceed(self, run_id: str, body: dict) -> dict:
        """Run on: leave a pause, finish an interrupted round, or reopen a finished run."""
        run_dir = self._run_dir(run_id)
        note = str(body.get("note", "")).strip()
        controller = self._controller(run_id)
        if controller is not None:
            if "pause" in body:
                controller.is_pause_enabled = bool(body["pause"])
            if not controller.resume(note):
                raise ApiError(409, "the participants are answering; wait for the pause, or abort")
            return {}
        state = read_state(run_dir)
        if state is None:
            raise ApiError(503, "the state is being written; ask again")
        if state["status"] == STATUS_BRIEF:
            raise ApiError(409, "this run has no task yet: write to the driver, or /go to start the rounds")
        is_round_open = bool(state["rounds"]) and not state["rounds"][-1]["complete"]
        if state["status"] == STATUS_CONSENSUS and not note and not is_round_open:
            raise ApiError(409, "this run already has a consensus; write a note to reopen it")
        self._launch(state, run_dir, note, body)
        return {}

    def stop(self, run_id: str) -> dict:
        self._run_dir(run_id)
        controller = self._controller(run_id)
        if controller is None or not controller.stop():
            raise ApiError(409, "the run is not paused; abort ends answers in flight")
        return {}

    def abort(self, run_id: str) -> dict:
        self._run_dir(run_id)
        worker = self._driver(run_id)
        controller = self._controller(run_id)
        if worker is None and controller is None:
            raise ApiError(409, "the run is not going")
        if worker is not None:
            worker.abort()
        # A paused run stays paused when only the driver was working.
        if controller is not None and (worker is None or not controller.is_paused):
            controller.abort()
        return {}

    def set_pause(self, run_id: str, body: dict) -> dict:
        self._run_dir(run_id)
        controller = self._controller(run_id)
        if controller is not None:
            controller.is_pause_enabled = bool(body.get("enabled", True))
        return {}

    def shutdown(self) -> None:
        """End every CLI that is still answering. The states on disk stay continuable."""
        with self._lock:
            controllers = list(self._controllers.values()) + list(self._drivers.values())
        for controller in controllers:
            controller.abort()
        for controller in controllers:
            controller.wait(10)

    # --- routing ---------------------------------------------------------

    def handle(self, method: str, path: str, query: dict[str, list[str]], body: dict) -> object:
        def first(name: str) -> str:
            return (query.get(name) or [""])[0]

        if path == "/api/runs":
            return self.runs() if method == "GET" else self.start(body)
        if path == "/api/config" and method == "GET":
            return self.config()
        if path == "/api/dirs" and method == "GET":
            return self.directories(first("path"))
        match = RUN_ROUTE.fullmatch(path)
        if match:
            run_id, action = match.groups()
            if method == "GET" and action is None:
                return self.view(run_id)
            if method == "GET" and action == "turn":
                return self.turn(run_id, first("round"), first("name"))
            if method == "POST" and action == "continue":
                return self.proceed(run_id, body)
            if method == "POST" and action == "stop":
                return self.stop(run_id)
            if method == "POST" and action == "abort":
                return self.abort(run_id)
            if method == "POST" and action == "pause":
                return self.set_pause(run_id, body)
            if method == "POST" and action == "driver":
                return self.driver_say(run_id, body)
            if method == "POST" and action == "go":
                return self.go(run_id, body)
        raise ApiError(404, f"no such route: {method} {path}")


def make_handler(manager: RunManager, token: str) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "conclave"

        def log_message(self, format: str, *args: object) -> None:
            # One line per poll would bury everything else on the console.
            return

        def _send(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", CONTENT_SECURITY_POLICY)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, payload: object) -> None:
            self._send(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

        def _is_host_local(self) -> bool:
            host, _, port = self.headers.get("Host", "").rpartition(":")
            return host in ("127.0.0.1", "localhost") and port == str(self.server.server_port)

        def _serve(self, method: str) -> None:
            if not self._is_host_local():
                self._json(403, {"error": "this server answers only as 127.0.0.1 or localhost"})
                return
            url = urlsplit(self.path)
            if method == "GET" and url.path in STATIC_FILES:
                name, content_type = STATIC_FILES[url.path]
                self._send(200, (WEB_DIR / name).read_bytes(), content_type)
                return
            if not url.path.startswith("/api/"):
                self._json(404, {"error": "not found"})
                return
            if not hmac.compare_digest(self.headers.get(TOKEN_HEADER, "").encode("utf-8"), token.encode("utf-8")):
                self._json(401, {"error": "missing or wrong token; open the address the server printed at start"})
                return
            body: object = {}
            if method == "POST":
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = -1
                if not 0 <= length <= MAX_BODY_BYTES:
                    self._json(413, {"error": "the request body is missing its length or is too large"})
                    return
                try:
                    body = json.loads(self.rfile.read(length) or b"{}")
                except ValueError:
                    body = None
                if not isinstance(body, dict):
                    self._json(400, {"error": "the request body must be a JSON object"})
                    return
            try:
                self._json(200, manager.handle(method, url.path, parse_qs(url.query), body))
            except ApiError as error:
                self._json(error.status, {"error": error.message})
            except Exception:
                # The page is the only place the owner looks; a bare 500 would tell nothing.
                self._json(500, {"error": traceback.format_exc()})

        def do_GET(self) -> None:
            self._serve("GET")

        def do_POST(self) -> None:
            self._serve("POST")

    return Handler


def make_server(manager: RunManager, token: str, port: int) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(manager, token))
    server.daemon_threads = True
    return server


def serve(runs_dir: Path, port: int = DEFAULT_PORT, is_browser_opened: bool = True) -> int:
    manager = RunManager(runs_dir)
    token = secrets.token_urlsafe(24)
    try:
        server = make_server(manager, token, port)
    except OSError:
        # The port is taken, most likely by another conclave window. Any free one will do.
        server = make_server(manager, token, 0)
    # The token rides in the fragment: a fragment is never sent to a server or kept in a referrer.
    address = f"http://127.0.0.1:{server.server_port}/#token={token}"
    print(f"conclave is at {address}")
    print("Ctrl+C stops the server and the participants that are still answering.")
    if is_browser_opened:
        webbrowser.open(address)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("stopping")
    finally:
        manager.shutdown()
        server.server_close()
    return 0
