"""User input echoes are quoted only in display, with literal raw fallbacks."""
import copy
from html.parser import HTMLParser
from pathlib import Path
import tempfile
import unittest

from markdown_it import MarkdownIt

from bridge import TelegramError
from input_echo import PREVIEW_NOTE, aggregate_parts, echo_parts, preview_pair, quote_markdown
from message_format import send_output, utf16_size
from topics_bridge import RoutedStore
import test_persistent_status as fixtures


SEPARATOR = '\n\n────────────\n\n'


class DisplayHTML(HTMLParser):
    def __init__(self, source):
        super().__init__(convert_charrefs=True)
        self.stack, self.nodes, self.text, self.quoted = [], [], [], []
        self.feed(source)

    def handle_starttag(self, tag, attrs):
        self.nodes.append((tag, tuple(self.stack)))
        if tag not in ('br', 'hr', 'img'):
            self.stack.append(tag)

    def handle_endtag(self, tag):
        if tag in self.stack:
            del self.stack[len(self.stack) - 1 - self.stack[::-1].index(tag):]

    def handle_data(self, text):
        self.text.append(text)
        if 'blockquote' in self.stack:
            self.quoted.append(text)


def markdown_display(source):
    return DisplayHTML(MarkdownIt('commonmark', {'html': False}).render(source))


def rich_display(payload):
    return DisplayHTML(payload['html']) if 'html' in payload else markdown_display(payload['markdown'])


class EchoQueueTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = RoutedStore(Path(self.tmp.name) / 'queue.sqlite', 'native')

    async def asyncTearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def rows(self):
        return self.store.db.execute('SELECT * FROM outbox ORDER BY rowid').fetchall()

    def telegram(self, reject=False):
        class Telegram:
            def __init__(self):
                self.calls = []

            async def call(self, method, **params):
                self.calls.append((method, copy.deepcopy(params)))
                if reject and method == 'sendRichMessage':
                    raise TelegramError(method, 400, "can't parse rich message")
                return {'message_id': len(self.calls)}

        return Telegram()

    async def test_all_skill_and_desktop_roles_quote_literal_text_without_media(self):
        body = '**literal** _value_ `code` <https://example.com> &copy;\n![图](/private/input.png)'
        for key, title in (('main-guard-input:draft:1', '📩 你在 All 说：'),
                           ('main-guard-input:skills:2', '📩 你在 All 说：'),
                           ('native-user:work:user', '🖥 你在 Codex 客户端说：')):
            self.store.enqueue_at(key, '123', title + '\n' + body, 42)
        tg = self.telegram()
        for row in self.rows():
            self.assertTrue(row['rich_text'])
            self.assertTrue(row['text'].endswith(body))
            self.assertIsNone(row['media_json'])
            parsed = markdown_display(row['rich_text'])
            self.assertIn('blockquote', [tag for tag, _ in parsed.nodes])
            self.assertIn(body.splitlines()[0], ''.join(parsed.quoted))
            self.assertIn(body.splitlines()[1], ''.join(parsed.quoted))
            self.assertNotIn('你在 All 说', ''.join(parsed.quoted))
            self.assertNotIn('你在 Codex 客户端说', ''.join(parsed.quoted))
            self.assertTrue(any(title in ''.join(parsed.text) for title in
                                ('📩 你在 All 说：', '🖥 你在 Codex 客户端说：')))
            self.assertFalse({'a', 'img', 'strong', 'em', 'code'} & {tag for tag, _ in parsed.nodes})
            await send_output(tg, chat_id=row['chat_id'], topic_id=row['message_thread_id'],
                              text=row['text'], rich_text=row['rich_text'], media_json=row['media_json'])
        self.assertEqual([method for method, _ in tg.calls], ['sendRichMessage'] * 3)
        self.assertTrue(all(params['message_thread_id'] == 42 for _, params in tg.calls))

    async def test_plain_preference_preserves_raw_echo_without_synthetic_markers(self):
        self.store.set('output_format', 'plain')
        raw = '📩 你在 All 说：\n**原文**\n> 已有引用\n\\ 保留反斜杠'
        self.store.enqueue_at('main-guard-input:draft:1', '123', raw, 42)
        row = self.rows()[0]
        self.assertEqual(row['text'], raw)
        self.assertIsNone(row['rich_text'])
        tg = self.telegram()
        await send_output(tg, chat_id=row['chat_id'], topic_id=42, text=row['text'], rich_text=row['rich_text'])
        self.assertEqual(tg.calls, [('sendMessage', {'chat_id': '123', 'message_thread_id': 42, 'text': raw})])

    async def test_rich_rejection_falls_back_to_original_raw_text(self):
        raw = '🖥 你在 Codex 客户端说：\n**原样** &copy; ![图](/private/input.png)'
        self.store.enqueue_at('native-user:work:user', '123', raw, 42)
        row, tg = self.rows()[0], self.telegram(reject=True)
        await send_output(tg, chat_id=row['chat_id'], topic_id=42, text=row['text'], rich_text=row['rich_text'])
        self.assertEqual([method for method, _ in tg.calls], ['sendRichMessage', 'sendMessage'])
        self.assertEqual(tg.calls[-1][1]['text'], raw)
        self.assertEqual(self.rows()[0]['text'], raw)

    async def test_long_unicode_echo_keeps_each_continuation_quoted_and_raw_intact(self):
        raw = '📩 你在 All 说：\n' + ('😀 **值** \\ <tag> &copy; ' * 800) + '\n最后一行\n'
        self.store.enqueue_at('main-guard-input:draft:1', '123', raw, 42)
        rows = self.rows()
        self.assertGreater(len(rows), 2)
        self.assertEqual(''.join(row['text'] for row in rows), raw)
        for index, row in enumerate(rows):
            self.assertLessEqual(utf16_size(row['text']), 3800)
            self.assertLessEqual(utf16_size(row['rich_text']), 3800)
            self.assertTrue(row['rich_text'].startswith('>') if index else
                            row['rich_text'].startswith('📩 你在 All 说：\n\n> '))
            parsed = markdown_display(row['rich_text'])
            self.assertIn('blockquote', [tag for tag, _ in parsed.nodes])
            self.assertNotIn('你在 All 说', ''.join(parsed.quoted))
            self.assertIsNone(row['media_json'])

    async def test_assistant_text_resembling_an_echo_label_is_not_reclassified(self):
        raw = '📩 你在 All 说：\n助手正在解释这个标签，**仍按助手排版**。'
        self.store.enqueue_at('turn:work:answer', '123', raw, 42)
        row = self.rows()[0]
        self.assertEqual(row['rich_text'], raw)
        self.assertNotIn('blockquote', [tag for tag, _ in markdown_display(row['rich_text']).nodes])


class EchoCompletionTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.PersistentStatusTests.asyncSetUp
    asyncTearDown = fixtures.PersistentStatusTests.asyncTearDown
    restart = fixtures.PersistentStatusTests.restart
    delivery = fixtures.PersistentStatusTests.delivery
    turn = fixtures.PersistentStatusTests.turn
    accept = fixtures.PersistentStatusTests.accept
    identity = fixtures.PersistentStatusTests.identity
    output = fixtures.PersistentStatusTests.output
    update = fixtures.PersistentStatusTests.update
    sends = fixtures.PersistentStatusTests.sends
    calls_for = fixtures.PersistentStatusTests.calls_for
    assert_status_keyboard = fixtures.PersistentStatusTests.assert_status_keyboard
    keyboard_text = fixtures.PersistentStatusTests.keyboard_text
    drain = fixtures.PersistentStatusTests.drain

    def echo(self, raw, role='main-guard-input:draft:7'):
        bridge = self.bridges['a']
        self.accept()
        bridge.store.mark(7, 'running', 'a-work')
        bridge.delivery.watch(self.turn())
        bridge.store.enqueue_at(role, '123', raw, 42)

    async def test_cumulative_preview_quotes_input_and_keeps_progress_outside_it(self):
        raw = '📩 你在 All 说：\n**字面要求**\n第二行要求'
        self.echo(raw)
        await self.update()
        mid = self.delivery().body_preview.load(self.identity())['message_id']
        self.output('普通进度 **正常加粗**')
        self.now += 15
        await self.update()
        self.assertEqual(self.delivery().body_preview.load(self.identity())['message_id'], mid)
        self.assertEqual(len(self.sends()), 1)
        message = self.messages[mid]
        parsed = markdown_display(message['rich_message']['markdown'])
        self.assertIn('**字面要求**', ''.join(parsed.quoted))
        self.assertNotIn('你在 All 说', ''.join(parsed.quoted))
        self.assertIn('📩 你在 All 说：', ''.join(parsed.text))
        self.assertNotIn('普通进度', ''.join(parsed.quoted))
        self.assertTrue(any(tag == 'strong' and 'blockquote' not in path for tag, path in parsed.nodes))
        self.assert_status_keyboard(message, '正在工作')
        source = self.bridges['a'].store.db.execute("SELECT text FROM outbox WHERE key LIKE 'main-guard-input:%'").fetchone()
        self.assertEqual(source['text'], raw)

    async def test_footer_preview_keeps_echo_as_normal_quote_and_dims_only_progress(self):
        self.bridges['a'].config['preview_body_style'] = 'footer'
        self.restart()
        self.echo('📩 你在 All 说：\n**输入原文**')
        self.output('中途进度段落。')
        await self.update()
        mid = self.delivery().body_preview.load(self.identity())['message_id']
        parsed = DisplayHTML(self.messages[mid]['rich_message']['html'])
        self.assertIn('**输入原文**', ''.join(parsed.quoted))
        self.assertNotIn('你在 All 说', ''.join(parsed.quoted))
        self.assertTrue(any(tag == 'blockquote' and 'footer' not in path for tag, path in parsed.nodes))
        self.assertTrue(any(tag == 'footer' and 'blockquote' not in path for tag, path in parsed.nodes))
        self.assertFalse(any(tag == 'footer' and 'blockquote' in path for tag, path in parsed.nodes))

    async def test_completed_history_quotes_both_sources_and_final_stays_normal(self):
        all_raw = '📩 你在 All 说：\n**All原文** ![图](/private/input.png)'
        native_raw = '🖥 你在 Codex 客户端说：\n<https://example.com> &copy;'
        self.echo(all_raw)
        self.bridges['a'].store.enqueue_at('native-user:a-work:desktop', '123', native_raw, 42)
        self.output('已核对正文', iid='progress')
        final_raw = '# 最终结果\n\n**完成正文**'
        self.output(final_raw, iid='final')
        self.delivery().seal(self.turn(status='completed'))
        rows = await self.drain()
        self.assertEqual([(text, silent) for _, text, silent in rows],
                         [(all_raw + SEPARATOR + native_raw + SEPARATOR + '已核对正文', True), (final_raw, False)])
        calls = self.sends()
        self.assertEqual(len(calls), 2)
        history_payload = calls[0][1]['rich_message']
        self.assertIn('<h6>已核对正文</h6>', history_payload['html'])
        history = rich_display(history_payload)
        self.assertEqual(sum(tag == 'blockquote' for tag, _ in history.nodes), 2)
        self.assertIn('**All原文** ![图](/private/input.png)', ''.join(history.quoted))
        self.assertIn('<https://example.com> &copy;', ''.join(history.quoted))
        self.assertNotIn('你在 All 说', ''.join(history.quoted))
        self.assertNotIn('你在 Codex 客户端说', ''.join(history.quoted))
        self.assertEqual([path for tag, path in history.nodes if tag == 'blockquote'], [('details',), ('details',)])
        final = markdown_display(calls[-1][1]['rich_message']['markdown'])
        self.assertNotIn('blockquote', [tag for tag, _ in final.nodes])
        self.assertIn('h1', [tag for tag, _ in final.nodes])
        self.assert_status_keyboard(calls[-1][1], '已完成')
        self.assertEqual(self.calls_for('sendPhoto', 'sendDocument'), [])

    async def test_completed_history_plain_fallback_retains_original_transcript(self):
        raw = '📩 你在 All 说：\n**原文** &copy; \\ ![图](/private/input.png)'
        self.echo(raw)
        self.output('独立最终回复', iid='final')
        self.delivery().seal(self.turn(status='completed'))
        self.failures['sendRichMessage'] = [TelegramError('sendRichMessage', 400, 'invalid HTML'),
                                            TelegramError('sendRichMessage', 400, 'invalid HTML'),
                                            TelegramError('sendRichMessage', 400, 'invalid Markdown')]
        rows = await self.drain()
        self.assertEqual([text for _, text, _ in rows], [raw, '独立最终回复'])
        folded_attempt, compact_attempt, markdown_attempt, plain, final = self.sends()
        self.assertIn('<details>', folded_attempt[1]['rich_message']['html'])
        self.assertNotIn('<details>', compact_attempt[1]['rich_message']['html'])
        self.assertIn('markdown', markdown_attempt[1]['rich_message'])
        self.assertEqual(plain[0], 'sendMessage')
        self.assertEqual(plain[1]['text'], raw)
        self.assertEqual(plain[1]['message_thread_id'], 42)
        self.assertEqual(final[1]['rich_message'], {'markdown': '独立最终回复'})

    async def test_preview_rich_rejection_uses_unescaped_original_body(self):
        raw = '📩 你在 All 说：\n**原文** &copy; \\ ![图](/private/input.png)'
        self.echo(raw)
        self.failures['sendRichMessage'] = [TelegramError('sendRichMessage', 400, "can't parse rich message")]
        await self.update()
        mid = self.delivery().body_preview.load(self.identity())['message_id']
        self.assertEqual(self.messages[mid]['text'], raw)
        self.assertNotIn('rich_message', self.messages[mid])
        self.assert_status_keyboard(self.messages[mid], '正在工作')

    async def test_plain_completed_history_never_inserts_quote_or_escape_markers(self):
        self.bridges['a'].store.set('output_format', 'plain')
        raw = '🖥 你在 Codex 客户端说：\n**原文** &copy; \\ <https://example.com>'
        self.echo(raw, 'native-user:a-work:desktop')
        self.output('正常最终回复', iid='final')
        self.delivery().seal(self.turn(status='completed'))
        rows = await self.drain()
        self.assertEqual([text for _, text, _ in rows], [raw, '正常最终回复'])
        self.assertTrue(all(method == 'sendMessage' for method, _ in self.sends()))
        self.assertEqual(self.sends()[0][1]['text'], raw)

    async def test_long_completed_echo_never_loses_quotation_on_continuation(self):
        raw = '🖥 你在 Codex 客户端说：\n' + ('😀 **原文** \\ <x> ' * 900) + '\n尾部'
        self.echo(raw, 'native-user:a-work:desktop')
        self.output('独立最终回复', iid='final')
        self.delivery().seal(self.turn(status='completed'))
        rows = await self.drain()
        self.assertGreater(len(rows), 3)
        self.assertEqual(''.join(text for _, text, _ in rows[:-1]), raw)
        for index, (method, params) in enumerate(self.sends()[:-1]):
            self.assertEqual(method, 'sendRichMessage')
            parsed = rich_display(params['rich_message'])
            text = ''.join(parsed.text).removeprefix('[展开执行过程]').strip()
            source = rows[index][1]
            if index == 0:
                source = source.removeprefix('🖥 你在 Codex 客户端说：\n')
            self.assertLessEqual(utf16_size(text), 3800)
            expected = '\n'.join(line.rstrip() for line in source.splitlines()).strip()
            self.assertEqual(''.join(parsed.quoted).strip(), expected)
            self.assertEqual('🖥 你在 Codex 客户端说：' in text, index == 0)
            self.assertEqual([path for tag, path in parsed.nodes if tag == 'blockquote'], [('details',)])
            self.assertTrue(params['disable_notification'])
        final = self.sends()[-1][1]
        self.assertEqual(final['rich_message'], {'markdown': '独立最终回复'})
        self.assertFalse(final['disable_notification'])

    async def test_long_preview_tail_stays_quoted_and_preserves_last_literal_symbols(self):
        raw = '📩 你在 All 说：\n' + ('长行😀 **原文** ' * 1000) + '保留结尾 **字面符号** &copy;'
        self.echo(raw)
        await self.update()
        mid = self.delivery().body_preview.load(self.identity())['message_id']
        markdown = self.messages[mid]['rich_message']['markdown']
        self.assertLessEqual(utf16_size(markdown), 3800)
        self.assertIn('保留结尾 **字面符号** &copy;', ''.join(markdown_display(markdown).quoted))
        self.assertEqual(''.join(row[0] for row in self.bridges['a'].store.db.execute(
            "SELECT text FROM outbox WHERE key LIKE 'main-guard-input:%' ORDER BY rowid")), raw)

    async def test_rate_limit_and_restart_preserve_frozen_quote_payload_and_route(self):
        raw = '📩 你在 All 说：\n**同一份原文**\n第二行'
        self.echo(raw)
        self.output('最终结果', iid='final')
        self.delivery().seal(self.turn(status='completed'))
        row = self.delivery().next_row()
        frozen = tuple(row[field] for field in ('key', 'text', 'rich_text', 'chat_id', 'message_thread_id'))
        self.delivery().begin(row)
        self.delivery().failed(row, TelegramError('sendRichMessage', 429, 'limited', retry_after=20))
        self.restart()
        self.assertIsNone(self.delivery().next_row())
        self.now += 20
        retry = self.delivery().next_row()
        self.assertEqual(tuple(retry[field] for field in ('key', 'text', 'rich_text', 'chat_id', 'message_thread_id')), frozen)
        self.assertIn('blockquote', [tag for tag, _ in markdown_display(retry['rich_text']).nodes])


