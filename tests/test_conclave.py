"""Run from the repo root: python -m unittest discover -s tests"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from conclave import agents, benchmark, config, control, driver, loop, server, sessions, transcripts  # noqa: E402
from conclave.agents import AgentAborted, AgentError, AgentSpec, TurnResult  # noqa: E402
from conclave.transcripts import ASSISTANT, USER, Turn  # noqa: E402

# Shape of the real output of claude 2.x, codex-cli 0.169.0 and cursor agent 2026.11.11; the ids are made up.
CLAUDE_OUTPUT = (
    '{"duration_api_ms":692,"stop_reason":"end_turn","session_id":"aaaa1111","result":"PROBE-OK",'
    '"is_error":false,"usage":{"input_tokens":2,"output_tokens":38}}'
)
CURSOR_OUTPUT = (
    '{"type":"result","subtype":"success","is_error":false,"result":"PROBE-OK\\nline two",'
    '"session_id":"bbbb2222","usage":{"inputTokens":15896,"outputTokens":55}}'
)
CODEX_OUTPUT = "\n".join([
    '{"type":"thread.started","thread_id":"cccc3333"}',
    '{"type":"turn.started"}',
    '{"type":"item.completed","item":{"id":"item_0","type":"agent_message","text":"Reading the file first."}}',
    '{"type":"item.completed","item":{"id":"item_1","type":"agent_message","text":"PROBE-OK"}}',
    '{"type":"turn.completed","usage":{"input_tokens":19166,"output_tokens":27}}',
])

SPECS = [AgentSpec("claude", "claude"), AgentSpec("codex", "codex"), AgentSpec("grok", "cursor", model="grok-4.7-high")]


class ParseOutputTests(unittest.TestCase):
    def test_claude_result_and_session(self):
        result = agents.parse_output("claude", "warning: something\n" + CLAUDE_OUTPUT)
        self.assertEqual(("PROBE-OK", "aaaa1111"), (result.text, result.session_id))

    def test_cursor_result_and_session(self):
        result = agents.parse_output("cursor", CURSOR_OUTPUT)
        self.assertEqual(("PROBE-OK\nline two", "bbbb2222"), (result.text, result.session_id))

    def test_codex_takes_last_message_and_thread_id(self):
        result = agents.parse_output("codex", CODEX_OUTPUT)
        self.assertEqual(("PROBE-OK", "cccc3333"), (result.text, result.session_id))
        self.assertEqual(27, result.usage["output_tokens"])

    def test_codex_resume_without_thread_event_keeps_previous_id(self):
        output = "\n".join(CODEX_OUTPUT.splitlines()[1:])
        self.assertEqual("kept", agents.parse_output("codex", output, "kept").session_id)

    def test_error_payload_raises(self):
        with self.assertRaises(AgentError):
            agents.parse_output("claude", '{"is_error":true,"result":"Credit balance is too low"}')
        with self.assertRaises(AgentError):
            agents.parse_output("codex", '{"type":"turn.started"}')
        with self.assertRaises(AgentError):
            agents.parse_output("cursor", "Error: No prompt provided for print mode")


class BuildCommandTests(unittest.TestCase):
    def setUp(self):
        patches = [
            mock.patch.object(agents, "resolve_executable", side_effect=lambda name: name),
            mock.patch.object(agents, "cursor_entry_point", return_value=["node.exe", "index.js"]),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def test_claude_new_and_resumed(self):
        spec = AgentSpec("claude", "claude", model="opus", effort="high", extra_args=["--setting-sources", "project,local"])
        fresh = agents.build_command(spec, "", Path("C:/w"))
        self.assertNotIn("--resume", fresh)
        self.assertEqual(["--setting-sources", "project,local"], fresh[-2:])
        resumed = agents.build_command(spec, "abc", Path("C:/w"))
        self.assertEqual("abc", resumed[resumed.index("--resume") + 1])
        self.assertEqual("opus", resumed[resumed.index("--model") + 1])
        self.assertEqual("high", resumed[resumed.index("--effort") + 1])

    def test_codex_resume_is_a_subcommand_and_prompt_comes_from_stdin(self):
        spec = AgentSpec("codex", "codex", model="gpt-6-astra", effort="high")
        fresh = agents.build_command(spec, "", Path("C:/w"))
        self.assertEqual(["codex", "exec", "--json"], fresh[:3])
        resumed = agents.build_command(spec, "abc", Path("C:/w"))
        self.assertEqual(["codex", "exec", "resume", "abc", "--json"], resumed[:5])
        for command in (fresh, resumed):
            self.assertEqual("-", command[-1])
            self.assertIn('sandbox_mode="read-only"', command)
            self.assertIn('model_reasoning_effort="high"', command)

    def test_cursor_is_read_only_and_resumable(self):
        resumed = agents.build_command(SPECS[2], "abc", Path("C:/w"))
        self.assertEqual(["node.exe", "index.js", "-p"], resumed[:3])
        self.assertEqual("ask", resumed[resumed.index("--mode") + 1])
        self.assertEqual("abc", resumed[resumed.index("--resume") + 1])
        self.assertEqual("grok-4.7-high", resumed[resumed.index("--model") + 1])

    def test_unknown_kind(self):
        with self.assertRaises(AgentError):
            agents.build_command(AgentSpec("x", "gemini"), "", Path("C:/w"))

    def test_a_pending_fork_branches_the_session_instead_of_resuming_it(self):
        claude = agents.build_command(AgentSpec("claude", "claude", is_fork_pending=True), "abc", Path("C:/w"))
        self.assertEqual(["--resume", "abc", "--fork-session"], claude[claude.index("--resume"):][:3])
        codex = agents.build_command(AgentSpec("codex", "codex", is_fork_pending=True), "abc", Path("C:/w"))
        self.assertEqual(["codex", "exec", "fork", "abc", "--json"], codex[:5])
        self.assertEqual("-", codex[-1])
        # Nothing to branch without a session, and Cursor chats are copied on disk instead.
        self.assertNotIn("--fork-session", agents.build_command(AgentSpec("claude", "claude", is_fork_pending=True), "", Path("C:/w")))
        with self.assertRaises(AgentError):
            agents.build_command(AgentSpec("grok", "cursor", is_fork_pending=True), "abc", Path("C:/w"))


class EnvironmentTests(unittest.TestCase):
    def test_caller_session_markers_do_not_reach_the_child(self):
        with mock.patch.dict("os.environ", {"CLAUDECODE": "1", "WT_SESSION": "tab", "CLAUDE_CODE_CHILD_SESSION": "1",
                                            "KEEP_ME": "yes"}):
            environment = agents.child_environment()
        self.assertEqual("yes", environment["KEEP_ME"])
        for name in ("CLAUDECODE", "WT_SESSION", "CLAUDE_CODE_CHILD_SESSION"):
            self.assertNotIn(name, environment)

    def test_cursor_entry_point_picks_newest_version(self):
        with tempfile.TemporaryDirectory() as temp:
            versions = Path(temp) / "versions"
            for name in ("2026.9.10-fd3934a", "2026.11.05-86047df", "2026.11.11-043ef28", "pending-launchers"):
                (versions / name).mkdir(parents=True)
            command = agents.cursor_entry_point(Path(temp))
        self.assertIn("2026.11.11-043ef28", command[0])
        self.assertTrue(command[1].endswith("index.js"))

    def test_run_turn_reports_timeout_as_agent_error(self):
        def runner(command, prompt, workspace, timeout_seconds):
            raise agents.subprocess.TimeoutExpired(command, timeout_seconds)

        with mock.patch.object(agents, "resolve_executable", side_effect=lambda name: name):
            with self.assertRaises(AgentError):
                agents.run_turn(SPECS[0], "hi", "", Path("."), 1, runner)


class ParseReplyTests(unittest.TestCase):
    def test_opening_needs_a_draft(self):
        self.assertEqual("text", loop.parse_reply("thinking\n<draft>\ntext\n</draft>", loop.OPENING, []).draft)
        with self.assertRaises(loop.ReplyFormatError):
            loop.parse_reply("text without tags", loop.OPENING, [])

    def test_vote_for_existing_draft(self):
        reply = loop.parse_reply("<vote> d2 </vote><objections>D1: too long</objections>", loop.CRITIQUE, ["D1", "D2"])
        self.assertEqual(("D2", "", "D1: too long"), (reply.vote, reply.draft, reply.objections))

    def test_new_vote_needs_a_draft(self):
        text = "<vote>NEW</vote><draft>better</draft><objections>none</objections>"
        reply = loop.parse_reply(text, loop.CRITIQUE, ["D1"])
        self.assertEqual(("NEW", "better"), (reply.vote, reply.draft))
        with self.assertRaises(loop.ReplyFormatError):
            loop.parse_reply("<vote>NEW</vote>", loop.CRITIQUE, ["D1"])

    def test_final_round_takes_votes_only(self):
        self.assertEqual("D1", loop.parse_reply("<vote>D1</vote>", loop.RUNOFF, ["D1"]).vote)
        with self.assertRaises(loop.ReplyFormatError):
            loop.parse_reply("<vote>NEW</vote><draft>better</draft>", loop.RUNOFF, ["D1"])

    def test_unknown_or_missing_vote(self):
        for text in ("<vote>D9</vote>", "I agree with D1."):
            with self.assertRaises(loop.ReplyFormatError):
                loop.parse_reply(text, loop.CRITIQUE, ["D1"])

    def test_draft_may_quote_a_closing_tag(self):
        reply = loop.parse_reply("<draft>use </draft> to close\nend</draft>", loop.OPENING, [])
        self.assertEqual("use </draft> to close\nend", reply.draft)


class ScriptedAgents:
    """Stands in for the CLIs: each participant answers from its own script, in order."""

    def __init__(self, scripts: dict[str, list]):
        self.scripts = {name: list(replies) for name, replies in scripts.items()}
        self.prompts: dict[str, list[str]] = {name: [] for name in scripts}
        self.sessions: dict[str, list[str]] = {name: [] for name in scripts}
        self.forks: dict[str, list[bool]] = {name: [] for name in scripts}

    def __call__(self, spec, prompt, session_id, workspace, timeout_seconds):
        self.prompts[spec.name].append(prompt)
        self.sessions[spec.name].append(session_id)
        self.forks[spec.name].append(spec.is_fork_pending)
        reply = self.scripts[spec.name].pop(0)
        if isinstance(reply, Exception):
            raise reply
        return TurnResult(text=reply, session_id=f"session-{spec.name}")


def draft(text):
    return f"<draft>{text}</draft>"


def vote(draft_id, objections="none"):
    return f"<vote>{draft_id}</vote><objections>{objections}</objections>"


def new(text, objections="none"):
    return f"<vote>NEW</vote><draft>{text}</draft><objections>{objections}</objections>"


class LoopTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.run_dir = Path(self.temp.name)
        self.state = loop.new_state("Name the function.", self.run_dir, SPECS)

    def run_loop(self, scripted, max_rounds=5, note="", state=None, ask_owner=None, is_runoff_enabled=True):
        return loop.run_loop(state or self.state, self.run_dir, max_rounds, note, turn=scripted,
                             report=lambda line: None, ask_owner=ask_owner, is_runoff_enabled=is_runoff_enabled)

    def test_consensus_when_everyone_votes_for_the_same_draft(self):
        scripted = ScriptedAgents({
            "claude": [draft("alpha"), vote("D2")],
            "codex": [draft("beta"), vote("D2")],
            "grok": [draft("gamma"), vote("D2", "D1: vague")],
        })
        state = self.run_loop(scripted)
        self.assertEqual((loop.STATUS_CONSENSUS, "D2"), (state["status"], state["winner"]))
        self.assertEqual("beta", state["drafts"]["D2"]["text"])
        self.assertIn("beta", (self.run_dir / loop.FINAL_FILE).read_text(encoding="utf-8"))
        # Later turns resume the session the first turn created.
        self.assertEqual(["", "session-claude"], scripted.sessions["claude"])

    def test_new_draft_needs_another_round_before_it_can_win(self):
        scripted = ScriptedAgents({
            "claude": [draft("alpha"), new("delta", "D2: misses the edge case"), vote("D4")],
            "codex": [draft("beta"), vote("D1"), vote("D4")],
            "grok": [draft("gamma"), vote("D1"), vote("D4")],
        })
        state = self.run_loop(scripted)
        self.assertEqual("D4", state["winner"])
        self.assertEqual(3, len(state["rounds"]))
        round_two_prompt = scripted.prompts["codex"][2]
        self.assertIn('<draft id="D4" yours="false">\ndelta', round_two_prompt)
        self.assertIn("D2: misses the edge case", round_two_prompt)
        # Authors stay hidden behind aliases.
        self.assertIn('<objections from="P1">', round_two_prompt)
        self.assertNotIn("claude", round_two_prompt)
        # Dead drafts leave the table.
        self.assertNotIn('id="D2"', round_two_prompt)

    def test_identical_new_drafts_in_one_round_are_one_draft_but_not_yet_consensus(self):
        scripted = ScriptedAgents({
            "claude": [draft("alpha"), new("same  text"), vote("D4")],
            "codex": [draft("beta"), new("same text"), vote("D4")],
            "grok": [draft("gamma"), new("same\ntext"), vote("D4")],
        })
        state = self.run_loop(scripted)
        self.assertEqual(4, len(state["drafts"]))
        self.assertEqual(3, len(state["rounds"]))
        self.assertEqual("D4", state["winner"])

    def test_resubmitting_a_live_draft_word_for_word_counts_as_a_vote(self):
        scripted = ScriptedAgents({
            "claude": [draft("alpha"), new("beta")],
            "codex": [draft("beta"), vote("D2")],
            "grok": [draft("gamma"), vote("D2")],
        })
        state = self.run_loop(scripted)
        self.assertEqual((loop.STATUS_CONSENSUS, "D2", 3), (state["status"], state["winner"], len(state["drafts"])))

    def test_round_cap_without_runoff_reports_the_majority_and_open_objections(self):
        scripted = ScriptedAgents({
            "claude": [draft("alpha"), vote("D1"), vote("D1")],
            "codex": [draft("beta"), vote("D1"), vote("D1")],
            "grok": [draft("gamma"), vote("D3"), vote("D3", "D1: drops the unit")],
        })
        state = self.run_loop(scripted, max_rounds=2, is_runoff_enabled=False)
        self.assertEqual((loop.STATUS_MAJORITY, "D1"), (state["status"], state["winner"]))
        self.assertEqual({"D1": ["claude", "codex"], "D3": ["grok"]}, loop.supporters(state))
        final = (self.run_dir / loop.FINAL_FILE).read_text(encoding="utf-8")
        self.assertLess(final.index("## D1"), final.index("## D3"))
        self.assertIn("D1: drops the unit", final)

    def test_three_way_split_is_no_consensus(self):
        scripted = ScriptedAgents({
            "claude": [draft("alpha"), vote("D1")],
            "codex": [draft("beta"), vote("D2")],
            "grok": [draft("gamma"), vote("D3")],
        })
        state = self.run_loop(scripted, max_rounds=1, is_runoff_enabled=False)
        self.assertEqual((loop.STATUS_NO_CONSENSUS, ""), (state["status"], state["winner"]))

    def test_final_round_can_settle_a_discussion_that_keeps_rewriting(self):
        scripted = ScriptedAgents({
            "claude": [draft("alpha"), new("alpha two"), "<vote>NEW</vote><draft>alpha three</draft>", vote("D5")],
            "codex": [draft("beta"), new("beta two"), vote("D5")],
            "grok": [draft("gamma"), vote("D2"), vote("D5")],
        })
        state = self.run_loop(scripted, max_rounds=1)
        self.assertEqual((loop.STATUS_CONSENSUS, "D5"), (state["status"], state["winner"]))
        self.assertEqual(loop.RUNOFF, state["rounds"][-1]["kind"])
        final_prompt = scripted.prompts["grok"][2]
        self.assertIn("new drafts are no longer accepted", final_prompt)
        # A rewrite in the final round is refused and asked again.
        self.assertIn("new drafts are not accepted in the final round", scripted.prompts["claude"][3])
        self.assertEqual(5, len(state["drafts"]))

    def test_final_round_majority(self):
        scripted = ScriptedAgents({
            "claude": [draft("alpha"), vote("D1"), vote("D1")],
            "codex": [draft("beta"), vote("D2"), vote("D1")],
            "grok": [draft("gamma"), vote("D3"), vote("D3")],
        })
        state = self.run_loop(scripted, max_rounds=1)
        self.assertEqual((loop.STATUS_MAJORITY, "D1"), (state["status"], state["winner"]))

    def test_everyone_writing_the_same_text_at_the_cap_is_a_consensus(self):
        scripted = ScriptedAgents({
            "claude": [draft("alpha"), new("same text")],
            "codex": [draft("beta"), new("same text")],
            "grok": [draft("gamma"), new("same text")],
        })
        state = self.run_loop(scripted, max_rounds=1)
        self.assertEqual((loop.STATUS_CONSENSUS, "D4"), (state["status"], state["winner"]))

    def test_bad_format_gets_one_repair_request_in_the_same_session(self):
        scripted = ScriptedAgents({
            "claude": [draft("alpha"), "I agree with the second one.", vote("D2")],
            "codex": [draft("beta"), vote("D2")],
            "grok": [draft("gamma"), vote("D2")],
        })
        state = self.run_loop(scripted)
        self.assertEqual("D2", state["winner"])
        self.assertIn("could not be used", scripted.prompts["claude"][2])
        self.assertIn("D1, D2, D3", scripted.prompts["claude"][2])

    def test_failed_participant_stops_the_run_and_continue_asks_only_that_one(self):
        scripted = ScriptedAgents({
            "claude": [draft("alpha"), vote("D2")],
            "codex": [draft("beta"), AgentError("rate limit"), AgentError("rate limit")],
            "grok": [draft("gamma"), vote("D2")],
        })
        with self.assertRaises(AgentError):
            self.run_loop(scripted, note="keep it short")
        saved = loop.load_state(self.run_dir)
        self.assertFalse(saved["rounds"][-1]["complete"])
        self.assertEqual({"claude", "grok"}, set(saved["rounds"][-1]["turns"]))
        # Votes of an unfinished round are not applied yet.
        self.assertEqual("D1", saved["participants"][0]["held"])

        retry = ScriptedAgents({"claude": [], "codex": [vote("D2")], "grok": []})
        state = self.run_loop(retry, state=saved)
        self.assertEqual((loop.STATUS_CONSENSUS, "D2"), (state["status"], state["winner"]))
        self.assertEqual(["session-codex"], retry.sessions["codex"])

    def test_owner_note_reaches_the_opening_round_only_once(self):
        scripted = ScriptedAgents({
            "claude": [draft("alpha"), vote("D1")],
            "codex": [draft("beta"), vote("D1")],
            "grok": [draft("gamma"), vote("D1")],
        })
        self.run_loop(scripted, note="British spelling.")
        self.assertIn("<owner_note>\nBritish spelling.\n</owner_note>", scripted.prompts["grok"][0])
        self.assertNotIn("owner_note", scripted.prompts["grok"][1])

    def test_finished_consensus_reopens_only_with_a_note(self):
        first = ScriptedAgents({
            "claude": [draft("alpha"), vote("D1")],
            "codex": [draft("beta"), vote("D1")],
            "grok": [draft("gamma"), vote("D1")],
        })
        state = self.run_loop(first)
        untouched = ScriptedAgents({"claude": [], "codex": [], "grok": []})
        self.run_loop(untouched, state=state)
        self.assertEqual(loop.STATUS_CONSENSUS, state["status"])

        second = ScriptedAgents({
            "claude": [new("alpha, six years"), vote("D4")],
            "codex": [vote("D1"), vote("D4")],
            "grok": [vote("D1"), vote("D4")],
        })
        state = self.run_loop(second, note="It was six years, not five.", state=state)
        self.assertEqual("D4", state["winner"])
        self.assertIn("six years, not five", second.prompts["codex"][0])
        self.assertIn('<draft id="D1" yours="true">', second.prompts["codex"][0])

    def test_steering_callback_supplies_notes_and_can_stop(self):
        scripted = ScriptedAgents({
            "claude": [draft("alpha"), vote("D1"), vote("D1")],
            "codex": [draft("beta"), vote("D2"), vote("D2")],
            "grok": [draft("gamma"), vote("D3"), vote("D3")],
        })
        # Asked after the opening round, after round 1 and after round 2.
        answers = iter(["", "Prefer the shortest.", None])
        state = self.run_loop(scripted, ask_owner=lambda current: next(answers))
        self.assertEqual(loop.STATUS_NO_CONSENSUS, state["status"])
        self.assertEqual(3, len(state["rounds"]))
        self.assertNotIn("owner_note", scripted.prompts["claude"][1])
        self.assertIn("Prefer the shortest.", scripted.prompts["claude"][2])

    def test_owner_can_steer_or_stop_right_after_the_opening_drafts(self):
        scripted = ScriptedAgents({
            "claude": [draft("alpha"), vote("D1")],
            "codex": [draft("beta"), vote("D1")],
            "grok": [draft("gamma"), vote("D1")],
        })
        state = self.run_loop(scripted, ask_owner=lambda current: "Shortest wins.")
        self.assertIn("Shortest wins.", scripted.prompts["codex"][1])
        self.assertEqual(loop.STATUS_CONSENSUS, state["status"])

        stopped = ScriptedAgents({"claude": [draft("alpha")], "codex": [draft("beta")], "grok": [draft("gamma")]})
        state = self.run_loop(stopped, state=loop.new_state("Name it.", self.run_dir, SPECS), ask_owner=lambda current: None)
        self.assertEqual(1, len(state["rounds"]))
        self.assertEqual(loop.STATUS_NO_CONSENSUS, state["status"])

    def test_abort_is_not_retried_and_keeps_the_answers_already_received(self):
        scripted = ScriptedAgents({
            "claude": [draft("alpha"), vote("D2")],
            "codex": [draft("beta"), AgentAborted("stopped by the owner")],
            "grok": [draft("gamma"), vote("D2")],
        })
        with self.assertRaises(AgentAborted):
            self.run_loop(scripted)
        self.assertEqual(2, len(scripted.prompts["codex"]))
        saved = loop.load_state(self.run_dir)
        self.assertEqual({"claude", "grok"}, set(saved["rounds"][-1]["turns"]))
        self.assertEqual("session-codex", saved["participants"][1]["session_id"])

    def test_new_state_rejects_single_or_duplicate_participants(self):
        with self.assertRaises(ValueError):
            loop.new_state("t", self.run_dir, SPECS[:1])
        with self.assertRaises(ValueError):
            loop.new_state("t", self.run_dir, [SPECS[0], SPECS[0]])


def at(minute: int) -> datetime:
    return datetime(2026, 11, 12, 19, 0, tzinfo=timezone.utc) + timedelta(minutes=minute)


class BenchmarkTests(unittest.TestCase):
    CLAUDE_ANSWER = "Built AI agent tooling for the research team with a gate that checks conventions before every merge"

    def classify(self, turns):
        return {(item.turn.agent, item.turn.time.minute): item.label for item in benchmark.classify(turns)}

    def test_text_first_written_by_another_agent_is_a_relay(self):
        labels = self.classify([
            Turn("claude", USER, "write one bullet about my agent tooling work for the cv please", at(0)),
            Turn("claude", ASSISTANT, self.CLAUDE_ANSWER, at(1)),
            Turn("codex", USER, self.CLAUDE_ANSWER, at(2)),
            Turn("codex", USER, "it was six engineers on that team, not five, fix the number", at(3)),
        ])
        self.assertEqual(benchmark.OWN, labels[("claude", 0)])
        self.assertEqual(benchmark.RELAY, labels[("codex", 2)])
        self.assertEqual(benchmark.OWN, labels[("codex", 3)])

    def test_owner_text_sent_to_a_second_agent_is_a_repeat_even_after_an_echo(self):
        candidate = "how about this one: shipped contracted quality control features for an automotive production line"
        labels = self.classify([
            Turn("claude", USER, candidate, at(0)),
            Turn("claude", ASSISTANT, "Good. " + candidate[20:], at(1)),
            Turn("codex", USER, candidate, at(2)),
        ])
        self.assertEqual(benchmark.REPEAT, labels[("codex", 2)])

    def test_quoting_an_agent_back_to_itself_is_not_a_relay(self):
        labels = self.classify([
            Turn("claude", ASSISTANT, self.CLAUDE_ANSWER, at(0)),
            Turn("claude", USER, self.CLAUDE_ANSWER + " -- drop the last clause", at(1)),
        ])
        self.assertEqual(benchmark.OWN, labels[("claude", 1)])

    def test_summary_counts_relay_share(self):
        turns = [
            Turn("claude", ASSISTANT, self.CLAUDE_ANSWER, at(0)),
            Turn("codex", USER, self.CLAUDE_ANSWER, at(1)),
            Turn("codex", USER, "also mention that the gate runs on every pull request we open", at(2)),
        ]
        summary = benchmark.summarize(turns, benchmark.classify(turns))
        self.assertEqual(2, summary["total"]["human_messages"])
        self.assertEqual(0.5, summary["total"]["relay_share"])


class TranscriptReaderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def write_lines(self, name, records):
        path = self.root / name
        path.write_text("\n".join(json.dumps(record) for record in records), encoding="utf-8")
        return path

    def test_claude_keeps_typed_text_and_drops_harness_records(self):
        stamp = "2026-11-12T19:03:00.000Z"
        path = self.write_lines("claude.jsonl", [
            {"type": "user", "timestamp": stamp, "message": {"content": "<command-name>/clear</command-name>"}},
            {"type": "user", "timestamp": stamp, "isMeta": True, "message": {"content": "meta"}},
            {"type": "user", "timestamp": stamp, "message": {"content": [
                {"type": "text", "text": "<pasted_content id=\"e0f3\">quoted</pasted_content> thoughts?"},
                {"type": "text", "text": "<system-reminder>ignore</system-reminder>"}]}},
            {"type": "user", "timestamp": stamp, "message": {"content": [{"type": "tool_result", "content": "x"}]}},
            {"type": "assistant", "timestamp": stamp, "message": {"content": [
                {"type": "thinking", "thinking": "hidden"}, {"type": "text", "text": "answer"}]}},
        ])
        turns = transcripts.read_claude(path)
        self.assertEqual([(USER, "quoted thoughts?"), (ASSISTANT, "answer")], [(t.role, t.text) for t in turns])
        self.assertTrue(turns[0].has_paste)

    def test_codex_reads_message_items_only(self):
        stamp = "2026-11-12T19:01:37.000Z"
        path = self.write_lines("rollout.jsonl", [
            {"type": "session_meta", "timestamp": stamp, "payload": {"cwd": "C:/x"}},
            {"type": "response_item", "timestamp": stamp, "payload": {
                "type": "message", "role": "user", "content": [{"type": "input_text", "text": "<environment_context>x"}]}},
            {"type": "response_item", "timestamp": stamp, "payload": {
                "type": "message", "role": "user", "content": [{"type": "input_text", "text": "the task"}]}},
            {"type": "response_item", "timestamp": stamp, "payload": {"type": "reasoning", "summary": []}},
            {"type": "response_item", "timestamp": stamp, "payload": {
                "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "done"}]}},
        ])
        self.assertEqual([(USER, "the task"), (ASSISTANT, "done")],
                         [(t.role, t.text) for t in transcripts.read_codex(path)])

    def test_cursor_reads_query_and_converts_local_time_to_utc(self):
        path = self.root / "store.db"
        connection = sqlite3.connect(path)
        connection.execute("create table blobs (id text primary key, data blob)")
        blobs = [
            b"\x0a\x20binary-root-blob",
            json.dumps({"role": "user", "content": [{"type": "text", "text": "<user_info>os</user_info>"}]}).encode(),
            json.dumps({"role": "user", "content": [{"type": "text", "text": (
                "<timestamp>Thursday, Nov 12, 2026, 9:04 PM (UTC+2)</timestamp>\n<user_query>\nthe task\n</user_query>")}]}).encode(),
            json.dumps({"role": "assistant", "content": [
                {"type": "tool-call", "toolName": "read"}, {"type": "text", "text": "done"}]}).encode(),
        ]
        connection.executemany("insert into blobs values (?, ?)", [(str(i), blob) for i, blob in enumerate(blobs)])
        connection.commit()
        connection.close()
        turns = transcripts.read_cursor(path)
        self.assertEqual([(USER, "the task"), (ASSISTANT, "done")], [(t.role, t.text) for t in turns])
        self.assertEqual(datetime(2026, 11, 12, 19, 4, tzinfo=timezone.utc), turns[0].time)


class ProcessTests(unittest.TestCase):
    """These start real child processes (the Python running the tests), no agent CLI."""

    def setUp(self):
        self.workspace = Path(tempfile.gettempdir())

    def test_prompt_goes_in_through_stdin_and_output_comes_back(self):
        command = [sys.executable, "-c", "import sys; sys.stdout.write(sys.stdin.read().upper())"]
        completed = agents.run_process(command, "draft one", self.workspace, 30)
        self.assertEqual((0, "DRAFT ONE"), (completed.returncode, completed.stdout))

    def test_timeout_ends_the_process(self):
        command = [sys.executable, "-c", "import time; time.sleep(60)"]
        started = time.monotonic()
        with self.assertRaises(agents.subprocess.TimeoutExpired):
            agents.run_process(command, "", self.workspace, 1)
        self.assertLess(time.monotonic() - started, 20)

    def test_cancel_ends_a_running_process_and_its_child(self):
        # The parent starts a child and prints its pid, like a CLI launcher around node.
        script = (
            "import subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "print(child.pid, flush=True)\n"
            "time.sleep(60)\n"
        )
        cancellation = agents.Cancellation()
        timer = threading.Timer(1.5, cancellation.cancel)
        timer.start()
        self.addCleanup(timer.cancel)
        started = time.monotonic()
        with self.assertRaises(AgentAborted):
            cancellation.run_process([sys.executable, "-c", script], "", self.workspace, 60)
        self.assertLess(time.monotonic() - started, 20)

    def test_nothing_starts_after_cancel(self):
        cancellation = agents.Cancellation()
        cancellation.cancel()
        with self.assertRaises(AgentAborted):
            cancellation.run_process([sys.executable, "-c", "print(1)"], "", self.workspace, 30)


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.runs_dir = Path(self.temp.name)
        self.state, self.run_dir = control.create_run("Name the function.", self.runs_dir, SPECS, self.runs_dir)

    def controller(self, scripted, **options):
        return control.RunController(self.state, self.run_dir, turn=scripted, **options)

    def next_event(self, controller):
        """The next event that is not a progress line."""
        while True:
            kind, text = controller.events.get(timeout=10)
            if kind != control.EVENT_REPORT:
                return kind, text

    def test_pauses_after_every_round_and_passes_the_note_on(self):
        scripted = ScriptedAgents({
            "claude": [draft("alpha"), vote("D1"), vote("D2")],
            "codex": [draft("beta"), vote("D2"), vote("D2")],
            "grok": [draft("gamma"), vote("D2"), vote("D2")],
        })
        controller = self.controller(scripted)
        controller.start()
        self.assertEqual(control.EVENT_PAUSED, self.next_event(controller)[0])
        self.assertTrue(controller.is_paused)
        self.assertEqual(1, len(control.read_state(self.run_dir)["rounds"]))
        self.assertTrue(controller.resume(""))
        self.assertEqual(control.EVENT_PAUSED, self.next_event(controller)[0])
        self.assertTrue(controller.resume("D2 is shorter."))
        # A second click before the round starts must not replace the note of the first.
        self.assertFalse(controller.resume(""))
        self.assertEqual((control.EVENT_FINISHED, loop.STATUS_CONSENSUS), self.next_event(controller))
        controller.wait(10)
        self.assertFalse(controller.is_running)
        self.assertIn("D2 is shorter.", scripted.prompts["claude"][2])

    def test_stop_at_a_pause_ends_with_the_drafts_as_they_stand(self):
        scripted = ScriptedAgents({"claude": [draft("alpha")], "codex": [draft("beta")], "grok": [draft("gamma")]})
        controller = self.controller(scripted)
        controller.start()
        self.assertEqual(control.EVENT_PAUSED, self.next_event(controller)[0])
        controller.stop()
        self.assertEqual((control.EVENT_FINISHED, loop.STATUS_NO_CONSENSUS), self.next_event(controller))
        self.assertTrue((self.run_dir / loop.FINAL_FILE).is_file())

    def test_without_pause_it_runs_to_the_end(self):
        scripted = ScriptedAgents({
            "claude": [draft("alpha"), vote("D1")],
            "codex": [draft("beta"), vote("D1")],
            "grok": [draft("gamma"), vote("D1")],
        })
        controller = self.controller(scripted, is_pause_enabled=False)
        controller.start()
        self.assertEqual((control.EVENT_FINISHED, loop.STATUS_CONSENSUS), self.next_event(controller))

    def test_failure_and_abort_are_reported_as_events(self):
        failing = ScriptedAgents({
            "claude": [draft("alpha")],
            "codex": [AgentError("rate limit"), AgentError("rate limit")],
            "grok": [draft("gamma")],
        })
        controller = self.controller(failing)
        controller.start()
        kind, text = self.next_event(controller)
        self.assertEqual(control.EVENT_FAILED, kind)
        self.assertIn("rate limit", text)
        controller.wait(10)

        aborted = ScriptedAgents({"claude": [], "codex": [AgentAborted("stopped by the owner")], "grok": []})
        controller = control.RunController(control.read_state(self.run_dir), self.run_dir, turn=aborted)
        controller.start()
        self.assertEqual(control.EVENT_ABORTED, self.next_event(controller)[0])

    def test_abort_at_a_pause_stops_the_run(self):
        scripted = ScriptedAgents({"claude": [draft("alpha")], "codex": [draft("beta")], "grok": [draft("gamma")]})
        controller = self.controller(scripted)
        controller.start()
        self.assertEqual(control.EVENT_PAUSED, self.next_event(controller)[0])
        controller.abort()
        self.assertEqual(control.EVENT_FINISHED, self.next_event(controller)[0])
        self.assertTrue(controller.cancellation.is_cancelled)


class ViewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.runs_dir = Path(self.temp.name)
        self.state, self.run_dir = control.create_run("Name\nthe function.", self.runs_dir, SPECS, self.runs_dir)

    def run_loop(self, scripted, **options):
        return loop.run_loop(self.state, self.run_dir, 5, turn=scripted, report=lambda line: None, **options)

    def test_new_run_is_listed_before_anything_is_asked(self):
        runs = control.list_runs(self.runs_dir)
        self.assertEqual([self.run_dir], [run.path for run in runs])
        self.assertEqual(("Name the function.", loop.STATUS_RUNNING), (runs[0].task, runs[0].status))
        self.assertRegex(runs[0].started, r"^\d\d-\d\d \d\d:\d\d$")
        self.assertEqual("not started", control.describe(self.state, False, False))
        (self.runs_dir / "not-a-run").mkdir()
        self.assertEqual(1, len(control.list_runs(self.runs_dir)))

    def test_view_shows_votes_and_tells_work_in_progress_from_a_missing_answer(self):
        scripted = ScriptedAgents({
            "claude": [draft("alpha"), vote("D2", "D1: mine is too short.")],
            "codex": [draft("beta"), AgentError("rate limit"), AgentError("rate limit")],
            "grok": [draft("gamma"), new("delta")],
        })
        with self.assertRaises(AgentError):
            self.run_loop(scripted)
        state = control.read_state(self.run_dir)
        view = control.run_view(state, self.run_dir, is_active=False, is_paused=False)
        json.dumps(view)  # a page gets this as JSON
        opening, first = view["rounds"]
        self.assertEqual([("opening", True), ("critique", False)], [(r["kind"], r["complete"]) for r in view["rounds"]])
        self.assertEqual([("new", "D1", "alpha"), ("new", "D2", "beta"), ("new", "D3", "gamma")],
                         [(t["state"], t["draft_id"], t["draft"]) for t in opening["turns"]])
        self.assertIsInstance(opening["turns"][0]["seconds"], int)
        # Round 1 is not applied yet: a vote names its draft, a new draft has no id.
        self.assertEqual([("vote", "D2"), ("missing", None), ("new", "")],
                         [(t["state"], t.get("draft_id")) for t in first["turns"]])
        self.assertEqual("D1: mine is too short.", first["turns"][0]["objections"])
        self.assertIn("no answer from codex", view["hint"])
        # Votes of the open round are not applied, so every opening draft still stands.
        self.assertEqual(["D1", "D2", "D3"], [entry["id"] for entry in view["standing"]])

        active = control.run_view(state, self.run_dir, is_active=True, is_paused=False)
        working = active["rounds"][1]["turns"][1]
        self.assertEqual("working", working["state"])
        self.assertIsInstance(working["asked_at"], float)
        self.assertEqual("2 of 3 answered", active["hint"])

    def test_standing_marks_each_draft_against_its_rival(self):
        scripted = ScriptedAgents({
            "claude": [draft("a fast red fox"), vote("D1", "D2: the fox is not slow.")],
            "codex": [draft("a slow red fox"), vote("D2")],
            "grok": [draft("a fast red fox"), vote("D1")],
        })
        answers = iter(["", None])
        self.run_loop(scripted, ask_owner=lambda current: next(answers))
        leader, rival = control.standing(self.state)
        self.assertEqual(("D1", ["claude", "grok"], "D2", True), (leader["id"], leader["backers"], leader["base_id"], leader["is_winner"]))
        self.assertEqual([["a ", False], ["fast", True], [" red fox", False]], leader["pieces"])
        self.assertEqual(("D2", "D1", [["claude", "the fox is not slow."]]), (rival["id"], rival["base_id"], rival["objections"]))

    def test_objections_are_grouped_by_the_draft_they_attack(self):
        scripted = ScriptedAgents({
            "claude": [draft("alpha"), vote("D1", "D2: too long.\nIt also repeats the task.\n- D3 drops the unit.")],
            "codex": [draft("beta"), vote("D2", "General remark first.\nD1: names no unit.\nD9: gone already.")],
            "grok": [draft("gamma"), vote("D1", "none")],
        })
        answers = iter(["", None])
        self.run_loop(scripted, ask_owner=lambda current: next(answers))
        grouped = control.objections_by_draft(self.state)
        self.assertEqual([("claude", "too long. It also repeats the task.")], grouped["D2"])
        self.assertEqual([("codex", "names no unit.")], grouped["D1"])
        # D3 lost its last backer in this round, D9 never existed: both keep their own words.
        self.assertEqual([("claude", "- D3 drops the unit."), ("codex", "General remark first."), ("codex", "D9: gone already.")],
                         grouped[""])
        self.assertEqual("D1", control.result_draft_id(self.state))
        self.assertIn("majority: 2 of 3 for D1", control.describe(self.state, False, False))

    def test_word_diff_marks_only_the_words_that_differ(self):
        pieces = control.word_diff("each with a status level sent to the panel", "status codes sent to the panel")
        self.assertEqual("status codes sent to the panel", "".join(text for text, _ in pieces))
        self.assertEqual(["codes"], [text.strip() for text, is_changed in pieces if is_changed])
        self.assertEqual([("same text", False)], control.word_diff("same text", "same text"))

    def test_token_totals_read_the_usage_keys_of_all_three_clis(self):
        self.state["rounds"] = [{"turns": {
            "claude": {"usage": {"input_tokens": 4, "cache_creation_input_tokens": 1000, "cache_read_input_tokens": 50000, "output_tokens": 357}},
            "codex": {"usage": {"input_tokens": 175299, "cached_input_tokens": 145024, "output_tokens": 2030}},
            "grok": {"usage": {"inputTokens": 4845, "outputTokens": 3002, "cacheReadTokens": 66560}},
        }}]
        self.assertEqual({"claude": (51004, 357), "codex": (175299, 2030), "grok": (71405, 3002)},
                         control.token_totals(self.state))


class SessionTests(unittest.TestCase):
    """Continuing conversations the owner had by hand, on duplicates."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.workspace = root / "project"
        self.workspace.mkdir()
        self.runs_dir = root / "runs"
        stores = {kind: root / kind for kind in ("claude", "codex", "cursor")}
        patch = mock.patch.dict(transcripts.STORE_ROOTS, stores)
        patch.start()
        self.addCleanup(patch.stop)

        self.claude_file = stores["claude"] / "C--project" / "11111111-aaaa-4bbb-8ccc-000000000001.jsonl"
        self.claude_file.parent.mkdir(parents=True)
        self.claude_file.write_text("\n".join(json.dumps(record) for record in [
            {"type": "summary"}, {"type": "user", "cwd": str(self.workspace), "message": {"content": "hi"}}]), encoding="utf-8")

        self.codex_id = "22222222-aaaa-7bbb-8ccc-000000000002"
        self.codex_file = stores["codex"] / "2026" / "11" / "12" / f"rollout-2026-11-12T21-01-37-{self.codex_id}.jsonl"
        self.codex_file.parent.mkdir(parents=True)
        self.codex_file.write_text(json.dumps(
            {"type": "session_meta", "payload": {"id": self.codex_id, "cwd": str(self.workspace)}}), encoding="utf-8")

        self.cursor_id = "33333333-aaaa-4bbb-8ccc-000000000003"
        self.cursor_dir = stores["cursor"] / sessions.cursor_store_name(self.workspace) / self.cursor_id
        self.cursor_dir.mkdir(parents=True)
        (self.cursor_dir / "meta.json").write_text(json.dumps({"cwd": str(self.workspace)}), encoding="utf-8")
        connection = sqlite3.connect(self.cursor_dir / "store.db")
        connection.execute("create table meta (key text primary key, value text)")
        connection.execute("create table blobs (id text primary key, data blob)")
        meta = {"agentId": self.cursor_id, "name": "by hand"}
        connection.execute("insert into meta values ('0', ?)", (json.dumps(meta).encode("utf-8").hex(),))
        connection.execute("insert into blobs values ('a', ?)", (b"history",))
        connection.commit()
        connection.close()

    def wanted(self):
        return {"claude": "11111111", "codex": "000000000002", "grok": self.cursor_id}

    def test_sessions_are_found_by_part_of_their_id_with_the_directory_they_started_in(self):
        found = {kind: sessions.find(kind, value) for kind, value in
                 [("claude", "11111111"), ("codex", "000000000002"), ("cursor", "33333333")]}
        self.assertEqual(["11111111-aaaa-4bbb-8ccc-000000000001", self.codex_id, self.cursor_id],
                         [session.session_id for session in found.values()])
        self.assertEqual([str(self.workspace)] * 3, [session.directory for session in found.values()])
        with self.assertRaises(FileNotFoundError):
            sessions.find("claude", "no-such-session")

    def test_a_cursor_chat_is_copied_under_a_new_id_and_the_original_is_untouched(self):
        before = {path.name: path.read_bytes() for path in self.cursor_dir.iterdir()}
        prepared = sessions.prepare(SPECS, {"grok": self.cursor_id}, self.workspace)["grok"]
        new_id = prepared["session_id"]
        self.assertEqual((False, self.cursor_id), (prepared["is_fork_pending"], prepared["source"]))
        self.assertNotEqual(self.cursor_id, new_id)
        self.assertEqual(before, {path.name: path.read_bytes() for path in self.cursor_dir.iterdir()})
        connection = sqlite3.connect(self.cursor_dir.parent / new_id / "store.db")
        meta = json.loads(bytes.fromhex(connection.execute("select value from meta").fetchone()[0]))
        history = connection.execute("select data from blobs").fetchone()[0]
        connection.close()
        self.assertEqual(({"agentId": new_id, "name": "by hand"}, b"history"), (meta, history))

    def test_nothing_is_copied_when_any_session_cannot_be_used(self):
        elsewhere = Path(self.temp.name) / "elsewhere"
        elsewhere.mkdir()
        cases = [
            ({**self.wanted(), "codex": "no-such-session"}, self.workspace, FileNotFoundError, "0 codex transcripts"),
            (self.wanted(), elsewhere, ValueError, "use that directory as the workspace"),
            ({"gemini": "x"}, self.workspace, ValueError, "not among the participants"),
        ]
        for wanted, workspace, error_type, reason in cases:
            with self.assertRaises(error_type) as refused:
                sessions.prepare(SPECS, wanted, workspace)
            self.assertIn(reason, str(refused.exception))
        self.assertEqual([self.cursor_id], [path.name for path in self.cursor_dir.parent.iterdir()])

    def test_a_run_branches_adopted_sessions_once_and_then_resumes_the_branch(self):
        state, run_dir = control.create_run("Shorten it.", self.workspace, SPECS, self.runs_dir,
                                            {"claude": "11111111", "codex": "000000000002"})
        claude, codex, grok = state["participants"]
        self.assertEqual(("11111111-aaaa-4bbb-8ccc-000000000001", True, "11111111-aaaa-4bbb-8ccc-000000000001"),
                         (claude["session_id"], claude["is_fork_pending"], claude["adopted_from"]))
        self.assertEqual(("", False, ""), (grok["session_id"], grok["is_fork_pending"], grok["adopted_from"]))

        scripted = ScriptedAgents({
            "claude": [draft("alpha"), vote("D1")],
            "codex": ["no tags here", draft("beta"), vote("D1")],
            "grok": [draft("gamma"), vote("D1")],
        })
        loop.run_loop(state, run_dir, 3, turn=scripted, report=lambda line: None)
        self.assertEqual([True, False], scripted.forks["claude"])
        self.assertEqual(["11111111-aaaa-4bbb-8ccc-000000000001", "session-claude"], scripted.sessions["claude"])
        # The branch exists after the first reply, so the format repair already goes to it.
        self.assertEqual([True, False, False], scripted.forks["codex"])
        self.assertEqual([self.codex_id, "session-codex", "session-codex"], scripted.sessions["codex"])
        self.assertEqual([False, False], scripted.forks["grok"])
        self.assertIn("continues a conversation you already had", scripted.prompts["claude"][0])
        self.assertNotIn("continues a conversation", scripted.prompts["grok"][0])
        # Every participant gets the same writing rule, in the opening round and after it.
        self.assertEqual([True, True], [loop.STYLE_RULE in prompt for prompt in scripted.prompts["grok"]])
        saved = loop.load_state(run_dir)
        self.assertEqual([False, False, False], [p["is_fork_pending"] for p in saved["participants"]])
        view = control.run_view(saved, run_dir, False, False)
        self.assertEqual("11111111-aaaa-4bbb-8ccc-000000000001", view["participants"][0]["adopted_from"])

    def test_the_task_may_be_left_out_only_when_every_participant_continues_a_session(self):
        state, run_dir = control.create_run(" ", self.workspace, SPECS, self.runs_dir, self.wanted())
        self.assertEqual(loop.CONTINUE_TASK, state["task"])
        self.assertIn(loop.CONTINUE_TASK, loop.build_prompt(state, 0, "", loop.OPENING))
        copies = sorted(path.name for path in self.cursor_dir.parent.iterdir())

        for some in ({"claude": "11111111", "grok": self.cursor_id}, None):
            with self.assertRaises(ValueError) as refused:
                control.create_run("", self.workspace, SPECS, self.runs_dir, some)
            self.assertIn("task is empty", str(refused.exception))
        # The refusal comes before a Cursor chat is copied or a run directory is made.
        self.assertEqual(copies, sorted(path.name for path in self.cursor_dir.parent.iterdir()))
        self.assertEqual([run_dir], list(self.runs_dir.iterdir()))

    def test_a_branch_that_reports_no_new_id_fails_instead_of_writing_into_the_original(self):
        state, run_dir = control.create_run("Shorten it.", self.workspace, SPECS, self.runs_dir, {"codex": "000000000002"})

        def turn(spec, prompt, session_id, workspace, timeout_seconds):
            # A CLI that echoes the id it was given back did not branch.
            return TurnResult(text=draft("text"), session_id=session_id or f"session-{spec.name}")

        with self.assertRaises(AgentError) as failed:
            loop.run_loop(state, run_dir, 1, turn=turn, report=lambda line: None)
        self.assertIn("did not report the id", str(failed.exception))
        saved = loop.load_state(run_dir)
        self.assertEqual((self.codex_id, True), (saved["participants"][1]["session_id"], saved["participants"][1]["is_fork_pending"]))

    def test_the_api_starts_a_run_on_given_sessions(self):
        manager = server.RunManager(self.runs_dir, turn=ScriptedAgents(
            {"claude": [draft("alpha")], "codex": [draft("beta")], "grok": [draft("gamma")]}))
        self.addCleanup(manager.shutdown)
        body = {"task": "Shorten it.", "workspace": str(self.workspace),
                "participants": [{"name": "claude", "session": "11111111"}, {"name": "codex", "session": " "}, {"name": "grok"}]}
        run_id = manager.start(body)["id"]
        state = loop.load_state(self.runs_dir / run_id)
        self.assertEqual(["11111111-aaaa-4bbb-8ccc-000000000001", "", ""], [p["adopted_from"] for p in state["participants"]])
        with self.assertRaises(server.ApiError) as refused:
            manager.start({**body, "participants": [{"name": "claude", "session": "nope"}, {"name": "codex"}]})
        self.assertEqual(400, refused.exception.status)


class DriverTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.runs_dir = Path(self.temp.name) / "runs"
        self.workspace = Path(self.temp.name) / "workspace"
        self.workspace.mkdir()
        (self.workspace / "empty.md").write_text("\n", encoding="utf-8")
        (self.workspace / "notes.md").write_text("kept\n", encoding="utf-8")

    def manager(self, scripted):
        manager = server.RunManager(self.runs_dir, turn=scripted)
        self.addCleanup(manager.shutdown)
        return manager

    def start(self, manager, **options):
        body = {"task": "bullets for all three CVs, and build them", "workspace": str(self.workspace),
                "participants": [{"name": "claude"}, {"name": "codex"}], "driver": {"model": "big", "effort": "high"}}
        return manager.handle("POST", "/api/runs", {}, {**body, **options})["id"]

    def view_when(self, manager, run_id, is_ready):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                view = manager.handle("GET", f"/api/runs/{run_id}", {}, {})
            except server.ApiError as error:
                self.assertEqual(503, error.status)
            else:
                if is_ready(view):
                    return view
            time.sleep(0.02)
        self.fail("the run never reached the expected state")

    def idle(self, manager, run_id):
        return self.view_when(manager, run_id, lambda view: not view["driver"]["is_busy"] and not view["is_active"])

    def test_a_reply_is_split_into_talk_brief_questions_files_and_note(self):
        reply = driver.parse_reply(
            "Three deliverables.\n\n<questions>1. Which one?</questions>\n"
            "<brief>old</brief>\n<brief>Write the bullet. Read plan.md.</brief>\n"
            '<file path="docs\\plan.md">The plan.</file><file path="gone.md"></file>\n<note>Use D2.</note>\nDone.')
        self.assertEqual(("Three deliverables.\n\nDone.", "Write the bullet. Read plan.md.", "1. Which one?", "Use D2."),
                         (reply["text"], reply["brief"], reply["questions"], reply["note"]))
        self.assertEqual({"docs/plan.md": "The plan.", "gone.md": ""}, reply["files"])
        self.assertEqual({"text": "Just talk.", "brief": "", "questions": "", "note": "", "files": {}},
                         driver.parse_reply("Just talk."))

    def test_a_proposed_file_is_written_only_where_it_can_do_no_harm(self):
        refused = ["../out.md", str(self.workspace / "abs.md"), ".git/hooks.md", "run.py", "CLAUDE.md", "docs/Agents.md", ""]
        for path in refused:
            with self.assertRaises(ValueError, msg=path):
                driver.file_target(self.workspace, path)
        self.assertEqual(self.workspace / "docs" / "plan.md", driver.file_target(self.workspace, "docs/plan.md"))
        statuses = {path: driver.file_status(self.workspace, path, "kept") for path in ("new.md", "empty.md", "notes.md")}
        self.assertEqual({"new.md": (driver.FILE_NEW, True), "empty.md": (driver.FILE_FILLS_EMPTY, True),
                          "notes.md": (driver.FILE_SAME, True)}, statuses)
        self.assertEqual((driver.FILE_REPLACES, False), driver.file_status(self.workspace, "notes.md", "other"))

        data = {"files": {"new.md": "fresh", "notes.md": "other"}}
        with self.assertRaises(ValueError) as blocked:
            driver.write_files(data, self.workspace, is_overwrite_allowed=False)
        self.assertIn("notes.md replaces a file that is not empty", str(blocked.exception))
        # One blocked file blocks all: nothing was written.
        self.assertFalse((self.workspace / "new.md").exists())
        driver.write_files(data, self.workspace, is_overwrite_allowed=True)
        self.assertEqual(("fresh\n", "other\n"), ((self.workspace / "new.md").read_text(encoding="utf-8"),
                                                  (self.workspace / "notes.md").read_text(encoding="utf-8")))

    def test_the_owner_shapes_the_task_with_the_driver_and_go_starts_the_rounds(self):
        scripted = ScriptedAgents({
            "driver": [
                "Three deliverables, and a run cannot build.\n<questions>1. Which CV?</questions>",
                'Clear.\n<brief>Write the Unity bullet. Read empty.md.</brief>\n<file path="empty.md">Settled facts.</file>',
            ],
            "claude": [draft("alpha"), vote("D2")],
            "codex": [draft("beta"), vote("D2")],
        })
        manager = self.manager(scripted)
        run_id = self.start(manager)
        view = self.idle(manager, run_id)
        self.assertEqual((loop.STATUS_BRIEF, [], "", "1. Which CV?"),
                         (view["status"], view["rounds"], view["driver"]["brief"], view["driver"]["messages"][1]["questions"]))
        self.assertEqual(("big", "high"), (view["driver"]["model"], view["driver"]["effort"]))
        self.assertIn("bullets for all three CVs", scripted.prompts["driver"][0])
        self.assertIn("You write no draft and cast no vote", scripted.prompts["driver"][0])
        self.assertEqual([], scripted.prompts["claude"])
        listed = manager.handle("GET", "/api/runs", {}, {})
        self.assertEqual([(loop.STATUS_BRIEF, False)], [(run["status"], run["is_active"]) for run in listed])

        # Before the task exists there is nothing to continue.
        with self.assertRaises(server.ApiError) as refused:
            manager.handle("POST", f"/api/runs/{run_id}/continue", {}, {"note": "x"})
        self.assertEqual(409, refused.exception.status)

        manager.handle("POST", f"/api/runs/{run_id}/driver", {}, {"text": "Unity only."})
        view = self.idle(manager, run_id)
        self.assertEqual("Write the Unity bullet. Read empty.md.", view["driver"]["brief"])
        self.assertEqual([{"path": "empty.md", "text": "Settled facts.", "status": driver.FILE_FILLS_EMPTY}], view["driver"]["files"])
        # The second message continues the driver's conversation and carries no role text again.
        self.assertEqual(["", "session-driver"], scripted.sessions["driver"])
        self.assertNotIn("You are the driver", scripted.prompts["driver"][1])
        self.assertEqual("\n", (self.workspace / "empty.md").read_text(encoding="utf-8"))

        manager.handle("POST", f"/api/runs/{run_id}/go", {}, {"pause": False})
        view = self.view_when(manager, run_id, lambda current: not current["is_active"] and current["status"] != loop.STATUS_RUNNING)
        self.assertEqual((loop.STATUS_CONSENSUS, "Write the Unity bullet. Read empty.md."), (view["status"], view["task"]))
        self.assertIn("Write the Unity bullet. Read empty.md.", scripted.prompts["claude"][0])
        self.assertNotIn("bullets for all three CVs", scripted.prompts["claude"][0])
        self.assertEqual("Settled facts.\n", (self.workspace / "empty.md").read_text(encoding="utf-8"))
        self.assertEqual(("", []), (view["driver"]["brief"], view["driver"]["files"]))
        with self.assertRaises(server.ApiError) as refused:
            manager.handle("POST", f"/api/runs/{run_id}/go", {}, {})
        self.assertEqual(409, refused.exception.status)

    def test_go_without_a_brief_sends_the_owners_text_and_a_blocked_file_stops_it(self):
        scripted = ScriptedAgents({
            "driver": [AgentError("rate limit"), '<brief>Shaped.</brief><file path="notes.md">Other.</file>'],
            "claude": [draft("alpha")], "codex": [draft("beta")],
        })
        manager = self.manager(scripted)
        run_id = self.start(manager)
        view = self.idle(manager, run_id)
        self.assertEqual(("rate limit", ""), (view["driver"]["error"], view["driver"]["brief"]))

        manager.handle("POST", f"/api/runs/{run_id}/driver", {}, {"text": "again"})
        view = self.idle(manager, run_id)
        self.assertEqual(("", driver.FILE_REPLACES), (view["driver"]["error"], view["driver"]["files"][0]["status"]))
        with self.assertRaises(server.ApiError) as blocked:
            manager.handle("POST", f"/api/runs/{run_id}/go", {}, {})
        self.assertEqual(409, blocked.exception.status)
        self.assertIn("/go overwrite", blocked.exception.message)
        self.assertEqual((loop.STATUS_BRIEF, "kept\n"), (loop.load_state(self.runs_dir / run_id)["status"],
                                                         (self.workspace / "notes.md").read_text(encoding="utf-8")))
        manager.handle("POST", f"/api/runs/{run_id}/go", {}, {"overwrite": True})
        self.view_when(manager, run_id, lambda current: current["is_paused"])
        self.assertEqual("Other.\n", (self.workspace / "notes.md").read_text(encoding="utf-8"))

        # A second run, started while its driver never answered: the owner's text is the task.
        second = ScriptedAgents({"driver": [AgentError("down")], "claude": [draft("alpha")], "codex": [draft("beta")]})
        other = self.manager(second)
        other_id = self.start(other)
        self.idle(other, other_id)
        other.handle("POST", f"/api/runs/{other_id}/go", {}, {})
        self.view_when(other, other_id, lambda current: current["is_paused"])
        self.assertIn("bullets for all three CVs, and build them", second.prompts["claude"][0])

    def test_at_a_pause_the_driver_advises_and_the_run_stays_paused(self):
        scripted = ScriptedAgents({
            "driver": ["Two words divide them. It is taste.\n<note>Use D1 as written.</note>"],
            "claude": [draft("alpha"), vote("D1")],
            "codex": [draft("beta"), vote("D1", "D2: it is longer")],
        })
        manager = self.manager(scripted)
        run_id = self.start(manager, driver=None)
        view = self.view_when(manager, run_id, lambda current: current["is_paused"])
        self.assertIsNone(view["driver"])

        manager.handle("POST", f"/api/runs/{run_id}/driver", {}, {"text": "which one?", "driver": {"model": "big"}})
        view = self.view_when(manager, run_id, lambda current: current["driver"] and not current["driver"]["is_busy"])
        self.assertEqual((True, "Use D1 as written.", 1), (view["is_paused"], view["driver"]["note"],
                                                           view["driver"]["messages"][0]["position"]))
        prompt = scripted.prompts["driver"][0]
        for expected in ("You are the driver", "after the opening round", '<draft id="D1" backers="claude">\nalpha',
                         "which one?", "bullets for all three CVs"):
            self.assertIn(expected, prompt)
        # The driver's words reach the participants only when the owner sends them.
        manager.handle("POST", f"/api/runs/{run_id}/continue", {}, {"note": view["driver"]["note"], "pause": False})
        view = self.view_when(manager, run_id, lambda current: not current["is_active"])
        self.assertEqual((loop.STATUS_CONSENSUS, "Use D1 as written."), (view["status"], view["rounds"][1]["note"]))
        self.assertNotIn("Two words divide them", scripted.prompts["claude"][1])

    def test_the_driver_is_refused_while_it_or_the_participants_answer(self):
        scripted = SlowAgents({"driver": ["<brief>Shaped.</brief>"], "claude": [draft("alpha")], "codex": [draft("beta")]})
        manager = self.manager(scripted)
        run_id = self.start(manager)
        for action, body in (("driver", {"text": "more"}), ("go", {})):
            with self.assertRaises(server.ApiError) as refused:
                manager.handle("POST", f"/api/runs/{run_id}/{action}", {}, body)
            self.assertEqual((409, True), (refused.exception.status, "still answering" in refused.exception.message))
        self.assertTrue(manager.handle("GET", "/api/runs", {}, {})[0]["is_driver_busy"])
        scripted.gate.set()
        self.idle(manager, run_id)
        with self.assertRaises(server.ApiError) as refused:
            manager.handle("POST", f"/api/runs/{run_id}/driver", {}, {"text": " "})
        self.assertEqual(400, refused.exception.status)

        scripted.gate.clear()
        manager.handle("POST", f"/api/runs/{run_id}/go", {}, {})
        with self.assertRaises(server.ApiError) as refused:
            manager.handle("POST", f"/api/runs/{run_id}/driver", {}, {"text": "advise"})
        self.assertEqual(409, refused.exception.status)
        scripted.gate.set()


