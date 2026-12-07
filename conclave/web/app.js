"use strict";

// The page of conclave: a chat where the first message is the task, the participants
// answer round by round, and every later message of the owner is a note to all of them.
//
// Everything that comes from a model or from disk is put into the page with textContent,
// never as HTML: a draft is text and must stay text.

const TOKEN_HEADER = "X-Conclave-Token";
const POLL_MILLISECONDS = 1000;
const NICK_COLOURS = 6;
const MAX_ROUNDS = 20;
const EFFORTS = ["", "low", "medium", "high", "xhigh", "max"];
// Above this share of changed text two drafts are different answers, not variants, and
// marking nearly every word would hide the few marks that matter elsewhere.
const WIDE_DIFFERENCE = 0.6;
const HELP = [
  "text + Enter     before the rounds: message to the driver, which shapes the task",
  "/go [overwrite]  start the rounds with the driver's brief; overwrite lets its files replace existing ones",
  "/driver on|off   new runs go to the driver first, or straight to the participants",
  "text + Enter     at a pause: note to all participants, then the next round",
  "Enter            at a pause: next round without a note",
  "/advise [text]   at a pause: the driver says what divides the drafts and proposes a note",
  "/note            put the note the driver proposed into the prompt, to edit and send",
  "/stop            end here with the drafts as they stand",
  "/abort           stop the participants that are answering now",
  "/new             start another run",
  "/copy [D4]       copy the result, or the draft you name",
  "/pause on|off    wait for you after each round, or run to the end",
  "/final on|off    one vote-only round when the rounds run out",
  "/rounds N        critique rounds to run at most",
].join("\n");

const nodes = {
  app: document.getElementById("app"),
  runs: document.getElementById("runs"),
  newRun: document.getElementById("new-run"),
  title: document.getElementById("title"),
  log: document.getElementById("log"),
  status: document.getElementById("status"),
  input: document.getElementById("input"),
  hint: document.getElementById("hint"),
  standing: document.getElementById("standing"),
  directories: document.getElementById("directories"),
};

const ui = {
  token: takeToken(),
  config: null,
  runs: [],
  runsJson: "",
  runId: null, // null shows the form for a new run
  view: null,
  viewJson: "",
  notes: [], // lines this page adds to the chat: {text, kind}
  raw: new Map(), // "round:name" -> prompt and replies shown under that message
  settings: loadStored("conclave.settings", { pause: true, runoff: true, rounds: 0, driver: true }),
  setup: loadStored("conclave.setup", { workspace: "", seats: [], driver: {} }),
  problem: "",
  isPolling: false,
};

// --- small helpers -----------------------------------------------------

function takeToken() {
  const parameters = new URLSearchParams(location.hash.slice(1));
  const token = parameters.get("token");
  if (token) {
    sessionStorage.setItem("conclave.token", token);
    parameters.delete("token");
    history.replaceState(null, "", location.pathname + (parameters.toString() ? "#" + parameters : ""));
  }
  return sessionStorage.getItem("conclave.token") || "";
}

function loadStored(key, fallback) {
  try {
    return Object.assign({}, fallback, JSON.parse(localStorage.getItem(key) || "{}"));
  } catch (error) {
    return fallback;
  }
}

function store(key, value) {
  try {
    localStorage.setItem(key, JSON.stringify(value));
  } catch (error) {
    // Private windows refuse storage; the page works without remembering.
  }
}

function make(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function action(label, handler, isEnabled = true) {
  const button = make("button", "action", label);
  button.type = "button";
  button.disabled = !isEnabled;
  button.addEventListener("click", handler);
  return button;
}

function formatSeconds(seconds) {
  const whole = Math.max(0, Math.round(seconds));
  return `${Math.floor(whole / 60)}:${String(whole % 60).padStart(2, "0")}`;
}

function formatTokens(count) {
  if (count >= 1000000) return `${(count / 1000000).toFixed(1)}M`;
  return count >= 1000 ? `${Math.round(count / 1000)}k` : String(count);
}

async function api(method, path, body) {
  const headers = { [TOKEN_HEADER]: ui.token };
  if (body) headers["Content-Type"] = "application/json";
  const response = await fetch(path, { method, headers, body: body ? JSON.stringify(body) : undefined });
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(payload.error || `${response.status} ${response.statusText}`);
    error.status = response.status;
    throw error;
  }
  return payload;
}

function say(text, kind = "") {
  ui.notes.push({ text, kind });
  if (ui.runId === null) {
    nodes.log.append(make("div", `system ${kind}`.trim(), text));
    nodes.log.scrollTop = nodes.log.scrollHeight;
  } else {
    render(true);
  }
}