class EchoProjectionTests(unittest.TestCase):
    def test_only_generated_first_title_is_outside_quote(self):
        title = '📩 你在 All 说：'
        body = title + '\n**用户正文仍是字面文本**'
        raw = title + '\n' + body
        parts = list(echo_parts(raw))
        self.assertEqual(parts[0][0], raw)
        parsed = markdown_display(parts[0][1])
        self.assertEqual(''.join(parsed.quoted).strip(), body)
        self.assertEqual(''.join(parsed.text).count(title), 2)

    def test_unrecognised_or_missing_title_keeps_entire_echo_quoted(self):
        for raw in ['**没有标题的历史回显**', '用户正文\n📩 你在 All 说：\n正文',
                    '📩 你在 All 说：相似正文']:
            with self.subTest(raw=raw):
                parts = list(echo_parts(raw))
                self.assertEqual(''.join(text for text, _ in parts), raw)
                self.assertEqual(''.join(markdown_display(parts[0][1]).quoted).strip(), raw)

    def test_empty_body_and_tiny_title_budget_preserve_every_raw_character(self):
        title = '🖥 你在 Codex 客户端说：\r\n'
        header_parts = list(echo_parts(title, 12))
        self.assertEqual(''.join(raw for raw, _ in header_parts), title)
        self.assertTrue(all(not markdown_display(rich).quoted for _, rich in header_parts))
        raw = title + '😀 *x*\n正文'
        parts = list(echo_parts(raw, 12))
        self.assertEqual(''.join(part for part, _ in parts), raw)
        self.assertTrue(all(max(utf16_size(part), utf16_size(rich)) <= 12 for part, rich in parts))
        self.assertEqual(''.join(''.join(markdown_display(rich).quoted) for _, rich in parts).replace('\n', ''),
                         '😀 *x*正文')

    def test_legacy_source_slices_rejoin_title_before_aggregate_rendering(self):
        title = '📩 你在 All 说：\n'
        rows = [{'key': 'main-guard-input:d:0', 'text': title[:5]},
                {'key': 'main-guard-input:d:1', 'text': title[5:] + '**正文**'},
                {'key': 'turn:t:answer:0', 'text': '**助手正文**'}]
        raw, rich = list(aggregate_parts(rows, rich=True))[0]
        parsed = markdown_display(rich)
        self.assertEqual(raw, title + '**正文**' + SEPARATOR + '**助手正文**')
        self.assertEqual(''.join(parsed.quoted).strip(), '**正文**')
        self.assertIn('助手正文', ''.join(parsed.text))

    def test_preview_retains_partial_title_outside_body_quote_and_exact_raw_tail(self):
        title = '📩 你在 All 说：\n'
        body = '**正文**'
        earlier = '前置过程' * 35
        rows = [{'key': 'turn:t:progress:0', 'text': earlier},
                {'key': 'main-guard-input:d:0', 'text': title + body}]
        original = earlier + SEPARATOR + title + body
        # Sweep across the boundary where a trimmed tail starts in the title.
        found_partial = False
        for limit in range(utf16_size(PREVIEW_NOTE) + utf16_size(quote_markdown(body)) + 2,
                           utf16_size(PREVIEW_NOTE) + utf16_size(title + body) + 7):
            raw, rich = preview_pair(rows, limit)
            self.assertLessEqual(max(utf16_size(raw), utf16_size(rich)), limit)
            parsed = markdown_display(rich)
            self.assertEqual(''.join(parsed.quoted).strip(), body)
            self.assertTrue(raw.startswith(PREVIEW_NOTE))
            tail = raw[len(PREVIEW_NOTE):]
            self.assertTrue(original.endswith(tail))
            if body != tail and title + body != tail and title.endswith(tail[:-len(body)]):
                found_partial = True
        self.assertTrue(found_partial)
        long_body = '😀 *正文* ' * 100
        long_rows = [{'key': 'main-guard-input:d:0', 'text': title + long_body}]
        raw, rich = preview_pair(long_rows, 200)
        self.assertTrue(raw.endswith('正文* '))
        self.assertNotIn('你在 All 说', ''.join(markdown_display(rich).quoted))
        self.assertLessEqual(max(utf16_size(raw), utf16_size(rich)), 200)

