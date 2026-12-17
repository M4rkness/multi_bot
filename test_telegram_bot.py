from __future__ import annotations

import tempfile
import unittest
import importlib.util
import io
from contextlib import redirect_stdout
from types import SimpleNamespace
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch, AsyncMock

import telegram_bot
from misp_case_assistant import MispClient


class FakeBot:
    def __init__(self) -> None:
        self.deleted_batches: list[tuple[int, list[int]]] = []

    async def delete_messages(self, *, chat_id: int, message_ids: list[int]) -> None:
        self.deleted_batches.append((chat_id, list(message_ids)))


class FakeReminderBot:
    def __init__(self) -> None:
        self.messages: list[dict[str, object]] = []

    async def send_message(self, **kwargs: object) -> None:
        self.messages.append(kwargs)


class MessageCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_cleanup_preserves_messages_younger_than_ttl(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "registry.json"
            with patch.object(telegram_bot, "MESSAGE_REGISTRY_PATH", path):
                telegram_bot.save_message_registry({"42": {"1": 1.0, "2": 20000.0}})
                bot = AsyncMock()
                with patch.object(telegram_bot.clock_time, "time", return_value=20001), patch.dict(
                    "os.environ", {"TELEGRAM_MESSAGE_TTL_SECONDS": "10800"}
                ):
                    await telegram_bot.cleanup_expired_messages(bot)
                bot.delete_message.assert_awaited_once_with(chat_id=42, message_id=1)
                self.assertEqual(telegram_bot.load_message_registry(), {"42": {"2": 20000.0}})


class NotificationStateTests(unittest.TestCase):
    def test_only_new_case_is_returned(self) -> None:
        state = {
            "known_case_ids": [],
            "notification_baseline_initialized": False,
        }

        self.assertEqual(
            telegram_bot.register_current_cases(state, {"10", "11"}),
            [],
        )
        self.assertEqual(
            telegram_bot.register_current_cases(state, {"10", "11", "12"}),
            ["12"],
        )

    def test_returning_case_is_not_reported_twice(self) -> None:
        state = {
            "known_case_ids": ["10", "11"],
            "notification_baseline_initialized": True,
        }

        self.assertEqual(
            telegram_bot.register_current_cases(state, {"10"}),
            [],
        )
        self.assertEqual(
            telegram_bot.register_current_cases(state, {"10", "11"}),
            [],
        )


class MispPaginationTests(unittest.TestCase):
    def make_client(self, pages: list[list[dict[str, str]]]) -> MispClient:
        client = object.__new__(MispClient)
        client.page_size = 2
        client.page_delay = 0
        client.sharing_group_id = "125"
        client.open_tag = 'status:type="open"'
        iterator = iter(pages)
        client._search = lambda payload: next(iterator)  # type: ignore[method-assign]
        return client

    def test_multiple_pages_are_combined(self) -> None:
        client = self.make_client(
            [[{"id": "10"}, {"id": "11"}], [{"id": "12"}]]
        )
        self.assertEqual(
            [event["id"] for event in client.available_cases()],
            ["10", "11", "12"],
        )

    def test_repeated_full_page_is_detected(self) -> None:
        client = self.make_client(
            [[{"id": "10"}, {"id": "11"}], [{"id": "10"}, {"id": "11"}]]
        )
        with self.assertRaisesRegex(RuntimeError, "повторно вернул"):
            client.available_cases()


class ReminderTests(unittest.IsolatedAsyncioTestCase):
    def test_datetime_parsing_uses_configured_timezone(self) -> None:
        with patch.dict("os.environ", {"TELEGRAM_TIMEZONE": "Asia/Almaty"}):
            parsed = telegram_bot.parse_reminder_datetime("18.09.2026 09:30")
        self.assertEqual(parsed.utcoffset(), timedelta(hours=5))
        self.assertEqual(parsed.strftime("%d.%m.%Y %H:%M"), "18.09.2026 09:30")

    async def test_only_due_reminder_is_sent_and_removed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "reminders.json"
            now = datetime.now(telegram_bot.reminder_timezone())
            due = {
                "id": 1,
                "user_id": 7,
                "chat_id": 70,
                "text": "Просроченная задача",
                "run_at": (now - timedelta(minutes=1)).isoformat(),
            }
            future = {
                "id": 2,
                "user_id": 7,
                "chat_id": 70,
                "text": "Будущая задача",
                "run_at": (now + timedelta(days=1)).isoformat(),
            }
            with patch.object(telegram_bot, "REMINDERS_PATH", path), patch.object(
                telegram_bot, "allowed_user_ids", return_value={70, 80}
            ), patch.object(telegram_bot, "send_temporary", new_callable=AsyncMock) as send:
                telegram_bot.save_reminders([due, future])
                bot = FakeReminderBot()

                sent = await telegram_bot.dispatch_due_reminders(bot)  # type: ignore[arg-type]

                self.assertEqual(sent, 2)
                self.assertEqual({call.args[1] for call in send.await_args_list}, {70, 80})
                self.assertIn("Просроченная задача", send.await_args_list[0].args[2])
                self.assertEqual(
                    [item["id"] for item in telegram_bot.load_reminders()],
                    [2],
                )


class ScheduledTaskTests(unittest.IsolatedAsyncioTestCase):
    async def test_removed_task_types_cannot_run(self):
        scheduler = telegram_bot.Scheduler(telegram_bot)
        async def run_inline(function, *args):
            return function(*args)
        with patch.object(telegram_bot, "load_case", return_value=[]) as load, patch.object(
            telegram_bot, "publish_case_comment", return_value="published"
        ) as publish, patch("task_scheduler.asyncio.to_thread", side_effect=run_inline):
            for kind in ('close', 'cards'):
                with self.assertRaises(ValueError):
                    await scheduler.execute({"kind": kind, "ids": ["123", "456"], "template": "2"})
            load.assert_not_called()
            publish.assert_not_called()

    def test_shared_reminder_can_be_found_by_another_participant(self):
        with patch.object(telegram_bot, "load_reminders", return_value=[{"id": 1, "user_id": 7}]):
            self.assertIsNotNone(telegram_bot.find_user_reminder(1, 99))

    def test_daily_time_is_future_in_local_timezone(self):
        at, daily = telegram_bot.SCHEDULER.parse_time("ежедневно 10:00")
        self.assertTrue(daily)
        self.assertEqual((at.hour, at.minute), (10, 0))
        self.assertGreater(at, datetime.now(telegram_bot.reminder_timezone()))

    async def test_daily_job_executes_once_and_moves_to_future(self):
        scheduler = telegram_bot.Scheduler(telegram_bot)
        with tempfile.TemporaryDirectory() as directory:
            scheduler.path = Path(directory) / "tasks.json"
            scheduler.save([{"id": "test", "kind": "zu", "ids": [], "daily": True,
                "at": (datetime.now(telegram_bot.reminder_timezone()) - timedelta(days=2)).isoformat(),
                "status": "ожидает", "delivered_to": []}])
            with patch.object(scheduler, "execute", new_callable=AsyncMock, return_value="Отчёт") as execute, patch.object(
                telegram_bot, "allowed_user_ids", return_value={70, 80}
            ), patch.object(telegram_bot, "send_temporary", new_callable=AsyncMock) as send:
                await scheduler.tick(FakeReminderBot())
                await scheduler.tick(FakeReminderBot())
                execute.assert_awaited_once()
                self.assertEqual(send.await_count, 2)
            job = scheduler.load()[0]
            self.assertEqual(job["status"], "ожидает")
            self.assertGreater(datetime.fromisoformat(job["at"]), datetime.now(telegram_bot.reminder_timezone()))

    async def test_delivery_retry_does_not_repeat_task(self):
        scheduler = telegram_bot.Scheduler(telegram_bot)
        with tempfile.TemporaryDirectory() as directory:
            scheduler.path = Path(directory) / "tasks.json"
            scheduler.save([{"id": "test", "kind": "google", "daily": False,
                "at": datetime.now(telegram_bot.reminder_timezone()).isoformat(),
                "status": "ожидает", "delivered_to": []}])
            error = telegram_bot.TelegramAPIError(method="sendMessage", message="offline")
            with patch.object(scheduler, "execute", new_callable=AsyncMock, return_value="Отчёт") as execute, patch.object(
                telegram_bot, "allowed_user_ids", return_value={70}
            ), patch.object(telegram_bot, "send_temporary", new_callable=AsyncMock, side_effect=[error, None]):
                await scheduler.tick(FakeReminderBot())
                self.assertEqual(scheduler.load()[0]["status"], "доставка")
                await scheduler.tick(FakeReminderBot())
                execute.assert_awaited_once()
                self.assertEqual(scheduler.load()[0]["status"], "завершена")

    async def test_direct_ids_start_case_flow(self):
        message = SimpleNamespace(from_user=SimpleNamespace(id=7), chat=SimpleNamespace(id=7), text="123, 456")
        with patch.object(telegram_bot, "track_message"), patch.object(telegram_bot, "is_allowed", return_value=True), patch.dict(
            telegram_bot.USER_DATA, {}, clear=True
        ), patch.object(telegram_bot, "show_next_case", new_callable=AsyncMock) as show:
            await telegram_bot.text_message(message, FakeReminderBot())
            self.assertEqual(telegram_bot.session(7)["close_queue"], ["123", "456"])
            show.assert_awaited_once()

    def test_report_contains_only_city_and_numbered_cases(self):
        spec = importlib.util.spec_from_file_location("zu_report", telegram_bot.BASE_DIR / "3.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        output = io.StringIO()
        with redirect_stdout(output):
            module.print_report({"almaty": {"123": "2026-10-01"}}, {"almaty": "Алматы"}, 1, 0)
        self.assertEqual(output.getvalue().strip(), "Алматы\n1. 123 - 2026-10-01")


class ContactAndPeriodTests(unittest.IsolatedAsyncioTestCase):
    def test_period_includes_whole_leap_month_and_limits_year(self):
        from report_period import month_range
        self.assertEqual(month_range("02.2024", "02.2024"), ("2024-02-01", "2024-02-29"))
        self.assertEqual(month_range("10.2025", "09.2026"), ("2025-10-01", "2026-09-30"))
        for first, last in [("01.2026", "01.2027"), ("02.2026", "01.2026"), ("13.2026", "01.2027")]:
            with self.assertRaises(ValueError):
                month_range(first, last)

    async def test_contact_create_edit_and_delete(self):
        from zu_numbers import PhoneBook
        book = PhoneBook(telegram_bot)
        message = SimpleNamespace(chat=SimpleNamespace(id=7), text="Анна")
        data = {"state": "numbers_name", "numbers_draft": {}}
        with tempfile.TemporaryDirectory() as directory, patch.object(
            telegram_bot, "send_temporary", new_callable=AsyncMock
        ), patch.object(telegram_bot, "edit_message", new_callable=AsyncMock):
            book.path = Path(directory) / "contacts.json"
            await book.text(message, None, data)
            message.text = "Алматы, Астана"
            await book.text(message, None, data)
            message.text = "+7 777 123 45 67"
            await book.text(message, None, data)
            entry = book.load()[0]
            self.assertEqual(book.format(entry), "Анна - [Алматы, Астана] (+7 777 123 45 67)")
            data.update(state="numbers_edit", numbers_id=entry["id"], numbers_field="name")
            message.text = "Анна Иванова"
            await book.text(message, None, data)
            self.assertEqual(book.load()[0]["name"], "Анна Иванова")
            query = SimpleNamespace(data="numbers:delete:" + entry["id"], message=message)
            await book.callback(query, None, data)
            self.assertEqual(len(book.load()), 1)
            query.data = "numbers:confirm:" + entry["id"]
            await book.callback(query, None, data)
            self.assertEqual(book.load(), [])

    async def test_scheduled_report_uses_selected_period(self):
        with patch.object(telegram_bot, "run_subprocess_script", new_callable=AsyncMock, return_value=(0, "ok")) as run:
            await telegram_bot.SCHEDULER.execute({"kind": "google", "dates": ["2025-01-01", "2025-12-31"]})
            run.assert_awaited_once_with("misp_closed_to_google.py", "--from-date", "2025-01-01", "--to-date", "2025-12-31")


if __name__ == "__main__":
    unittest.main()