function nickClass(view, name) {
  const position = view.participants.findIndex((participant) => participant.name === name);
  return `nick-${Math.max(0, position) % NICK_COLOURS}`;
}

// --- runs list ---------------------------------------------------------

function isDriverBusy(run) {
  // A row of the runs list carries the flag itself; a view carries it in its driver part.
  return Boolean(run.is_driver_busy || (run.driver && run.driver.is_busy));
}

function runTag(run) {
  if (isDriverBusy(run)) return "run";
  if (run.is_paused) return "wait";
  if (run.is_active) return "run";
  return { brief: "brief", consensus: "done", majority: "maj", no_consensus: "split" }[run.status] || "stop";
}

function renderRuns() {
  nodes.runs.replaceChildren(...ui.runs.map((run) => {
    const item = make("li", run.id === ui.runId ? "selected" : "");
    item.tabIndex = 0;
    item.title = run.task;
    const meta = make("div", "meta");
    const tag = runTag(run);
    meta.append(make("span", `tag ${tag}`, tag), make("span", "", run.started));
    item.append(meta, make("div", "task", run.task));
    item.addEventListener("click", () => selectRun(run.id));
    item.addEventListener("keydown", (event) => {
      if (event.key === "Enter") selectRun(run.id);
    });
    return item;
  }));
  document.title = ui.runs.some((run) => run.is_paused) ? "(waiting) conclave" : "conclave";
}

function selectRun(runId) {
  ui.runId = runId;
  ui.view = null;
  ui.viewJson = "";
  ui.notes = [];
  ui.raw.clear();
  history.replaceState(null, "", runId ? `#run=${encodeURIComponent(runId)}` : location.pathname);
  renderRuns();
  if (runId === null) {
    renderNewRun();
  } else {
    nodes.log.replaceChildren(make("div", "system", "loading"));
    nodes.standing.replaceChildren();
    refreshView();
  }
  nodes.input.focus();
}

// --- new run -----------------------------------------------------------

function renderNewRun() {
  nodes.app.classList.add("no-standing");
  nodes.title.textContent = "new run";
  const setup = make("div", "setup");

  const workspace = make("input", "field wide");
  workspace.id = "workspace";
  workspace.setAttribute("list", "directories");
  // No fallback to the server's own directory: what the participants may read is a
  // choice the owner makes, not a default.
  workspace.value = ui.setup.workspace || ui.config.workspaces[0] || "";
  workspace.placeholder = "directory the participants may read, for example C:\\Repos\\project";
  workspace.addEventListener("input", () => suggestDirectories(workspace.value));
  const workspaceCell = make("div");
  workspaceCell.append(workspace, make("div", "note",
    "participants can read everything in this directory; they cannot change files"));
  setup.append(make("div", "key", "workspace"), workspaceCell);

  const seats = make("div");
  seats.id = "seats";
  const seatList = make("div");
  seatList.id = "seat-list";
  savedSeats().forEach((seat) => seatList.append(seatRow(seat)));
  const addSeat = action("+ add participant", () => {
    if (seatList.children.length >= ui.config.max_participants) {
      say(`at most ${ui.config.max_participants} participants`, "error");
      return;
    }
    const last = seatList.lastElementChild;
    seatList.append(seatRow(agentDefaults(last ? last.querySelector("select.agent-pick").value : "")));
    renumberSeats(seatList);
  });
  seats.append(seatList, addSeat, make("div", "note",
    "pick any agent for any seat; the same agent may sit several times (claude, claude-2). A session id lets a "
    + "participant continue a conversation you already had with its CLI. The run works on a duplicate, and the "
    + "workspace must be the directory that conversation was started in. When every participant has one, Enter "
    + "without a task continues that work"));
  setup.append(make("div", "key", "participants"), seats);
  renumberSeats(seatList);

  const driverRow = agentRow(savedDriver(), "driver-row");
  driverRow.id = "driver";
  const driverCell = make("div");
  driverCell.append(driverRow, make("div", "note",
    "any agent can drive. With driver:on your first message goes to the driver. It reads the workspace, shapes "
    + "the message into a task with one deliverable and asks you what only you can answer. /go starts the rounds"));
  setup.append(make("div", "key", "driver"), driverCell);

  nodes.log.replaceChildren(
    make("div", "system", "new run: your first message says what you want. With driver:on the driver shapes it "
      + "into a task first; with driver:off it is the task as written. Every participant drafts an answer, "
      + "then they criticise the drafts and vote until all back the same one."),
    setup,
  );
  renderStatus();
  renderHint();
}

function agentByName(name) {
  return ui.config.agents.find((agent) => agent.name === name) || ui.config.agents[0];
}

