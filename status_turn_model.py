"""Read model, reasoning effort and requested speed for a Codex turn."""
import asyncio
from collections import OrderedDict
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import stat
import time

from legacy_questions import _rollout_roots
from message_format import plain_chunks, utf16_size
from speed_settings import current_speed, speed_label
from turn_state import TERMINAL


MAX_HEADER_BYTES = 256 * 1024
MAX_TAIL_BYTES = 4 * 1024 * 1024
MAX_BATCH_TURNS = 8
MAX_CACHED_TURNS = 32
MAX_FEEDBACK_ROWS = 192
MAX_FEEDBACK_CHARS = 64 * 1024
RETRY_SECONDS = 15
TURN_SPAN = re.compile(
    r'\bturn\{otel\.name="session_task\.turn"\s+thread\.id="?([\w-]+)"?\s+turn\.id="?([\w-]+)"?(?=[\s}])')


def status_model_label(settings):
    model, effort, *speed = settings
    match = re.fullmatch(r'gpt-(\d+(?:\.\d+)*)(?:-([a-z]+))?(?:-\d{4}-\d{2}-\d{2})?', model)
    short = (match[2] or 'gpt') + match[1] if match else model
    suffix = f' · {speed[0]}' if speed and speed[0] else ''
    width = 50 - utf16_size(suffix)
    return next(plain_chunks(f"{short} {effort or '默认'}", width)) + suffix


def _settings(model, effort):
    if all(isinstance(value, str) and value.strip() for value in (model, effort)):
        return model.strip(), effort.strip()
    return None


def _payload(line, record_type):
    try:
        record = json.loads(line)
    except (ValueError, UnicodeError):
        return None
    if isinstance(record, dict) and record.get('type') == record_type:
        payload = record.get('payload')
        if isinstance(payload, dict):
            return payload
    return None


def _known_speed(settings):
    return speed_label(settings) if current_speed(settings) in ('default', 'fast') else None


def _recorded_speeds(home, thread_id, turn_ids):
    """Read only the speed from native feedback tags for the exact turn."""
    path = home / 'logs_2.sqlite'
    if not path.is_file() or path.is_symlink():
        return {}
    decoder = json.JSONDecoder()
    remaining = set(turn_ids)
    found = {}
    try:
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0.05)) as db:
            rows = db.execute(
                'SELECT substr(feedback_log_body,1,?) FROM logs WHERE thread_id=? AND target=? '
                'ORDER BY ts DESC,ts_nanos DESC,id DESC LIMIT ?',
                (MAX_FEEDBACK_CHARS, thread_id, 'feedback_tags', MAX_FEEDBACK_ROWS))
            for (body,) in rows:
                if not isinstance(body, str):
                    continue
                prefix, delimiter, raw = body.partition(' tags_json=')
                span = TURN_SPAN.search(prefix) if delimiter else None
                if span is None or span[1] != thread_id or span[2] not in remaining:
                    continue
                try:
                    tags, _ = decoder.raw_decode(raw.lstrip())
                except ValueError:
                    continue
                if not isinstance(tags, dict) or 'service_tier' not in tags:
                    continue
                tier = tags['service_tier']
                label = _known_speed({'serviceTier': None if tier == 'unset' else tier})
                if label:
                    found[span[2]] = label
                remaining.remove(span[2])
                if not remaining:
                    break
    except (sqlite3.Error, OSError, ValueError):
        pass
    return found