class SlowAgents(ScriptedAgents):
    """Scripted participants that answer only when the test lets them."""

    def __init__(self, scripts):
        super().__init__(scripts)
        self.gate = threading.Event()

    def __call__(self, spec, prompt, session_id, workspace, timeout_seconds):
        self.gate.wait(10)
        return super().__call__(spec, prompt, session_id, workspace, timeout_seconds)


class ConfigTests(unittest.TestCase):
    def write(self, data):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / "participants.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return config.read_config(path)

    def test_repeated_agents_get_their_own_names(self):
        self.assertEqual(["codex", "codex-2", "grok", "codex-3"],
                         config.unique_names(["codex", "codex", "grok", "codex"]))
        # An agent that is itself called codex-2 does not collide with a repeated codex.
        self.assertEqual(["codex-2", "codex", "codex-2-2"], config.unique_names(["codex-2", "codex", "codex"]))

    def test_lineup_copies_the_agent_and_refuses_unknown_ones(self):
        settings = config.read_config(control.DEFAULT_CONFIG)
        specs = config.lineup_specs(settings, ["grok", "grok"])
        self.assertEqual([("grok", "cursor"), ("grok-2", "cursor")], [(spec.name, spec.kind) for spec in specs])
        specs[0].model = "changed"
        self.assertEqual("grok-4.7-high", settings.agents["grok"].model)
        with self.assertRaises(ValueError):
            config.lineup_specs(settings, ["nobody"])
        with self.assertRaises(ValueError):
            config.lineup_specs(settings, ["claude"] * (config.MAX_PARTICIPANTS + 1))

    def test_the_older_form_is_still_read(self):
        settings = self.write({
            "driver": {"kind": "codex", "model": "big"},
            "participants": [{"name": "claude", "kind": "claude"}, {"name": "grok", "kind": "cursor", "model": "g"}],
        })
        self.assertEqual(["claude", "grok"], settings.lineup)
        self.assertEqual(("driver", "codex", "big"), (lambda spec: (spec.name, spec.kind, spec.model))(
            config.driver_spec(settings)))
        same = self.write({"participants": [{"name": "c", "kind": "claude", "extra_args": DEFAULT_ARGS}]})
        self.assertEqual("c", same.driver)

    def test_bad_entries_are_refused(self):
        for data in ({"agents": {"x": {"kind": "gemini"}}}, {"agents": {"a/b": {"kind": "claude"}}},
                     {"agents": {"x": {"kind": "claude"}}, "participants": ["y"]},
                     {"agents": {"x": {"kind": "claude"}}, "driver": "y"}):
            with self.assertRaises(ValueError):
                self.write(data)