function agentDefaults(name) {
  const agent = agentByName(name);
  return agent ? { agent: agent.name, model: agent.model, effort: agent.effort } : { agent: "", model: "", effort: "" };
}

function savedSeats() {
  const known = (seat) => seat && ui.config.agents.some((agent) => agent.name === seat.agent);
  const seats = Array.isArray(ui.setup.seats) ? ui.setup.seats.filter(known) : [];
  return seats.length ? seats : ui.config.lineup.map(agentDefaults);
}

function savedDriver() {
  const saved = ui.setup.driver || {};
  return ui.config.agents.some((agent) => agent.name === saved.agent) ? saved : agentDefaults(ui.config.driver);
}

// One agent with its model and effort: a seat of a participant, or the driver.
function agentRow(seat, className) {
  const row = make("div", className);
  const pick = make("select", "field agent-pick");
  ui.config.agents.forEach((agent) => {
    const option = make("option", "", `${agent.name} (${agent.kind})`);
    option.value = agent.name;
    pick.append(option);
  });
  pick.value = seat.agent;
  const model = make("input", "field model");
  model.placeholder = "model: CLI default";
  model.value = seat.model || "";
  const effort = make("select", "field effort");
  EFFORTS.forEach((level) => {
    const option = make("option", "", level || "effort: CLI default");
    option.value = level;
    effort.append(option);
  });
  effort.value = seat.effort || "";
  const noEffort = make("span", "note", "effort is part of the model id");
  const showKind = () => {
    const isCursor = agentByName(pick.value).kind === "cursor";
    effort.hidden = isCursor;
    noEffort.hidden = !isCursor;
  };
  pick.addEventListener("change", () => {
    const defaults = agentDefaults(pick.value);
    model.value = defaults.model;
    effort.value = defaults.effort;
    showKind();
    renumberSeats();
  });
  showKind();
  row.append(pick, model, effort, noEffort);
  return row;
}

function seatRow(seat) {
  const row = agentRow(seat, "agent");
  const name = make("span", "name");
  row.prepend(name);
  // Not remembered between runs: a session is continued once, on purpose.
  const session = make("input", "field session");
  session.placeholder = "continue session: id (optional)";
  row.append(session, action("remove", () => {
    if (row.parentNode.children.length <= 2) {
      say("a consensus needs at least two participants", "error");
      return;
    }
    row.remove();
    renumberSeats();
  }));
  return row;
}

// The names the server will give: an agent that sits twice becomes claude, claude-2.
function renumberSeats(list = document.getElementById("seat-list")) {
  if (!list) return;
  const counts = new Map();
  list.querySelectorAll(".agent").forEach((row, position) => {
    const agent = row.querySelector("select.agent-pick").value;
    counts.set(agent, (counts.get(agent) || 0) + 1);
    const count = counts.get(agent);
    const name = row.querySelector(".name");
    name.className = `name nick-${position % NICK_COLOURS}`;
    name.textContent = count === 1 ? agent : `${agent}-${count}`;
  });
}

function readAgentRow(row) {
  const effort = row.querySelector("select.effort");
  return {
    agent: row.querySelector("select.agent-pick").value,
    model: row.querySelector("input.model").value.trim(),
    effort: effort.hidden ? "" : effort.value,
  };
}

let directoryTimer = 0;
function suggestDirectories(prefix) {
  clearTimeout(directoryTimer);
  directoryTimer = setTimeout(async () => {
    try {
      const found = await api("GET", `/api/dirs?path=${encodeURIComponent(prefix)}`);
      nodes.directories.replaceChildren(...found.map((path) => {
        const option = make("option");
        option.value = path;
        return option;
      }));
    } catch (error) {
      // Suggestions are a convenience; the path can still be typed in full.
    }
  }, 150);
}

function readSetup() {
  const rows = [...document.querySelectorAll("#seat-list .agent")];
  const seats = rows.map(readAgentRow);
  const sessions = rows.map((row) => row.querySelector("input.session").value.trim());
  const driver = readAgentRow(document.getElementById("driver"));
  ui.setup = { workspace: document.getElementById("workspace").value.trim(), seats, driver };
  store("conclave.setup", ui.setup);
  return { setup: ui.setup, sessions };
}

function driverOptions() {
  return savedDriver();
}

