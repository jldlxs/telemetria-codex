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
TOKEN_FIELDS = ("input_tokens", "output_tokens", "cached_input_tokens", "reasoning_output_tokens", "total_tokens")
LOCAL_ITEMS = {"CommandExecution", "FileChange"}
TOOL_ITEMS = LOCAL_ITEMS | {"McpToolCall", "DynamicToolCall", "WebSearch", "ImageView", "CollabAgentToolCall", "Extension"}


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
    except (ValueError, OverflowError, OSError):
        return None


def timestamp_ms(value):
    return round(datetime.fromisoformat(value).timestamp() * 1000) if value else None


def token_snapshot(value):
    usage = mapping(value)
    snapshot = {key: nonnegative_integer(usage.get(key)) for key in TOKEN_FIELDS}
    if snapshot["total_tokens"] is None:
        input_tokens, output_tokens = snapshot["input_tokens"], snapshot["output_tokens"]
        if input_tokens is not None and output_tokens is not None:
            snapshot["total_tokens"] = input_tokens + output_tokens
    return snapshot if any(count is not None for count in snapshot.values()) else None


def merge_ranges(ranges):
    merged = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def ranges_duration(ranges):
    return sum(end - start for start, end in merge_ranges(ranges))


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
        self.agent_turn_links = {}
        self.signature = None
        self.turns = {}
        self.active = None
        self.tokens = None
        self.windows = {}
        self.model = None
        self.partial = False
        self.has_recorded_thread_totals = False
        self.legacy_tokens = {}
        self.legacy_usage = {}
        self.turn_projection = None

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
            if kind == "event_msg" and payload.get("type") == "token_count":
                self.update_legacy_tokens(None, mapping(payload.get("info")).get("total_token_usage"), inherited=True)
            return
        event_thread = thread_id(payload.get("thread_id"))
        if self.parent and event_thread and event_thread != self.identity:
            return
        tid = thread_id(payload.get("turn_id"))
        if kind == "turn_context":
            self.store_turn_context(tid or self.active, payload)
        if kind == "token_usage_record" and tid:
            self.store_turn_usage(tid, payload, timestamp(record.get("timestamp")))
        if kind != "event_msg":
            return
        event = payload.get("type")
        if event == "token_count":
            usage = mapping(mapping(payload.get("info")).get("total_token_usage"))
            self.update_legacy_tokens(tid or self.active, usage)
            self.store_limits(payload, timestamp(record.get("timestamp")))
        elif event == "task_started" and tid:
            self.active = tid
            turn = self.turns.setdefault(tid, {})
            attribution = mapping(payload.get("turn_attribution"))
            turn.update({
                "startedAt": timestamp(record.get("timestamp")),
                "status": "running",
            })
            self.store_attribution(turn, payload, attribution)
        elif event in ("task_complete", "turn_aborted") and tid:
            status = "complete"
            if event == "turn_aborted":
                status = "interrupted"
            elif payload.get("error"):
                status = "failed"
            turn = self.turns.setdefault(tid, {})
            end = timestamp(record.get("timestamp"))
            duration = nonnegative_integer(payload.get("duration_ms"))
            if duration is None and turn.get("startedAt") and end:
                duration = max(0, timestamp_ms(end) - timestamp_ms(turn["startedAt"]))
            turn.update({
                "durationMs": duration,
                "firstTokenMs": nonnegative_integer(payload.get("time_to_first_token_ms")),
                "endedAt": end,
                "status": status,
            })
            self.store_attribution(turn, payload)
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
            self.store_attribution(turn, payload)
            if model:
                turn["model"] = model
            if effort:
                turn["reasoningEffort"] = effort

    @staticmethod
    def store_attribution(turn, payload, attribution=None):
        affiliation = attribution or {}
        parent = thread_id(affiliation.get("parent_turn_id"))
        root = thread_id(affiliation.get("root_turn_id") or payload.get("root_turn_id"))
        if parent:
            turn["parentTurnId"] = parent
        if root:
            turn["rootTurnId"] = root

    def store_turn_usage(self, tid, payload, recorded_at):
        turn = self.turns.setdefault(tid, {})
        self.store_attribution(turn, payload)
        thread_usage = token_snapshot(payload.get("thread_token_usage"))
        if thread_usage:
            self.tokens = thread_usage
            self.has_recorded_thread_totals = True
        usage = token_snapshot(payload.get("turn_token_usage"))
        if usage:
            # This value is already accumulated by Codex for this turn.
            turn["tokens"] = usage
        if recorded_at:
            turn["lastResponseAt"] = max(turn.get("lastResponseAt", recorded_at), recorded_at)

    def update_legacy_tokens(self, tid, value, inherited=False):
        snapshot = token_snapshot(value)
        if not snapshot:
            return
        usage = self.legacy_usage.setdefault(tid, {}) if tid else None
        for key, count in snapshot.items():
            if count is None:
                continue
            if usage is not None:
                previous = self.legacy_tokens.get(key, 0)
                delta = count - previous if count >= previous else count
                if delta > 0:
                    usage[key] = usage.get(key, 0) + delta
            self.legacy_tokens[key] = count
        if not inherited and not self.has_recorded_thread_totals:
            self.tokens = snapshot

    def store_item(self, tid, payload):
        item = mapping(payload.get("item"))
        kind = item.get("type")
        if tid and kind in TOOL_ITEMS:
            start = nonnegative_integer(payload.get("started_at_ms"))
            end = nonnegative_integer(payload.get("completed_at_ms"))
            if start is not None and end is not None and end >= start:
                environment = item.get("environmentId") or item.get("environment_id") or payload.get("environment_id")
                local = (kind in LOCAL_ITEMS and environment in (None, "local")) or (
                    kind == "McpToolCall" and environment == "local"
                )
                identifier = item.get("id")
                key = identifier if isinstance(identifier, str) else (kind, start, end)
                self.turns.setdefault(tid, {}).setdefault("tools", {})[key] = (start, end, local)
        if kind == "SubAgentActivity":
            agent = thread_id(item.get("agent_thread_id"))
            if agent:
                self.agent_refs.add(agent)
                item_id = item.get("id")
                prefix = "subagent-completed-"
                if tid and item.get("kind") == "completed" and isinstance(item_id, str) and item_id.startswith(prefix):
                    child_turn = thread_id(item_id[len(prefix):])
                    if child_turn:
                        self.agent_turn_links[(agent, child_turn)] = tid
        elif kind == "CollabAgentToolCall" and item.get("tool") in ("spawn", "spawn_agent"):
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
            minutes = nonnegative_integer(window.get("window_minutes"))
            resets_at = nonnegative_integer(window.get("resets_at"))
            previous = self.windows.get(bucket, {})
            comparable = (minutes and resets_at and observed_at and previous.get("observedAt")
                          and minutes == previous.get("minutes") and resets_at == previous.get("resetsAt")
                          and percent >= previous["usedPercent"])
            baseline = previous["baselinePercent"] if comparable else percent
            since = previous["baselineAt"] if comparable else observed_at
            self.windows[bucket] = {
                "minutes": minutes,
                "usedPercent": percent,
                "resetsAt": resets_at,
                "observedAt": observed_at,
                "baselinePercent": baseline,
                "baselineAt": since,
                "accountDeltaPoints": round(percent - baseline, 4) if comparable and observed_at > since else None,
            }

    def read(self, stream, size):
        self.turn_projection = None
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
        if self.turn_projection is not None:
            return self.turn_projection
        visible = {}
        for tid, turn in self.turns.items():
            if "status" not in turn:
                continue
            row = {key: value for key, value in turn.items() if key not in ("tools", "lastResponseAt")}
            usage = turn.get("tokens") or self.legacy_usage.get(tid)
            if usage:
                row["tokens"] = token_snapshot(usage)
            intervals = list(turn.get("tools", {}).values())
            local = [(start, end) for start, end, is_local in intervals if is_local]
            row["toolsMs"] = ranges_duration(local) if local else None
            start = timestamp_ms(turn.get("startedAt"))
            stop = timestamp_ms(turn.get("lastResponseAt"))
            if start is not None and stop is not None and stop >= start:
                excluded = [(max(start, left), min(stop, right)) for left, right, _ in intervals
                            if left < stop and right > start]
                row["inferenceEstimateMs"] = stop - start - ranges_duration(excluded)
            visible[tid] = row
        self.turn_projection = visible
        return visible

    def summary(self):
        visible = list(self.visible_turns().values())
        ended = [turn for turn in visible if turn["status"] != "running"]
        timed = [turn["durationMs"] for turn in ended if turn["durationMs"] is not None]
        local = [(start, end) for turn in self.turns.values()
                 for start, end, is_local in turn.get("tools", {}).values() if is_local]
        estimates = [turn["inferenceEstimateMs"] for turn in visible if "inferenceEstimateMs" in turn]
        local_ms = ranges_duration(local) if local else None
        return {
            "status": "ok",
            "threadId": self.identity,
            "tokens": self.tokens,
            "model": self.model,
            "durationMs": sum(timed) if timed else None,
            "commandsMs": local_ms,
            "toolsMs": local_ms,
            "inferenceEstimateMs": sum(estimates) if estimates else None,
            "inferenceEstimatedTurns": len(estimates),
            "activeStartedAt": self.turns.get(self.active, {}).get("startedAt"),
            "firstTokenMs": next((turn["firstTokenMs"] for turn in reversed(ended)
                                  if turn["firstTokenMs"] is not None), None),
            "finishedTurns": len(ended),
            "timedTurns": len(timed),
            "turns": [public_turn(row) for row in ended[-TURN_PAGE_SIZE:]],
            "limits": [{key: value for key, value in window.items() if key != "baselinePercent"}
                       for window in self.windows.values()],
            "active": self.active is not None,
            "partial": self.partial,
        }


