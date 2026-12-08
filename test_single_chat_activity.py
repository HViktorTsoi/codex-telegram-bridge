"""Progress updates in the same owner-only Telegram private chat."""
import copy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

from bridge import Bridge, Store


class SingleChatActivityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        (self.path / 'access.json').write_text(json.dumps({'dmPolicy': 'allowlist', 'allowFrom': ['123']}))
        self.config = {'mode': 'single', 'single_chat_menus': True, 'owner_id': '123',
                       'thread_id': 'notes-native', 'socket_path': '/unused',
                       'telegram_state_dir': str(self.path), 'expected_bot_username': 'notes_bot'}
        self.calls, self.messages = [], {}
        self.lose_first_send = False
        self.now = 1000

    def make_bridge(self):
        bridge = Bridge(self.config, self.path)
        self.addCleanup(bridge.store.db.close)
        bridge.bot_id, bridge.username = 456, 'notes_bot'
        bridge.telegram = SimpleNamespace(call=AsyncMock(side_effect=self.telegram_call))
        bridge.single_activity.clock = lambda: self.now
        return bridge

    def telegram_call(self, method, **params):
        self.calls.append((method, copy.deepcopy(params)))
        if method == 'sendMessage':
            message_id = 100 + len(self.messages)
        elif method == 'editMessageText':
            message_id = params['message_id']
            self.assertIn(message_id, self.messages)
        else:
            self.fail(f'Unexpected Telegram call: {method}')
        self.assertEqual(str(params['chat_id']), '123')
        self.assertNotIn('message_thread_id', params)
        result = {**params, 'message_id': message_id, 'date': 1,
                  'chat': {'id': 123, 'type': 'private'}, 'from': {'id': 456}}
        self.messages[message_id] = result
        if method == 'sendMessage' and self.lose_first_send:
            self.lose_first_send = False
            raise ConnectionError('Lost status-message response')
        return copy.deepcopy(result)

    @staticmethod
    def message(update_id, text, *, sender=123, **fields):
        return {'update_id': update_id, 'message': {'message_id': update_id, 'date': 1,
                'chat': {'id': 123, 'type': 'private'}, 'from': {'id': sender}, 'text': text, **fields}}

    def accept(self, bridge, update_id, text='记下这个想法'):
        bridge.ingest_update(self.message(update_id, text))
        with bridge.store.db:
            bridge.store.db.execute('UPDATE inbox SET received_ms=? WHERE id=?', (self.now * 1000, update_id))

    async def test_receipt_precedes_connection_and_same_message_tracks_the_turn(self):
        bridge = self.make_bridge()
        self.accept(bridge, 10)
        self.assertFalse(bridge.ready.is_set())
        await bridge.single_activity.update()
        method, receipt = self.calls[-1]
        self.assertEqual(method, 'sendMessage')
        self.assertTrue(receipt['disable_notification'])
        self.assertIn('已收到', receipt['text'])
        self.assertIn('正在准备', receipt['text'])
        self.assertEqual(bridge.store.pending()['id'], 10)

        bridge.ready.set()
        bridge.store.mark(10, 'running', 'notes-turn')
        bridge.codex.turn_state.started({'id': 'notes-turn', 'startedAt': self.now})
        self.now += 63
        await bridge.single_activity.update()
        method, working = self.calls[-1]
        self.assertEqual(method, 'editMessageText')
        self.assertEqual(working['message_id'], 100)
        self.assertIn('正在工作', working['text'])
        self.assertIn('1m3s', working['text'])
        self.assertNotIn('记下这个想法', working['text'])

        self.now += 1
        await bridge.single_activity.update()
        self.assertEqual(len(self.calls), 2)

        self.now += 6
        bridge.record_item('notes-turn', {'id': 'note-reply', 'type': 'agentMessage', 'text': '已保存笔记'},
                           completed_ms=self.now * 1000)
        bridge.codex.turn_state.finished({'id': 'notes-turn', 'status': 'completed', 'completedAt': self.now})
        bridge.finish_turn({'id': 'notes-turn', 'status': 'completed'})
        await bridge.single_activity.update()
        self.assertEqual([method for method, _ in self.calls], ['sendMessage', 'editMessageText', 'editMessageText'])
        self.assertEqual(self.calls[-1][1]['message_id'], 100)
        self.assertIn('已完成', self.calls[-1][1]['text'])
        self.assertIn('1m10s', self.calls[-1][1]['text'])
        queued = bridge.store.db.execute('SELECT text FROM outbox WHERE message_id IS NULL').fetchall()
        self.assertEqual([row['text'] for row in queued], ['已保存笔记'])
        self.now += 60
        await bridge.single_activity.update()
        self.assertEqual(len(self.calls), 3)

    async def test_working_model_label_is_from_the_exact_connected_turn(self):
        bridge = self.make_bridge()
        self.accept(bridge, 10)
        bridge.ready.set()
        bridge.store.mark(10, 'running', 'tracked-turn')
        bridge.codex.turn_state.started({'id': 'tracked-turn', 'startedAt': self.now})
        bridge.codex.turn_state.started({'id': 'unrelated-turn', 'startedAt': self.now + 1})
        bridge.single_activity.models.refresh = AsyncMock()
        bridge.single_activity.models.get = Mock(side_effect=lambda turn_id: (
            ('gpt-6.2-sol', 'max') if turn_id == 'tracked-turn' else ('gpt-6.2-astra', 'low')))
        await bridge.single_activity.update()
        self.assertEqual(self.calls[-1][1]['text'].splitlines(), ['⏳ 正在工作 0s', 'sol6.2 max'])
        bridge.single_activity.models.get.assert_called_once_with('tracked-turn')

    async def test_existing_done_rows_controls_and_unauthorized_input_do_not_create_status(self):
        legacy = Store(self.path / 'bridge.sqlite')
        old = self.message(10, '旧笔记')
        legacy.accept(old, old['message'])
        legacy.mark(10, 'done', 'old-turn')
        legacy.db.close()
        bridge = self.make_bridge()
        bridge.ready.set()
        for update_id, text in enumerate(('/start', '/status', '/model', '/usage', '/stop'), start=11):
            bridge.ingest_update(self.message(update_id, text))
        bridge.ingest_update(self.message(20, '越权消息', sender=999))
        bridge.ingest_update(self.message(21, '来自话题', message_thread_id=77))
        await bridge.single_activity.update()
        self.assertEqual(self.calls, [])

    async def test_restart_reuses_acknowledged_message_and_never_invents_terminal_state(self):
        bridge = self.make_bridge()
        self.accept(bridge, 10)
        bridge.ready.set()
        bridge.store.mark(10, 'running', 'tracked-turn')
        bridge.codex.turn_state.started({'id': 'tracked-turn', 'startedAt': self.now})
        await bridge.single_activity.update()
        self.assertIn('正在工作', self.calls[-1][1]['text'])

        restarted = self.make_bridge()
        self.now += 60
        await restarted.single_activity.update()
        method, unknown = self.calls[-1]
        self.assertEqual(method, 'editMessageText')
        self.assertEqual(unknown['message_id'], 100)
        self.assertIn('状态待确认', unknown['text'])
        self.assertNotIn('已完成', unknown['text'])

        restarted.ready.set()
        restarted.codex.turn_state.started({'id': 'unrelated-turn', 'startedAt': self.now})
        self.now += 30
        await restarted.single_activity.update()
        self.assertNotIn('已完成', self.calls[-1][1]['text'])
        self.assertEqual(sum(method == 'sendMessage' for method, _ in self.calls), 1)

    async def test_reconciled_exact_terminal_updates_existing_card_after_restart(self):
        bridge = self.make_bridge()
        self.accept(bridge, 10)
        bridge.ready.set()
        bridge.store.mark(10, 'running', 'tracked-turn')
        bridge.codex.turn_state.started({'id': 'tracked-turn', 'startedAt': self.now})
        await bridge.single_activity.update()

        restarted = self.make_bridge()
        restarted.ready.set()
        self.now += 25
        restarted.single_activity.observe_turns([
            {'id': 'unrelated-turn', 'status': 'completed', 'completedAt': self.now},
            {'id': 'tracked-turn', 'status': 'failed', 'completedAt': self.now},
        ])
        restarted.finish_turn({'id': 'tracked-turn', 'status': 'failed'})
        await restarted.single_activity.update()
        self.assertEqual([method for method, _ in self.calls], ['sendMessage', 'editMessageText'])
        self.assertEqual(self.calls[-1][1]['message_id'], 100)
        self.assertIn('执行失败', self.calls[-1][1]['text'])

    async def test_lost_creation_acknowledgement_does_not_send_a_duplicate_after_restart(self):
        bridge = self.make_bridge()
        self.accept(bridge, 10)
        self.lose_first_send = True
        try:
            await bridge.single_activity.update()
        except ConnectionError:
            pass  # In production the worker catches transport failures.
        restarted = self.make_bridge()
        self.now += 60
        await restarted.single_activity.update()
        self.assertEqual([method for method, _ in self.calls], ['sendMessage'])
        self.assertEqual(tuple(self.messages), (100,))