async function startRun(task) {
  const { setup, sessions } = readSetup();
  const participants = setup.seats.map((seat, position) => Object.assign({ session: sessions[position] }, seat));
  // Without a task the run continues the work of the sessions, so each participant needs one.
  if (!task && !(participants.length && participants.every((participant) => participant.session))) {
    say("type the task, then press Enter. Only when every participant continues a session can it be left out");
    return;
  }
  try {
    const driver = ui.settings.driver ? driverOptions() : null;
    const created = await api("POST", "/api/runs",
      Object.assign({ task, workspace: setup.workspace, participants, driver }, runOptions()));
    nodes.input.value = "";
    growInput();
    await refreshRuns();
    selectRun(created.id);
  } catch (error) {
    say(error.message, "error");
  }
}

// --- one run -----------------------------------------------------------

function roundLabel(round) {
  if (round.kind === "opening") return "opening";
  return round.kind === "runoff" ? "final vote" : `round ${round.index}`;
}

function ownerMessage(text, nick = "you>") {
  const message = make("div", "message owner");
  const head = make("div", "head");
  head.append(make("span", "nick", nick));
  message.append(head, make("pre", "body", text));
  return message;
}

function driverMessage(message) {
  if (message.role === "owner") return ownerMessage(message.text || "/advise");
  const node = make("div", "message driver");
  const head = make("div", "head");
  head.append(make("span", "nick", "driver>"));
  const what = [];
  if (message.kind === "advice") what.push("advice");
  if (message.is_brief_changed) what.push("brief updated");
  (message.files || []).forEach((path) => what.push(`file ${path}`));
  if (what.length) head.append(make("span", "what", what.join(", ")));
  if (message.seconds !== null && message.seconds !== undefined) head.append(make("span", "took", formatSeconds(message.seconds)));
  node.append(head);
  if (message.text) node.append(make("pre", "body", message.text));
  if (message.questions) node.append(make("pre", "questions", message.questions));
  if (message.note) node.append(make("pre", "suggested", message.note));
  return node;
}

function driverBusyMessage(driver) {
  const node = make("div", "message driver");
  const head = make("div", "head");
  head.append(make("span", "nick", "driver>"), make("span", "what", "is working"));
  if (driver.asked_at) {
    const timer = make("span", "took timer", formatSeconds(Date.now() / 1000 - driver.asked_at));
    timer.dataset.asked = driver.asked_at;
    head.append(timer);
  }
  head.append(make("span", "cursor"));
  node.append(head);
  return node;
}

function turnMessage(view, round, turn) {
  const message = make("div", `message ${nickClass(view, turn.name)}`);
  const head = make("div", "head");
  head.append(make("span", "nick", `${turn.name}>`));
  const what = make("span", "what");
  if (turn.state === "working") {
    what.textContent = "is writing";
    head.append(what);
    if (turn.asked_at) {
      const timer = make("span", "took timer", formatSeconds(Date.now() / 1000 - turn.asked_at));
      timer.dataset.asked = turn.asked_at;
      head.append(timer);
    }
    head.append(make("span", "cursor"));
    message.append(head);
    return message;
  }
  if (turn.state === "missing") {
    what.textContent = "no answer";
    head.append(what);
    message.append(head);
    return message;
  }
  if (turn.state === "new") {
    what.append(round.kind === "opening" ? "drafts " : "writes new draft ", make("b", "", turn.draft_id));
  } else {
    what.append("votes for ", make("b", "", turn.draft_id));
  }
  head.append(what);
  if (turn.seconds !== null) head.append(make("span", "took", formatSeconds(turn.seconds)));
  const key = `${round.index}:${turn.name}`;
  head.append(action(ui.raw.has(key) ? "hide raw" : "raw", () => toggleRaw(round.index, turn.name)));
  message.append(head);
  if (turn.draft) message.append(make("pre", "body", turn.draft));
  if (turn.objections) message.append(make("pre", "objections", turn.objections));
  if (ui.raw.has(key)) message.append(make("pre", "raw", ui.raw.get(key)));
  return message;
}

function standingLine(round) {
  const backers = new Map();
  round.turns.forEach((turn) => {
    if (!turn.draft_id) return;
    backers.set(turn.draft_id, (backers.get(turn.draft_id) || []).concat(turn.name));
  });
  const line = make("div", "system");
  let isFirst = true;
  [...backers.entries()].sort((left, right) => right[1].length - left[1].length).forEach(([draftId, names]) => {
    line.append(isFirst ? "" : "    ", make("span", "draft-id", draftId), ` <- ${names.join(", ")}`);
    isFirst = false;
  });
  return line;
}

