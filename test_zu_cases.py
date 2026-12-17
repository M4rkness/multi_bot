import unittest
from contextlib import redirect_stdout
from datetime import date, datetime
from io import StringIO
from pathlib import Path
from ssl import SSLCertVerificationError
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from aiogram.types import Chat, Message, User
from openpyxl import load_workbook

import telegram_bot as bot
import misp_closed_to_google as exporter
from zu_cases import ZuMispClient, cities_for
from zu_export_files import CaseExportSnapshot, ZuExportSnapshot
from misp_closed_to_google import fetch_closed_cases


def event(key, group, city='Алматы'):
    return {'id': key, 'sharing_group_id': group,
            'Attribute': [{'comment': 'Город', 'value': city}] if city else []}


class ZuCasesTests(unittest.TestCase):
    def test_scope_excludes_ca_and_requires_city(self):
        client = object.__new__(ZuMispClient)
        client.excluded_group = '125'
        client.sharing_group_id = '!125'
        client.open_tag = 'open'
        client._search = Mock(return_value=[event('1', '200')])
        self.assertEqual(client.get_case('1')['id'], '1')
        self.assertEqual(client._search.call_args.args[0]['sharinggroup'], '!125')
        for wrong in (event('1', '125'), event('1', '200', '')):
            client._search.return_value = [wrong]
            with self.assertRaises(ValueError):
                client.get_case('1')

    def test_nested_city(self):
        self.assertEqual(cities_for({'Object': [{'Attribute': [
            {'comment': 'Город', 'value': 'Астана'}]}]}), ['Астана'])

    def test_monthly_zu_excludes_ca_and_events_without_city(self):
        with patch('misp_closed_to_google.request_json', return_value={'response': [
            {'Event': event('1', '200')}, {'Event': event('2', '125')},
            {'Event': event('3', '200', '')}]}):
            rows = fetch_closed_cases(Mock(), 'https://example.test', '!125', 'closed',
                date(2026, 1, 1), date(2026, 12, 31), True, scope='zu')
        self.assertEqual(set(rows), {'1'})

    def test_exact_group_export_runs_selected_searches_and_includes_both_dates(self):
        def record(key, group, day):
            return {'Event': dict(event(key, group, ''), date=day)}

        records = {
            'open': [
                [record('1', '200', '2026-10-02'), record('2', '201', '2026-10-03')],
                [record('3', '200', '2026-10-01'), record('4', '200', '2026-10-03')],
            ],
            'close': [[record('4', '200', '2026-10-03'), record('5', '200', '2026-10-04')]],
        }

        def search(session, url, payload, verify_ssl):
            self.assertEqual(payload['sharinggroup'], '200')
            self.assertEqual((payload['from'], payload['to']), ('2026-10-02', '2026-10-03'))
            pages = records[payload['tags']]
            page = payload['page']
            return {'response': pages[page - 1] if page <= len(pages) else []}

        for status, tags, expected in (
            ('open', ['open'] * 3, [('1', 'Открыт'), ('4', 'Открыт')]),
            ('closed', ['close'] * 2, [('4', 'Закрыт')]),
            ('both', ['open'] * 3 + ['close'] * 2, [('1', 'Открыт'), ('4', 'Закрыт')]),
        ):
            argv = ['misp_closed_to_google.py', '--from-date', '2026-10-02', '--to-date', '2026-10-03',
                    '--scope', 'zu', '--status', status, '--sharing-group-id', '0200']
            with self.subTest(status=status), redirect_stdout(StringIO()), patch('sys.argv', argv), \
                    patch.dict('os.environ', {'MISP_URL': 'https://example.test', 'MISP_KEY': 'test',
                               'OPEN_TAG': 'open', 'CLOSED_TAG': 'close', 'GOOGLE_SPREADSHEET_ID': 'test',
                               'GOOGLE_SHEET_NAME': 'ЦА', 'GOOGLE_CREDENTIALS_FILE': 'test.json'}, clear=True), \
                    patch.object(exporter, 'load_dotenv'), patch.object(exporter.time, 'sleep'), \
                    patch.object(exporter, 'request_json', side_effect=search) as request, \
                    patch.object(exporter, 'fetch_event_discussion', return_value=('', '')) as discussion, \
                    patch.object(exporter, 'build_sheets_service'), patch.object(exporter, 'ensure_sheet'), \
                    patch.object(exporter, 'sync_rows', return_value=(0, len(expected), 0)) as sync:
                exporter.main()

                self.assertEqual([call.args[2]['tags'] for call in request.call_args_list], tags)
                self.assertEqual([call.kwargs['event_id'] for call in discussion.call_args_list],
                                 [key for key, _ in expected])
                self.assertEqual(sync.call_args.args[2], 'ЦА — ЗУ')
                self.assertEqual([(row[0], row[-1]) for row in sync.call_args.args[3]], expected)
                self.assertTrue(sync.call_args.kwargs['include_status'])

    def test_zu_sheet_updates_existing_rows_and_writes_status_without_clearing_columns(self):
        service = MagicMock()
        values = service.spreadsheets().values()
        values.get.return_value.execute.return_value = {'values': [['1']]}
        rows = [['1', '', '', '', '', '', 'Закрыт'], ['2', '', '', '', '', '', 'Открыт']]

        with patch.object(exporter, 'apply_month_colors') as colors:
            result = exporter.sync_rows(service, 'sheet-id', 'ЗУ', rows, include_status=True)

        self.assertEqual(result, (1, 1, 0))
        self.assertEqual(values.update.call_args.kwargs['body']['values'][0][-1], 'Статус')
        self.assertEqual(values.batchUpdate.call_args.kwargs['body']['data'],
                         [{'range': "'ЗУ'!A2:G2", 'values': [rows[0]]}])
        self.assertEqual(values.append.call_args.kwargs['range'], "'ЗУ'!A:G")
        values.clear.assert_not_called()
        colors.assert_called_once_with(service, 'sheet-id', 'ЗУ', 7)

    def test_checkpoint_is_saved_without_google_and_can_retry_after_tls_error(self):
        case = dict(event('1', '200'), date='2026-10-02', info='Test')
        with TemporaryDirectory() as folder, redirect_stdout(StringIO()), patch.object(exporter, 'load_dotenv'):
            path = Path(folder) / '.zu_exports' / '7.json'
            collect = ['misp_closed_to_google.py', '--from-date', '2026-10-02', '--to-date', '2026-10-03',
                       '--scope', 'zu', '--sharing-group-id', '200', '--save-zu-snapshot', str(path)]
            with patch('sys.argv', collect), \
                    patch.dict('os.environ', {'MISP_URL': 'https://example.test', 'MISP_KEY': 'test'}, clear=True), \
                    patch.object(exporter.time, 'sleep'), \
                    patch.object(exporter, 'fetch_cases', side_effect=[{'1': case}, {}]), \
                    patch.object(exporter, 'fetch_event_discussion', return_value=('Ответ', '2026-10-02')), \
                    patch.object(exporter, 'export_to_google') as google:
                exporter.main()
                saved = path.read_bytes()
                exporter.main()
                self.assertEqual(path.read_bytes(), saved)
                google.assert_not_called()

            upload = ['misp_closed_to_google.py', '--load-zu-snapshot', str(path)]
            with patch('sys.argv', upload), patch.dict('os.environ', {}, clear=True), \
                    patch.object(exporter, 'fetch_cases') as fetch, \
                    patch.object(exporter, 'export_to_google',
                                 side_effect=[SSLCertVerificationError('certificate verify failed'), None]) as google:
                with self.assertRaises(SystemExit) as error:
                    exporter.main()
                self.assertEqual(error.exception.code, 1)
                self.assertEqual(path.read_bytes(), saved)
                exporter.main()
                fetch.assert_not_called()
                self.assertEqual(google.call_count, 2)
                self.assertEqual(google.call_args.args[0][0][-1], 'Закрыт')
                self.assertTrue(google.call_args.kwargs['is_zu'])

    def test_comment_rechecks_zu_scope_before_write(self):
        client = Mock()
        client.get_case.side_effect = ValueError('not ZU')
        with patch.object(bot, 'ZuMispClient', return_value=client):
            with self.assertRaises(ValueError):
                bot.publish_case_comment('123', 'test', 'zu')
        client.publish_comment.assert_not_called()
        client.close.assert_called_once()


