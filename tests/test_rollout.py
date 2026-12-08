import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "telemetria" / "server"))
from main import selection
from rollout import Sessions

THREAD = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
TURN = "33333333-3333-4333-8333-333333333333"


def record(kind, **payload):
    return json.dumps({"timestamp": "2026-12-08T13:10:00Z", "type": kind, "payload": payload}) + "\n"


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