async function toggleRaw(roundIndex, name) {
  const key = `${roundIndex}:${name}`;
  if (ui.raw.has(key)) {
    ui.raw.delete(key);
  } else {
    try {
      const turn = await api("GET", `/api/runs/${encodeURIComponent(ui.runId)}/turn?round=${roundIndex}&name=${encodeURIComponent(name)}`);
      const parts = [`=== prompt ===\n\n${turn.prompt.trim()}`];
      turn.replies.forEach((reply) => parts.push(`=== reply (${reply.file}) ===\n\n${reply.text.trim()}`));
      ui.raw.set(key, parts.join("\n\n\n"));
    } catch (error) {
      say(error.message, "error");
      return;
    }
  }
  render(true);
}

function verdictLine(view) {
  if (isDriverBusy(view) || view.status === "brief") return null;
  if (view.is_paused) return make("div", "system wait", "waiting for you");
  if (view.is_active) return null;
  const kind = { consensus: "good", majority: "warn", no_consensus: "error" }[view.status] || "";
  return make("div", `system ${kind}`.trim(), view.hint);
}

function renderLog(view) {
  const log = nodes.log;
  const isAtBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 60;
  const driver = view.driver;
  const talk = driver ? driver.messages : [];
  const children = [];
  // What the owner and the driver said before the rounds comes first; advice asked at a
  // pause sits before the round that followed it.
  talk.filter((message) => message.kind === "brief").forEach((message) => children.push(driverMessage(message)));
  if (view.status !== "brief") {
    const isShaped = Boolean(driver && driver.has_brief_talk);
    if (isShaped) children.push(make("div", "rule", "task"));
    children.push(ownerMessage(view.task, isShaped ? "task>" : "you>"));
  }
  const who = view.participants.map((participant) => {
    const continued = participant.adopted_from ? `continues ${participant.adopted_from.slice(0, 8)}` : "";
    const detail = [participant.model, participant.effort, continued].filter(Boolean).join(", ");
    return detail ? `${participant.name} (${detail})` : participant.name;
  });
  children.push(make("div", "system", `in the room: ${who.join(", ")}`));
  const advice = talk.filter((message) => message.kind !== "brief");
  view.rounds.forEach((round) => {
    advice.filter((message) => message.position === round.index).forEach((message) => children.push(driverMessage(message)));
    children.push(make("div", "rule", roundLabel(round)));
    if (round.note) children.push(ownerMessage(round.note));
    round.turns.forEach((turn) => children.push(turnMessage(view, round, turn)));
    if (round.complete) children.push(standingLine(round));
  });
  advice.filter((message) => message.position >= view.rounds.length).forEach((message) => children.push(driverMessage(message)));
  if (driver && driver.is_busy) children.push(driverBusyMessage(driver));
  if (driver && driver.error) children.push(make("div", "system error", `driver: ${driver.error}`));
  if (view.notice) {
    children.push(make("div", "system error", view.notice.kind === "aborted" ? `aborted: ${view.notice.text}` : view.notice.text));
  }
  const verdict = verdictLine(view);
  if (verdict) children.push(verdict);
  ui.notes.forEach((note) => children.push(make("div", `system ${note.kind}`.trim(), note.text)));
  log.replaceChildren(...children);
  if (isAtBottom) log.scrollTop = log.scrollHeight;
}

function renderBrief(view) {
  const driver = view.driver;
  const children = [make("h2", "", "brief")];
  if (!driver || !driver.brief) {
    children.push(make("p", "empty", "no brief yet. /go now would send your first message as written"));
  } else {
    const card = make("div", "card");
    const head = make("div", "head");
    head.append(make("span", "draft-id", "task"), "for the participants", make("span", "spacer"),
      action("copy", () => copyText(driver.brief, "the brief")));
    card.append(head, make("pre", "text", driver.brief));
    children.push(card);
  }
  ((driver && driver.files) || []).forEach((file) => {
    const card = make("div", "card");
    const head = make("div", "head");
    const isFree = !file.status.startsWith("refused") && !file.status.startsWith("replaces");
    head.append(make("span", "draft-id", file.path), make("span", isFree ? "origin" : "origin blocked", file.status));
    card.append(head, make("div", "origin", "written into the workspace at /go"), make("pre", "text", file.text));
    children.push(card);
  });
  nodes.standing.replaceChildren(...children);
}