class ZuExportBotTests(unittest.IsolatedAsyncioTestCase):
    async def test_zu_export_uses_today_and_splits_ethernet_collection_from_wifi_upload(self):
        user = User(id=7, is_bot=False, first_name='Test')
        message = Message(message_id=1, date=datetime.now(), chat=Chat(id=7, type='private'), from_user=user)
        telegram = AsyncMock()

        async def callback(action):
            query = SimpleNamespace(data=action, message=message, from_user=user, answer=AsyncMock())
            await bot.callback_router(query, telegram)

        async def send(text):
            await bot.text_message(message.model_copy(update={'text': text}), telegram)

        async def run_script(script, *args):
            if "--save-zu-snapshot" in args:
                ZuExportSnapshot('a' * 32, args[1], args[3], 'all', '200',
                                 [['1', args[1], '', '', '', '', 'Открыт']]).save(Path(args[-1]))
                return 0, 'Сохранено'
            return 1, 'Ошибка: certificate verify failed'

        with TemporaryDirectory() as folder, patch.object(bot, 'BASE_DIR', Path(folder)), \
                patch.dict(bot.USER_DATA, {}, clear=True), patch.object(bot, 'is_allowed', return_value=True), \
                patch.object(bot, 'track_message'), patch.object(bot, 'send_temporary', AsyncMock()) as reply, \
                patch.object(bot, 'edit_message', AsyncMock()) as edit, \
                patch('bot_zu_export.datetime', wraps=datetime) as clock, \
                patch.object(bot, 'run_subprocess_script', AsyncMock(side_effect=run_script)) as run:
            clock.now.return_value = datetime(2026, 10, 2, 23, 59)
            await callback('misp:closed_zu')
            status_buttons = edit.call_args.args[2].inline_keyboard[:4]
            self.assertEqual([row[0].text for row in status_buttons], ['Open', 'Close', 'Ongoing', 'Все'])
            await callback(status_buttons[-1][0].callback_data)
            await callback(edit.call_args.args[2].inline_keyboard[0][0].callback_data)
            await send('!125')
            self.assertEqual(bot.session(user.id)['state'], 'zu_report_group')
            await send('200')
            await send('03.10.2026')
            self.assertEqual(bot.session(user.id)['state'], 'zu_report_first')
            self.assertIn('Начальная дата не может быть позже сегодняшней', reply.call_args.args[2])
            await send('02.10.2026')
            self.assertIn('02.10.2026 — 02.10.2026', reply.call_args.args[2])

            async def choose_google():
                destination = reply.call_args.args[3].inline_keyboard[1][0]
                self.assertEqual(destination.text, 'В Google Таблицы')
                await callback(destination.callback_data)
                return edit.call_args.args[2].inline_keyboard[0][0]

            button = await choose_google()
            self.assertEqual(button.text, 'Кабель подключён, Wi-Fi отключён')
            await callback('report:run_zu:' + bot.session(user.id)['report_token'])
            run.assert_not_awaited()

            clock.now.return_value = datetime(2026, 10, 3, 0, 1)
            await callback(button.callback_data)
            run.assert_not_awaited()
            self.assertIn('02.10.2026 — 03.10.2026', reply.call_args.args[2])
            button = await choose_google()
            await callback(button.callback_data)
            await callback(button.callback_data)
            path = bot.ZU_EXPORT.snapshot_path(user.id)
            run.assert_awaited_once_with('misp_closed_to_google.py', '--from-date', '2026-10-02',
                '--to-date', '2026-10-03', '--scope', 'zu', '--status', 'all', '--sharing-group-id', '200',
                '--save-zu-snapshot', str(path))
            self.assertIn('Кейсов в контрольной точке: 1', reply.call_args.args[2])
            wifi = reply.call_args.args[3].inline_keyboard[0][0]
            self.assertEqual(wifi.text, 'Wi-Fi подключён — выгрузить в Google')
            await callback(wifi.callback_data)
            self.assertIn('Данные сохранены', reply.call_args.args[2])
            saved = path.read_bytes()

            bot.USER_DATA.clear()
            run.side_effect = None
            run.return_value = (0, 'Добавлено в Google Таблицу: 1')
            await callback('report:zu_saved')
            google = reply.call_args.args[3].inline_keyboard[1][0]
            await callback(google.callback_data)
            self.assertEqual(run.await_count, 2)
            await callback(reply.call_args.args[3].inline_keyboard[0][0].callback_data)
            run.assert_awaited_with('misp_closed_to_google.py', '--load-zu-snapshot', str(path))
            self.assertEqual(run.await_count, 3)
            self.assertEqual(path.read_bytes(), saved)
            self.assertIn('Добавлено в Google Таблицу: 1', reply.call_args.args[2])

    async def test_local_xlsx_is_written_after_misp_and_sent_without_wifi_step(self):
        user = User(id=7, is_bot=False, first_name='Test')
        message = Message(message_id=1, date=datetime.now(), chat=Chat(id=7, type='private'), from_user=user)
        telegram = AsyncMock()
        snapshot = ZuExportSnapshot('b' * 32, '2026-10-02', '2026-10-03', 'open', '200',
                                    [['1', '2026-10-02', '=1+1', '', 'Текст', '', 'Открыт']])

        async def collect(script, *args):
            self.assertIn('--save-zu-snapshot', args)
            snapshot.save(Path(args[-1]))
            return 0, 'Сохранено'

        with TemporaryDirectory() as folder, patch.object(bot, 'BASE_DIR', Path(folder)), \
                patch.dict(bot.USER_DATA, {}, clear=True), patch.object(bot, 'is_allowed', return_value=True), \
                patch.object(bot, 'track_message'), patch.object(bot, 'send_temporary', AsyncMock()), \
                patch('bot_zu_export.datetime', wraps=datetime) as clock, \
                patch.object(bot, 'run_subprocess_script', AsyncMock(side_effect=collect)) as run:
            clock.now.return_value = datetime(2026, 10, 3)
            bot.session(user.id).update(state='zu_report_confirm', report_token='test', report_destination='xlsx',
                report_status='open', report_group_id='200', report_dates=['2026-10-02', '2026-10-03'])
            query = SimpleNamespace(data='report:zu_network_ready:test', message=message, from_user=user, answer=AsyncMock())
            await bot.callback_router(query, telegram)
            run.assert_awaited_once()
            telegram.send_document.assert_awaited_once()
            document = telegram.send_document.call_args.args[1]
            path = Path(document.path)
            self.assertEqual(path.parent, Path(folder) / 'reports')
            workbook = load_workbook(path)
            try:
                sheet = workbook['Кейсы ЗУ']
                self.assertEqual(sheet['G2'].value, 'Открыт')
                self.assertEqual(sheet['C2'].value, '=1+1')
                self.assertEqual(sheet['C2'].data_type, 's')
            finally:
                workbook.close()


