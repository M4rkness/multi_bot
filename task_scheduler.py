"""Общий планировщик задач. Состояние сохраняется между перезапусками."""
import asyncio
import json
from datetime import datetime, timedelta
from uuid import uuid4
from report_period import parse_month, month_range


TASKS = {
    "zu": "Available Cases (ZU)",
    "google": "Closed Cases (Month) → Google",
    "open": "Automation of Closing Open Cases: список для обработки",
}


class Scheduler:
    def __init__(self, api):
        self.api = api
        self.path = api.BASE_DIR / ".telegram_schedules.json"
        self.lock = asyncio.Lock()

    def load(self):
        try:
            # Retired actions must not run, including jobs saved before upgrade.
            return [job for job in json.loads(self.path.read_text(encoding="utf-8"))
                    if job.get('kind') in TASKS]
        except FileNotFoundError:
            return []

    def save(self, jobs):
        temp = self.path.with_suffix(".tmp")
        temp.write_text(json.dumps(jobs, ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(self.path)

    def menu(self):
        return self.api.keyboard([
            [("Добавить: " + title, "job:new:" + key)] for key, title in TASKS.items()
        ] + [[("Все задачи", "job:list")], [("Главное меню", "menu:main")]])

    def parse_time(self, text):
        tz = self.api.reminder_timezone()
        now = datetime.now(tz)
        if text.lower().startswith("ежедневно "):
            value = self.api.parse_clock(text.split(maxsplit=1)[1])
            at = datetime.combine(now.date(), value, tz)
            if at <= now:
                at += timedelta(days=1)
            return at, True
        return self.api.ensure_future(self.api.parse_reminder_datetime(text)), False

    async def prompt(self, bot, chat):
        await self.api.send_temporary(bot, chat,
            "Введите дату и время: ДД.ММ.ГГГГ ЧЧ:ММ\n"
            "Или повторение: ежедневно 10:00\n"
            "Часовой пояс: " + self.api.reminder_timezone().key,
            self.api.keyboard([[("Отмена", "job:menu")]]))

    async def callback(self, query, bot, data):
        action = query.data
        chat = query.message.chat.id
        if action == "job:menu":
            self.api.clear_interactive_state(data)
            await self.api.edit_message(query.message, "Общий планировщик задач", self.menu())
        elif action.startswith("job:new:"):
            key = action.split(":")[-1]
            if key not in TASKS:
                return
            self.api.clear_interactive_state(data)
            data.update(job_kind=key, state="job_time")
            if key == "google":
                data["state"] = "job_first"
                await self.api.send_temporary(bot, chat, "Введите первый месяц отчёта (ММ.ГГГГ):",
                    self.api.keyboard([[("Отмена", "job:menu")]]))
            else:
                await self.prompt(bot, chat)
        elif action == "job:list":
            self.api.clear_interactive_state(data)
            jobs = self.load()
            if not jobs:
                await self.api.send_temporary(bot, chat, "Задач пока нет.", self.menu())
            for job in jobs:
                await self.api.send_temporary(bot, chat,
                    TASKS[job["kind"]] + "\n" + job["at"] +
                    ("\nПериод отчёта: " + " — ".join(job["dates"]) if job.get("dates") else "") +
                    (" · ежедневно" if job["daily"] else " · однократно") +
                    "\nСтатус: " + job.get("status", "ожидает") +
                    ("\nПоследний результат: " + job["summary"] if job.get("summary") else ""),
                    self.api.keyboard([
                        [("Изменить время / повторить", "job:edit:" + job["id"])],
                        [("Удалить", "job:delete:" + job["id"])]]))
        elif action.startswith("job:edit:"):
            self.api.clear_interactive_state(data)
            data.update(state="job_time", job_id=action.split(":")[-1])
            await self.prompt(bot, chat)
        elif action.startswith("job:delete:"):
            key = action.split(":")[-1]
            await self.api.edit_message(query.message, "Удалить общую задачу?",
                self.api.keyboard([[("Да, удалить", "job:confirm:" + key)],
                                   [("Отмена", "job:menu")]]))
        elif action.startswith("job:confirm:"):
            async with self.lock:
                self.save([j for j in self.load() if j["id"] != action.split(":")[-1]])
            await self.api.edit_message(query.message, "Задача удалена.", self.menu())

    async def text(self, message, bot, data):
        if data.get("state") in {"job_first", "job_last"}:
            try:
                if data["state"] == "job_first":
                    parse_month(message.text)
                    data.update(job_first=message.text.strip(), state="job_last")
                    await self.api.send_temporary(bot, message.chat.id,
                        "Введите последний месяц включительно (ММ.ГГГГ), всего от 1 до 12 месяцев:",
                        self.api.keyboard([[("Отмена", "job:menu")]]))
                    return
                data["job_dates"] = list(month_range(data["job_first"], message.text))
            except ValueError as exc:
                await self.api.send_temporary(bot, message.chat.id, str(exc))
                return
            data["state"] = "job_time"
            await self.api.send_temporary(bot, message.chat.id,
                "Период отчёта: " + " — ".join(data["job_dates"]) +
                "\nЭтот диапазон остаётся фиксированным при ежедневном повторении.")
            await self.prompt(bot, message.chat.id)
            return
        try:
            at, daily = self.parse_time(message.text)
        except ValueError as exc:
            await self.api.send_temporary(bot, message.chat.id, str(exc))
            return
        async with self.lock:
            jobs = self.load()
            if data.get("job_id"):
                job = next((j for j in jobs if j["id"] == data["job_id"]), None)
                if job is None:
                    await self.api.send_temporary(bot, message.chat.id, "Задача уже удалена.")
                    self.api.clear_interactive_state(data)
                    return
            else:
                if data.get('job_kind') not in TASKS:
                    self.api.clear_interactive_state(data)
                    return
                job = {"id": uuid4().hex, "kind": data["job_kind"], "dates": data.get("job_dates")}
                jobs.append(job)
            job.update(at=at.isoformat(), daily=daily, status="ожидает", delivered_to=[], result=None)
            self.save(jobs)
        self.api.clear_interactive_state(data)
        await self.api.send_temporary(bot, message.chat.id,
            "Общая задача сохранена: " + at.strftime("%d.%m.%Y %H:%M"), self.menu())

    async def execute(self, job):
        api = self.api
        if job["kind"] == "zu":
            code, output = await api.run_subprocess_script("3.py")
        elif job["kind"] == "google":
            today = datetime.now(api.reminder_timezone()).date()
            # Старые задачи сохраняют прежнее поведение текущего месяца.
            first, last = job.get("dates") or [today.replace(day=1).isoformat(), today.isoformat()]
            code, output = await api.run_subprocess_script("misp_closed_to_google.py",
                "--from-date", first, "--to-date", last)
        elif job["kind"] == "open":
            output = api.render_cases(await asyncio.to_thread(api.load_available_cases))
            output += "\n\nДля обработки отправьте ID кейсов боту."
            code = 0
        else:
            raise ValueError('Этот тип задачи больше не поддерживается')
        if code:
            raise RuntimeError(f"Код {code}: {output}")
        return output or "Готово"

    async def tick(self, bot):
        # Один запуск за раз; изменение/удаление ждёт завершения текущей операции.
        async with self.lock:
            jobs = self.load()
            now = datetime.now(self.api.reminder_timezone())
            for job in jobs:
                if job.get("status") == "выполняется":
                    job.update(status="требует проверки", summary="Бот перезапущен во время выполнения. Проверьте результат перед повтором.")
                    self.save(jobs)
                if job.get("status") == "ожидает" and datetime.fromisoformat(job["at"]) <= now:
                    job["status"] = "выполняется"
                    self.save(jobs)
                    try:
                        job["result"] = await self.execute(job)
                        job["summary"] = "Выполнено " + now.isoformat()
                    except Exception as exc:
                        job["result"] = "Ошибка задачи " + TASKS[job["kind"]] + ": " + str(exc)
                        job["summary"] = job["result"][:300]
                    job.setdefault("outbox", []).append({"text": job["result"], "delivered_to": []})
                    job.update(status="доставка", result=None)
                    if job["daily"]:
                        at = datetime.fromisoformat(job["at"]).astimezone(self.api.reminder_timezone())
                        now = datetime.now(self.api.reminder_timezone())
                        while at <= now:
                            at += timedelta(days=1)
                        job.update(at=at.isoformat(), status="ожидает")
                    self.save(jobs)
                recipients = self.api.allowed_user_ids()
                for delivery in list(job.get("outbox", [])):
                    for chat in sorted(recipients - set(delivery["delivered_to"])):
                        try:
                            for chunk in self.api.split_text(delivery["text"]):
                                await self.api.send_temporary(bot, chat, chunk)
                        except self.api.TelegramAPIError:
                            continue
                        delivery["delivered_to"].append(chat)
                        self.save(jobs)
                    if recipients and recipients <= set(delivery["delivered_to"]):
                        job["outbox"].remove(delivery)
                        self.save(jobs)
                if job.get("status") == "доставка" and not job.get("outbox"):
                    job["status"] = "завершена"
                    self.save(jobs)

    async def loop(self, bot):
        while True:
            try:
                await self.tick(bot)
            except Exception:
                self.api.LOGGER.exception("Scheduler failed")
            await asyncio.sleep(15)
