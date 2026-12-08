"""Quiet, durable progress for Telegram input to a single Codex session."""
import asyncio
import json
import logging
import secrets
import time

from single_chat_stop import SingleChatStop
from status_turn_model import StatusTurnModels, status_model_label
from turn_state import TERMINAL

LOG = logging.getLogger('codex_telegram_activity')
INTERVAL = 15
HEADINGS = {
    'preparing': '📨 已收到，正在准备…',
    'inProgress': '⏳ 正在工作',
    'unknown': '⚠️ 状态待确认',
    'completed': '✅ 已完成',
    'failed': '❌ 执行失败',
    'interrupted': '⏹ 已停止',
}


class SingleChatActivity:
    def __init__(self, bridge, clock=time.time):
        self.bridge, self.store, self.clock = bridge, bridge.store, clock
        self.key = f'single_chat_activity_v1:{bridge.owner}:{bridge.thread_id}'
        self.wake = asyncio.Event()
        self.models = StatusTurnModels(bridge.thread_id)
        self.stop = SingleChatStop(self)
        self.turns = {}
        self.turn_epoch = None
        if self.store.get(self.key) is None:
            self.save(self.baseline())

    def baseline(self):
        last = self.store.db.execute(
            'SELECT received_ms,id FROM inbox WHERE chat_id=? ORDER BY received_ms DESC,id DESC LIMIT 1',
            (self.bridge.owner,)).fetchone()
        return {'cursor': list(last) if last else [0, 0]}

    def load(self):
        return json.loads(self.store.get(self.key))

    def save(self, state):
        self.store.set(self.key, json.dumps(state, ensure_ascii=False))

    def observe_turns(self, turns):
        self.turns = {turn['id']: turn for turn in turns}
        self.turn_epoch = self.bridge.codex.turn_state.epoch
        self.wake.set()

    def next_source(self, state):
        for row in self.store.db.execute(
                'SELECT * FROM inbox WHERE chat_id=? AND (received_ms,id)>(?,?) ORDER BY received_ms,id',
                (self.bridge.owner, *state['cursor'])):
            state['cursor'] = [row['received_ms'], row['id']]
            if (row['media_group_id'] and row['media_group_id'] == state.get('media_group_id')
                    and row['state'] in ('cancelled', 'failed')):
                continue
            text = row['text'].strip()
            payload = row['message_json'] not in (None, '{}')
            if (payload or (text and not text.startswith('/'))) and (
                    not row['turn_id'] or row['turn_id'] != state.get('turn_id')):
                return row
        return None

    def turn(self, turn_id):
        native = self.bridge.codex.turn_state
        turn = native.terminal.get(turn_id) or native.active.get(turn_id)
        if not turn and native.epoch == self.turn_epoch:
            turn = self.turns.get(turn_id)
        return turn or {}

    def markup(self, state, source=None, phase=None):
        row = []
        files = self.bridge.files_menu.entry_callback(self.bridge)
        if files:
            row.append({'text': '📎 文件', 'callback_data': files})
        stop = self.stop.button(state, source, phase) if source is not None else None
        if stop:
            row.append(stop)
        return {'inline_keyboard': [row] if row else []}

    async def update(self):
        if self.bridge.telegram is None or not self.bridge.owner_allowed():
            return
        state = self.load()
        bot_id = self.bridge.bot_id
        if state.get('bot_id') is not None and state['bot_id'] != bot_id:
            state = self.baseline()
            self.save(state)
        if state.get('closed') or 'source_id' not in state:
            cursor = state['cursor']
            source = self.next_source(state)
            if source is None:
                if cursor != state['cursor']:
                    self.save(state)
                if state.get('closed') and state.get('message_id') and state.get('text'):
                    await self.publish(state, state['text'], self.markup(state), self.clock())
                return
            state = {'cursor': state['cursor'], 'source_id': source['id'], 'bot_id': bot_id,
                     'media_group_id': source['media_group_id'],
                     'started_at': source['received_ms'] / 1000}
        else:
            source = self.store.db.execute('SELECT * FROM inbox WHERE id=?', (state['source_id'],)).fetchone()
        if source is None or source['state'] == 'denied':
            self.save({**state, 'closed': True})
            self.wake.set()
            return

        now = self.clock()
        if not state.get('stop_token'):
            state['stop_token'] = secrets.token_urlsafe(12)
        turn_id = source['turn_id']
        if turn_id:
            state['turn_id'] = turn_id
        turn = self.turn(turn_id) if turn_id else {}
        phase = turn.get('status')
        terminal = False
        if state.get('terminal_phase'):
            phase, terminal = state['terminal_phase'], True
        elif phase in TERMINAL:
            terminal = True
        elif source['state'] in ('done', 'uncertain', 'cancelled', 'failed'):
            phase = {'failed': 'failed', 'cancelled': 'interrupted'}.get(source['state'], 'unknown')
            terminal = True
        elif source['state'] in ('pending', 'dispatching') and not turn_id:
            phase = 'preparing'
        elif not self.bridge.ready.is_set() or phase != 'inProgress':
            phase = 'unknown'

        started = turn.get('startedAt')
        if isinstance(started, (int, float)):
            state['started_at'] = started
        if terminal and not state.get('terminal_phase'):
            ended = turn.get('completedAt')
            state.update(terminal_phase=phase,
                         finished_at=ended if isinstance(ended, (int, float)) else now)
        self.save(state)

        if turn:
            await self.models.refresh([turn])
        model = self.models.get(turn_id) if turn_id else None
        text = HEADINGS[phase]
        if phase != 'preparing':
            elapsed = max(0, int(state.get('finished_at', now) - state['started_at']))
            minutes, seconds = divmod(elapsed, 60)
            hours, minutes = divmod(minutes, 60)
            duration = (f'{hours}h' if hours else '') + (f'{minutes}m' if hours or minutes else '') + f'{seconds}s'
            text += ' ' + duration
        if model:
            text += '\n' + status_model_label(model)
        model_key = list(model) if model else None
        markup = self.markup(state, source, phase)
        if (not terminal and phase == state.get('phase') and model_key == state.get('model')
                and markup == state.get('markup')
                and now - state.get('updated_at', 0) < INTERVAL):
            return
        if state.get('delivery') not in ('sending', 'uncertain', 'failed'):
            await self.publish(state, text, markup, now)
        sent = state.get('text') == text and state.get('markup') == markup
        if terminal and (sent or state.get('delivery') in ('sending', 'uncertain', 'failed')):
            state['closed'] = True
            self.save(state)
            self.wake.set()
        elif sent:
            state['phase'] = phase
            state['model'] = model_key
            self.save(state)

    async def publish(self, state, text, markup, now):
        if ((text == state.get('text') and markup == state.get('markup'))
                or state.get('delivery') == 'failed' or now < state.get('retry_at', 0)
                or not self.bridge.owner_allowed()):
            return
        message_id = state.get('message_id')
        route = {'chat_id': self.bridge.owner}
        if message_id:
            route['message_id'] = message_id
        else:
            route['disable_notification'] = True
            state['delivery'] = 'sending'
            self.save(state)  # A lost creation acknowledgement must not resend.
        telegram = self.bridge.telegram
        try:
            result = await telegram.call('editMessageText' if message_id else 'sendMessage',
                                         **route, text=text, reply_markup=markup)
            if not message_id:
                if not isinstance(result, dict) or not result.get('message_id'):
                    raise ConnectionError('Status creation acknowledgement unavailable')
                state['message_id'] = result['message_id']
        except Exception as error:
            code = getattr(error, 'code', None)
            if not (message_id and code == 400 and 'message is not modified' in str(error).lower()):
                if code == 429 or (message_id and code not in (400, 403, 404)):
                    state.update(delivery='retry', retry_at=now + max(INTERVAL, getattr(error, 'retry_after', 0)))
                else:
                    state['delivery'] = 'failed' if code in (400, 403, 404) else 'uncertain'
                self.save(state)
                LOG.warning('Single-chat status delivery failed (%s)', type(error).__name__)
                return
        state.update(delivery='sent', text=text, markup=markup, updated_at=now, retry_at=0)
        self.save(state)

    async def loop(self):
        while True:
            self.wake.clear()
            try:
                await self.update()
            except Exception as error:
                LOG.warning('Single-chat status refresh failed (%s)', type(error).__name__)
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=INTERVAL)
            except asyncio.TimeoutError:
                pass
