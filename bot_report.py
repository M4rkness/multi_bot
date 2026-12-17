"""Interactive report workflow; no terminal prompts or snapshot files."""
import asyncio
import json
import os
from datetime import datetime
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from aiogram.types import FSInputFile

STATUSES = ('В процессе работы', 'Выполнено', 'Ожидание ответа')


class ReportFlow:
    def __init__(self, host):
        self.host = host
        self.jobs = {}
        self.tasks = set()
        self.lock = asyncio.Lock()
        self.path = host.BASE_DIR / '.telegram_report_settings.json'

    def limit(self):
        try:
            value = int(json.loads(self.path.read_text())['limit'])
            return value if 1 <= value <= 1000 else 10
        except (OSError, ValueError, KeyError, TypeError):
            return 10

    def menu(self):
        return self.host.keyboard([[('Создать отчёт', 'gen:start')],
            [('← MISP', 'menu:misp')]])

    def buttons(self, job, rows):
        return self.host.keyboard([[(label, f'gen:{job["token"]}:{action}') for label, action in row] for row in rows])

    async def say(self, bot, job, text, rows=None):
        await self.host.send_temporary(bot, job['chat'], text, self.buttons(job, rows) if rows else None)

    def launch(self, coro):
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def callback(self, query, bot, data):
        uid, chat = query.from_user.id, query.message.chat.id
        action = query.data.removeprefix('gen:')
        if action == 'menu':
            await self.host.send_temporary(bot, chat, 'Generate Report (24h)\nMISP: комментарии за сегодня с 00:00. '
                'Лимит ограничивает число проверенных закрытых кейсов. Браузер Trellix открывается на компьютере бота.', self.menu())
            return
        if action == 'limit':
            data['state'] = 'gen_limit'
            await self.host.send_temporary(bot, chat, 'Введите общий лимит MISP: от 1 до 1000.')
            return
        if action == 'start':
            if uid in self.jobs:
                await self.say(bot, self.jobs[uid], 'Отчёт уже начат.', [[('Продолжить', 'resume'), ('Отменить', 'cancel')]])
                return
            job = dict(token=uuid4().hex[:12], chat=chat, uid=uid, stage='network', limit=self.limit(), ca=[], zu=[])
            self.jobs[uid] = job
            await self.prompt(bot, job)
            return
        job = self.jobs.get(uid)
        if not job or action.split(':')[0] != job['token'] or chat != job['chat']:
            return
        action = action.split(':', 1)[1]
        stage = job['stage']
        if action == 'cancel':
            if stage in ('misp', 'trellix', 'sending'):
                await self.say(bot, job, 'Дождитесь завершения текущего этапа.')
                return
            self.jobs.pop(uid, None)
            data.pop('state', None)
            await self.say(bot, job, 'Генерация отменена.')
        elif action == 'resume':
            await self.prompt(bot, job)
        elif action == 'network' and stage == 'network':
            job['stage'] = 'misp'
            self.launch(self.collect_misp(bot, job))
        elif action in ('vpn', 'skip') and stage == 'vpn':
            job['stage'] = 'trellix'
            if action == 'skip':
                job['dashboard'] = None
                job['stage'] = 'ca'
                await self.prompt(bot, job)
            else:
                self.launch(self.collect_trellix(bot, job))
        elif action in ('add', 'next') and stage in ('ca', 'zu'):
            if action == 'next':
                job['stage'] = 'zu' if stage == 'ca' else 'ready'
                await self.prompt(bot, job)
            else:
                job['kind'] = stage
                job['stage'] = 'place'
                data['state'] = 'gen_text'
                await self.say(bot, job, 'Введите кабинет:' if stage == 'ca' else 'Введите город:')
        elif action.startswith('status') and stage == 'status':
            index = int(action[-1])
            if index not in range(len(STATUSES)):
                return
            job['draft']['status'] = STATUSES[index]
            job['stage'] = 'comment'
            data['state'] = 'gen_text'
            await self.say(bot, job, 'Введите комментарий к заявке (или «-», если пусто):')
        elif action == 'send' and stage == 'ready':
            job['stage'] = 'sending'
            self.launch(self.send(bot, job))

    async def text(self, message, bot, data):
        if data.get('state') == 'gen_limit':
            try:
                limit = int(message.text.strip())
                if not 1 <= limit <= 1000:
                    raise ValueError
            except ValueError:
                await self.host.send_temporary(bot, message.chat.id, 'Нужно целое число от 1 до 1000.')
                return
            temp = self.path.with_suffix('.tmp')
            temp.write_text(json.dumps({'limit': limit}))
            temp.replace(self.path)
            data.pop('state', None)
            await self.host.send_temporary(bot, message.chat.id, f'Общий лимит сохранён: {limit}', self.host.settings_keyboard('misp'))
            return
        job = self.jobs.get(message.from_user.id)
        if not job or job['chat'] != message.chat.id:
            return
        value = message.text.strip()
        if not value or len(value) > 3000:
            await self.say(bot, job, 'Введите от 1 до 3000 символов.')
            return
        if job['stage'] == 'place':
            job['draft'] = {'place': value}
            job['stage'] = 'status'
            data.pop('state', None)
            await self.say(bot, job, 'Статус заявки:', [[(label, f'status{i}')] for i, label in enumerate(STATUSES)])
        elif job['stage'] == 'comment':
            job['draft']['comment'] = '' if value == '-' else value
            job[job['kind']].append(job.pop('draft'))
            job['stage'] = job['kind']
            data.pop('state', None)
            await self.prompt(bot, job)

    async def prompt(self, bot, job):
        stage = job['stage']
        if stage == 'network':
            await self.say(bot, job, 'Перед сбором MISP подключите внешний Ethernet-кабель и отключите VPN '
                'на компьютере, где работает бот. После подготовки подтвердите начало.',
                [[('Кабель подключён, VPN отключён', 'network')], [('Отменить', 'cancel')]])
        elif stage == 'vpn':
            await self.say(bot, job, 'MISP собран. Подключите VPN Trellix на компьютере бота.',
                [[('VPN подключён', 'vpn')], [('Без Trellix', 'skip')], [('Отменить', 'cancel')]])
        elif stage in ('ca', 'zu'):
            await self.say(bot, job, f'Заявки {"ЦА" if stage == "ca" else "ЗУ"}: добавлено {len(job[stage])}.',
                [[('Добавить заявку', 'add'), ('Далее / нет заявок', 'next')], [('Отменить', 'cancel')]])
        elif stage == 'ready':
            await self.say(bot, job, f'В отчёте: MISP {len(job["rows"])}; ЦА {len(job["ca"])}; ЗУ {len(job["zu"])}.',
                [[('Получить Excel', 'send')], [('Отменить', 'cancel')]])
        elif stage == 'status':
            await self.say(bot, job, 'Статус заявки:', [[(label, f'status{i}')] for i, label in enumerate(STATUSES)])
        elif stage in ('place', 'comment'):
            self.host.session(job['uid'])['state'] = 'gen_text'
            await self.say(bot, job, 'Введите кабинет / город:' if stage == 'place' else 'Введите комментарий (или «-»):')
        else:
            await self.say(bot, job, f'Текущий этап: {stage}.')

    async def collect_misp(self, bot, job):
        try:
            await self.say(bot, job, f'Сбор MISP: до {job["limit"]} кейсов. Это может занять несколько минут.')
            async with self.lock:
                def collect():
                    from closed_daily_report import ClosedMisp, select_cases
                    tz = ZoneInfo(os.getenv('REPORT_TIMEZONE', 'Asia/Almaty'))
                    log_tz = ZoneInfo(os.environ['MISP_TIMEZONE'])
                    end = datetime.now(tz)
                    start = end.replace(hour=0, minute=0, second=0, microsecond=0)
                    tag = os.getenv('CLOSED_TAG', 'status:type="close"')
                    client = ClosedMisp()
                    try:
                        events = client.collect_closed(start, end, 'published', log_tz, tag, job['limit'])
                    finally:
                        client.session.close()
                    rows, unknown, excluded = select_cases(events, start, end, 'published', log_tz, tag)
                    return dict(start=start, end=end, rows=rows, unknown=unknown, excluded=excluded)
                job.update(await asyncio.to_thread(collect))
            job['stage'] = 'vpn'
            await self.say(bot, job, f'Подошло за сегодня: {len(job["rows"])}. Без подходящего комментария: {len(job["unknown"])}.')
            await self.prompt(bot, job)
        except Exception as exc:
            self.jobs.pop(job['uid'], None)
            await self.say(bot, job, f'Ошибка сбора MISP: {type(exc).__name__}. Подробности в журнале бота.')
            self.host.LOGGER.exception('Report MISP failed')

    async def collect_trellix(self, bot, job):
        try:
            await self.say(bot, job, 'Открываю Trellix на компьютере бота. Ожидаю дашборд и загрузку списка инцидентов.')
            async with self.lock:
                def collect():
                    from trellix_report import collect_browser_stats
                    from closed_daily_report import dashboard_snapshot
                    return collect_browser_stats(job['end'].date(), processor=lambda charts:
                        dashboard_snapshot(charts, datetime.now(job['end'].tzinfo), allow_drilldown=True))
                job['dashboard'] = await asyncio.to_thread(collect)
            job['stage'] = 'ca'
            await self.say(bot, job, f'Trellix: всего {job["dashboard"]["total"]}.')
            await self.prompt(bot, job)
        except Exception:
            self.host.LOGGER.exception('Report Trellix failed')
            # Не отправляем второй одинаковый запрос VPN: исходная клавиатура
            # уже остаётся у пользователя и позволяет повторить этап.
            job['stage'] = 'vpn'
            await self.say(bot, job, 'Trellix не удалось прочитать. Проверьте VPN и журнал бота; нажмите «VPN подключён» в предыдущем сообщении для повтора.')

    async def send(self, bot, job):
        try:
            from closed_daily_report import create_workbook
            report_dir = self.host.BASE_DIR / 'files'
            report_dir.mkdir(parents=True, exist_ok=True)
            path = report_dir / f'report_{job["end"]:%Y-%m-%d}_{uuid4().hex[:8]}.xlsx'
            await asyncio.to_thread(create_workbook, path, job['start'], job['end'], job['rows'],
                job['dashboard'], job['unknown'], job['excluded'], 'published',
                ca_rows=job['ca'], zu_rows=job['zu'], test_limit=job['limit'])
            message = await bot.send_document(job['chat'], FSInputFile(path),
                caption=f'Отчёт за {job["end"]:%d.%m.%Y}')
            self.host.track_message(message)
            self.jobs.pop(job['uid'], None)
        except Exception:
            self.host.LOGGER.exception('Report delivery failed')
            job['stage'] = 'ready'
            await self.say(bot, job, 'Не удалось создать или отправить Excel. Можно повторить.')
            await self.prompt(bot, job)