function renderStanding(view) {
  if (view.status === "brief") {
    renderBrief(view);
    return;
  }
  const children = [make("h2", "", "standing")];
  if (!view.standing.length) children.push(make("p", "empty", "no drafts yet"));
  view.standing.forEach((draft) => {
    const card = make("div", "card");
    if (draft.is_winner) card.classList.add("winner", view.status);
    const head = make("div", "head");
    head.append(make("span", "draft-id", draft.id), "<-");
    draft.backers.forEach((name) => head.append(make("span", `name ${nickClass(view, name)}`, name)));
    if (draft.is_winner) head.append(make("span", "verdict", view.status === "consensus" ? "consensus" : "majority"));
    head.append(make("span", "spacer"), action("copy", () => copyDraft(draft.id)));
    card.append(head);

    const changed = draft.pieces.filter((piece) => piece[1]).reduce((sum, piece) => sum + piece[0].length, 0);
    const isWide = changed > draft.text.length * WIDE_DIFFERENCE;
    let origin = `by ${draft.author}, ${draft.round === 0 ? "opening" : `round ${draft.round}`}`;
    if (draft.base_id) origin += isWide ? `; differs widely from ${draft.base_id}` : `; marked: differs from ${draft.base_id}`;
    card.append(make("div", "origin", origin));

    const text = make("pre", "text");
    draft.pieces.forEach(([piece, isChanged]) => {
      text.append(isChanged && !isWide ? make("mark", "", piece) : piece);
    });
    card.append(text);

    if (draft.objections.length) {
      const against = make("div", "against");
      against.append(make("div", "origin", "objections against it"));
      draft.objections.forEach(([name, objection]) => {
        const line = make("p");
        line.append(make("span", `name ${nickClass(view, name)}`, `${name}:`), ` ${objection}`);
        against.append(line);
      });
      card.append(against);
    }
    children.push(card);
  });
  if (view.other_objections.length) {
    const card = make("div", "card");
    card.append(make("div", "origin", "other objections"));
    view.other_objections.forEach(([name, objection]) => {
      const line = make("p");
      line.append(make("span", `name ${nickClass(view, name)}`, `${name}:`), ` ${objection}`);
      card.append(line);
    });
    children.push(card);
  }
  nodes.standing.replaceChildren(...children);
}

function renderStatus() {
  const view = ui.runId === null ? null : ui.view;
  const state = make("div", "row");
  const options = make("div", "row");
  if (view) {
    const tag = runTag(view);
    const isIdle = !view.is_active;
    const isBusy = isDriverBusy(view);
    state.append(
      make("span", `tag ${tag}`, `[${tag}]`),
      make("span", "", isBusy ? "the driver is working" : view.hint),
      make("span", "spacer"),
    );
    if (view.status === "brief") {
      state.append(
        action("go", () => go(false), !isBusy),
        action("abort", () => post("abort"), isBusy),
      );
    } else {
      state.append(
        action("continue", () => proceed(nodes.input.value.trim()), view.is_paused || isIdle),
        action("advise", () => advise(""), !isBusy && (view.is_paused || isIdle) && view.standing.length > 0),
        action("stop", () => post("stop"), view.is_paused),
        action("abort", () => {
          if (isBusy && view.is_paused) post("abort");
          else if (confirm("Stop all participants now? Answers already received are kept.")) post("abort");
        }, view.is_active || isBusy),
        action("copy", () => copyDraft(""), Boolean(view.result_id)),
      );
    }
  }
  options.append(
    action(`driver:${ui.settings.driver ? "on" : "off"}`, () => setToggle("driver", !ui.settings.driver)),
    action(`pause:${ui.settings.pause ? "on" : "off"}`, () => setToggle("pause", !ui.settings.pause)),
    action(`final:${ui.settings.runoff ? "on" : "off"}`, () => setToggle("runoff", !ui.settings.runoff)),
    action(`rounds:${ui.settings.rounds}`, () => setRounds(ui.settings.rounds % 10 + 1)),
    make("span", "spacer"),
  );
  if (view) {
    const used = Object.entries(view.tokens);
    if (view.driver) used.push(["driver", view.driver.tokens]);
    const tokens = used.map(([name, count]) => `${name} ${formatTokens(count[0])}/${formatTokens(count[1])}`);
    options.append(make("span", "tokens", `tokens in/out: ${tokens.join("  ")}`));
  }
  nodes.status.replaceChildren(...(view ? [state, options] : [options]));
}

function renderHint() {
  const view = ui.view;
  let text;
  if (ui.problem) {
    text = ui.problem;
  } else if (ui.runId === null) {
    text = ui.settings.driver
      ? "Enter sends your text to the driver  |  Shift+Enter: new line  |  /driver off  /help"
      : "Enter starts the run  |  Shift+Enter: new line  |  /driver on  /help";
  } else if (!view) {
    text = "";
  } else if (isDriverBusy(view)) {
    text = "the driver is working  |  /abort stops it";
  } else if (view.status === "brief") {
    text = "text + Enter: answer the driver  |  /go: start the rounds with the brief  |  /help";
  } else if (view.is_paused) {
    text = "Enter: next round  |  text + Enter: note to all, then next round  |  /advise  /stop  /abort  /help";
  } else if (view.is_active) {
    text = "participants are answering  |  /abort stops them  |  notes go in at the pause";
  } else if (view.status === "consensus") {
    text = "text + Enter reopens the run with your note  |  /copy  /new  /help";
  } else {
    text = "Enter: more rounds  |  text + Enter: reopen with your note  |  /copy  /new  /help";
  }
  nodes.hint.textContent = text;
  nodes.hint.className = ui.problem ? "system error" : "";
}

