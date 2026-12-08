"""Stop controls frozen to one status message and one native task."""
import asyncio
import json
import logging

from bridge import RpcError, TelegramError

LOG = logging.getLogger('codex_telegram_activity')
PREFIX = 'single-stop:'


class SingleChatStop:
    def __init__(self, activity):
        self.activity, self.bridge, self.store = activity, activity.bridge, activity.store
        self.store.db.execute('''CREATE TABLE IF NOT EXISTS single_stop_jobs (
            id INTEGER PRIMARY KEY, callback TEXT, state TEXT DEFAULT 'pending')''')
        self.wake = asyncio.Event()

    def authorized(self, callback):
        origin = callback.get('message') or {}
        chat = origin.get('chat') or {}
        return (self.bridge.bot_id is not None and self.bridge.owner_allowed()
                and isinstance(callback.get('id'), str) and bool(callback['id'])
                and str(callback.get('from', {}).get('id')) == self.bridge.owner
                and not callback.get('from', {}).get('is_bot', False)
                and chat.get('type') == 'private' and str(chat.get('id')) == self.bridge.owner
                and not origin.get('message_thread_id') and not origin.get('is_topic_message')
                and origin.get('from', {}).get('id') == self.bridge.bot_id
                and type(origin.get('date')) is int and origin['date'] > 0
                and type(origin.get('message_id')) is int
                and origin['message_id'] > 0)

    def ingest(self, update):
        callback = update.get('callback_query') or {}
        if not str(callback.get('data', '')).startswith(PREFIX):
            return False
        with self.store.db:
            if self.authorized(callback):
                self.store.db.execute('INSERT OR IGNORE INTO single_stop_jobs(id,callback) VALUES(?,?)',
                                      (update['update_id'], json.dumps(callback)))
            self.store.db.execute("UPDATE kv SET value=? WHERE key='offset'",
                                  (str(max(self.store.offset(), update['update_id'] + 1)),))
        self.wake.set()
        return True

    def resolve(self, callback, action):
        if not self.authorized(callback):
            return None
        state = self.activity.load()
        token = state.get('stop_token')
        if (not token or state.get('closed') or state.get('terminal_phase')
                or state.get('bot_id') != self.bridge.bot_id
                or state.get('message_id') != callback['message']['message_id']
                or callback['data'] != f'{PREFIX}{action}:{token}'):
            return None
        return self.store.db.execute('SELECT * FROM inbox WHERE id=? AND chat_id=?',
                                     (state['source_id'], self.bridge.owner)).fetchone()

    def request_key(self, turn_id):
        return f"{self.activity.key}:stop:{self.bridge.bot_id}:{turn_id}"

    def button(self, state, source, phase):
        token = state['stop_token']
        if phase == 'preparing' and source['state'] == 'pending' and not source['turn_id']:
            return {'text': '⏹ 取消待处理', 'callback_data': f'{PREFIX}cancel:{token}'}
        if phase == 'inProgress' and not self.store.get(self.request_key(source['turn_id'])):
            return {'text': '⏹ 停止当前任务', 'callback_data': f'{PREFIX}stop:{token}'}
        return None

    def cancel(self, callback):
        source = self.resolve(callback, 'cancel')
        if source is None or source['state'] != 'pending' or source['turn_id']:
            return '这条消息已离开待处理队列。'
        with self.store.db:
            for part in self.store.batch(source):
                self.store.db.execute("UPDATE inbox SET state='cancelled' "
                                      "WHERE id=? AND chat_id=? AND state='pending' AND turn_id IS NULL",
                                      (part['id'], self.bridge.owner))
        self.activity.wake.set()
        return '已取消这条待处理消息。'

    async def interrupt(self, callback):
        source = self.resolve(callback, 'stop')
        if source is None or source['state'] != 'running' or not self.bridge.ready.is_set():
            return '这条任务已不在运行。'
        turn_id = source['turn_id']
        request = self.request_key(turn_id)
        if self.store.get(request):
            return '这条任务的停止请求已处理。'
        try:
            turns = await asyncio.wait_for(self.bridge.codex.turns(limit=1), 6)
        except (ConnectionError, RpcError, asyncio.TimeoutError, OSError):
            return '暂时无法核对任务状态，请稍后再点。'
        current = self.resolve(callback, 'stop')
        if (current is None or current['turn_id'] != turn_id or current['state'] != 'running'
                or not self.bridge.ready.is_set() or not turns or turns[0].get('id') != turn_id
                or turns[0].get('status') != 'inProgress'):
            return '这条任务已不在运行。'
        self.store.set(request, 'sending')
        self.activity.wake.set()
        try:
            await asyncio.wait_for(self.bridge.codex.call('turn/interrupt',
                                   {'threadId': self.bridge.thread_id, 'turnId': turn_id}), 6)
        except RpcError:
            with self.store.db:
                self.store.db.execute('DELETE FROM kv WHERE key=?', (request,))
            self.activity.wake.set()
            return 'Codex 未接受停止请求，请稍后再试。'
        except (ConnectionError, asyncio.TimeoutError, OSError):
            self.store.set(request, 'uncertain')
            return '停止请求待确认，请查看当前任务状态。'
        self.store.set(request, 'requested')
        return '已请求停止这条任务。'

    async def handle_one(self):
        row = self.store.db.execute("SELECT * FROM single_stop_jobs WHERE state='pending' ORDER BY id LIMIT 1").fetchone()
        if row is None:
            return False
        with self.store.db:
            self.store.db.execute("UPDATE single_stop_jobs SET state='processing' WHERE id=?", (row['id'],))
        callback = json.loads(row['callback'])
        if self.authorized(callback):
            try:
                text = (self.cancel(callback) if callback['data'].startswith(PREFIX + 'cancel:')
                        else await self.interrupt(callback))
                if self.authorized(callback):
                    await self.bridge.telegram.call('answerCallbackQuery', callback_query_id=callback['id'], text=text)
            except (TelegramError, ConnectionError, asyncio.TimeoutError, OSError) as error:
                LOG.warning('Single-chat stop callback unavailable (%s)', type(error).__name__)
        with self.store.db:
            self.store.db.execute("DELETE FROM single_stop_jobs WHERE id=?", (row['id'],))
        return True

    def recover(self):
        # A processing job may already have sent a native interrupt.
        with self.store.db:
            self.store.db.execute("DELETE FROM single_stop_jobs WHERE state='processing'")

    async def loop(self):
        while True:
            self.wake.clear()
            if await self.handle_one():
                continue
            await self.wake.wait()
