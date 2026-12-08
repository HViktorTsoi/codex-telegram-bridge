import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from bridge import Codex
from status_turn_model import StatusTurnModels, read_turn_models
from topics_bridge import ExactCodex


class RolloutTurnModelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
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


if __name__ == '__main__':
    unittest.main()
