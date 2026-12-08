"""Read only the numeric telemetry and identifiers needed for the selected thread."""

import json
import math
import os
import re
import stat
from collections import OrderedDict
from datetime import datetime
from pathlib import Path

UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE | re.ASCII)
MODEL = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,99}")
MAX_LINE = 16 * 1024 * 1024
MAX_FILE = 128 * 1024 * 1024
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
        return datetime.fromisoformat(value.replace("Z", "+00:00")).isoformat()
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
        self.identity = None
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
            return
        if kind == "turn_context":
            model = payload.get("model")
            if isinstance(model, str) and MODEL.fullmatch(model):
                self.model = model
        if kind != "event_msg":
            return
        event = payload.get("type")
        tid = thread_id(payload.get("turn_id"))
        if event == "token_count":
            usage = mapping(mapping(payload.get("info")).get("total_token_usage"))
            snapshot = {key: nonnegative_integer(usage.get(key)) for key in TOKEN_FIELDS}
            if snapshot["input_tokens"] is not None or snapshot["output_tokens"] is not None:
                self.tokens = snapshot
            self.store_limits(payload, timestamp(record.get("timestamp")))
        elif event == "task_started" and tid:
            self.active = tid
        elif event in ("task_complete", "turn_aborted") and tid:
            self.turns[tid] = {
                "durationMs": nonnegative_integer(payload.get("duration_ms")),
                "firstTokenMs": nonnegative_integer(payload.get("time_to_first_token_ms")),
                "endedAt": timestamp(record.get("timestamp")),
                "status": "complete" if event == "task_complete" else "interrupted",
                "commands": self.turns.get(tid, {}).get("commands", []),
            }
            if self.active == tid:
                self.active = None
        elif event == "item_completed" and mapping(payload.get("item")).get("type") == "CommandExecution":
            start = nonnegative_integer(payload.get("started_at_ms"))
            end = nonnegative_integer(payload.get("completed_at_ms"))
            if tid and start is not None and end is not None and end >= start:
                self.turns.setdefault(tid, {}).setdefault("commands", []).append((start, end))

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
            if self.discard_line or len(line) > MAX_LINE:
                self.discard_line = False
                self.partial = True
                continue
            try:
                self.ingest(mapping(json.loads(line)))
            except (ValueError, RecursionError):
                self.partial = True

    def summary(self):
        ended = [turn for turn in self.turns.values() if "status" in turn]
        timed = [turn["durationMs"] for turn in ended if turn["durationMs"] is not None]
        command_ranges = merge_ranges(pair for turn in self.turns.values() for pair in turn["commands"])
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
            "turns": [{key: value for key, value in row.items() if key != "commands"} for row in ended[-8:]],
            "limits": list(self.windows.values()),
            "active": self.active is not None,
            "partial": self.partial,
        }


class Sessions:
    def __init__(self, root=None):
        self.root = Path(root or os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()
        self.cache = OrderedDict()

    def files_for(self, tid):
        for folder in ("sessions", "archived_sessions"):
            base = self.root / folder
            if base.is_symlink():
                continue
            for directory, _, names in os.walk(base):
                for name in names:
                    if name.lower().endswith(f"-{tid}.jsonl"):
                        yield Path(directory) / name

    def read(self, tid):
        previous = self.cache.get(tid)
        if previous:
            path, rollout = previous
            result = self.read_file(path, tid, rollout)
            if result is not None:
                self.cache.move_to_end(tid)
                return result
            del self.cache[tid]
        saw_large = False
        for path in self.files_for(tid):
            rollout = Rollout()
            result = self.read_file(path, tid, rollout)
            if result is None:
                continue
            if result["status"] == "too_large":
                saw_large = True
                continue
            self.cache[tid] = (path, rollout)
            if len(self.cache) > 8:
                self.cache.popitem(last=False)
            return result
        return {"status": "too_large" if saw_large else "not_found", "threadId": tid}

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
                if info.st_size > MAX_FILE:
                    return {"status": "too_large", "threadId": tid}
                if not previous:
                    # Bind the file to its metadata identity before reading its body.
                    first = stream.readline(MAX_LINE + 1)
                    if not first.endswith(b"\n") or len(first) > MAX_LINE:
                        return None
                    rollout.ingest(mapping(json.loads(first)))
                    if rollout.identity != tid:
                        return None
                    rollout.offset = stream.tell()
                if source != previous:
                    rollout.read(stream, info.st_size)
                    rollout.signature = source
                return rollout.summary()
        except (OSError, ValueError, RecursionError):
            return None