function render(isForced = false) {
  if (ui.runId === null) {
    renderStatus();
    renderHint();
    return;
  }
  const view = ui.view;
  if (!view) return;
  const json = JSON.stringify(view);
  if (!isForced && json === ui.viewJson) return;
  ui.viewJson = json;
  nodes.app.classList.remove("no-standing");
  nodes.title.textContent = `${view.id}    ${view.workspace}`;
  renderLog(view);
  renderStanding(view);
  renderStatus();
  renderHint();
}

// --- actions -----------------------------------------------------------

function runOptions() {
  return { rounds: ui.settings.rounds, pause: ui.settings.pause, runoff: ui.settings.runoff };
}

async function proceed(note) {
  const view = ui.view;
  if (!view) return;
  if (view.is_active && !view.is_paused) {
    say("the participants are answering; send the note at the pause, or /abort");
    return;
  }
  try {
    await api("POST", `/api/runs/${encodeURIComponent(view.id)}/continue`, Object.assign({ note }, runOptions()));
    nodes.input.value = "";
    growInput();
    ui.notes = [];
    await refreshRuns();
    await refreshView();
  } catch (error) {
    say(error.message, "error");
  }
}

async function driverSay(text) {
  if (!text) {
    say("write to the driver, or /go to start the rounds");
    return;
  }
  try {
    await api("POST", `/api/runs/${encodeURIComponent(ui.runId)}/driver`, { text });
    nodes.input.value = "";
    growInput();
    ui.notes = [];
    await refreshRuns();
    await refreshView();
  } catch (error) {
    say(error.message, "error");
  }
}

async function advise(question) {
  if (ui.runId === null || !ui.view || ui.view.status === "brief") {
    say("/advise works at a pause of a run, once there are drafts");
    return;
  }
  try {
    await api("POST", `/api/runs/${encodeURIComponent(ui.runId)}/driver`, { text: question, driver: driverOptions() });
    await refreshRuns();
    await refreshView();
  } catch (error) {
    say(error.message, "error");
  }
}

async function go(isOverwrite) {
  if (ui.runId === null || !ui.view || ui.view.status !== "brief") {
    say("/go starts the rounds of a run that is still with the driver");
    return;
  }
  try {
    await api("POST", `/api/runs/${encodeURIComponent(ui.runId)}/go`, Object.assign({ overwrite: isOverwrite }, runOptions()));
    ui.notes = [];
    await refreshRuns();
    await refreshView();
  } catch (error) {
    say(error.message, "error");
  }
}

function takeNote() {
  const note = ui.view && ui.view.driver ? ui.view.driver.note : "";
  if (!note) {
    say("the driver has proposed no note; /advise asks for one");
    return;
  }
  nodes.input.value = note;
  growInput();
  nodes.input.focus();
}

async function copyText(text, label) {
  try {
    await navigator.clipboard.writeText(text);
    say(`copied ${label} to the clipboard`);
  } catch (error) {
    say(`the browser refused the clipboard: ${error.message}`, "error");
  }
}

async function post(name) {
  if (ui.runId === null) {
    say(`/${name} needs a run; pick one on the left`);
    return;
  }
  try {
    await api("POST", `/api/runs/${encodeURIComponent(ui.runId)}/${name}`, {});
    await refreshRuns();
    await refreshView();
  } catch (error) {
    say(error.message, "error");
  }
}

async function copyDraft(draftId) {
  const view = ui.view;
  const wanted = draftId || (view && view.result_id);
  const draft = view && view.standing.find((entry) => entry.id === wanted);
  if (!draft) {
    say(draftId ? `${draftId} is not among the drafts still backed` : "there is no draft to copy yet");
    return;
  }
  await copyText(draft.text, draft.id);
}

function setToggle(name, value) {
  ui.settings[name] = value;
  store("conclave.settings", ui.settings);
  if (name === "pause" && ui.view && ui.view.is_active) {
    api("POST", `/api/runs/${encodeURIComponent(ui.view.id)}/pause`, { enabled: value }).catch((error) => say(error.message, "error"));
  }
  renderStatus();
  renderHint();
}

function setRounds(count) {
  ui.settings.rounds = count;
  store("conclave.settings", ui.settings);
  renderStatus();
}

