import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "telemetria" / "server"))
from main import selection
from rollout import Sessions

THREAD = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
TURN = "33333333-3333-4333-8333-333333333333"
AGENT = "44444444-4444-4444-8444-444444444444"
NESTED_AGENT = "55555555-5555-4555-8555-555555555555"


def record(kind, at="2026-12-08T13:10:00Z", **payload):
    return json.dumps({"timestamp": at, "type": kind, "payload": payload}) + "\n"


def event(event_type, **payload):
    return record("event_msg", type=event_type, **payload)


def tokens(total):
    return event("token_count", info={"total_token_usage": {"input_tokens": total, "cached_input_tokens": 10},
                                     "last_token_usage": {"input_tokens": 500}},
                 rate_limits={"limit_id": "codex",
                              "primary": {"used_percent": 45, "window_minutes": 300},
                              "credits": {"balance": "test-private-value"}})


class TestRollout(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.sessions = Sessions(temporary.name)
        self.root = self.sessions.root
        self.directory = self.root / "sessions" / "2026" / "12" / "08"
        self.directory.mkdir(parents=True)
        self.path = self.directory / f"rollout-2026-12-08T13-00-00-{THREAD}.jsonl"
        self.path.write_text(record("session_meta", id=THREAD), encoding="utf-8")

    def append(self, text):
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(text)

    def test_cumulative_usage_and_partial_record(self):
        new_total = tokens(125)
        midpoint = len(new_total) // 2
        self.append(tokens(100) + tokens(100) + new_total[:midpoint])
        summary = self.sessions.read(THREAD)
        self.assertEqual(100, summary["tokens"]["input_tokens"])
        self.assertNotIn("test-private-value", json.dumps(summary))
        self.assertIsNone(summary["tokens"]["output_tokens"])
        self.append(new_total[midpoint:])
        summary = self.sessions.read(THREAD)
        self.assertEqual(125, summary["tokens"]["input_tokens"])
        self.assertEqual(45, summary["limits"][0]["usedPercent"])

    def test_archiving_and_exact_identity(self):
        self.append(tokens(55))
        self.assertEqual(55, self.sessions.read(THREAD)["tokens"]["input_tokens"])
        archived = self.root / "archived_sessions"
        archived.mkdir()
        self.path.rename(archived / self.path.name)
        self.path.write_text(record("session_meta", id=OTHER) + tokens(99), encoding="utf-8")
        self.assertEqual(55, self.sessions.read(THREAD)["tokens"]["input_tokens"])
        self.assertEqual("not_found", self.sessions.read(OTHER)["status"])

    def test_interrupted_turn_and_parallel_commands(self):
        self.append(event("task_started", turn_id=TURN))
        self.assertTrue(self.sessions.read(THREAD)["active"])
        for start, end in [(1000, 2200), (1800, 2500), (3000, 3600)]:
            self.append(event("item_completed", item={"type": "CommandExecution", "command": "private-command"},
                              turn_id=TURN, started_at_ms=start, completed_at_ms=end))
        self.append(event("turn_aborted", turn_id=TURN, duration_ms=4000))
        summary = self.sessions.read(THREAD)
        self.assertFalse(summary["active"])
        self.assertEqual(2100, summary["commandsMs"])
        self.assertEqual(4000, summary["durationMs"])
        self.assertEqual("interrupted", summary["turns"][0]["status"])
        self.assertNotIn("private-command", json.dumps(summary))

    def test_request_context(self):
        self.assertEqual((THREAD, None), selection({"_meta": {"threadId": THREAD}}))
        self.assertEqual((THREAD, None), selection({"arguments": {"threadId": THREAD}}))
        self.assertEqual((None, "invalid_context"), selection({
            "_meta": {"threadId": THREAD}, "arguments": {"threadId": OTHER},
        }))
        self.assertEqual((None, "invalid_context"), selection({"arguments": {"threadId": "../../other"}}))
        self.assertEqual((None, "missing_context"), selection({}))

    def test_turn_context_stays_with_its_turn_and_survives_refresh(self):
        self.append(record("turn_context", turn_id=TURN, model="gpt-6.2-sol", effort="high"))
        self.append(event("task_started", turn_id=TURN))
        first = self.sessions.read(THREAD)["history"][0]
        self.assertEqual("running", first["status"])
        self.assertEqual(("gpt-6.2-sol", "high"), (first["model"], first["reasoningEffort"]))
        self.append(event("task_complete", turn_id=TURN, duration_ms=1000))
        self.append(event("task_started", turn_id=OTHER))
        self.append(record("turn_context", turn_id=OTHER, model="gpt-6.2-astra",
                           collaboration_mode={"settings": {"reasoning_effort": "xhigh"}}))
        poll = self.sessions.read(THREAD)
        by_model = {row["model"]: row for row in poll["history"]}
        self.assertEqual("complete", by_model["gpt-6.2-sol"]["status"])
        self.assertEqual("high", by_model["gpt-6.2-sol"]["reasoningEffort"])
        self.assertEqual("xhigh", by_model["gpt-6.2-astra"]["reasoningEffort"])
        self.assertEqual(1000, poll["durationMs"])

    def test_nested_agent_turns_omit_inherited_history_and_preserve_totals(self):
        self.append(tokens(50) + event("task_complete", turn_id=TURN, duration_ms=1000))
        first = self.directory / f"rollout-agent-{AGENT}.jsonl"
        first.write_text(record("session_meta", id=AGENT, parent_thread_id=THREAD,
                                agent_nickname="Turing", subagent_history_start_ordinal=3)
                         + event("task_complete", turn_id=TURN, duration_ms=1000)
                         + event("task_complete", turn_id=THREAD, duration_ms=12345)
                         + record("turn_context", turn_id=AGENT, model="gpt-6.2-sol", effort="medium")
                         + tokens(500) + event("task_complete", turn_id=AGENT, duration_ms=2000),
                         encoding="utf-8")
        archived = self.root / "archived_sessions"
        archived.mkdir()
        nested = archived / f"rollout-nested-{NESTED_AGENT}.jsonl"
        nested.write_text(record("session_meta", id=NESTED_AGENT,
                                 source={"subagent": {"thread_spawn": {"parent_thread_id": AGENT}}})
                          + event("task_complete", turn_id=AGENT, duration_ms=2000)
                          + record("turn_context", turn_id=NESTED_AGENT, model="gpt-6.2-astra")
                          + event("task_complete", turn_id=NESTED_AGENT, duration_ms=4000),
                          encoding="utf-8")
        with sqlite3.connect(self.root / "state_5.sqlite") as db:
            db.execute("CREATE TABLE thread_spawn_edges (parent_thread_id, child_thread_id)")
            db.execute("CREATE TABLE threads (id, rollout_path)")
            db.executemany("INSERT INTO thread_spawn_edges VALUES (?, ?)",
                           [(THREAD, AGENT), (AGENT, NESTED_AGENT), (NESTED_AGENT, THREAD)])
            db.executemany("INSERT INTO threads VALUES (?, ?)",
                           [(AGENT, str(first)), (NESTED_AGENT, str(nested))])
        response = self.sessions.read(THREAD)
        by_agent = {row["agent"]: row for row in response["history"]}
        self.assertEqual(3, response["turnCount"])
        self.assertEqual(50, response["tokens"]["input_tokens"])
        self.assertEqual(1000, response["durationMs"])
        self.assertEqual("medium", by_agent["Turing"]["reasoningEffort"])
        nested_label = NESTED_AGENT[-6:]
        self.assertEqual("gpt-6.2-astra", by_agent[nested_label]["model"])
        self.assertNotIn("reasoningEffort", by_agent[nested_label])

    def test_unindexed_agent_reference_requires_matching_parent(self):
        file = self.directory / f"rollout-agent-{AGENT}.jsonl"
        file.write_text(record("session_meta", id=AGENT, parent_thread_id=OTHER)
                        + event("task_complete", turn_id=AGENT, duration_ms=500), encoding="utf-8")
        self.append(event("item_completed", turn_id=TURN,
                          item={"type": "SubAgentActivity", "agent_thread_id": AGENT}))
        self.assertEqual([], self.sessions.read(THREAD)["history"])
        file.write_text(record("session_meta", id=AGENT, parent_thread_id=THREAD)
                        + event("task_complete", turn_id=AGENT, duration_ms=500), encoding="utf-8")
        self.assertEqual(1, self.sessions.read(THREAD)["turnCount"])

    def test_turn_pages_cover_history_without_overlaps(self):
        for index in range(11):
            turn_id = f"{index:08x}-0000-4000-8000-000000000000"
            self.append(event("task_complete", turn_id=turn_id, duration_ms=index))
        page_one = self.sessions.read(THREAD)
        page_two = self.sessions.read(THREAD, turn_offset=8)
        self.assertEqual(11, page_one["turnCount"])
        self.assertEqual(8, len(page_one["history"]))
        self.assertEqual(3, len(page_two["history"]))
        self.assertEqual(8, self.sessions.read(THREAD, turn_offset=10_000)["turnOffset"])
        durations = [row["durationMs"] for page in (page_one, page_two) for row in page["history"]]
        self.assertEqual(list(range(11)), sorted(durations))

    def test_same_subagent_is_grouped_under_each_triggering_turn(self):
        self.append(event("task_complete", turn_id=TURN, duration_ms=1000))
        self.append(event("task_complete", at="2026-12-08T13:12:00Z", turn_id=OTHER, duration_ms=1200))
        third_turn = "66666666-6666-4666-8666-666666666666"
        child = self.directory / f"rollout-agent-{AGENT}.jsonl"
        child.write_text(record("session_meta", id=AGENT, parent_thread_id=THREAD, agent_nickname="Turing")
                         + event("task_started", turn_id=AGENT, turn_attribution={"parent_turn_id": TURN})
                         + event("task_complete", turn_id=AGENT, duration_ms=200)
                         + event("task_started", turn_id=third_turn, turn_attribution={"parent_turn_id": OTHER})
                         + event("task_complete", turn_id=third_turn, duration_ms=300),
                         encoding="utf-8")
        self.append(event("item_completed", turn_id=OTHER,
                          item={"type": "SubAgentActivity", "agent_thread_id": AGENT}))
        response = self.sessions.read(THREAD)
        self.assertEqual(2, response["turnCount"])
        history = response["history"]
        self.assertEqual([1200, 1000], [row["durationMs"] for row in history])
        self.assertEqual([[300], [200]], [[child["durationMs"] for child in row["children"]] for row in history])
        self.assertEqual(["Turing", "Turing"], [row["children"][0]["agent"] for row in history])

    def test_completion_activity_groups_legacy_subagent_turn(self):
        self.append(event("task_complete", turn_id=TURN, duration_ms=1000))
        child = self.directory / f"rollout-agent-{AGENT}.jsonl"
        child.write_text(record("session_meta", id=AGENT, parent_thread_id=THREAD)
                         + event("task_complete", turn_id=AGENT, duration_ms=500), encoding="utf-8")
        self.append(event("item_completed", turn_id=TURN, item={
            "type": "SubAgentActivity", "kind": "completed",
            "id": f"subagent-completed-{AGENT}", "agent_thread_id": AGENT,
        }))
        self.assertEqual(500, self.sessions.read(THREAD)["history"][0]["children"][0]["durationMs"])

    def test_turn_token_snapshots_and_legacy_deltas(self):
        self.append(tokens(100) + event("task_started", turn_id=TURN) + tokens(100) + tokens(130))
        self.assertEqual(30, self.sessions.read(THREAD)["history"][0]["tokens"]["input_tokens"])
        self.append(event("task_complete", turn_id=TURN, duration_ms=2000))
        self.append(event("task_started", turn_id=OTHER))
        counted = {"input_tokens": 40, "output_tokens": 10, "cached_input_tokens": 20}
        for _ in range(2):
            self.append(record("token_usage_record", thread_id=THREAD, turn_id=OTHER, turn_token_usage=counted))
        self.append(tokens(200))
        updated = self.sessions.read(THREAD)
        active = next(row for row in updated["history"] if row["status"] == "running")
        self.assertEqual(50, active["tokens"]["total_tokens"])
        self.assertEqual(20, active["tokens"]["cached_input_tokens"])

    def test_timings_separate_elapsed_local_tools_and_model_estimate(self):
        self.append(event("task_started", turn_id=TURN, at="2026-12-08T13:10:00Z"))
        start = int(datetime.fromisoformat("2026-12-08T13:10:00+00:00").timestamp() * 1000)
        for kind, environment, begin, end in [
            ("CommandExecution", None, 100, 500),
            ("McpToolCall", "local", 400, 700),
            ("McpToolCall", "remote", 800, 900),
        ]:
            self.append(event("item_completed", turn_id=TURN, started_at_ms=start + begin,
                              completed_at_ms=start + end, item={"type": kind, "environmentId": environment}))
        self.append(record("token_usage_record", at="2026-12-08T13:10:01Z", turn_id=TURN))
        self.append(event("task_complete", at="2026-12-08T13:10:02Z", turn_id=TURN, duration_ms=2000))
        report = self.sessions.read(THREAD)
        for scope in (report, report["history"][0]):
            self.assertEqual(2000, scope["durationMs"])
            self.assertEqual(600, scope["toolsMs"])
            self.assertEqual(300, scope["inferenceEstimateMs"])

    def test_quota_delta_requires_samples_with_same_reset(self):
        for at, percent, reset in [("00", 10, 10000), ("01", 13, 10000)]:
            self.append(event("token_count", at=f"2026-12-08T13:10:{at}Z", rate_limits={
                "limit_id": "codex", "primary": {"window_minutes": 300, "used_percent": percent, "resets_at": reset},
            }))
        self.assertEqual(3, self.sessions.read(THREAD)["limits"][0]["accountDeltaPoints"])
        self.append(event("token_count", at="2026-12-08T13:10:02Z", rate_limits={
            "limit_id": "codex", "primary": {"window_minutes": 300, "used_percent": 1, "resets_at": 20000},
        }))
        self.assertIsNone(self.sessions.read(THREAD)["limits"][0]["accountDeltaPoints"])

    def test_archived_prefix_and_indexed_continuation_form_one_history(self):
        previous = self.path
        kept = previous.read_text() + event("task_complete", turn_id=TURN, duration_ms=1000)
        previous.write_text(kept + event("turn_aborted", turn_id=AGENT, duration_ms=9999), encoding="utf-8")
        current = self.directory / f"rollout-continuation-{THREAD}_{NESTED_AGENT}.jsonl"
        header = json.loads(record("session_meta", id=THREAD, history_base={
            "thread_id": THREAD, "end_ordinal_exclusive": 2, "end_byte_offset": len(kept.encode("utf-8")),
        }))
        header["ordinal"] = 2
        current.write_text(json.dumps(header) + "\n"
                           + event("task_complete", turn_id=OTHER, duration_ms=2000), encoding="utf-8")
        with sqlite3.connect(self.root / "state_5.sqlite") as db:
            db.execute("CREATE TABLE thread_spawn_edges (parent_thread_id, child_thread_id)")
            db.execute("CREATE TABLE threads (id, rollout_path)")
            db.execute("INSERT INTO threads VALUES (?, ?)", (THREAD, str(current)))
        report = self.sessions.read(THREAD)
        self.assertEqual(2, report["turnCount"])
        self.assertEqual(3000, report["durationMs"])
        self.assertFalse(report["partial"])