def read_turn_models(path, thread_id, turn_ids, *, roots=None):
    """Read verified settings from one local rollout and its native feedback log."""
    if not isinstance(path, str) or not Path(path).is_absolute() or not turn_ids:
        return {}
    try:
        source = Path(path).resolve(strict=True)
        allowed = (Path(root).resolve() for root in (_rollout_roots() if roots is None else roots))
        rollout_root = next((root for root in allowed if source.is_relative_to(root)), None)
        if source.suffix != '.jsonl' or rollout_root is None or not stat.S_ISREG(source.stat().st_mode):
            return {}
        with source.open('rb') as rollout:
            size = rollout.seek(0, 2)
            rollout.seek(0)
            header = _payload(rollout.readline(MAX_HEADER_BYTES), 'session_meta')
            if not header or header.get('id') != thread_id:
                return {}
            start = max(0, size - MAX_TAIL_BYTES)
            if start:
                rollout.seek(start - 1)
                if rollout.read(1) != b'\n':
                    rollout.readline(size - start)
            else:
                rollout.seek(0)
            tail = rollout.read(max(0, size - rollout.tell()))
    except (OSError, RuntimeError, ValueError):
        return {}

    found = {}
    requested = set(turn_ids)
    for line in reversed(tail.splitlines()):
        if b'"turn_context"' not in line:
            continue
        payload = _payload(line, 'turn_context')
        if payload is None:
            continue
        turn_id = payload.get('turn_id')
        if not isinstance(turn_id, str) or turn_id not in requested:
            continue
        settings = _settings(payload.get('model'), payload.get('effort'))
        if settings is not None:
            found[turn_id] = settings
            requested.remove(turn_id)
            if not requested:
                break
    if found:
        for turn_id, label in _recorded_speeds(rollout_root.parent, thread_id, found).items():
            found[turn_id] += (label,)
    return found


class StatusTurnModels:
    def __init__(self, thread_id):
        self.thread_id = thread_id
        self.path = None
        self.session = None
        self.session_speed = None
        self._turns = OrderedDict()
        self._completed = set()
        self._retry_at = {}

    def get(self, turn_id):
        settings = self.session if turn_id is None else self._turns.get(turn_id)
        if settings and len(settings) == 2 and self.session_speed:
            return (*settings, f'设置 {self.session_speed}')
        return settings

    def observe(self, result):
        """Reuse an existing native reply for rollout path and session settings."""
        thread = result.get('thread') if isinstance(result, dict) else None
        if not isinstance(thread, dict) or thread.get('id') != self.thread_id:
            return
        path = thread.get('path')
        if isinstance(path, str) and path and path != self.path:
            self.path = path
            self._retry_at.clear()
        settings = (_settings(thread.get('model'), thread.get('reasoningEffort'))
                    or _settings(result.get('model'), result.get('reasoningEffort')))
        if settings is not None:
            self.session = settings
        if 'serviceTier' in result or 'serviceTier' in thread:
            self.session_speed = _known_speed(result if 'serviceTier' in result else thread)

    async def refresh(self, turns):
        path = self.path
        if path is None:
            return
        now = time.monotonic()
        self._retry_at = {key: retry for key, retry in self._retry_at.items() if retry > now}
        requested = {}
        for turn in turns:
            turn_id = turn['id']
            status = turn.get('status')
            key = (turn_id, status)
            cached = self._turns.get(turn_id)
            # Retry incomplete metadata and give a terminal turn one fresh read.
            if key in self._retry_at or turn_id in self._completed or (
                    cached and len(cached) > 2 and status not in TERMINAL):
                continue
            self._retry_at[key] = now + RETRY_SECONDS
            requested[turn_id] = status
            if len(requested) == MAX_BATCH_TURNS:
                break
        if not requested:
            return
        found = await asyncio.to_thread(read_turn_models, path, self.thread_id, requested)
        if self.path != path:
            return
        for turn_id, settings in found.items():
            cached = self._turns.get(turn_id)
            if len(settings) == 2 and cached and len(cached) > 2:
                settings += cached[2:]
            if len(settings) > 2 and requested.get(turn_id) in TERMINAL:
                self._completed.add(turn_id)
            self._turns[turn_id] = settings
            self._turns.move_to_end(turn_id)
        while len(self._turns) > MAX_CACHED_TURNS:
            turn_id, _ = self._turns.popitem(last=False)
            self._completed.discard(turn_id)