class CaExportTests(unittest.TestCase):
    def test_ca_snapshot_applies_status_group_and_event_month_filters(self):
        def record(key, group, day, *tags):
            return {'Event': dict(event(key, group, ''), date=day, Tag=[{'name': tag} for tag in tags])}

        events = {
            'open': [record('1', '125', '2024-02-01', 'open'), record('2', '777', '2024-02-01', 'open'),
                     record('3', '125', '2024-01-31', 'open'), record('4', '125', '2024-02-29', 'open', 'close')],
            'ongoing': [record('4', '125', '2024-02-29', 'ongoing', 'close'),
                        record('6', '125', '2024-02-29', 'ongoing')],
            'close': [record('4', '125', '2024-02-29', 'close'), record('5', '125', '2024-03-01', 'close')],
        }

        def search(session, url, payload, verify_ssl):
            self.assertEqual(payload['sharinggroup'], '125')
            self.assertEqual((payload['from'], payload['to']), ('2024-02-01', '2024-02-29'))
            return {'response': events[payload['tags']] if payload['page'] == 1 else []}

        for status, expected in (
            ('open', [('1', 'Открыт')]),
            ('close', [('4', 'Закрыт')]),
            ('ongoing', [('6', 'В работе')]),
            ('all', [('1', 'Открыт'), ('4', 'Закрыт'), ('6', 'В работе')]),
            ('both', [('1', 'Открыт'), ('4', 'Закрыт')]),
        ):
            with self.subTest(status=status), TemporaryDirectory() as folder, redirect_stdout(StringIO()), \
                    patch.dict('os.environ', {'MISP_URL': 'https://example.test', 'MISP_KEY': 'test',
                                            'OPEN_TAG': 'open', 'ONGOING_TAG': 'ongoing', 'CLOSED_TAG': 'close'},
                                clear=True), \
                    patch.object(exporter, 'load_dotenv'), patch.object(exporter.time, 'sleep'), \
                    patch.object(exporter, 'request_json', side_effect=search), \
                    patch.object(exporter, 'fetch_event_discussion', return_value=('', '')) as discussion, \
                    patch.object(exporter, 'export_to_google') as google:
                path = Path(folder) / 'ca.json'
                argv = ['misp_closed_to_google.py', '--scope', 'ca', '--status', status, '--from-date', '2024-02-01',
                        '--to-date', '2024-02-29', '--save-ca-snapshot', str(path)]
                with patch('sys.argv', argv):
                    exporter.main()
                snapshot = CaseExportSnapshot.load(path, scope='ca')
                self.assertEqual([(row[0], row[-1]) for row in snapshot.rows], expected)
                self.assertEqual([call.kwargs['event_id'] for call in discussion.call_args_list],
                                 [key for key, _ in expected])
                google.assert_not_called()
                with self.assertRaises(ValueError):
                    ZuExportSnapshot.load(path)
                with patch('sys.argv', ['misp_closed_to_google.py', '--load-ca-snapshot', str(path)]), \
                        patch.dict('os.environ', {}, clear=True):
                    exporter.main()
                google.assert_called_once_with(snapshot.rows, is_zu=False, include_status=True)

    def test_internal_snapshot_uses_only_internal_credentials_and_cannot_upload_to_external_sheet(self):
        settings = {'MISP_URL': 'https://external.test', 'MISP_KEY': 'external-key',
                    'MISP_URL_INTERNAL': 'https://internal.test', 'MISP_KEY_INTERAL': 'internal-key',
                    'SHARING_GROUP_ID_INTERNAL': '700'}

        def search(session, url, payload, verify_ssl):
            self.assertEqual(url, 'https://internal.test/events/restSearch')
            self.assertEqual(session.headers['Authorization'], 'internal-key')
            self.assertEqual(payload['sharinggroup'], '700')
            self.assertEqual(payload['tags'], 'status:type="ongoing"')
            case = dict(event('1', 700, ''), date='2026-02-28')
            return {'response': [{'Event': case}] if payload['page'] == 1 else []}

        with TemporaryDirectory() as folder, redirect_stdout(StringIO()), patch.dict('os.environ', settings, clear=True), \
                patch.object(exporter, 'load_dotenv'), patch.object(exporter.time, 'sleep'), \
                patch.object(exporter, 'request_json', side_effect=search) as request, \
                patch.object(exporter, 'fetch_event_discussion', return_value=('', '')), \
                patch.object(exporter, 'export_to_google') as google:
            path = Path(folder) / 'internal.json'
            argv = ['misp_closed_to_google.py', '--misp-source', 'internal', '--status', 'ongoing',
                    '--from-date', '2026-02-01', '--to-date', '2026-02-28', '--save-ca-snapshot', str(path)]
            with patch('sys.argv', argv):
                with patch.dict('os.environ', {'MISP_KEY_INTERAL': ''}):
                    with self.assertRaises(SystemExit):
                        exporter.main()
                request.assert_not_called()
                exporter.main()
            snapshot = CaseExportSnapshot.load(path, scope='ca', source='internal')
            self.assertEqual(snapshot.rows[0][-1], 'В работе')
            with patch('sys.argv', ['misp_closed_to_google.py', '--load-ca-snapshot', str(path)]):
                with self.assertRaises(SystemExit):
                    exporter.main()
            google.assert_not_called()

    def test_snapshot_without_group_omits_filter_and_accepts_events_from_multiple_groups(self):
        settings = {'MISP_URL': 'https://external.test', 'MISP_KEY': 'external-key',
                    'MISP_URL_INTERNAL': 'https://internal.test', 'MISP_KEY_INTERNAL': 'internal-key',
                    'SHARING_GROUP_ID': '125', 'EXCLUDE_SHARING_GROUP_ID': '125'}
        pages = [
            [dict(event('1', '125', ''), date='2026-02-01')],
            [dict(event('2', '700', ''), date='2026-02-28')],
            [{'id': '3', 'date': '2026-02-28'}, {'id': '4', 'date': '2026-03-01'}],
            [],
        ]

        def search(session, url, payload, verify_ssl):
            self.assertNotIn('sharinggroup', payload)
            self.assertEqual(payload['tags'], 'status:type="open"')
            return {'response': [{'Event': case} for case in pages[payload['page'] - 1]]}

        for scope, source in (('ca', 'external'), ('ca', 'internal'), ('zu', 'external')):
            with self.subTest(scope=scope, source=source), TemporaryDirectory() as folder, redirect_stdout(StringIO()), \
                    patch.dict('os.environ', settings, clear=True), patch.object(exporter, 'load_dotenv'), \
                    patch.object(exporter.time, 'sleep'), patch.object(exporter, 'request_json', side_effect=search), \
                    patch.object(exporter, 'fetch_event_discussion', return_value=('', '')):
                path = Path(folder) / 'export.json'
                argv = ['misp_closed_to_google.py', '--scope', scope, '--misp-source', source,
                        '--status', 'open', '--from-date', '2026-02-01', '--to-date', '2026-02-28',
                        '--all-sharing-groups', f'--save-{scope}-snapshot', str(path)]
                with patch('sys.argv', argv):
                    exporter.main()
                snapshot = CaseExportSnapshot.load(path, scope=scope, source=source)
                self.assertIsNone(snapshot.sharing_group_id)
                self.assertEqual([row[0] for row in snapshot.rows], ['1', '2', '3'])

    def test_ca_google_export_targets_separate_status_sheet(self):
        service = MagicMock()
        values = service.spreadsheets().values()
        values.get.return_value.execute.return_value = {'values': [['1']]}
        rows = [['1', '', '', '', '', '', 'Открыт']]
        settings = {'GOOGLE_SPREADSHEET_ID': 'test', 'GOOGLE_SHEET_NAME': 'Закрытые кейсы',
                    'GOOGLE_CREDENTIALS_FILE': 'test.json'}
        with redirect_stdout(StringIO()), patch.dict('os.environ', settings, clear=True), \
                patch.object(exporter, 'build_sheets_service', return_value=service) as build, \
                patch.object(exporter, 'ensure_sheet') as ensure, patch.object(exporter, 'apply_month_colors'):
            exporter.export_to_google(rows, is_zu=False, include_status=True)
            ensure.assert_called_once_with(service, 'test', 'Кейсы ЦА')
            self.assertEqual(values.update.call_args.kwargs['body']['values'][0][-1], 'Статус')
            self.assertEqual(values.batchUpdate.call_args.kwargs['body']['data'],
                             [{'range': "'Кейсы ЦА'!A2:G2", 'values': rows}])
            values.clear.assert_not_called()
            with patch.dict('os.environ', {'GOOGLE_CA_SHEET_NAME': 'закрытые кейсы'}):
                with self.assertRaises(ValueError):
                    exporter.export_to_google(rows, is_zu=False, include_status=True)
            build.assert_called_once()


