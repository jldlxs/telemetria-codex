"""Project local Codex metrics and the selected thread's turn history."""

import json
import math
import os
import re
import sqlite3
import stat
from collections import OrderedDict, defaultdict, deque
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE | re.ASCII)
MODEL = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,99}")
AGENT_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,39}")
EFFORTS = frozenset(("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"))
MAX_LINE = 16 * 1024 * 1024
MAX_FILE = 128 * 1024 * 1024
TURN_PAGE_SIZE = 8
TOKEN_FIELDS = ("input_tokens", "output_tokens", "cached_input_tokens", "reasoning_output_tokens")


def mapping(value):
    return value if isinstance(value, dict) else {}


def thread_id(value):
    return value.lower() if isinstance(value, str) and UUID.fullmatch(value) else None


def nonnegative_integer(value):
    return value if type(value) is int and 0 <= value < 2**53 else None


def timestamp(value):
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds")
    except ValueError:
        return None


def merge_ranges(ranges):
    merged = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


class Rollout:
    def __init__(self):
        self.offset = 0
        self.discard_line = False
        self.line_number = 0
        self.identity = None
        self.parent = None
        self.nickname = None
        self.own_history_start = None
        self.agent_refs = set()
        self.signature = None
        self.turns = {}
        self.active = None
        self.tokens = None
        self.windows = {}
        self.model = None
        self.partial = False

    def ingest(self, record):
        payload = mapping(record.get("payload"))
        kind = record.get("type")
        if self.identity is None:
            if kind == "session_meta":
                self.identity = thread_id(payload.get("id") or payload.get("session_id"))
                spawn = mapping(mapping(mapping(payload.get("source")).get("subagent")).get("thread_spawn"))
                self.parent = thread_id(payload.get("parent_thread_id")) or thread_id(spawn.get("parent_thread_id"))
                nickname = payload.get("agent_nickname") or spawn.get("agent_nickname")
                if isinstance(nickname, str) and AGENT_NAME.fullmatch(nickname):
                    self.nickname = nickname
                self.own_history_start = nonnegative_integer(payload.get("subagent_history_start_ordinal"))
            return
        ordinal = nonnegative_integer(record.get("ordinal"))
        if ordinal is None:
            ordinal = self.line_number
        if self.own_history_start is not None and ordinal < self.own_history_start:
            return
        event_thread = thread_id(payload.get("thread_id"))
        if self.parent and event_thread and event_thread != self.identity:
            return
        tid = thread_id(payload.get("turn_id"))
        if kind == "turn_context":
            self.store_turn_context(tid or self.active, payload)
        if kind != "event_msg":
            return
        event = payload.get("type")
        if event == "token_count":
            usage = mapping(mapping(payload.get("info")).get("total_token_usage"))
            snapshot = {key: nonnegative_integer(usage.get(key)) for key in TOKEN_FIELDS}
            if snapshot["input_tokens"] is not None or snapshot["output_tokens"] is not None:
                self.tokens = snapshot
            self.store_limits(payload, timestamp(record.get("timestamp")))
        elif event == "task_started" and tid:
            self.active = tid
            self.turns.setdefault(tid, {}).update({
                "startedAt": timestamp(record.get("timestamp")),
                "status": "running",
            })
        elif event in ("task_complete", "turn_aborted") and tid:
            status = "complete"
            if event == "turn_aborted":
                status = "interrupted"
            elif payload.get("error"):
                status = "failed"
            self.turns.setdefault(tid, {}).update({
                "durationMs": nonnegative_integer(payload.get("duration_ms")),
                "firstTokenMs": nonnegative_integer(payload.get("time_to_first_token_ms")),
                "endedAt": timestamp(record.get("timestamp")),
                "status": status,
            })
            if self.active == tid:
                self.active = None
        elif event == "item_completed":
            self.store_item(tid, payload)
        elif event == "collab_agent_spawn_end":
            agent = thread_id(payload.get("new_agent_id"))
            if agent:
                self.agent_refs.add(agent)

    def store_turn_context(self, tid, payload):
        model = payload.get("model")
        model = model if isinstance(model, str) and MODEL.fullmatch(model) else None
        mode = mapping(mapping(payload.get("collaboration_mode")).get("settings"))
        effort = payload.get("effort") or mode.get("reasoning_effort")
        effort = effort if isinstance(effort, str) and effort in EFFORTS else None
        if model:
            self.model = model
        if tid:
            turn = self.turns.setdefault(tid, {})
            if model:
                turn["model"] = model
            if effort:
                turn["reasoningEffort"] = effort

    def store_item(self, tid, payload):
        item = mapping(payload.get("item"))
        if item.get("type") == "CommandExecution":
            start = nonnegative_integer(payload.get("started_at_ms"))
            end = nonnegative_integer(payload.get("completed_at_ms"))
            if tid and start is not None and end is not None and end >= start:
                self.turns.setdefault(tid, {}).setdefault("commands", []).append((start, end))
        elif item.get("type") == "SubAgentActivity":
            agent = thread_id(item.get("agent_thread_id"))
            if agent:
                self.agent_refs.add(agent)
        elif item.get("type") == "CollabAgentToolCall" and item.get("tool") in ("spawn", "spawn_agent"):
            receivers = item.get("receiver_thread_ids")
            if isinstance(receivers, list):
                self.agent_refs.update(agent for value in receivers if (agent := thread_id(value)))

    def store_limits(self, payload, observed_at):
        limits = mapping(payload.get("rate_limits"))
        # The Codex bucket is the default when older rollouts omit limit_id.
        if limits.get("limit_id") not in (None, "codex"):
            return
        for bucket in ("primary", "secondary"):
            window = mapping(limits.get(bucket))
            percent = window.get("used_percent")
            if type(percent) not in (int, float) or not 0 <= percent <= 100 or not math.isfinite(percent):
                continue
            self.windows[bucket] = {
                "minutes": nonnegative_integer(window.get("window_minutes")),
                "usedPercent": percent,
                "resetsAt": nonnegative_integer(window.get("resets_at")),
                "observedAt": observed_at,
            }

    def read(self, stream, size):
        stream.seek(self.offset)
        while stream.tell() < size:
            start = stream.tell()
            line = stream.readline(min(size - start, MAX_LINE + 1))
            if not line:
                break
            if not line.endswith(b"\n"):
                if len(line) > MAX_LINE or self.discard_line:
                    self.discard_line = True
                    self.partial = True
                    self.offset = stream.tell()
                    continue
                # An append can leave a partial record across refreshes.
                break
            self.offset = stream.tell()
            self.line_number += 1
            if self.discard_line or len(line) > MAX_LINE:
                self.discard_line = False
                self.partial = True
                continue
            try:
                self.ingest(mapping(json.loads(line)))
            except (ValueError, RecursionError):
                self.partial = True

    def visible_turns(self):
        return {
            tid: {key: value for key, value in turn.items() if key != "commands"}
            for tid, turn in self.turns.items() if "status" in turn
        }

    def summary(self):
        ended = [turn for turn in self.visible_turns().values() if turn["status"] != "running"]
        timed = [turn["durationMs"] for turn in ended if turn["durationMs"] is not None]
        command_ranges = merge_ranges(pair for turn in self.turns.values() for pair in turn.get("commands", ()))
        return {
            "status": "ok",
            "threadId": self.identity,
            "tokens": self.tokens,
            "model": self.model,
            "durationMs": sum(timed) if timed else None,
            "commandsMs": sum(end - start for start, end in command_ranges) if command_ranges else None,
            "firstTokenMs": next((turn["firstTokenMs"] for turn in reversed(ended)
                                  if turn["firstTokenMs"] is not None), None),
            "finishedTurns": len(ended),
            "timedTurns": len(timed),
            "turns": ended[-TURN_PAGE_SIZE:],
            "limits": list(self.windows.values()),
            "active": self.active is not None,
            "partial": self.partial,
        }


