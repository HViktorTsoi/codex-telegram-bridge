"""Read the model and reasoning effort recorded for an exact Codex turn."""
import asyncio
from collections import OrderedDict
import json
from pathlib import Path
import re
import stat
import time

from legacy_questions import _rollout_roots
from message_format import plain_chunks


MAX_HEADER_BYTES = 256 * 1024
MAX_TAIL_BYTES = 4 * 1024 * 1024
MAX_BATCH_TURNS = 8
MAX_CACHED_TURNS = 32
RETRY_SECONDS = 15


def status_model_label(settings):
    model, effort = settings
    match = re.fullmatch(r'gpt-(\d+(?:\.\d+)*)(?:-([a-z]+))?(?:-\d{4}-\d{2}-\d{2})?', model)
    short = (match[2] or 'gpt') + match[1] if match else model
    return next(plain_chunks(f"{short} {effort or '默认'}", 50))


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


def read_turn_models(path, thread_id, turn_ids, *, roots=None):
    """Read only verified model labels from a bounded tail of a local rollout."""
    if not isinstance(path, str) or not Path(path).is_absolute() or not turn_ids:
        return {}
    try:
        source = Path(path).resolve(strict=True)
        allowed = _rollout_roots() if roots is None else roots
        if (source.suffix != '.jsonl'
                or not any(source.is_relative_to(Path(root).resolve()) for root in allowed)
                or not stat.S_ISREG(source.stat().st_mode)):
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
    return found


class StatusTurnModels:
    def __init__(self, thread_id):
        self.thread_id = thread_id
        self.path = None
        self.session = None
        self._turns = OrderedDict()
        self._retry_at = {}

    def get(self, turn_id):
        return self.session if turn_id is None else self._turns.get(turn_id)

    def observe(self, result):
        """Reuse an existing native reply for rollout path and pending-turn defaults."""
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

    async def refresh(self, turns):
        path = self.path
        if path is None:
            return
        now = time.monotonic()
        self._retry_at = {key: retry for key, retry in self._retry_at.items() if retry > now}
        requested = []
        for turn in turns:
            turn_id = turn['id']
            # A turn that finished since an unsuccessful active read gets one immediate retry.
            key = (turn_id, turn.get('status'))
            if turn_id in self._turns or key in self._retry_at:
                continue
            self._retry_at[key] = now + RETRY_SECONDS
            requested.append(turn_id)
            if len(requested) == MAX_BATCH_TURNS:
                break
        if not requested:
            return
        found = await asyncio.to_thread(read_turn_models, path, self.thread_id, requested)
        if self.path != path:
            return
        for turn_id, settings in found.items():
            self._turns[turn_id] = settings
            self._turns.move_to_end(turn_id)
        while len(self._turns) > MAX_CACHED_TURNS:
            self._turns.popitem(last=False)
