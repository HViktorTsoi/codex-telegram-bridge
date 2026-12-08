"""The single-chat stop button can only act on the card's own pending or live task."""
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from bridge import Bridge


class SingleChatStopTests(unittest.IsolatedAsyncioTestCase):
    OWNER, BOT, THREAD = 123, 456, 'notes-native'
    CHAT = {'id': OWNER, 'type': 'private'}

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        (self.path / 'access.json').write_text(json.dumps({'dmPolicy': 'allowlist', 'allowFrom': [self.OWNER]}))
        self.messages = {}
        self.bridge = self.make_bridge()

    def make_bridge(self):
        bridge = Bridge({'mode': 'single', 'single_chat_menus': True, 'owner_id': self.OWNER,
                         'thread_id': self.THREAD, 'socket_path': '/unused',
                         'telegram_state_dir': str(self.path), 'expected_bot_username': 'notes_bot'},
                        self.path)
        self.addCleanup(bridge.store.db.close)
        bridge.username, bridge.bot_id = 'notes_bot', self.BOT
        bridge.telegram = SimpleNamespace(call=AsyncMock(side_effect=self.telegram))
        bridge.codex.call = AsyncMock(return_value={})
        bridge.codex.turns = AsyncMock(side_effect=lambda **_: list(bridge.codex.turn_state.active.values())[::-1])
        return bridge

    def telegram(self, method, **params):
        if method == 'answerCallbackQuery':
            return True
        self.assertIn(method, ('sendMessage', 'editMessageText'))
        self.assertEqual(str(params['chat_id']), str(self.OWNER))
        self.assertNotIn('message_thread_id', params)
        message_id = params.get('message_id', 100 + len(self.messages))
        self.messages[message_id] = params
        return {'message_id': message_id, 'chat': self.CHAT, 'from': {'id': self.BOT}}

    def accept(self, update_id, **fields):
        self.bridge.ingest_update({'update_id': update_id, 'message': {
            'message_id': update_id, 'date': 1, 'from': {'id': self.OWNER}, 'chat': self.CHAT,
            'text': '处理这条记录', **fields}})

    async def show_turn(self, update_id, turn_id):
        self.accept(update_id)
        self.activate(self.bridge, update_id, turn_id)
        await self.bridge.single_activity.update()
        return self.bridge.single_activity.load()['message_id']

    @staticmethod
    def activate(bridge, update_id, turn_id):
        bridge.ready.set()
        bridge.store.mark(update_id, 'running', turn_id)
        bridge.codex.turn_state.started({'id': turn_id})

    def buttons(self, message_id):
        return {button['text']: button['callback_data']
                for row in self.messages[message_id]['reply_markup']['inline_keyboard'] for button in row}

    def callback(self, update_id, message_id, data, *, actor=None, bot=None, chat=None):
        return {'update_id': update_id, 'callback_query': {
            'id': f'query-{update_id}', 'data': data, 'from': {'id': self.OWNER if actor is None else actor},
            'message': {'message_id': message_id, 'date': 1, 'from': {'id': self.BOT if bot is None else bot},
                        'chat': self.CHAT if chat is None else chat}}}

    async def press(self, update, bridge=None):
        bridge = bridge or self.bridge
        bridge.ingest_update(update)
        return await bridge.single_activity.stop.handle_one()

    async def test_working_card_interrupts_its_exact_turn_once_and_ends_with_files(self):
        bridge = self.bridge
        message_id = await self.show_turn(10, 'first')
        buttons = self.buttons(message_id)
        self.assertIn('📎 文件', buttons)
        data = buttons['⏹ 停止当前任务']
        self.assertTrue(await self.press(self.callback(11, message_id, data)))
        bridge.codex.call.assert_awaited_once_with('turn/interrupt', {'threadId': self.THREAD, 'turnId': 'first'})
        self.assertTrue(await self.press(self.callback(12, message_id, data)))
        self.assertEqual(bridge.codex.call.await_count, 1)
        ended = {'id': 'first', 'status': 'interrupted'}
        bridge.codex.turn_state.finished(ended)
        bridge.finish_turn(ended)
        await bridge.single_activity.update()
        self.assertIn('已停止', self.messages[message_id]['text'])
        self.assertEqual(set(self.buttons(message_id)), {'📎 文件'})

    async def test_stale_card_and_altered_origin_cannot_interrupt_the_new_turn(self):
        bridge = self.bridge
        first = await self.show_turn(10, 'first')
        old_data = self.buttons(first)['⏹ 停止当前任务']
        ended = {'id': 'first', 'status': 'completed'}
        bridge.codex.turn_state.finished(ended)
        bridge.finish_turn(ended)
        await bridge.single_activity.update()
        current = await self.show_turn(11, 'current')
        current_data = self.buttons(current)['⏹ 停止当前任务']
        self.assertNotEqual(current, first)
        for update in (
            self.callback(12, first, old_data),
            self.callback(13, first, current_data),
            self.callback(14, current, current_data, actor=99),
            self.callback(15, current, current_data, bot=99),
            self.callback(16, current, current_data, chat={'id': 99, 'type': 'private'}),
        ):
            await self.press(update)
        bridge.codex.turns.assert_not_awaited()
        bridge.codex.call.assert_not_awaited()

    async def test_newer_native_turn_rejects_stop_even_before_status_card_refresh(self):
        message_id = await self.show_turn(10, 'first')
        self.bridge.codex.turn_state.started({'id': 'new-from-codex-client'})
        await self.press(self.callback(11, message_id, self.buttons(message_id)['⏹ 停止当前任务']))
        self.bridge.codex.turns.assert_awaited_once_with(limit=1)
        self.bridge.codex.call.assert_not_awaited()

    async def test_turn_finishing_during_native_lookup_is_not_interrupted(self):
        bridge = self.bridge
        message_id = await self.show_turn(10, 'first')

        async def finish_before_returning(**_):
            ended = {'id': 'first', 'status': 'completed'}
            bridge.codex.turn_state.finished(ended)
            bridge.finish_turn(ended)
            return [{'id': 'first', 'status': 'inProgress'}]

        bridge.codex.turns.side_effect = finish_before_returning
        await self.press(self.callback(11, message_id, self.buttons(message_id)['⏹ 停止当前任务']))
        bridge.codex.call.assert_not_awaited()

    async def test_pending_album_cancel_works_before_native_is_ready(self):
        bridge = self.bridge
        self.accept(10, media_group_id='album')
        self.accept(11, media_group_id='album')
        await bridge.single_activity.update()
        message_id = bridge.single_activity.load()['message_id']
        data = self.buttons(message_id)['⏹ 取消待处理']
        self.assertFalse(bridge.ready.is_set())
        self.assertTrue(await self.press(self.callback(12, message_id, data)))
        states = [row['state'] for row in bridge.store.db.execute('SELECT state FROM inbox ORDER BY id')]
        self.assertEqual(states, ['cancelled', 'cancelled'])
        bridge.codex.call.assert_not_awaited()
        bridge.codex.turns.assert_not_awaited()
        await bridge.single_activity.update()
        self.assertIn('已停止', self.messages[message_id]['text'])
        self.assertEqual(set(self.buttons(message_id)), {'📎 文件'})
        await bridge.single_activity.update()
        self.assertEqual(list(self.messages), [message_id])

    async def test_ambiguous_interrupt_is_never_retried_after_restart(self):
        bridge = self.bridge
        message_id = await self.show_turn(10, 'first')
        data = self.buttons(message_id)['⏹ 停止当前任务']
        bridge.codex.call.side_effect = ConnectionError('Socket detached after interrupt was submitted')
        await self.press(self.callback(11, message_id, data))
        bridge.codex.call.assert_awaited_once()
        request = bridge.single_activity.stop.request_key('first')
        self.assertEqual(bridge.store.get(request), 'uncertain')

        restarted = self.make_bridge()
        restarted.ready.set()
        restarted.codex.turn_state.started({'id': 'first'})
        restarted.single_activity.stop.recover()
        await self.press(self.callback(12, message_id, data), restarted)
        restarted.codex.call.assert_not_awaited()

    async def test_existing_completed_card_acquires_files_without_a_new_message(self):
        bridge = self.bridge
        message_id = await self.show_turn(10, 'first')
        ended = {'id': 'first', 'status': 'completed'}
        bridge.codex.turn_state.finished(ended)
        bridge.finish_turn(ended)
        await bridge.single_activity.update()
        state = bridge.single_activity.load()
        self.assertTrue(state['closed'])
        state.pop('markup')
        self.messages[message_id].pop('reply_markup')
        bridge.single_activity.save(state)

        restarted = self.make_bridge()
        await restarted.single_activity.update()
        restarted.telegram.call.assert_awaited_once()
        method, = restarted.telegram.call.await_args.args
        self.assertEqual(method, 'editMessageText')
        self.assertEqual(restarted.telegram.call.await_args.kwargs['message_id'], message_id)
        self.assertEqual(set(self.buttons(message_id)), {'📎 文件'})