class Sessions:
    def __init__(self, root=None):
        self.root = Path(root or os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()
        self.cache = OrderedDict()

    def indexed_agents(self, tid):
        # Query only lineage and rollout locations; the state database also stores private text.
        children = defaultdict(dict)
        databases = sorted(
            (path for path in self.root.glob("state_*.sqlite")
             if re.fullmatch(r"state_[0-9]+\.sqlite", path.name) and not path.is_symlink()),
            key=lambda path: int(path.stem[6:]), reverse=True,
        )
        for path in databases:
            try:
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
                    rows = db.execute("""
                        WITH RECURSIVE family(id) AS (
                            VALUES (?)
                            UNION
                            SELECT edge.child_thread_id
                            FROM thread_spawn_edges AS edge JOIN family ON edge.parent_thread_id = family.id
                        )
                        SELECT edge.parent_thread_id, edge.child_thread_id, threads.rollout_path
                        FROM thread_spawn_edges AS edge JOIN family ON edge.parent_thread_id = family.id
                        LEFT JOIN threads ON threads.id = edge.child_thread_id
                    """, (tid,)).fetchall()
            except sqlite3.Error:
                continue
            for parent, child, file in rows:
                if thread_id(parent) and thread_id(child):
                    children[thread_id(parent)][thread_id(child)] = file
            break
        return children

    def files_for(self, tid):
        for folder in ("sessions", "archived_sessions"):
            base = self.root / folder
            if base.is_symlink():
                continue
            for directory, _, names in os.walk(base):
                for name in names:
                    if name.lower().endswith(f"-{tid}.jsonl"):
                        yield Path(directory) / name

    def load(self, tid, indexed_file=None):
        previous = self.cache.get(tid)
        if previous:
            path, rollout = previous
            status = self.read_file(path, tid, rollout)
            if status == "ok":
                self.cache.move_to_end(tid)
                return rollout, status
            del self.cache[tid]
        candidates = self.files_for(tid)
        indexed_path = Path(indexed_file) if isinstance(indexed_file, str) else None
        if indexed_path and indexed_path.suffix == ".jsonl" and any(
            indexed_path.is_relative_to(self.root / folder) for folder in ("sessions", "archived_sessions")
        ):
            candidates = self.prefer_path(indexed_path, candidates)
        saw_large = False
        for path in candidates:
            rollout = Rollout()
            status = self.read_file(path, tid, rollout)
            if status is None:
                continue
            if status == "too_large":
                saw_large = True
                continue
            self.cache[tid] = (path, rollout)
            if len(self.cache) > 32:
                self.cache.popitem(last=False)
            return rollout, status
        return None, "too_large" if saw_large else "not_found"

    @staticmethod
    def prefer_path(path, candidates):
        yield path
        yield from (candidate for candidate in candidates if candidate != path)

    def timeline(self, root):
        index = self.indexed_agents(root.identity)
        examined = {root.identity}
        seen_turns = set()
        pending = deque([(root.identity, root)])
        rows = []
        while pending:
            owner, rollout = pending.popleft()
            children = index.get(owner, {})
            if rollout:
                for tid, turn in rollout.visible_turns().items():
                    # Old child rollouts can also contain turns inherited from a parent.
                    if tid in seen_turns:
                        continue
                    seen_turns.add(tid)
                    agent = None if owner == root.identity else rollout.nickname or owner[-6:]
                    rows.append({**turn, "agent": agent})
            references = rollout.agent_refs if rollout else set()
            for child in sorted(set(children) | references):
                if child in examined:
                    continue
                agent, _ = self.load(child, children.get(child))
                if agent and agent.parent != owner and (agent.parent is not None or child not in children):
                    continue
                if agent or child in children:
                    examined.add(child)
                    pending.append((child, agent))
        rows.sort(key=lambda turn: turn.get("startedAt") or turn.get("endedAt") or "", reverse=True)
        return rows

    def read(self, tid, turn_offset=0):
        rollout, status = self.load(tid)
        if not rollout:
            return {"status": status, "threadId": tid}
        summary = rollout.summary()
        history = self.timeline(rollout)
        max_offset = ((len(history) - 1) // TURN_PAGE_SIZE) * TURN_PAGE_SIZE if history else 0
        offset = min(turn_offset, max_offset)
        summary.update({
            "history": history[offset:offset + TURN_PAGE_SIZE],
            "turnCount": len(history),
            "turnOffset": offset,
        })
        return summary

    @staticmethod
    def read_file(path, tid, rollout):
        try:
            # No arbitrary path input. Do not follow symlinks at the rollout file.
            if path.resolve(strict=True) != path:
                return None
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode):
                    return None
                source = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
                previous = rollout.signature
                if previous and (source[:2] != previous[:2] or info.st_size < previous[2]
                                 or (info.st_size == previous[2] and source[3] != previous[3])):
                    return None
                if not previous:
                    # Bind the file to its metadata identity before reading its body.
                    first = stream.readline(MAX_LINE + 1)
                    if not first.endswith(b"\n") or len(first) > MAX_LINE:
                        return None
                    rollout.ingest(mapping(json.loads(first)))
                    if rollout.identity != tid:
                        return None
                    rollout.offset = stream.tell()
                if info.st_size > MAX_FILE:
                    return "too_large"
                if source != previous:
                    rollout.read(stream, info.st_size)
                    rollout.signature = source
                return "ok"
        except (OSError, ValueError, RecursionError):
            return None