DEFAULT_ARGS = ["--setting-sources", "project,local"]


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.runs_dir = Path(self.temp.name) / "runs"
        self.workspace = Path(self.temp.name) / "workspace"
        (self.workspace / "docs").mkdir(parents=True)
        (self.workspace / "data").mkdir()

    def manager(self, scripted):
        manager = server.RunManager(self.runs_dir, turn=scripted)
        self.addCleanup(manager.shutdown)
        return manager

    def start(self, manager, **options):
        body = {"task": "Name the function.", "workspace": str(self.workspace),
                "participants": [{"name": "claude"}, {"name": "codex", "effort": "high"}, {"name": "grok", "model": "grok-4.7-high"}]}
        return manager.handle("POST", "/api/runs", {}, {**body, **options})["id"]

    def view_when(self, manager, run_id, is_ready):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                view = manager.handle("GET", f"/api/runs/{run_id}", {}, {})
            except server.ApiError as error:
                self.assertEqual(503, error.status)
            else:
                if is_ready(view):
                    return view
            time.sleep(0.02)
        self.fail("the run never reached the expected state")

    def test_a_run_is_started_steered_and_finished_through_the_api(self):
        scripted = ScriptedAgents({
            "claude": [draft("alpha"), vote("D2")],
            "codex": [draft("beta"), vote("D2")],
            "grok": [draft("gamma"), vote("D2")],
        })
        manager = self.manager(scripted)
        self.assertEqual([], manager.handle("GET", "/api/runs", {}, {}))
        run_id = self.start(manager)
        view = self.view_when(manager, run_id, lambda current: current["is_paused"])
        self.assertEqual(("waiting for you", 1), (view["hint"], len(view["rounds"])))
        self.assertEqual([("codex", "high"), ("grok", "")], [(p["name"], p["effort"]) for p in view["participants"][1:]])
        listed = manager.handle("GET", "/api/runs", {}, {})
        self.assertEqual([(run_id, True, True)], [(run["id"], run["is_active"], run["is_paused"]) for run in listed])

        manager.handle("POST", f"/api/runs/{run_id}/continue", {}, {"note": "The shortest wins."})
        view = self.view_when(manager, run_id, lambda current: not current["is_active"])
        self.assertEqual((loop.STATUS_CONSENSUS, "D2", "The shortest wins."),
                         (view["status"], view["result_id"], view["rounds"][1]["note"]))

        raw = manager.handle("GET", f"/api/runs/{run_id}/turn", {"round": ["1"], "name": ["codex"]}, {})
        self.assertIn("The shortest wins.", raw["prompt"])
        self.assertEqual(["round-01-codex.reply.md"], [reply["file"] for reply in raw["replies"]])

        # A finished consensus reopens only with a note.
        with self.assertRaises(server.ApiError) as refused:
            manager.handle("POST", f"/api/runs/{run_id}/continue", {}, {"note": ""})
        self.assertEqual(409, refused.exception.status)

    def test_stop_and_abort_act_only_on_a_run_that_is_going(self):
        slow = SlowAgents({"claude": [draft("alpha")], "codex": [draft("beta")], "grok": [draft("gamma")]})
        manager = self.manager(slow)
        run_id = self.start(manager)
        # Working, not paused: a note has nowhere to go and stop has nothing to stop.
        for action in ("continue", "stop"):
            with self.assertRaises(server.ApiError) as refused:
                manager.handle("POST", f"/api/runs/{run_id}/{action}", {}, {"note": "too early"})
            self.assertEqual(409, refused.exception.status)
        slow.gate.set()
        self.view_when(manager, run_id, lambda current: current["is_paused"])
        manager.handle("POST", f"/api/runs/{run_id}/stop", {}, {})
        view = self.view_when(manager, run_id, lambda current: not current["is_active"])
        self.assertEqual(loop.STATUS_NO_CONSENSUS, view["status"])
        with self.assertRaises(server.ApiError) as refused:
            manager.handle("POST", f"/api/runs/{run_id}/abort", {}, {})
        self.assertEqual(409, refused.exception.status)

    def test_a_failed_run_keeps_its_reason_for_the_page(self):
        failing = ScriptedAgents({
            "claude": [draft("alpha")],
            "codex": [AgentError("rate limit"), AgentError("rate limit")],
            "grok": [draft("gamma")],
        })
        manager = self.manager(failing)
        run_id = self.start(manager)
        view = self.view_when(manager, run_id, lambda current: not current["is_active"] and current["notice"])
        self.assertEqual("failed", view["notice"]["kind"])
        self.assertIn("rate limit", view["notice"]["text"])
        self.assertIn("no answer from codex", view["hint"])

    def test_bad_requests_are_refused_with_a_reason(self):
        manager = self.manager(ScriptedAgents({}))
        cases = [
            ({"task": " "}, "task is empty"),
            ({"workspace": ""}, "choose the workspace"),
            ({"workspace": str(self.workspace / "missing")}, "not a directory"),
            ({"participants": [{"name": "claude"}]}, "at least two"),
            ({"participants": [{"agent": "claude"}, {"agent": "nobody"}]}, "unknown agent"),
            ({"participants": "claude"}, "list of objects"),
        ]
        for change, reason in cases:
            with self.assertRaises(server.ApiError) as refused:
                self.start(manager, **change)
            self.assertEqual(400, refused.exception.status)
            self.assertIn(reason, refused.exception.message)
        self.assertEqual([], list(self.runs_dir.glob("*")))
        # A run id is a directory name under the runs directory and nothing else.
        for run_id in ("..", "missing", "a%2Fb"):
            with self.assertRaises(server.ApiError) as refused:
                manager.handle("GET", f"/api/runs/{run_id}", {}, {})
            self.assertEqual(404, refused.exception.status)

    def test_config_and_directory_suggestions(self):
        manager = self.manager(ScriptedAgents({}))
        config = manager.handle("GET", "/api/config", {}, {})
        self.assertEqual(["claude", "codex", "grok"], config["lineup"])
        self.assertIn("cursor", [agent["name"] for agent in config["agents"]])
        self.assertEqual("claude", config["driver"])
        self.assertNotIn("extra_args", config["agents"][0])
        found = manager.handle("GET", "/api/dirs", {"path": [str(self.workspace / "d")]}, {})
        self.assertEqual([str(self.workspace / "data"), str(self.workspace / "docs")], found)
        self.assertEqual([str(self.workspace / "docs")], manager.directories(str(self.workspace / "DO")))
        self.assertEqual(2, len(manager.directories(str(self.workspace) + os.sep)))
        self.assertEqual([], manager.directories(str(self.workspace / "missing" / "x")))

    def test_one_agent_can_fill_every_seat_and_any_agent_can_drive(self):
        scripted = ScriptedAgents({
            "claude": [draft("alpha"), vote("D1")], "claude-2": [draft("alpha"), vote("D1")],
            "claude-3": [draft("alpha"), vote("D1")], "claude-4": [draft("alpha"), vote("D1")],
        })
        manager = self.manager(scripted)
        seats = [{"agent": "claude", "extra_args": ["--dangerously-skip-permissions"]}] + [{"agent": "claude"}] * 3
        run_id = self.start(manager, participants=seats, pause=False)
        view = self.view_when(manager, run_id, lambda current: not current["is_active"])
        self.assertEqual(["claude", "claude-2", "claude-3", "claude-4"], [p["name"] for p in view["participants"]])
        self.assertEqual("consensus", view["status"])
        state = loop.load_state(self.runs_dir / run_id)
        # extra_args come from the participants file, never from the request.
        self.assertTrue(all(p["extra_args"] == ["--setting-sources", "project,local"] for p in state["participants"]))

        spec = manager._driver_spec({"agent": "grok", "model": "grok-5"})
        self.assertEqual(("driver", "cursor", "grok-5", []), (spec.name, spec.kind, spec.model, spec.extra_args))
        self.assertEqual("claude", manager._driver_spec(None).kind)
        with self.assertRaises(server.ApiError):
            manager._driver_spec({"agent": "nobody"})

    def test_http_serves_the_page_and_guards_the_api(self):
        manager = self.manager(ScriptedAgents({}))
        httpd = server.make_server(manager, "secret-token", 0)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        base = f"http://127.0.0.1:{httpd.server_port}"

        def fetch(path, headers=None, data=None):
            request = urllib.request.Request(base + path, headers=headers or {}, data=data)
            try:
                with urllib.request.urlopen(request, timeout=10) as response:
                    return response.status, response.headers, response.read().decode("utf-8")
            except urllib.error.HTTPError as error:
                return error.code, error.headers, error.read().decode("utf-8")

        status, headers, page = fetch("/")
        self.assertEqual(200, status)
        self.assertIn('<script src="app.js">', page)
        self.assertIn("script-src 'self'", headers["Content-Security-Policy"])
        for path in ("/app.js", "/app.css"):
            self.assertEqual(200, fetch(path)[0])
        self.assertEqual(404, fetch("/participants.json")[0])

        token = {server.TOKEN_HEADER: "secret-token"}
        self.assertEqual(401, fetch("/api/runs")[0])
        self.assertEqual(401, fetch("/api/runs", {server.TOKEN_HEADER: "wrong"})[0])
        self.assertEqual((200, "[]"), fetch("/api/runs", token)[::2])
        # A page on another site that resolves its own name to 127.0.0.1 sends that name as Host.
        self.assertEqual(403, fetch("/api/runs", {**token, "Host": "evil.example"})[0])
        self.assertEqual(400, fetch("/api/runs", token, data=b"[1]")[0])
        status, _, body = fetch("/api/runs", token, data=json.dumps({"task": "x"}).encode("utf-8"))
        self.assertEqual((400, {"error": "choose the workspace: the directory the participants may read"}),
                         (status, json.loads(body)))


if __name__ == "__main__":
    unittest.main()
