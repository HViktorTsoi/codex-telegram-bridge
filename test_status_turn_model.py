from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

from bridge import Codex
from status_turn_model import StatusTurnModels, read_turn_models
from topics_bridge import ExactCodex


class RolloutTurnModelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'sessions'
        self.root.mkdir()
        self.path = self.root / 'rollout.jsonl'

    def write(self, *records):
        header = {'type': 'session_meta', 'payload': {'id': 'native'}}
        self.path.write_text(''.join(json.dumps(record) + '\n' for record in (header, *records)))

    @staticmethod
    def context(turn_id, model, effort):
        return {'type': 'turn_context', 'payload': {'turn_id': turn_id, 'model': model, 'effort': effort}}

    def test_latest_exact_turn_context_wins_and_thread_must_match(self):
        self.write(self.context('first', 'gpt-6.2-sol', 'high'),
                   self.context('second', 'gpt-6.2-astra', 'low'),
                   self.context('first', 'gpt-6.1-sol', 'max'),
                   {'type': 'response_item', 'payload': self.context('first', 'spoofed', 'low')['payload']})
        self.assertEqual(read_turn_models(str(self.path), 'native', ['first', 'missing'], roots=[self.root]),
                         {'first': ('gpt-6.1-sol', 'max')})
        self.assertEqual(read_turn_models(str(self.path), 'different', ['first'], roots=[self.root]), {})
        self.assertEqual(read_turn_models(str(self.path), 'native', ['first'], roots=[self.root / 'other']), {})

    def test_tail_limit_skips_a_partial_line_and_older_turn(self):
        self.write(self.context('older', 'gpt-6.1-sol', 'max'),
                   {'type': 'response_item', 'payload': {'output': 'x' * 500}},
                   self.context('current', 'gpt-6.2-sol', 'max'))
        with patch('status_turn_model.MAX_TAIL_BYTES', 256):
            self.assertEqual(read_turn_models(str(self.path), 'native', ['older', 'current'], roots=[self.root]),
                             {'current': ('gpt-6.2-sol', 'max')})

    def test_only_native_feedback_for_the_exact_turn_supplies_speed(self):
        turn_ids = ['fast', 'standard', 'unset', 'unknown']
        self.write(*(self.context(turn_id, 'gpt-6.2-sol', 'high') for turn_id in turn_ids))
        database = self.root.parent / 'logs_2.sqlite'
        with closing(sqlite3.connect(database)) as db, db:
            db.execute('CREATE TABLE logs (id INTEGER PRIMARY KEY, ts INTEGER NOT NULL, '
                       'ts_nanos INTEGER NOT NULL, thread_id TEXT, target TEXT NOT NULL, feedback_log_body TEXT)')

            def log(turn_id, tags, *, thread='native', span_thread=None, target='feedback_tags'):
                body = (f'session_loop{{thread_id={thread}}}:turn{{otel.name="session_task.turn" '
                        f'thread.id={span_thread or thread} '
                        f'turn.id={turn_id} model=gpt-6.2-sol}}:session_task.run: '
                        f'tags_json={json.dumps(tags)}')
                db.execute('INSERT INTO logs (ts,ts_nanos,thread_id,target,feedback_log_body) VALUES (?,?,?,?,?)',
                           (int(time.time()), 0, thread, target, body))

            log('fast', {'service_tier': 'priority'})
            log('standard', {'service_tier': 'default'})
            log('unset', {'service_tier': 'unset'})
            log('unknown', {})
            log('fast-other', {'service_tier': 'default'})
            log('fast', {'service_tier': 'default'}, thread='other')
            log('fast', {'service_tier': 'default'}, span_thread='other')
            log('unknown', {'service_tier': 'priority'}, target='some_other_target')

        self.assertEqual(read_turn_models(str(self.path), 'native', turn_ids, roots=[self.root]), {
            'fast': ('gpt-6.2-sol', 'high', 'Fast'),
            'standard': ('gpt-6.2-sol', 'high', 'Standard'),
            'unset': ('gpt-6.2-sol', 'high', 'Standard'),
            'unknown': ('gpt-6.2-sol', 'high'),
        })


class StatusTurnModelCacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_native_replies_seed_only_the_exact_sessions_pending_settings(self):
        models = StatusTurnModels('native')
        client = ExactCodex('/unused', 'native', status_models=models)
        with patch.object(Codex, 'call', new=AsyncMock(side_effect=[
            {'thread': {'id': 'other', 'path': '/other.jsonl'}, 'model': 'wrong', 'reasoningEffort': 'low'},
            {'thread': {'id': 'native', 'path': '/rollout.jsonl'}, 'model': 'gpt-6.2-sol', 'reasoningEffort': 'high'},
        ])) as rpc:
            await client.call('thread/read', {'threadId': 'native'})
            self.assertIsNone(models.path)
            self.assertIsNone(models.get(None))
            await client.settings()
        self.assertEqual(rpc.await_count, 2)
        self.assertEqual(models.path, '/rollout.jsonl')
        self.assertEqual(models.get(None), ('gpt-6.2-sol', 'high'))
        self.assertIsNone(models.get('active'))

    async def test_cached_active_miss_gets_one_immediate_retry_when_turn_completes(self):
        models = StatusTurnModels('native')
        models.observe({'thread': {'id': 'native', 'path': '/rollout.jsonl'}})
        active = [{'id': 'turn', 'status': 'inProgress'}]
        finished = [{'id': 'turn', 'status': 'completed'}]
        with patch('status_turn_model.read_turn_models', side_effect=[{}, {'turn': ('gpt-6.1-sol', 'max')}]) as read:
            await models.refresh(active)
            await models.refresh(active)
            self.assertIsNone(models.get('turn'))
            self.assertEqual(read.call_count, 1)
            await models.refresh(finished)
            await models.refresh(finished)
            self.assertEqual(read.call_count, 2)
        self.assertEqual(models.get('turn'), ('gpt-6.1-sol', 'max'))

    async def test_configured_speed_stays_explicit_until_exact_turn_feedback_is_recorded(self):
        models = StatusTurnModels('native')
        thread = {'id': 'native', 'path': '/rollout.jsonl', 'model': 'gpt-6.2-sol', 'reasoningEffort': 'max'}
        models.observe({'thread': thread, 'serviceTier': 'priority'})
        models.observe({'thread': {'id': 'other'}, 'serviceTier': 'default'})
        models.observe({'thread': thread})
        self.assertEqual(models.get(None), ('gpt-6.2-sol', 'max', '设置 Fast'))

        active = [{'id': 'turn', 'status': 'inProgress'}]
        finished = [{'id': 'turn', 'status': 'completed'}]
        first_read = {'turn': ('gpt-6.2-sol', 'max')}
        final_read = {'turn': ('gpt-6.2-sol', 'max', 'Standard')}
        with patch('status_turn_model.read_turn_models', side_effect=[first_read, final_read]) as read:
            await models.refresh(active)
            await models.refresh(active)
            self.assertEqual(read.call_count, 1)
            self.assertEqual(models.get('turn'), ('gpt-6.2-sol', 'max', '设置 Fast'))
            await models.refresh(finished)
            await models.refresh(finished)
            self.assertEqual(read.call_count, 2)
        self.assertEqual(models.get('turn'), ('gpt-6.2-sol', 'max', 'Standard'))


if __name__ == '__main__':
    unittest.main()
