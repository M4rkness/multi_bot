"""Telegram workflow for collecting MISP cases and exporting the saved result."""
import asyncio
from datetime import date, datetime
from secrets import token_hex

from aiogram.exceptions import TelegramAPIError
from aiogram.types import FSInputFile

from report_period import month_range, parse_month
from zu_cases import parse_sharing_group_id
from zu_export_files import CASE_SCOPE_LABELS, CASE_STATUS_DESCRIPTIONS, CASE_STATUS_OPTIONS, CaseExportSnapshot


DESTINATIONS = {"xlsx": "Локальный .xlsx", "google": "В Google Таблицы"}
EXPORT_SCRIPT = "misp_closed_to_google.py"
CANCEL = [("Отмена", "menu:misp")]


class CaseExportFlow:
    def __init__(self, host, scope, *, internal=False):
        self.host = host
        self.scope = scope
        self.label = CASE_SCOPE_LABELS[scope]
        self.internal = internal
        self.source = "internal" if internal else "external"
        self.network_label = "внутренняя сеть" if internal else "внешняя сеть"
        self.title = f"MISP Cases {scope.upper()} (Month) — {self.network_label}"
        self.menu_action = "misp:closed_zu" if scope == "zu" else "misp:cases_ca"
        if internal:
            self.menu_action = "misp:cases_internal"
        flow = "internal" if internal else scope
        self.state_prefix = f"{flow}_report_"
        self.input_states = {f"{self.state_prefix}{step}" for step in ("group_choice", "group", "first", "last")}
        self.callback_prefix = f"report:{flow}_"
        self.saved = [("Последняя сохранённая выгрузка", f"{self.callback_prefix}saved")]
        self.destinations = {"xlsx": DESTINATIONS["xlsx"]} if internal else DESTINATIONS

    def snapshot_path(self, user_id):
        directory = self.host.BASE_DIR / f".{self.scope}_exports"
        if self.internal:
            directory /= "internal"
        return directory / f"{user_id}.json"

    async def read_snapshot(self, path):
        try:
            return await asyncio.to_thread(CaseExportSnapshot.load, path, scope=self.scope, source=self.source)
        except FileNotFoundError:
            return None

    def describe(self, status, group_id, first, last):
        group = f"Sharing Group ID: {group_id}" if group_id is not None else "Sharing Group: без фильтра"
        return (f"MISP: {self.network_label}\nСтатусы: {CASE_STATUS_DESCRIPTIONS[status]}\n"
                f"{group}\n"
                f"Дата события: {first:%d.%m.%Y} — {last:%d.%m.%Y} (включительно)")

    def describe_snapshot(self, snapshot):
        return (f"Кейсов в контрольной точке: {len(snapshot.rows)}\n"
                + self.describe(snapshot.status, snapshot.sharing_group_id,
                                date.fromisoformat(snapshot.from_date), date.fromisoformat(snapshot.to_date)))

    async def choose_destination(self, bot, chat, data, first, last):
        if first > last:
            data["state"] = f"{self.state_prefix}first"
            await self.host.send_temporary(bot, chat,
                f"Начальная дата не может быть позже сегодняшней ({last:%d.%m.%Y}).",
                self.host.keyboard([CANCEL]))
            return
        token = token_hex(12)  # Telegram limits callback_data to 64 bytes.
        data.update(state=f"{self.state_prefix}destination", report_token=token,
                    report_dates=[first.isoformat(), last.isoformat()])
        rows = [[(label, f"{self.callback_prefix}destination:{token}:{destination}")]
                for destination, label in self.destinations.items()]
        summary = self.describe(data["report_status"], data["report_group_id"], first, last)
        await self.host.send_temporary(bot, chat, summary + "\n\nКуда выгрузить кейсы?",
                                      self.host.keyboard(rows + [CANCEL]))

    async def text(self, message, bot, data):
        chat, text = message.chat.id, message.text.strip()
        if data["state"] == f"{self.state_prefix}group_choice":
            await self.host.send_temporary(bot, chat, "Выберите «Ввести Sharing Group ID» или «Без фильтра» кнопкой.")
            return
        if data["state"] == f"{self.state_prefix}group":
            try:
                group_id = parse_sharing_group_id(text)
            except ValueError as exc:
                await self.host.send_temporary(bot, chat, str(exc))
                return
            data.update(report_group_id=group_id, state=f"{self.state_prefix}first")
            await self.host.send_temporary(bot, chat, self.first_date_prompt(), self.host.keyboard([CANCEL]))
            return
        if self.scope == "ca":
            await self.month_text(bot, chat, text, data)
            return
        try:
            first = datetime.strptime(text, "%d.%m.%Y").date()
        except ValueError:
            await self.host.send_temporary(bot, chat, "Введите корректную дату в формате ДД.ММ.ГГГГ.")
            return
        await self.choose_destination(bot, chat, data, first, datetime.now(self.host.reminder_timezone()).date())

    async def month_text(self, bot, chat, text, data):
        try:
            if data["state"] == f"{self.state_prefix}first":
                parse_month(text)
                data.update(report_first=text, state=f"{self.state_prefix}last")
                await self.host.send_temporary(bot, chat,
                    "Введите последний месяц включительно (ММ.ГГГГ). Для одного месяца повторите первый.",
                    self.host.keyboard([CANCEL]))
                return
            first, last = month_range(data["report_first"], text)
        except ValueError as exc:
            await self.host.send_temporary(bot, chat, str(exc), self.host.keyboard([CANCEL]))
            return
        await self.choose_destination(bot, chat, data, date.fromisoformat(first), date.fromisoformat(last))

    async def callback(self, query, bot, data):
        action, message = query.data, query.message
        chat = message.chat.id
        if action == self.menu_action:
            self.host.clear_interactive_state(data)
            data["state"] = f"{self.state_prefix}status"
            rows = [[(label, f"{self.callback_prefix}status:{status}")]
                    for status, label in CASE_STATUS_OPTIONS.items()]
            await self.host.edit_message(message, f"{self.title}\nКакие кейсы выгрузить?",
                                         self.host.keyboard(rows + [self.saved, CANCEL]))
        elif action.startswith(f"{self.callback_prefix}status:"):
            status = action.removeprefix(f"{self.callback_prefix}status:")
            if data.get("state") != f"{self.state_prefix}status" or status not in CASE_STATUS_OPTIONS:
                return
            token = token_hex(12)
            data.update(report_status=status, state=f"{self.state_prefix}group_choice", report_token=token)
            await self.host.edit_message(message,
                f"Статусы: {CASE_STATUS_OPTIONS[status]}.\n"
                "Ограничить выгрузку одной Sharing Group? Без фильтра — все доступные кейсы за выбранный период.",
                self.host.keyboard([
                    [("Ввести Sharing Group ID", f"{self.callback_prefix}group:{token}:enter")],
                    [("Без фильтра", f"{self.callback_prefix}group:{token}:skip")],
                    CANCEL,
                ]))
        elif action.startswith(f"{self.callback_prefix}group:"):
            token, _, choice = action.removeprefix(f"{self.callback_prefix}group:").partition(":")
            if (data.get("state") != f"{self.state_prefix}group_choice" or token != data.get("report_token")
                    or choice not in {"enter", "skip"}):
                return
            if choice == "enter":
                data["state"] = f"{self.state_prefix}group"
                prompt = f"Введите Sharing Group ID для поиска ({self.network_label})."
            else:
                data.update(report_group_id=None, state=f"{self.state_prefix}first")
                prompt = f"Sharing Group: без фильтра.\n{self.first_date_prompt()}"
            await self.host.edit_message(message, prompt, self.host.keyboard([CANCEL]))
        elif action.startswith(f"{self.callback_prefix}destination:"):
            token, _, destination = action.removeprefix(f"{self.callback_prefix}destination:").partition(":")
            if (data.get("state") != f"{self.state_prefix}destination" or token != data.get("report_token")
                    or destination not in self.destinations):
                return
            data.update(state=f"{self.state_prefix}confirm", report_destination=destination)
            first, last = (date.fromisoformat(day) for day in data["report_dates"])
            summary = self.describe(data["report_status"], data["report_group_id"], first, last)
            prompt = ("На компьютере бота доступен MISP во внутренней сети?" if self.internal else
                      "На компьютере бота подключён внешний Ethernet-кабель и отключён Wi-Fi?")
            confirm = ("Внутренняя сеть подключена" if self.internal else "Кабель подключён, Wi-Fi отключён")
            await self.host.edit_message(message,
                f"{summary}\nНазначение: {self.destinations[destination]}\n\n"
                f"{prompt} Сбор MISP начнётся после подтверждения.",
                self.host.keyboard([[(confirm, f"{self.callback_prefix}network_ready:{token}")],
                                    CANCEL]))
        elif action.startswith(f"{self.callback_prefix}network_ready:"):
            if (data.get("state") != f"{self.state_prefix}confirm"
                    or action != f"{self.callback_prefix}network_ready:{data.get('report_token')}"):
                return
            if self.scope == "zu":
                first, last = data["report_dates"]
                today = datetime.now(self.host.reminder_timezone()).date()
                if last != today.isoformat():
                    await self.choose_destination(bot, chat, data, date.fromisoformat(first), today)
                    return
            await self.collect(bot, chat, query.from_user.id, data)
        else:
            await self.saved_action(bot, query, data)

    def first_date_prompt(self):
        if self.scope == "ca":
            return ("Выберите период от 1 до 12 месяцев. "
                    "Введите первый месяц: ММ.ГГГГ, например 01.2026.")
        return ("Введите начальную дату события в формате ДД.ММ.ГГГГ, например 01.10.2026. "
                "Конечная дата — сегодня.")

    async def collect(self, bot, chat, user_id, data):
        if data.get("task_running"):
            await self.host.send_temporary(bot, chat, "Другая задача уже выполняется.")
            return
        path = self.snapshot_path(user_id)
        first, last = data["report_dates"]
        status, group_id = data["report_status"], data["report_group_id"]
        destination = data["report_destination"]
        self.host.clear_interactive_state(data)
        data["task_running"] = True
        try:
            try:
                previous = await self.read_snapshot(path)
            except (OSError, ValueError):
                previous = None
            try:
                await self.host.send_temporary(bot, chat,
                    f"Собираю кейсы MISP ({self.network_label}). Дождитесь завершения сбора перед переключением сети.")
            except TelegramAPIError as exc:
                self.host.LOGGER.warning("%s collection notification failed: %s", self.scope, type(exc).__name__)
            args = ["--from-date", first, "--to-date", last, "--scope", self.scope, "--status", status]
            if group_id is None:
                args.append("--all-sharing-groups")
            else:
                args.extend(["--sharing-group-id", group_id])
            args.extend([f"--save-{self.scope}-snapshot", str(path)])
            if self.internal:
                args.extend(["--misp-source", self.source])
            code, output = await self.host.run_subprocess_script(EXPORT_SCRIPT, *args)
            if code:
                await self.export_error(bot, chat, "Сбор MISP не завершился.", code, output)
                return
            snapshot = await self.read_snapshot(path)
            if snapshot is None or (previous is not None and snapshot.key == previous.key):
                await self.host.send_temporary(bot, chat, "Кейсы с выбранными условиями не найдены.",
                                              self.host.keyboard([self.saved, CANCEL]))
            elif destination == "xlsx":
                await self.send_xlsx(bot, chat, snapshot)
            else:
                await self.show_wifi_prompt(bot, chat, snapshot)
        except (OSError, ValueError) as exc:
            self.host.LOGGER.exception("%s snapshot could not be read", self.scope)
            await self.host.send_temporary(bot, chat, str(exc), self.host.keyboard([self.saved, CANCEL]))
        finally:
            data["task_running"] = False

    async def saved_action(self, bot, query, data):
        action, chat = query.data, query.message.chat.id
        command, _, key = action.removeprefix(self.callback_prefix).partition(":")
        if command not in {"saved", "xlsx", "google", "wifi"}:
            return
        if self.internal and command not in {"saved", "xlsx"}:
            return
        if data.get("task_running"):
            await self.host.send_temporary(bot, chat, "Другая задача уже выполняется.")
            return
        path = self.snapshot_path(query.from_user.id)
        data["task_running"] = True
        try:
            snapshot = await self.read_snapshot(path)
            if snapshot is None:
                await self.host.send_temporary(bot, chat, "Сохранённой выгрузки пока нет.",
                                              self.host.keyboard([CANCEL]))
                return
            if command == "saved":
                self.host.clear_interactive_state(data)
                rows = [[(label, f"{self.callback_prefix}{destination}:{snapshot.key}")]
                        for destination, label in self.destinations.items()]
                await self.host.send_temporary(bot, chat,
                    self.describe_snapshot(snapshot) + "\n\nКуда выгрузить сохранённые кейсы?",
                    self.host.keyboard(rows + [CANCEL]))
            elif snapshot.key != key:
                await self.host.send_temporary(bot, chat, "Эта выгрузка устарела. Откройте последнюю сохранённую.",
                                              self.host.keyboard([self.saved, CANCEL]))
            elif command == "xlsx":
                await self.send_xlsx(bot, chat, snapshot)
            elif command == "google":
                await self.show_wifi_prompt(bot, chat, snapshot)
            else:
                await self.send_google(bot, chat, path)
        except (OSError, ValueError) as exc:
            self.host.LOGGER.exception("%s saved export failed", self.scope)
            await self.host.send_temporary(bot, chat, str(exc), self.host.keyboard([self.saved, CANCEL]))
        finally:
            data["task_running"] = False

    async def show_wifi_prompt(self, bot, chat, snapshot):
        await self.host.send_temporary(bot, chat,
            self.describe_snapshot(snapshot) + "\n\nДанные сохранены. На компьютере бота отключите внешний "
            "Ethernet-кабель и подключите Wi-Fi. Подтвердите, когда Wi-Fi будет подключён.",
            self.host.keyboard([[("Wi-Fi подключён — выгрузить в Google", f"{self.callback_prefix}wifi:{snapshot.key}")],
                                [("Вместо этого получить .xlsx", f"{self.callback_prefix}xlsx:{snapshot.key}")], CANCEL]))

    async def send_google(self, bot, chat, path):
        await self.host.send_temporary(bot, chat, "Отправляю сохранённые строки в Google Таблицы…")
        async with self.host.GOOGLE_EXPORT_LOCK:
            code, output = await self.host.run_subprocess_script(EXPORT_SCRIPT, f"--load-{self.scope}-snapshot", str(path))
        if code:
            await self.export_error(bot, chat, "Google Таблицы не приняли выгрузку. Данные сохранены.", code, output)
            return
        totals = [line for line in output.splitlines()
                  if line.startswith(("Обновлено в Google", "Добавлено в Google", "Предупреждение:"))]
        await self.host.send_temporary(bot, chat,
            "\n".join([f"Кейсы {self.label} выгружены в Google Таблицы.", *totals]),
            self.host.keyboard([self.saved, CANCEL]))

    async def send_xlsx(self, bot, chat, snapshot):
        prefix = "internal_cases" if self.internal else f"{self.scope}_cases"
        name = f"{prefix}_{snapshot.from_date}_{snapshot.to_date}_{snapshot.key[:12]}.xlsx"
        path = self.host.BASE_DIR / "reports" / name
        try:
            if not path.is_file():
                await asyncio.to_thread(snapshot.write_xlsx, path)
        except Exception:
            self.host.LOGGER.exception("Could not write %s Excel", self.scope)
            await self.host.send_temporary(bot, chat,
                "Не удалось создать .xlsx. Данные MISP сохранены, выгрузку можно повторить.",
                self.host.keyboard([self.saved, CANCEL]))
            return
        try:
            sent = await bot.send_document(chat, FSInputFile(path),
                caption=f"Кейсы {self.label}: {len(snapshot.rows)}. {name}")
            self.host.track_message(sent)
        except TelegramAPIError as exc:
            self.host.LOGGER.warning("%s Excel saved in %s, Telegram delivery failed: %s",
                                     self.scope, path, type(exc).__name__)

    async def export_error(self, bot, chat, title, code, output):
        error = next((line for line in reversed(output.splitlines()) if line.startswith("Ошибка:")), f"Код {code}.")
        await self.host.send_temporary(bot, chat, f"{title}\n{error[:2000]}", self.host.keyboard([self.saved, CANCEL]))