function readSwitch(argument, current) {
  if (argument === "on") return true;
  if (argument === "off") return false;
  return !current;
}

function command(text) {
  const [name, ...rest] = text.slice(1).split(/\s+/);
  const argument = rest.join(" ").trim();
  nodes.input.value = "";
  growInput();
  switch (name.toLowerCase()) {
    case "new":
      selectRun(null);
      break;
    case "stop":
    case "abort":
      post(name.toLowerCase());
      break;
    case "continue":
      proceed(argument);
      break;
    case "go":
      go(argument.toLowerCase() === "overwrite");
      break;
    case "advise":
      advise(argument);
      break;
    case "note":
      takeNote();
      break;
    case "driver":
      setToggle("driver", readSwitch(argument.toLowerCase(), ui.settings.driver));
      break;
    case "copy":
      copyDraft(argument.toUpperCase());
      break;
    case "pause":
      setToggle("pause", readSwitch(argument.toLowerCase(), ui.settings.pause));
      break;
    case "final":
      setToggle("runoff", readSwitch(argument.toLowerCase(), ui.settings.runoff));
      break;
    case "rounds": {
      const count = Number.parseInt(argument, 10);
      if (count >= 1 && count <= MAX_ROUNDS) setRounds(count);
      else say(`/rounds takes a number from 1 to ${MAX_ROUNDS}`, "error");
      break;
    }
    case "help":
      say(HELP);
      break;
    default:
      say(`unknown command /${name}; /help lists them`, "error");
  }
}

function submit() {
  const text = nodes.input.value.trim();
  if (text.startsWith("/")) command(text);
  else if (ui.runId === null) startRun(text);
  else if (ui.view && ui.view.status === "brief") driverSay(text);
  else proceed(text);
}

function growInput() {
  nodes.input.style.height = "auto";
  nodes.input.style.height = `${nodes.input.scrollHeight}px`;
}

// --- polling -----------------------------------------------------------

async function refreshRuns() {
  const runs = await api("GET", "/api/runs");
  const json = JSON.stringify(runs);
  if (json !== ui.runsJson) {
    ui.runsJson = json;
    ui.runs = runs;
    renderRuns();
  }
}

async function refreshView() {
  const runId = ui.runId;
  if (runId === null) return;
  let view;
  try {
    view = await api("GET", `/api/runs/${encodeURIComponent(runId)}`);
  } catch (error) {
    // 503: the state file is being replaced this instant. The next poll reads it.
    if (error.status === 503) return;
    throw error;
  }
  if (runId !== ui.runId) return;
  ui.view = view;
  render();
}

function setProblem(text) {
  if (text === ui.problem) return;
  ui.problem = text;
  renderHint();
}

async function poll() {
  if (ui.isPolling) return;
  ui.isPolling = true;
  try {
    await refreshRuns();
    await refreshView();
    setProblem("");
  } catch (error) {
    if (error.status === 401) setProblem("this tab has no valid token: open the address the server printed at start");
    else if (error.status === 404 && ui.runId !== null) selectRun(null);
    else if (error.status) setProblem(error.message);
    else setProblem("the server is not answering: start conclave again");
  } finally {
    ui.isPolling = false;
  }
}

function tickTimers() {
  document.querySelectorAll(".timer").forEach((timer) => {
    timer.textContent = formatSeconds(Date.now() / 1000 - Number(timer.dataset.asked));
  });
}

async function boot() {
  nodes.newRun.addEventListener("click", () => selectRun(null));
  nodes.input.addEventListener("input", growInput);
  nodes.input.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      submit();
    }
  });
  // Typing anywhere lands in the prompt, as in a terminal.
  document.addEventListener("keydown", (event) => {
    const isPlain = event.key.length === 1 && !event.ctrlKey && !event.metaKey && !event.altKey;
    if (isPlain && (event.target === document.body || event.target === nodes.log)) nodes.input.focus();
  });
  try {
    ui.config = await api("GET", "/api/config");
    await refreshRuns();
  } catch (error) {
    ui.config = { agents: [], lineup: [], driver: "", max_participants: 12, workspaces: [], rounds: 5 };
    setProblem(error.status === 401
      ? "this tab has no valid token: open the address the server printed at start"
      : error.message);
  }
  if (!ui.settings.rounds) ui.settings.rounds = ui.config.rounds;
  const wanted = new URLSearchParams(location.hash.slice(1)).get("run");
  const known = ui.runs.find((run) => run.id === wanted) || ui.runs[0];
  selectRun(known ? known.id : null);
  setInterval(poll, POLL_MILLISECONDS);
  setInterval(tickTimers, 1000);
}

boot();