class CaExportBotTests(unittest.IsolatedAsyncioTestCase):
    async def test_ca_menu_month_range_and_both_destinations(self):
        user = User(id=7, is_bot=False, first_name='Test')
        message = Message(message_id=1, date=datetime.now(), chat=Chat(id=7, type='private'), from_user=user)
        telegram = AsyncMock()

        async def callback(action):
            query = SimpleNamespace(data=action, message=message, from_user=user, answer=AsyncMock())
            await bot.callback_router(query, telegram)

        async def send(text):
            await bot.text_message(message.model_copy(update={'text': text}), telegram)

        async def collect(script, *args):
            CaseExportSnapshot('c' * 32, '2025-12-01', '2026-02-28', 'all', None,
                               [['1', '2026-02-27', '', '', '', '', 'Закрыт']], scope='ca').save(Path(args[-1]))
            return 0, 'Сохранено'

        with TemporaryDirectory() as folder, patch.object(bot, 'BASE_DIR', Path(folder)), \
                patch.dict(bot.USER_DATA, {}, clear=True), patch.object(bot, 'is_allowed', return_value=True), \
                patch.dict('os.environ', {'SHARING_GROUP_ID': '126'}), patch.object(bot, 'track_message'), \
                patch.object(bot, 'send_temporary', AsyncMock()) as reply, \
                patch.object(bot, 'edit_message', AsyncMock()) as edit, \
                patch.object(bot, 'run_subprocess_script', AsyncMock(side_effect=collect)) as run:
            await callback('menu:misp')
            menu = edit.call_args.args[2].inline_keyboard
            ca_button = next(button for row in menu for button in row
                             if button.callback_data == bot.CA_EXPORT.menu_action)
            await callback(ca_button.callback_data)
            statuses = [row[0] for row in edit.call_args.args[2].inline_keyboard[:4]]
            self.assertEqual([button.text for button in statuses], ['Open', 'Close', 'Ongoing', 'Все'])
            await callback(statuses[-1].callback_data)
            group_buttons = edit.call_args.args[2].inline_keyboard
            self.assertEqual([row[0].text for row in group_buttons[:2]], ['Ввести Sharing Group ID', 'Без фильтра'])
            await callback(group_buttons[1][0].callback_data)
            await send('12.2025')
            await send('11.2025')
            self.assertIn('конец не раньше начала', reply.call_args.args[2])
            await send('02.2026')
            self.assertIn('01.12.2025 — 28.02.2026', reply.call_args.args[2])
            self.assertIn('Sharing Group: без фильтра', reply.call_args.args[2])
            await callback(reply.call_args.args[3].inline_keyboard[0][0].callback_data)
            run.assert_not_awaited()
            ready = edit.call_args.args[2].inline_keyboard[0][0].callback_data
            await callback(ready)
            await callback(ready)
            path = bot.CA_EXPORT.snapshot_path(user.id)
            run.assert_awaited_once_with('misp_closed_to_google.py', '--from-date', '2025-12-01',
                '--to-date', '2026-02-28', '--scope', 'ca', '--status', 'all', '--all-sharing-groups',
                '--save-ca-snapshot', str(path))
            self.assertFalse(bot.ZU_EXPORT.snapshot_path(user.id).exists())
            document = telegram.send_document.call_args.args[1]
            workbook = load_workbook(document.path)
            try:
                self.assertEqual(workbook['Кейсы ЦА']['G2'].value, 'Закрыт')
            finally:
                workbook.close()

            bot.USER_DATA.clear()
            run.side_effect = None
            run.return_value = (0, 'Добавлено в Google Таблицу: 1')
            await callback('report:ca_saved')
            self.assertIn('Sharing Group: без фильтра', reply.call_args.args[2])
            await callback(reply.call_args.args[3].inline_keyboard[1][0].callback_data)
            run.assert_awaited_once()
            await callback(reply.call_args.args[3].inline_keyboard[0][0].callback_data)
            run.assert_awaited_with('misp_closed_to_google.py', '--load-ca-snapshot', str(path))

    async def test_internal_menu_asks_for_group_and_exports_one_excel_file(self):
        user = User(id=7, is_bot=False, first_name='Test')
        message = Message(message_id=1, date=datetime.now(), chat=Chat(id=7, type='private'), from_user=user)
        telegram = AsyncMock()

        async def callback(action):
            self.assertLessEqual(len(action.encode()), 64)
            query = SimpleNamespace(data=action, message=message, from_user=user, answer=AsyncMock())
            await bot.callback_router(query, telegram)

        async def collect(script, *args):
            rows = [['1', '2026-02-01', '', '', '', '', 'Открыт'],
                    ['2', '2026-02-02', '', '', '', '', 'Закрыт'],
                    ['3', '2026-02-03', '', '', '', '', 'В работе']]
            CaseExportSnapshot('d' * 32, '2026-02-01', '2026-02-28', 'all', '700', rows, scope='ca',
                               source='internal').save(Path(args[args.index('--save-ca-snapshot') + 1]))
            return 0, 'Сохранено'

        with TemporaryDirectory() as folder, patch.object(bot, 'BASE_DIR', Path(folder)), \
                patch.dict(bot.USER_DATA, {}, clear=True), patch.object(bot, 'is_allowed', return_value=True), \
                patch.dict('os.environ', {'SHARING_GROUP_ID_INTERNAL': ''}), patch.object(bot, 'track_message'), \
                patch.object(bot, 'send_temporary', AsyncMock()) as reply, \
                patch.object(bot, 'edit_message', AsyncMock()) as edit, \
                patch.object(bot, 'run_subprocess_script', AsyncMock(side_effect=collect)) as run:
            await callback('menu:misp')
            menu = edit.call_args.args[2].inline_keyboard
            internal = next(button for row in menu for button in row if 'внутренняя сеть' in button.text)
            await callback(internal.callback_data)
            statuses = [row[0] for row in edit.call_args.args[2].inline_keyboard[:4]]
            self.assertEqual([button.text for button in statuses], ['Open', 'Close', 'Ongoing', 'Все'])
            await callback(statuses[-1].callback_data)
            await callback(edit.call_args.args[2].inline_keyboard[0][0].callback_data)
            self.assertIn('Введите Sharing Group ID', edit.call_args.args[1])
            for text in ('700', '02.2026', '02.2026'):
                await bot.text_message(message.model_copy(update={'text': text}), telegram)
            destinations = reply.call_args.args[3].inline_keyboard
            self.assertEqual([row[0].text for row in destinations], ['Локальный .xlsx', 'Отмена'])
            await callback(destinations[0][0].callback_data)
            await callback(edit.call_args.args[2].inline_keyboard[0][0].callback_data)
            path = bot.INTERNAL_EXPORT.snapshot_path(user.id)
            run.assert_awaited_once_with('misp_closed_to_google.py', '--from-date', '2026-02-01',
                '--to-date', '2026-02-28', '--scope', 'ca', '--status', 'all', '--sharing-group-id', '700',
                '--save-ca-snapshot', str(path), '--misp-source', 'internal')
            self.assertFalse(bot.CA_EXPORT.snapshot_path(user.id).exists())
            telegram.send_document.assert_awaited_once()
            workbook = load_workbook(telegram.send_document.call_args.args[1].path)
            try:
                self.assertEqual([cell.value for cell in workbook.active['G'][1:]], ['Открыт', 'Закрыт', 'В работе'])
            finally:
                workbook.close()