def public_turn(turn):
    return {key: value for key, value in turn.items() if key not in ("parentTurnId", "rootTurnId")}


def group_turns(rows, links):
    parents = {}
    for tid, (owner, turn) in rows.items():
        if not turn["agent"]:
            continue
        for candidate in (turn.get("parentTurnId"), links.get((owner, tid)), turn.get("rootTurnId")):
            if candidate in rows and candidate != tid:
                parents[tid] = candidate
                break
    by_id = {tid: public_turn(turn) for tid, (_, turn) in rows.items()}
    roots = []
    ordered = sorted(rows, key=lambda tid: rows[tid][1].get("startedAt") or rows[tid][1].get("endedAt") or "")
    for tid in ordered:
        row = by_id[tid]
        parent = parents.get(tid)
        ancestors = {tid}
        cursor = parent
        while cursor and cursor not in ancestors:
            ancestors.add(cursor)
            cursor = parents.get(cursor)
        if parent and not cursor:
            by_id[parent].setdefault("children", []).append(row)
        else:
            if row["agent"]:
                row["unlinked"] = True
            roots.append(row)
    return list(reversed(roots))


class Sessions:
    def __init__(self, root=None):
        self.root = Path(root or os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()
        self.cache = OrderedDict()

    def indexed_family(self, tid):
        # Query only lineage and rollout locations; the state database also stores private text.
        children = defaultdict(dict)
        selected = None
        databases = sorted(
            (path for path in self.root.glob("state_*.sqlite")
             if re.fullmatch(r"state_[0-9]+\.sqlite", path.name) and not path.is_symlink()),
            key=lambda path: int(path.stem[6:]), reverse=True,
        )
        for path in databases:
            try:
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
                    selected = db.execute("SELECT rollout_path FROM threads WHERE id = ?", (tid,)).fetchone()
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
        return selected[0] if selected else None, children

    def files_for(self, tid, physical=False):
        suffix = re.compile(rf"-{tid}(?:_[0-9a-f-]{{36}})?\.jsonl$")
        for folder in ("sessions", "archived_sessions"):
            base = self.root / folder
            if base.is_symlink():
                continue
            for directory, _, names in os.walk(base):
                for name in names:
                    name_key = name.lower()
                    if physical:
                        matches = name_key.endswith((f"-{tid}.jsonl", f"_{tid}.jsonl"))
                    else:
                        matches = suffix.search(name_key)
                    if matches:
                        yield Path(directory) / name

    def load(self, tid, indexed_file=None):
        indexed_path = Path(indexed_file) if isinstance(indexed_file, str) else None
        if indexed_path and not (indexed_path.suffix == ".jsonl" and any(
            indexed_path.is_relative_to(self.root / folder) for folder in ("sessions", "archived_sessions")
        )):
            indexed_path = None
        previous = self.cache.get(tid)
        if previous:
            path, rollout = previous
            if not indexed_path or indexed_path == path or not indexed_path.is_file():
                status = self.read_file(path, tid, rollout)
                if status == "ok":
                    self.cache.move_to_end(tid)
                    return rollout, status
            del self.cache[tid]
        candidates = sorted(self.files_for(tid), key=lambda path: path.name, reverse=True)
        if indexed_path:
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

    def timeline(self, root, index):
        examined = {root.identity}
        pending = deque([(root.identity, root)])
        rows = {}
        links = {}
        while pending:
            owner, rollout = pending.popleft()
            children = index.get(owner, {})
            if rollout:
                links.update(rollout.agent_turn_links)
                for tid, turn in rollout.visible_turns().items():
                    # Old child rollouts can also contain turns inherited from a parent.
                    agent = None if owner == root.identity else rollout.nickname or owner[-6:]
                    rows.setdefault(tid, (owner, {**turn, "agent": agent}))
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
        return group_turns(rows, links)

    def read(self, tid, turn_offset=0):
        current, index = self.indexed_family(tid)
        rollout, status = self.load(tid, current)
        if not rollout:
            return {"status": status, "threadId": tid}
        summary = rollout.summary()
        history = self.timeline(rollout, index)
        max_offset = ((len(history) - 1) // TURN_PAGE_SIZE) * TURN_PAGE_SIZE if history else 0
        offset = min(turn_offset, max_offset)
        summary.update({
            "history": history[offset:offset + TURN_PAGE_SIZE],
            "turnCount": len(history),
            "turnOffset": offset,
        })
        return summary

    @staticmethod
    def open_rollout(path):
        # Both the rollout and its parent directories must be real paths inside the session roots.
        if path.resolve(strict=True) != path:
            raise OSError("linked rollout path")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        return os.fdopen(fd, "rb")

    def find_history_base(self, ref, tid, upper_ordinal, visited):
        physical = thread_id(ref.get("thread_id"))
        boundary = nonnegative_integer(ref.get("end_byte_offset"))
        ordinal = nonnegative_integer(ref.get("end_ordinal_exclusive"))
        if not physical or not boundary or not ordinal or ordinal > upper_ordinal or boundary > MAX_FILE:
            return None
        for path in self.files_for(physical, physical=True):
            if path in visited:
                continue
            try:
                with self.open_rollout(path) as stream:
                    info = os.fstat(stream.fileno())
                    if not stat.S_ISREG(info.st_mode) or boundary > info.st_size:
                        continue
                    header = mapping(json.loads(stream.readline(MAX_LINE + 1)))
                    meta = mapping(header.get("payload"))
                    first = nonnegative_integer(header.get("ordinal")) or 0
                    offset = stream.tell()
                    if header.get("type") != "session_meta" or not offset <= boundary or first >= ordinal:
                        continue
                    # Forks of other conversations keep their own metrics.
                    if thread_id(meta.get("id") or meta.get("session_id")) != tid:
                        return ()
                    stream.seek(boundary - 1)
                    if stream.read(1) == b"\n":
                        return path, offset, boundary, first, meta
            except (OSError, ValueError, RecursionError):
                continue
        return None

    def read_history_base(self, path, rollout, header):
        ref = mapping(mapping(header.get("payload")).get("history_base"))
        ordinal = nonnegative_integer(header.get("ordinal")) or 0
        visited = {path}
        prefix = []
        while ref:
            base = self.find_history_base(ref, rollout.identity, ordinal, visited)
            if not base:
                if base is None:
                    rollout.partial = True
                break
            previous, offset, boundary, ordinal, meta = base
            visited.add(previous)
            prefix.append((previous, offset, boundary))
            if rollout.own_history_start is None:
                rollout.own_history_start = nonnegative_integer(meta.get("subagent_history_start_ordinal"))
            ref = mapping(meta.get("history_base"))
        for previous, offset, boundary in reversed(prefix):
            try:
                with self.open_rollout(previous) as stream:
                    rollout.offset = offset
                    rollout.line_number = 0
                    rollout.discard_line = False
                    rollout.read(stream, boundary)
                    if rollout.offset != boundary:
                        rollout.partial = True
            except OSError:
                rollout.partial = True

    def read_file(self, path, tid, rollout):
        try:
            with self.open_rollout(path) as stream:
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
                    header = mapping(json.loads(first))
                    rollout.ingest(header)
                    if rollout.identity != tid:
                        return None
                    if info.st_size <= MAX_FILE:
                        self.read_history_base(path, rollout, header)
                    rollout.offset = stream.tell()
                    rollout.line_number = 0
                    rollout.discard_line = False
                if info.st_size > MAX_FILE:
                    return "too_large"
                if source != previous:
                    rollout.read(stream, info.st_size)
                    rollout.signature = source
                return "ok"
        except (OSError, ValueError, RecursionError):
            return None
