import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from openpyxl import load_workbook
import telegram_bot as host
from bot_report import ReportFlow


class NotificationDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_recipient_does_not_repeat_success_after_restart(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(host, 'STATE_PATH', Path(folder)/'state.json'), \
                patch.object(host, 'allowed_user_ids', return_value={1, 2}), patch.object(host, 'track_message'):
            state = host.load_state()
            host.register_current_cases(state, {'10'})
            host.save_state(state)
            bot = AsyncMock()
            bot.send_message.side_effect = [NS(), TelegramBadRequest(method=Mock(), message='test')]
            await host.dispatch_case_notifications(bot, [{'id': '10'}, {'id': '11'}])
            self.assertEqual(host.load_state()['notification_pending']['11']['recipients'], {'1': 'sent', '2': 'pending'})
            bot.reset_mock()
            bot.send_message.side_effect = None
            await host.dispatch_case_notifications(bot, [{'id': '11'}])
            self.assertEqual([c.args[0] for c in bot.send_message.call_args_list], [2])
            await host.dispatch_case_notifications(bot, [{'id': '11'}])
            self.assertEqual(bot.send_message.call_count, 1)

    async def test_ambiguous_delivery_not_resent(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(host, 'STATE_PATH', Path(folder)/'state.json'), \
                patch.object(host, 'allowed_user_ids', return_value={1}):
            state = host.load_state()
            host.register_current_cases(state, {'10'})
            host.save_state(state)
            bot = AsyncMock()
            bot.send_message.side_effect = TelegramNetworkError(method=Mock(), message='timeout')
            await host.dispatch_case_notifications(bot, [{'id': '11'}])
            await host.dispatch_case_notifications(bot, [{'id': '11'}])
            self.assertEqual(bot.send_message.call_count, 1)


class FlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_network_confirmation_before_misp(self):
        flow = ReportFlow(host)
        query = NS(from_user=NS(id=1), message=NS(chat=NS(id=1)), data='gen:start')
        with patch.object(host, 'send_temporary', AsyncMock()), patch.object(flow, 'limit', return_value=10), \
                patch.object(flow, 'launch') as launch:
            await flow.callback(query, AsyncMock(), {})
            launch.assert_not_called()
            job = flow.jobs[1]
            self.assertEqual(job['stage'], 'network')
            query.data = 'gen:' + job['token'] + ':network'
            await flow.callback(query, AsyncMock(), {})
            self.assertEqual(job['stage'], 'misp')
            launch.assert_called_once()
            launch.call_args.args[0].close()
            self.assertNotIn('gen:limit', str(flow.menu()))
            self.assertIn('gen:limit', str(host.settings_keyboard('misp')))
            self.assertNotIn('setting:MISP_REQUEST_DELAY', str(host.settings_keyboard()))
    async def test_collection_handoff_and_browser_retry_preserve_misp(self):
        flow = ReportFlow(host)
        job = dict(uid=1, chat=1, token='abc', stage='misp', limit=25, ca=[], zu=[])
        flow.jobs[1] = job
        async def inline(fn, *args, **kwargs):
            return fn(*args, **kwargs)
        with patch.object(host, 'send_temporary', AsyncMock()), patch.dict('os.environ', {'MISP_TIMEZONE': 'Asia/Almaty'}), \
                patch('bot_report.asyncio.to_thread', side_effect=inline), \
                patch('closed_daily_report.ClosedMisp') as client, \
                patch('trellix_report.collect_browser_stats', side_effect=[RuntimeError('loading'), {'total': 138}]):
            client.return_value.collect_closed.return_value = []
            await flow.collect_misp(AsyncMock(), job)
            self.assertEqual(job['stage'], 'vpn')
            self.assertEqual(client.return_value.collect_closed.call_args.args[-1], 25)
            await flow.collect_trellix(AsyncMock(), job)
            self.assertEqual(job['stage'], 'vpn')
            await flow.collect_trellix(AsyncMock(), job)
            self.assertEqual(job['stage'], 'ca')
            self.assertEqual(job['dashboard']['total'], 138)
            client.return_value.collect_closed.assert_called_once()

    async def test_custom_comment_confirmed_and_cleared(self):
        from aiogram.types import Message, Chat, User
        message = Message(message_id=1, date=datetime.now(), chat=Chat(id=7, type='private'),
                          from_user=User(id=7, is_bot=False, first_name='Test'), text='Произвольный комментарий')
        query = NS(from_user=NS(id=7), message=message, data='close:confirm', answer=AsyncMock())
        async def inline(fn, *args, **kwargs):
            return fn(*args, **kwargs)
        with patch.dict(host.USER_DATA, {}, clear=True), patch.object(host, 'is_allowed', return_value=True), \
                patch.object(host, 'track_message'), patch.object(host, 'send_temporary', AsyncMock()), \
                patch.object(host, 'edit_message', AsyncMock()), patch.object(host, 'show_next_case', AsyncMock()), \
                patch.object(host, 'publish_case_comment', return_value='ok') as publish, \
                patch('telegram_bot.asyncio.to_thread', side_effect=inline):
            host.session(7).update(state='custom_comment', close_queue=['123'], close_index=0)
            await host.text_message(message, AsyncMock())
            publish.assert_not_called()
            await host.callback_router(query, AsyncMock())
            publish.assert_called_once_with('123', 'Произвольный комментарий')
            self.assertNotIn('custom_comment', host.session(7))
            await host.callback_router(query, AsyncMock())
            self.assertEqual(publish.call_count, 1)

    async def test_requests_status_buttons_and_excel_delivery(self):
        flow = ReportFlow(host)
        bot = AsyncMock()
        end = datetime(2026, 10, 5, 14, tzinfo=ZoneInfo('Asia/Almaty'))
        job = dict(uid=1, token='abc', chat=1, stage='ca', ca=[], zu=[], rows=[], unknown=[], excluded={},
                   start=end.replace(hour=0), end=end, limit=15, dashboard=None)
        flow.jobs[1] = job
        data = {}
        query = NS(from_user=NS(id=1), message=NS(chat=NS(id=1)))
        message = NS(from_user=NS(id=1), chat=NS(id=1))
        async def action(value):
            query.data = 'gen:abc:' + value
            await flow.callback(query, bot, data)
        async def answer(value):
            message.text = value
            await flow.text(message, bot, data)
        with patch.object(host, 'send_temporary', AsyncMock()), patch.object(host, 'track_message'):
            await action('add')
            await answer('101')
            await action('status1')
            await answer('Готово')
            await action('next')
            await action('add')
            await answer('Алматы')
            await action('status2')
            await answer('-')
            await action('next')
            self.assertEqual(job['stage'], 'ready')
            async def send_document(chat, document, **kwargs):
                self.assertEqual(kwargs['caption'], 'Отчёт за 05.10.2026')
                wb = load_workbook(document.path)
                self.assertEqual(wb['Заявки ЦА']['C5'].value, 'Выполнено')
                self.assertEqual(wb['Заявки ЗУ']['C5'].value, 'Ожидание ответа')
                self.assertNotIn('Методика', wb.sheetnames)
                wb.close()
                return NS()
            bot.send_document.side_effect = send_document
            # Inline worker avoids unrelated executor shutdown in the sandbox.
            async def inline(fn, *args, **kwargs):
                return fn(*args, **kwargs)
            with patch('bot_report.asyncio.to_thread', side_effect=inline):
                await flow.send(bot, job)
            self.assertNotIn(1, flow.jobs)
            bot.send_document.assert_awaited_once()

    async def test_limit_shared_persisted_and_invalid_rejected(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(host, 'send_temporary', AsyncMock()):
            flow = ReportFlow(host)
            flow.path = Path(folder)/'settings.json'
            data = {'state': 'gen_limit'}
            message = NS(text='0', chat=NS(id=1))
            await flow.text(message, AsyncMock(), data)
            self.assertEqual(flow.limit(), 10)
            message.text = '250'
            await flow.text(message, AsyncMock(), data)
            other = ReportFlow(host)
            other.path = flow.path
            self.assertEqual(other.limit(), 250)


if __name__ == '__main__':
    unittest.main()
