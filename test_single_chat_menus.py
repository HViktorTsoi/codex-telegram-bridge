"""Modern controls on the original one-thread Telegram connection."""
import asyncio
import copy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from bridge import Bridge, Store


class SingleChatMenusTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        (self.path / 'access.json').write_text(json.dumps({'dmPolicy': 'allowlist', 'allowFrom': ['123']}))
        self.config = {'mode': 'single', 'single_chat_menus': True, 'owner_id': '123',
                       'thread_id': 'notes-native', 'socket_path': '/unused',
                       'telegram_state_dir': str(self.path), 'expected_bot_username': 'notes_bot'}
        self.settings = {'thread': {'id': 'notes-native', 'name': '云笔记'},
                         'model': 'model-a', 'reasoningEffort': 'low', 'serviceTier': None}
        self.calls, self.messages, self.updates = [], {}, []

    def make_bridge(self, modern=True):
        bridge = Bridge({**self.config, 'single_chat_menus': modern}, self.path)
        self.addCleanup(bridge.store.db.close)
        bridge.bot_id, bridge.username = 456, 'notes_bot'
        bridge.ready.set()
        bridge.telegram = SimpleNamespace(call=AsyncMock(side_effect=self.telegram_call))
        bridge.codex.call = AsyncMock(side_effect=self.native_call)
        bridge.codex.models = AsyncMock(return_value=[
            {'id': model, 'supportedReasoningEfforts': [{'reasoningEffort': 'low'}, {'reasoningEffort': 'high'}],
             'defaultReasoningEffort': 'low'} for model in ('model-a', 'model-b')])
        bridge.codex.settings = AsyncMock(side_effect=lambda: copy.deepcopy(self.settings))
        return bridge

    async def native_call(self, method, params):
        self.assertNotIn('turn/', method)
        self.updates.append((method, params))
        if method == 'thread/settings/update':
            self.assertEqual(params['threadId'], 'notes-native')
            for source, field in [('model', 'model'), ('effort', 'reasoningEffort'), ('serviceTier', 'serviceTier')]:
                if source in params:
                    self.settings[field] = params[source]
            return {}
        if method == 'account/rateLimits/read':
            return {'rateLimits': {'primary': {'usedPercent': 25, 'windowDurationMins': 300}}}
        self.fail(f'Unexpected native request: {method}')

    async def telegram_call(self, method, **params):
        self.calls.append((method, copy.deepcopy(params)))
        if method in ('sendMessage', 'editMessageText'):
            message_id = params.get('message_id') or 100 + len(self.messages)
            previous = self.messages.get(message_id, {})
            result = {**previous, **params, 'message_id': message_id, 'date': 1,
                      'chat': {'id': 123, 'type': 'private'}, 'from': {'id': 456}}
            self.messages[message_id] = result
            return copy.deepcopy(result)
        if method in ('answerCallbackQuery', 'pinChatMessage'):
            return True
        self.fail(f'Unexpected Telegram request: {method}')

    @staticmethod
    def message(update_id, text, *, sender=123, **fields):
        return {'update_id': update_id, 'message': {'message_id': update_id, 'date': 1,
                'chat': {'id': 123, 'type': 'private'}, 'from': {'id': sender}, 'text': text, **fields}}

    @staticmethod
    def callback(update_id, panel, text, *, sender=123, **fields):
        button = next(b for row in panel['reply_markup']['inline_keyboard'] for b in row if b['text'] == text)
        return {'update_id': update_id, 'callback_query': {'id': str(update_id), 'from': {'id': sender},
                'message': {**panel, **fields}, 'data': button['callback_data']}}

    def jobs(self, bridge, table):
        return bridge.store.db.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0]

    async def test_root_poll_uses_modern_callback_menu_with_fixed_native_session(self):
        bridge = self.make_bridge()
        normal_call = bridge.telegram.call.side_effect
        requests = []

        async def poll_once(method, **params):
            if method != 'getUpdates':
                return await normal_call(method, **params)
            requests.append(params)
            if len(requests) == 1:
                return [self.message(11, '/model')]
            raise asyncio.CancelledError

        bridge.telegram.call.side_effect = poll_once
        with self.assertRaises(asyncio.CancelledError):
            await bridge.poll_loop()
        self.assertEqual(set(requests[0]['allowed_updates']), {'message', 'callback_query'})
        self.assertEqual(requests[1]['offset'], 12)
        self.assertEqual(self.jobs(bridge, 'inbox'), 0)
        self.assertTrue(await bridge.settings_menu.handle_one())
        panel = self.messages[100]
        self.assertNotIn('message_thread_id', panel)
        rows = panel['reply_markup']['inline_keyboard']
        self.assertIn('model-b', [button['text'] for row in rows for button in row])
        self.assertEqual(next(button for row in rows for button in row if button['text'] == '模型'),
                         {'text': '模型', 'disabled': {}})
        self.assertEqual(self.updates, [])

        bridge.ingest_update(self.callback(12, panel, 'model-b', sender=999))
        bridge.ingest_update(self.callback(13, panel, 'model-b', message_thread_id=89))
        self.assertFalse(await bridge.settings_menu.handle_one())
        self.assertEqual(self.updates, [])
        bridge.ingest_update(self.callback(14, panel, 'model-b'))
        self.assertTrue(await bridge.settings_menu.handle_one())
        self.assertEqual(self.updates, [('thread/settings/update', {'threadId': 'notes-native',
                                                                    'model': 'model-b', 'effort': 'low'})])
        self.assertIn('当前 model：model-b', self.messages[100]['text'])
        self.assertEqual(self.jobs(bridge, 'inbox'), 0)
        self.assertEqual(bridge.store.get('offset'), '15')

    async def test_format_changes_are_metadata_only_and_command_arguments_still_work(self):
        bridge = self.make_bridge()
        bridge.ingest_update(self.message(30, '/format'))
        self.assertTrue(await bridge.settings_menu.handle_one())
        panel = self.messages[100]
        bridge.ingest_update(self.callback(31, panel, '纯文本'))
        self.assertTrue(await bridge.settings_menu.handle_one())
        self.assertEqual(bridge.store.get('output_format'), 'plain')
        bridge.codex.settings.assert_not_awaited()
        bridge.codex.models.assert_not_awaited()
        self.assertEqual(self.updates, [])

        bridge.ingest_update(self.message(32, '/model model-b'))
        row = bridge.store.pending()
        self.assertIsNotNone(row)
        self.assertEqual(row['text'], '/model model-b')
        await bridge.dispatch_one(row)
        self.assertEqual(self.settings['model'], 'model-b')
        self.assertEqual(self.jobs(bridge, 'settings_jobs'), 2)

    async def test_usage_pins_in_the_direct_chat_without_a_model_turn(self):
        bridge = self.make_bridge()
        bridge.usage.network = SimpleNamespace(poll=lambda: None, label=lambda: '')
        self.assertEqual(bridge.codex.on_account_event, bridge.usage.on_account_event)
        bridge.ingest_update(self.message(40, '/usage'))
        self.assertTrue(await bridge.usage.handle_one())
        self.assertEqual([method for method, _ in self.calls], ['sendMessage', 'pinChatMessage'])
        self.assertNotIn('message_thread_id', self.calls[0][1])
        self.assertIn('剩余 75%', self.calls[0][1]['text'])
        self.assertEqual(self.updates, [('account/rateLimits/read', {})])
        self.assertEqual(self.jobs(bridge, 'inbox'), 0)

    def test_activation_keeps_existing_queue_and_ignores_nonroot_controls(self):
        legacy = Store(self.path / 'bridge.sqlite')
        legacy.accept({'update_id': 50}, self.message(50, '已经排队的笔记')['message'])
        legacy.db.close()
        bridge = self.make_bridge()
        bridge.ingest_update(self.message(51, '/model', message_thread_id=7))
        bridge.ingest_update(self.message(52, '来自话题的输入', message_thread_id=7))
        bridge.ingest_update(self.message(53, '/model', sender=999))
        bridge.ingest_update(self.message(54, '/model'))
        self.assertEqual(self.jobs(bridge, 'inbox'), 1)
        self.assertEqual(bridge.store.pending()['text'], '已经排队的笔记')
        self.assertEqual(bridge.store.get('offset'), '55')
        self.assertEqual(self.jobs(bridge, 'settings_jobs'), 1)

    async def test_legacy_mode_still_accepts_the_existing_text_model_command(self):
        bridge = self.make_bridge(modern=False)
        bridge.ingest_update(self.message(60, '/model'))
        self.assertEqual(bridge.store.pending()['text'], '/model')
        await bridge.dispatch_one(bridge.store.pending())
        row = bridge.store.db.execute('SELECT text FROM outbox').fetchone()
        self.assertIn('可选模型及 effort', row['text'])
        self.assertEqual(self.updates, [])
