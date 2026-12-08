"""Only the bound single session's confirmed output can be browsed or resent."""

import copy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from bridge import Bridge


class SingleChatFilesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        (self.path / 'access.json').write_text(json.dumps({'dmPolicy': 'allowlist', 'allowFrom': ['123']}))
        self.messages = {}
        self.bridge = self.make_bridge('notes-native')

    def make_bridge(self, thread_id):
        bridge = Bridge({'mode': 'single', 'single_chat_menus': True, 'owner_id': '123',
                         'thread_id': thread_id, 'socket_path': '/unused', 'telegram_state_dir': str(self.path),
                         'expected_bot_username': 'notes_bot'}, self.path)
        self.addCleanup(bridge.store.db.close)
        bridge.bot_id, bridge.username = 456, 'notes_bot'
        bridge.telegram = SimpleNamespace(call=AsyncMock(side_effect=self.telegram_call),
                                          upload=AsyncMock(side_effect=self.telegram_upload))
        bridge.codex.call = AsyncMock(side_effect=AssertionError('File controls must not invoke Codex'))
        return bridge

    async def telegram_call(self, method, **params):
        if method == 'answerCallbackQuery':
            return True
        self.assertIn(method, ('sendMessage', 'editMessageText', 'sendDocument'))
        self.assertEqual(params['chat_id'], '123')
        self.assertNotIn('message_thread_id', params)
        message_id = params.get('message_id') or 100 + len(self.messages)
        message = {**params, 'message_id': message_id, 'date': 1,
                   'chat': {'id': 123, 'type': 'private'}, 'from': {'id': 456, 'is_bot': True}}
        self.messages[message_id] = message
        return copy.deepcopy(message)

    async def telegram_upload(self, method, field, path, **params):
        self.assertEqual(field, 'document')
        self.assertTrue(Path(path).is_file())
        return await self.telegram_call(method, **params)

    @staticmethod
    def message(update_id, text, **fields):
        return {'update_id': update_id, 'message': {'message_id': update_id, 'text': text, 'date': 1,
                'chat': {'id': 123, 'type': 'private'}, 'from': {'id': 123}, **fields}}

    @staticmethod
    def callback(update_id, origin, token, sender=123, **fields):
        return {'update_id': update_id, 'callback_query': {'id': str(update_id), 'from': {'id': sender},
                'data': token, 'message': {**origin, **fields}}}

    def outgoing(self, update_id, turn_id, name, *, observed=True, delivered=True,
                 include_inbox=True, topic_id=None):
        store = self.bridge.store
        if include_inbox:
            update = self.message(update_id, '生成文档')
            store.accept(update, update['message'])
            store.mark(update_id, 'done', turn_id)
        path = self.path / name
        path.write_text('Sample document ' + name)
        key = f'turn:{turn_id}:item'
        if observed and topic_id is None:
            self.bridge.record_item(turn_id, {'type': 'agentMessage', 'id': 'item',
                                              'text': f'[文件]({path})'})
        else:
            store.enqueue_parts(key, '123', f'[文件]({path})', topic_id)
            if observed:
                self.bridge.files_menu.observe_turn(turn_id)
        row = store.db.execute('SELECT * FROM outbox WHERE key=?', (key + ':media:0',)).fetchone()
        if include_inbox or not observed:
            self.assertIsNotNone(row)
        if delivered and row is not None:
            store.images.sent(row, update_id + 40)

    def latest_panel(self):
        return max((message for message in self.messages.values() if 'reply_markup' in message),
                   key=lambda message: message['message_id'])

    @staticmethod
    def button_for(panel, label):
        return next(button['callback_data'] for row in panel['reply_markup']['inline_keyboard']
                    for button in row if label in button['text'])

    async def test_command_and_status_button_browse_and_resend_only_confirmed_outputs(self):
        self.outgoing(1, 'fresh', 'report.pdf')
        self.outgoing(2, 'legacy', 'old-unknown.pdf', observed=False)
        self.outgoing(3, 'unsent', 'queued.pdf', delivered=False)
        self.outgoing(4, 'topic', 'topic-only.pdf', topic_id=88)
        self.outgoing(5, 'unmatched', 'unmatched.pdf', observed=False, include_inbox=False)
        self.bridge.files_menu.observe_turn('unmatched')
        self.bridge.ingest_update(self.message(6, '', document={'file_name': 'user-upload.pdf',
                                                               'file_id': 'uploaded', 'file_unique_id': 'uploaded'}))

        self.bridge.ingest_update(self.message(10, '/files@notes_bot'))
        self.assertTrue(await self.bridge.files_menu.handle_one())
        panel = self.latest_panel()
        self.assertIn('共 1 项', panel['text'])
        self.assertIn('report.pdf', panel['text'])
        for filename in ('old-unknown.pdf', 'queued.pdf', 'topic-only.pdf', 'unmatched.pdf', 'user-upload.pdf'):
            self.assertNotIn(filename, panel['text'])
        self.assertEqual(self.bridge.store.offset(), 11)
        self.assertIsNone(self.bridge.store.db.execute('SELECT 1 FROM inbox WHERE id=10').fetchone())

        entry = self.bridge.files_menu.entry_callback(self.bridge)
        self.assertIsNotNone(entry)
        status = await self.telegram_call('sendMessage', chat_id='123', text='✅ 已完成')
        self.bridge.ingest_update(self.callback(11, status, entry, sender=888))
        self.bridge.ingest_update(self.callback(12, status, entry, is_topic_message=True))
        self.assertFalse(await self.bridge.files_menu.handle_one())
        self.bridge.ingest_update(self.callback(13, status, entry))
        await self.bridge.files_menu.handle_one()
        panel = self.latest_panel()
        token = self.button_for(panel, 'report.pdf')
        self.bridge.ingest_update(self.callback(14, panel, token))
        await self.bridge.files_menu.handle_one()
        self.bridge.ingest_update(self.callback(15, panel, token))
        await self.bridge.files_menu.handle_one()
        self.bridge.telegram.upload.assert_awaited_once()
        call = self.bridge.telegram.upload.await_args
        self.assertEqual(call.args[0], 'sendDocument')
        self.assertEqual(call.kwargs['filename'], 'report.pdf')
        self.assertTrue(call.kwargs['disable_notification'])
        self.bridge.codex.call.assert_not_awaited()

    async def test_exact_native_observation_backfills_files_and_rebind_rejects_old_inventory_and_buttons(self):
        self.outgoing(1, 'historical-turn', 'verified.pdf', observed=False)
        bridge = self.bridge
        self.assertEqual(bridge.files_menu.inventory(bridge), [])
        bridge.codex.turns = AsyncMock(return_value=[{'id': 'historical-turn', 'status': 'completed'}])
        await bridge.reconcile(replay=True)
        self.assertEqual([row['name'] for row in bridge.files_menu.inventory(bridge)], ['verified.pdf'])
        bridge.ingest_update(self.message(20, '/files'))
        await bridge.files_menu.handle_one()
        panel = self.latest_panel()
        token = self.button_for(panel, 'verified.pdf')

        replacement = self.make_bridge('other-native')
        self.assertEqual(replacement.files_menu.inventory(replacement), [])
        replacement.ingest_update(self.callback(21, panel, token))
        await replacement.files_menu.handle_one()
        replacement.telegram.upload.assert_not_awaited()
        self.assertIn('绑定已变化', self.messages[max(self.messages)]['text'])
