#!/usr/bin/env python3
"""Расширяемый Telegram-интерфейс scripts_inova на aiogram 3."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import sys
import time as clock_time
from uuid import uuid4
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    BotCommand,
    MenuButtonCommands,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    FSInputFile,
    ReplyKeyboardMarkup,
)
from dotenv import load_dotenv, set_key
from task_scheduler import Scheduler
from zu_numbers import PhoneBook
from report_period import parse_month, month_range
from bot_report import ReportFlow
from bot_documents import DocumentLibrary, FILE_EXTENSIONS
from bot_zu_export import CaseExportFlow

from misp_case_assistant import (
    MispClient,
    RESPONSE_TEMPLATES,
    case_card_values,
    compact_text,
    flatten_attributes,
)
from daily_report import organization_matches
from zu_cases import ZuMispClient, load_cities

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
STATE_PATH = BASE_DIR / ".telegram_bot_state.json"
MESSAGE_REGISTRY_PATH = BASE_DIR / ".telegram_message_registry.json"
REMINDERS_PATH = BASE_DIR / ".telegram_reminders.json"
TEXT_LIMIT = 3900
REMINDERS_PAGE_SIZE = 8

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
LOGGER = logging.getLogger("scripts_inova_bot")
router = Router(name="scripts_inova")
USER_DATA: dict[int, dict[str, Any]] = {}
REMINDER_LOCK = asyncio.Lock()
COMMENT_CHECK_LOCK = asyncio.Lock()
GOOGLE_EXPORT_LOCK = asyncio.Lock()
COMMENT_TASKS = set()
UPLOAD_BATCHES = {}
UPLOAD_TASKS = set()
UPLOAD_SUMMARY_DELAY = 3.0
SCHEDULER = Scheduler(sys.modules[__name__])
PHONEBOOK = PhoneBook(sys.modules[__name__])
REPORT_FLOW = ReportFlow(sys.modules[__name__])
DOCUMENTS = DocumentLibrary(BASE_DIR)
ZU_EXPORT = CaseExportFlow(sys.modules[__name__], "zu")
CA_EXPORT = CaseExportFlow(sys.modules[__name__], "ca")
INTERNAL_EXPORT = CaseExportFlow(sys.modules[__name__], "ca", internal=True)
CASE_EXPORTS = (ZU_EXPORT, CA_EXPORT, INTERNAL_EXPORT)

RESPONSE_BUTTON_LABELS = {
    "1": "1 — Легитимное ПО",
    "2": "2 — Файл удалён АВПО",
    "3": "3 — Удалён администратором",
    "4": "4 — Действие отклонено АВПО",
}


def validate_nonempty(value: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError("значение не может быть пустым")
    return value


def validate_bool(value: str) -> str:
    value = value.strip().lower()
    if value in {"1", "true", "yes", "да", "on"}:
        return "true"
    if value in {"0", "false", "no", "нет", "off"}:
        return "false"
    raise ValueError("используйте true/false")


def int_validator(minimum: int, maximum: int) -> Callable[[str], str]:
    def validate(value: str) -> str:
        try:
            parsed = int(value.strip())
        except ValueError as exc:
            raise ValueError("требуется целое число") from exc
        if not minimum <= parsed <= maximum:
            raise ValueError(f"допустимо от {minimum} до {maximum}")
        return str(parsed)
    return validate


def float_validator(minimum: float, maximum: float) -> Callable[[str], str]:
    def validate(value: str) -> str:
        try:
            parsed = float(value.strip().replace(",", "."))
        except ValueError as exc:
            raise ValueError("требуется число") from exc
        if not minimum <= parsed <= maximum:
            raise ValueError(f"допустимо от {minimum:g} до {maximum:g}")
        return f"{parsed:g}"
    return validate


def validate_timezone(value: str) -> str:
    value = validate_nonempty(value)
    try:
        ZoneInfo(value)
    except ZoneInfoNotFoundError as exc:
        raise ValueError("неизвестный часовой пояс, например Asia/Almaty") from exc
    return value


# Секреты намеренно отсутствуют в этом белом списке.
SAFE_SETTINGS: dict[str, tuple[str, Callable[[str], str]]] = {
    "CASE_ASSISTANT_SHARING_GROUP_ID": ("Sharing Group для закрытия", int_validator(1, 1_000_000)),
    "SHARING_GROUP_ID": ("Sharing Group закрытых кейсов", int_validator(1, 1_000_000)),
    "EXCLUDE_SHARING_GROUP_ID": ("Исключаемая Sharing Group (ZU)", int_validator(1, 1_000_000)),
    "OPEN_TAG": ("Тег открытого кейса", validate_nonempty),
    "CLOSED_TAG": ("Тег закрытого кейса", validate_nonempty),
    "CITY_ATTRIBUTE_COMMENT": ("Комментарий атрибута города", validate_nonempty),
    "GOOGLE_SHEET_NAME": ("Название листа Google", validate_nonempty),
    "DISCUSSION_ORGANIZATION": ("Организация Discussion", validate_nonempty),
    "VERIFY_SSL": ("Проверка SSL", validate_bool),
    "MISP_REQUEST_DELAY": ("Пауза запросов MISP", float_validator(0, 60)),
    "MISP_RETRY_ATTEMPTS": ("Число повторов MISP", int_validator(1, 10)),
    "MISP_RETRY_SLEEP_SECONDS": ("Пауза перед повтором", float_validator(0.5, 300)),
    "DISCUSSION_REQUEST_DELAY": ("Пауза Discussion", float_validator(0.2, 60)),
    "TELEGRAM_MESSAGE_TTL_SECONDS": ("Удаление сообщений через, сек.", int_validator(60, 10800)),
    "MISP_NOTIFICATION_ENABLED": ("Уведомления о новых кейсах", validate_bool),
    "MISP_NOTIFICATION_INTERVAL_SECONDS": ("Интервал уведомлений, сек.", int_validator(120, 3600)),
    "TELEGRAM_TIMEZONE": ("Часовой пояс напоминаний", validate_timezone),
    "MISP_TIMEZONE": ("Часовой пояс комментариев MISP", validate_timezone),
    "TRELLIX_BROWSER_WAIT": ("Ожидание дашборда, сек. (обычно 180)", int_validator(30, 900)),
    "TRELLIX_DRILLDOWN_WAIT": ("Ожидание списка инцидентов, сек. (обычно 120)", int_validator(30, 900)),
    "TRELLIX_LOGIN_WAIT": ("Ожидание авторизации, сек. (обычно 90)", int_validator(30, 300)),
}

SETTINGS_GROUPS = {
    'misp': ('MISP', [
        'MISP_TIMEZONE', 'MISP_NOTIFICATION_ENABLED',
        'MISP_NOTIFICATION_INTERVAL_SECONDS',
    ]),
    'trellix': ('Trellix', [key for key in SAFE_SETTINGS if key.startswith('TRELLIX_')]),
    'telegram': ('Telegram и напоминания', ['TELEGRAM_TIMEZONE', 'TELEGRAM_MESSAGE_TTL_SECONDS']),
    'google': ('Google Sheets', ['GOOGLE_SHEET_NAME']),
}


def env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    return default if value is None else value.strip().lower() in {"1", "true", "yes", "y", "да", "on"}


def env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.getenv(name, str(default)).strip())
    except ValueError:
        return default
    return min(max(value, minimum), maximum)


def parse_id_set(value: str | None) -> set[int]:
    if not value:
        return set()
    return {int(part) for part in re.split(r"[\s,;]+", value.strip()) if part and part.lstrip("-").isdigit()}


def allowed_user_ids() -> set[int]:
    return parse_id_set(os.getenv("TELEGRAM_ALLOWED_USER_IDS"))


def is_allowed(user_id: int | None) -> bool:
    return user_id is not None and user_id in allowed_user_ids()


def session(user_id: int) -> dict[str, Any]:
    return USER_DATA.setdefault(user_id, {})


def load_state() -> dict[str, Any]:
    default = {
        "known_case_ids": [],
        "notification_chat_ids": [],
        "notification_baseline_initialized": False,
        "notification_state_version": 2,
        "notification_pending": {},
    }
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return default
    if not isinstance(data, dict):
        return default
    known_case_ids = [str(value) for value in data.get("known_case_ids", [])]
    try:
        state_version = int(data.get("notification_state_version", 1))
    except (TypeError, ValueError):
        state_version = 1
    return {
        "known_case_ids": known_case_ids,
        "notification_chat_ids": [
            int(value) for value in data.get("notification_chat_ids", [])
            if str(value).lstrip("-").isdigit()
        ],
        # Версия 1 заменяла список ID текущим снимком и могла повторно
        # уведомлять о старых кейсах. После обновления создаём новую базу.
        "notification_baseline_initialized": bool(
            state_version >= 2
            and data.get("notification_baseline_initialized", False)
        ),
        "notification_state_version": state_version,
        "notification_pending": data.get("notification_pending", {}),
    }


def save_state(state: dict[str, Any]) -> None:
    temporary = STATE_PATH.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(STATE_PATH)


def register_current_cases(
    state: dict[str, Any],
    current_case_ids: set[str],
) -> list[str]:
    """Запомнить все ID навсегда и вернуть только ранее не встречавшиеся."""
    known = {str(value) for value in state.get("known_case_ids", [])}
    initialized = bool(state.get("notification_baseline_initialized", False))
    new_ids = sorted(current_case_ids - known, key=int) if initialized else []

    # Не заменяем known текущим снимком: закрывшийся или временно отсутствующий
    # кейс не должен снова стать «новым» при следующем опросе.
    state["known_case_ids"] = sorted(known | current_case_ids, key=int)
    state["notification_baseline_initialized"] = True
    state["notification_state_version"] = 2
    return new_ids


def keyboard(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=text, callback_data=data) for text, data in row]
        for row in rows
    ])


def main_menu_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="MISP"), KeyboardButton(text="Настройки")],
            [KeyboardButton(text="Напоминания")],
            [KeyboardButton(text="Планировщик")],
            [KeyboardButton(text="ZU Numbers")],
            [KeyboardButton(text="Инструкции/Полезные файлы")],
        ],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="Выберите раздел",
    )


def misp_menu_keyboard() -> InlineKeyboardMarkup:
    notifications = "ON 🟢" if env_bool("MISP_NOTIFICATION_ENABLED", True) else "OFF 🔴"
    return keyboard([
        [("Automation of Closing Open Cases", "misp:close")],
        [("Closed Cases (Month)", "misp:closed_google")],
        [(CA_EXPORT.title, CA_EXPORT.menu_action)],
        [(INTERNAL_EXPORT.title, INTERNAL_EXPORT.menu_action)],
        [("Available Cases (ZU)", "misp:available_zu")],
        [("Обработка кейсов ЗУ", "zu:menu")],
        [(ZU_EXPORT.title, ZU_EXPORT.menu_action)],
        [("Generate Report (24h)", "gen:menu")],
        [(f"Уведомления: {notifications}", "notify:toggle")],
        [("← Главное меню", "menu:main")],
    ])


def settings_keyboard(group=None) -> InlineKeyboardMarkup:
    if group not in SETTINGS_GROUPS:
        rows = [[(label, f'settings:{name}')] for name, (label, _) in SETTINGS_GROUPS.items()]
        rows.append([('← Главное меню', 'menu:main')])
        return keyboard(rows)
    rows = [[(SAFE_SETTINGS[key][0], f'setting:{key}')] for key in SETTINGS_GROUPS[group][1]]
    if group == 'misp':
        rows.insert(0, [(f'Лимит кейсов для отчёта: {REPORT_FLOW.limit()}', 'gen:limit')])
    rows.append([('← Разделы настроек', 'misp:settings')])
    return keyboard(rows)


def templates_keyboard() -> InlineKeyboardMarkup:
    rows = [[(label, f"template:{number}")] for number, label in RESPONSE_BUTTON_LABELS.items()]
    rows.append([("Отмена", "close:cancel")])
    rows.insert(-1, [("Свой комментарий", "close:custom")])
    return keyboard(rows)


def confirmation_keyboard() -> InlineKeyboardMarkup:
    return keyboard([
        [("Опубликовать", "close:confirm"), ("Назад", "close:back_templates")],
        [("Отмена", "close:cancel")],
    ])


def reminders_menu_keyboard() -> InlineKeyboardMarkup:
    return keyboard([
        [("➕ На завтра", "reminder:create:tomorrow")],
        [("➕ На дату и время", "reminder:create:custom")],
        [("📋 Действующие напоминания", "reminder:list:0")],
        [("← Главное меню", "menu:main")],
    ])


def reminder_timezone() -> ZoneInfo:
    name = os.getenv("TELEGRAM_TIMEZONE", "Asia/Almaty").strip() or "Asia/Almaty"
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        LOGGER.warning("Unknown TELEGRAM_TIMEZONE=%s; using Asia/Almaty", name)
        return ZoneInfo("Asia/Almaty")


def load_reminders() -> list[dict[str, Any]]:
    try:
        raw = json.loads(REMINDERS_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return []
    if not isinstance(raw, list):
        return []
    reminders: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            reminder_id = int(item["id"])
            user_id = int(item["user_id"])
            chat_id = int(item["chat_id"])
            run_at = datetime.fromisoformat(str(item["run_at"]))
        except (KeyError, TypeError, ValueError):
            continue
        if run_at.tzinfo is None:
            run_at = run_at.replace(tzinfo=reminder_timezone())
        text_value = str(item.get("text", "")).strip()
        if not text_value:
            continue
        reminders.append({
            "id": reminder_id,
            "user_id": user_id,
            "chat_id": chat_id,
            "text": text_value,
            "run_at": run_at.isoformat(),
            "delivered_to": item.get("delivered_to", []),
        })
    return reminders


def save_reminders(reminders: list[dict[str, Any]]) -> None:
    temporary = REMINDERS_PATH.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(reminders, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temporary.replace(REMINDERS_PATH)


def reminder_datetime(reminder: dict[str, Any]) -> datetime:
    value = datetime.fromisoformat(str(reminder["run_at"]))
    if value.tzinfo is None:
        value = value.replace(tzinfo=reminder_timezone())
    return value.astimezone(reminder_timezone())


def reminder_sort_key(reminder: dict[str, Any]) -> tuple[datetime, int]:
    return reminder_datetime(reminder), int(reminder["id"])


def format_reminder(reminder: dict[str, Any]) -> str:
    run_at = reminder_datetime(reminder)
    return (
        f"Напоминание №{reminder['id']}\n"
        f"Когда: {run_at.strftime('%d.%m.%Y %H:%M')} "
        f"({getattr(run_at.tzinfo, 'key', run_at.tzname())})\n\n"
        f"{reminder['text']}"
    )


def parse_clock(value: str) -> time:
    try:
        return datetime.strptime(value.strip(), "%H:%M").time()
    except ValueError as exc:
        raise ValueError("используйте формат ЧЧ:ММ, например 09:30") from exc


def parse_reminder_datetime(value: str) -> datetime:
    candidate = value.strip()
    parsed: datetime | None = None
    for date_format in ("%d.%m.%Y %H:%M", "%Y-%m-%d %H:%M"):
        try:
            parsed = datetime.strptime(candidate, date_format)
            break
        except ValueError:
            continue
    if parsed is None:
        now = datetime.now(reminder_timezone())
        try:
            parsed = datetime.strptime(
                f"{candidate}.{now.year}",
                "%d.%m %H:%M.%Y",
            )
        except ValueError:
            pass
        else:
            parsed = parsed.replace(tzinfo=reminder_timezone())
            if parsed <= now:
                try:
                    parsed = parsed.replace(year=parsed.year + 1)
                except ValueError as exc:
                    raise ValueError("укажите год для этой даты") from exc
    if parsed is None:
        raise ValueError("используйте формат ДД.ММ ЧЧ:ММ или ДД.ММ.ГГГГ ЧЧ:ММ")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=reminder_timezone())
    return parsed


def ensure_future(value: datetime) -> datetime:
    now = datetime.now(reminder_timezone())
    if value <= now:
        raise ValueError("дата и время должны быть в будущем")
    return value


def find_user_reminder(reminder_id: int, user_id: int) -> dict[str, Any] | None:
    return next(
        (
            reminder for reminder in load_reminders()
            if reminder["id"] == reminder_id
        ),
        None,
    )


def clear_reminder_state(data: dict[str, Any]) -> None:
    for key in ("state", "reminder_mode", "reminder_text", "reminder_id", "prompt_message_id"):
        data.pop(key, None)


async def show_reminders_menu(bot: Bot, chat_id: int) -> None:
    await send_temporary(
        bot,
        chat_id,
        "Напоминания\nЧасовой пояс: " + reminder_timezone().key,
        reminders_menu_keyboard(),
    )


async def show_reminders_list(
    bot: Bot,
    chat_id: int,
    user_id: int,
    page: int = 0,
) -> None:
    reminders = sorted(
        load_reminders(),
        key=reminder_sort_key,
    )
    if not reminders:
        await send_temporary(
            bot,
            chat_id,
            "Действующих напоминаний нет.",
            reminders_menu_keyboard(),
        )
        return
    last_page = (len(reminders) - 1) // REMINDERS_PAGE_SIZE
    page = min(max(page, 0), last_page)
    start = page * REMINDERS_PAGE_SIZE
    current = reminders[start:start + REMINDERS_PAGE_SIZE]
    rows = [
        [(
            f"{reminder_datetime(item).strftime('%d.%m %H:%M')} — {compact_text(item['text'])[:28]}",
            f"reminder:view:{item['id']}",
        )]
        for item in current
    ]
    navigation: list[tuple[str, str]] = []
    if page > 0:
        navigation.append(("←", f"reminder:list:{page - 1}"))
    if page < last_page:
        navigation.append(("→", f"reminder:list:{page + 1}"))
    if navigation:
        rows.append(navigation)
    rows.append([("← Напоминания", "reminder:menu")])
    await send_temporary(
        bot,
        chat_id,
        f"Действующие напоминания: {len(reminders)}\nСтраница {page + 1}/{last_page + 1}",
        keyboard(rows),
    )


def load_message_registry() -> dict[str, dict[str, float]]:
    try:
        raw = json.loads(MESSAGE_REGISTRY_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    # Миграция старого реестра: возраст старых ID неизвестен.
    registry = {
        str(chat): ({str(mid): float(ts) for mid, ts in ids.items()}
                    if isinstance(ids, dict) else
                    {str(mid): clock_time.time() for mid in ids})
        for chat, ids in raw.items()
    }
    if any(isinstance(ids, list) for ids in raw.values()):
        save_message_registry(registry)
    return registry


def save_message_registry(registry: dict) -> None:
    temporary = MESSAGE_REGISTRY_PATH.with_suffix(".tmp")
    temporary.write_text(json.dumps(registry), encoding="utf-8")
    temporary.replace(MESSAGE_REGISTRY_PATH)


def track_message(message: Message) -> None:
    registry = load_message_registry()
    registry.setdefault(str(message.chat.id), {}).setdefault(
        str(message.message_id), message.date.timestamp())
    save_message_registry(registry)


async def cleanup_expired_messages(bot: Bot) -> None:
    ttl = env_int("TELEGRAM_MESSAGE_TTL_SECONDS", 10800, 60, 10800)
    cutoff = clock_time.time() - ttl
    for chat, messages in load_message_registry().items():
        for mid, created in messages.items():
            if created > cutoff:
                continue
            try:
                await bot.delete_message(chat_id=int(chat), message_id=int(mid))
            except TelegramBadRequest as exc:
                if not any(text in str(exc).lower() for text in
                           ("message to delete not found", "message can't be deleted")):
                    LOGGER.warning("Cleanup failed: %s", exc)
                    continue
            except TelegramAPIError as exc:
                LOGGER.warning("Cleanup failed: %s", exc)
                continue
            registry = load_message_registry()
            registry.get(chat, {}).pop(mid, None)
            save_message_registry({key: value for key, value in registry.items() if value})


async def send_temporary(
    bot: Bot,
    chat_id: int,
    text: str,
    reply_markup: InlineKeyboardMarkup | ReplyKeyboardMarkup | None = None,
) -> Message:
    message = await bot.send_message(chat_id=chat_id, text=text, reply_markup=reply_markup)
    track_message(message)
    return message


async def show_main_menu(bot: Bot, chat_id: int) -> None:
    await send_temporary(bot, chat_id, "Меню", main_menu_keyboard())


async def deny_access(message: Message, bot: Bot) -> None:
    user_id = message.from_user.id if message.from_user else "неизвестен"
    await send_temporary(
        bot, message.chat.id,
        f"Доступ запрещён.",
    )


async def edit_message(message: Message, text: str, reply_markup: InlineKeyboardMarkup | None = None) -> None:
    try:
        await message.edit_text(text=text, reply_markup=reply_markup)
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise


def load_available_cases() -> list[dict[str, Any]]:
    client = MispClient()
    try:
        # Сначала возвращаем актуальный список без N запросов Discussion.
        # Проверка комментариев выполняется отдельным фоновым этапом.
        return client.available_cases()
    finally:
        client.close()


def comment_presence(posts):
    """An absent author cannot prove absence of our organisation's comment."""
    def has_author(post):
        if any(post.get(key) for key in ('org_id', 'org_name')):
            return True
        for key in ('Org', 'Organisation', 'Organization'):
            org = post.get(key)
            if isinstance(org, dict) and (org.get('id') or org.get('name')):
                return True
        user = post.get('User')
        return isinstance(user, dict) and has_author(user)
    comments = [post for post in posts if compact_text(post.get('contents'))]
    if any(organization_matches(post) for post in comments):
        return True
    return False if all(has_author(post) for post in comments) else None


def annotate_available_case_comments(events: list[dict[str, Any]], on_update=None) -> None:
    """Дополняет уже полученный список индикаторами Discussion, не блокируя UI."""
    client = MispClient()
    # Повторы и паузы контролируем здесь, в фоновом потоке.
    client.max_retries = 1
    try:
        for index, event in enumerate(events):
            if index:
                clock_time.sleep(max(5.0, client.page_delay))
            for attempt in range(3):
                try:
                    posts = client.discussion_posts(str(event.get("id", "")))
                    event["_has_ociib_comment"] = comment_presence(posts)
                    LOGGER.info('Discussion %s/%s, ID %s: прочитано %s; комментарий ОЦИБ: %s',
                        index + 1, len(events), event.get('id'), len(posts), event['_has_ociib_comment'])
                    break
                except Exception as exc:
                    event["_has_ociib_comment"] = None
                    # Log status/type only, never private server response bodies.
                    http = re.search(r'HTTP (\d{3})', str(exc))
                    code = int(http[1]) if http else None
                    LOGGER.warning('Discussion ID %s: попытка %s/3, %s%s',
                        event.get('id'), attempt + 1, type(exc).__name__,
                        ', HTTP ' + str(code) if code else '')
                    retryable = code in (429, 500, 502, 503, 504) or (code is None and isinstance(exc, RuntimeError))
                    if retryable and (attempt < 2 or code == 429):
                        delay = max(30.0 * (2 ** attempt),
                                    getattr(client, 'discussion_retry_after', 0.0))
                        LOGGER.info('Discussion ID %s: пауза %.0f сек.; далее %s',
                            event.get('id'), delay, 'повтор' if attempt < 2 else 'следующий кейс')
                        clock_time.sleep(delay)
                    if not retryable or attempt == 2:
                        LOGGER.warning('Discussion ID %s: осталось ⚪; продолжаем список', event.get('id'))
                        break
            if on_update:
                on_update()
    finally:
        client.close()


def load_case(event_id: str, scope='ca') -> list[tuple[str, str]]:
    client = ZuMispClient() if scope == 'zu' else MispClient()
    try:
        return case_card_values(flatten_attributes(client.get_case(event_id)))
    finally:
        client.close()


def publish_case_comment(event_id: str, message: str, scope='ca') -> str:
    client = ZuMispClient() if scope == 'zu' else MispClient()
    try:
        if scope == 'zu':
            client.get_case(event_id)
        return client.publish_comment(event_id, message)
    finally:
        client.close()


def render_cases(events: list[dict[str, Any]]) -> str:
    if not events:
        return "Открытые кейсы Sharing Group 125 не найдены."
    lines = ["Доступные открытые кейсы Sharing Group 125:", ""]
    for event in events:
        event_id = compact_text(event.get("id")) or "?"
        event_date = compact_text(event.get("date")) or "нет даты"
        info = compact_text(event.get("info")) or "без описания"
        value = event.get('_has_ociib_comment')
        marker = '🟢' if value is True else '🔴' if value is False else '⚪'
        lines.append(f"{marker} {event_id} | {event_date} | {info}")
    lines.append(f"\nВсего: {len(events)}")
    lines.append('🟢 — комментарий ОЦИБ есть; 🔴 — нет; ⚪ — проверяется или не удалось проверить.')
    return "\n".join(lines)


def render_case_card(event_id: str, card: list[tuple[str, str]]) -> str:
    lines = [f"MISP-кейс: {event_id}", ""]
    lines.extend(f"{index}) {label}: {value}" for index, (label, value) in enumerate(card, 1))
    lines.append("\nВыберите комментарий для публикации:")
    return "\n".join(lines)


def split_text(text: str, limit: int = TEXT_LIMIT) -> list[str]:
    chunks: list[str] = []
    while len(text) > limit:
        split_at = text.rfind("\n", 0, limit)
        split_at = split_at if split_at > 0 else limit
        chunks.append(text[:split_at].rstrip())
        text = text[split_at:].lstrip("\n")
    chunks.append(text or "Нет вывода")
    return chunks


async def show_next_case(bot: Bot, chat_id: int, data: dict[str, Any]) -> None:
    queue = data.get("close_queue", [])
    index = data.get("close_index", 0)
    if index >= len(queue):
        for key in ("state", "close_queue", "close_index", "selected_template"):
            data.pop(key, None)
        await send_temporary(bot, chat_id, "Обработка выбранных кейсов завершена.", misp_menu_keyboard())
        return
    event_id = queue[index]
    status = await send_temporary(bot, chat_id, f"Загрузка кейса {event_id}…")
    try:
        card = await asyncio.to_thread(load_case, event_id, *(['zu'] if data.get('case_scope') == 'zu' else []))
    except Exception as exc:

        await send_temporary(
            bot, chat_id, f"Не удалось загрузить кейс {event_id}: {exc}",
            keyboard([[("Пропустить", "close:skip")], [("Отмена", "close:cancel")]]),
        )
        return

    await send_temporary(bot, chat_id, render_case_card(event_id, card), templates_keyboard())


async def begin_close_flow(bot: Bot, chat_id: int, data: dict[str, Any]) -> None:
    data['case_scope'] = 'ca'
    status = await send_temporary(bot, chat_id, "Загрузка доступных кейсов MISP…")
    try:
        events = await asyncio.to_thread(load_available_cases)
    except Exception as exc:

        await send_temporary(bot, chat_id, f"Ошибка MISP: {exc}", misp_menu_keyboard())
        return

    data["available_case_ids"] = {compact_text(event.get("id")) for event in events if event.get("id")}
    data["state"] = "awaiting_case_ids"
    list_messages = []
    for chunk in split_text(render_cases(events)):
        list_messages.append(await send_temporary(bot, chat_id, chunk))
    prompt = await send_temporary(
        bot, chat_id,
        "Отправьте один или несколько ID через пробел, запятую или с новой строки.\n"
        "Пример: 1433611 1433620",
        keyboard([[("Отмена", "close:cancel")]]),
    )
    data["prompt_message_id"] = prompt.message_id

    async def update_comment_markers() -> None:
        async def refresh():
            for message, text in zip(list_messages, split_text(render_cases(events))):
                try:
                    await edit_message(message, text)
                except TelegramAPIError:
                    LOGGER.debug("Не удалось обновить индикаторы комментариев", exc_info=True)
        loop = asyncio.get_running_loop()
        def on_update():
            asyncio.run_coroutine_threadsafe(refresh(), loop).result()
        async with COMMENT_CHECK_LOCK:
            await asyncio.to_thread(annotate_available_case_comments, events, on_update)

    # Пользователь сразу получает список и может выбрать кейсы; медленная
    # проверка Discussion выполняется после выдачи и лишь обновляет значки.
    task = asyncio.create_task(update_comment_markers())
    COMMENT_TASKS.add(task)
    task.add_done_callback(COMMENT_TASKS.discard)


def parse_case_ids(text: str) -> list[str]:
    return list(dict.fromkeys(re.findall(r"\d+", text)))


def clear_interactive_state(data: dict[str, Any]) -> None:
    data.pop('custom_comment', None)
    for key in (
        "state",
        "setting_key",
        "available_case_ids",
        "close_queue",
        "close_index",
        "selected_template",
        "prompt_message_id",
        "reminder_mode",
        "reminder_text",
        "reminder_id",
        "job_id", "job_kind",
        "numbers_draft", "numbers_id", "numbers_field", "report_first", "report_dates",
        "case_scope", "zu_cities", "report_status", "report_group_id", "report_token", "report_destination",
        "job_first", "job_dates",
    ):
        data.pop(key, None)


@router.message(Command("menu"))
@router.message(CommandStart())
async def start_command(message: Message, bot: Bot) -> None:
    track_message(message)
    if not is_allowed(message.from_user.id if message.from_user else None):

        await deny_access(message, bot)
        return
    if message.chat.type == "private":
        state = load_state()
        state["notification_chat_ids"] = sorted(set(state["notification_chat_ids"]) | {message.chat.id})
        save_state(state)

    clear_interactive_state(session(message.from_user.id))
    await show_main_menu(bot, message.chat.id)


async def send_upload_summary(bot, key, batch):
    """Wait for all downloads and a quiet interval before acknowledging a batch."""
    try:
        while True:
            await asyncio.sleep(UPLOAD_SUMMARY_DELAY)
            if batch['active'] or clock_time.monotonic() - batch['last_finished'] < UPLOAD_SUMMARY_DELAY:
                continue
            UPLOAD_BATCHES.pop(key, None)
            text = f'Файлы добавлены: {batch["saved"]}.'
            if batch['failed']:
                text += f' Не удалось загрузить: {batch["failed"]}. Можно отправить их повторно.'
            await send_temporary(bot, key[0], text, DOCUMENTS.menu(keyboard))
            return
    except asyncio.CancelledError:
        raise
    except Exception:
        LOGGER.exception('Upload summary failed')
    finally:
        if UPLOAD_BATCHES.get(key) is batch:
            UPLOAD_BATCHES.pop(key, None)


@router.message(F.document)
async def document_message(message: Message, bot: Bot) -> None:
    """Сохраняет загруженный пользователем файл в общий каталог."""
    track_message(message)
    user_id = message.from_user.id if message.from_user else None
    if not is_allowed(user_id):
        await deny_access(message, bot)
        return
    data = session(user_id)
    state = data.get('state', '')
    if state != 'docs_upload' and not state.startswith('docs_upload:'):
        await send_temporary(bot, message.chat.id, 'Сначала выберите «Загрузить файл».')
        return
    document = message.document
    name = Path(document.file_name or '').name
    allowed = FILE_EXTENSIONS
    if not name or Path(name).suffix.casefold() not in allowed:
        await send_temporary(bot, message.chat.id,
            'Поддерживаемые форматы: xlsx, xls, csv, json, md, docx, pdf, txt.')
        return
    if document.file_size and document.file_size > 50 * 1024 * 1024:
        await send_temporary(bot, message.chat.id, 'Файл слишком большой. Максимальный размер — 50 МБ.')
        return
    DOCUMENTS.migrate()
    folder = DOCUMENTS.folder
    folder.mkdir(parents=True, exist_ok=True)
    destination = folder / name
    if destination.exists():
        destination = folder / f'{destination.stem}_{uuid4().hex[:12]}{destination.suffix}'
    key = (message.chat.id, user_id)
    batch = UPLOAD_BATCHES.get(key)
    if batch is None:
        batch = {'active': 0, 'saved': 0, 'failed': 0, 'last_finished': clock_time.monotonic()}
        UPLOAD_BATCHES[key] = batch
        task = asyncio.create_task(send_upload_summary(bot, key, batch))
        UPLOAD_TASKS.add(task)
        task.add_done_callback(UPLOAD_TASKS.discard)
    batch['active'] += 1
    try:
        remote = await bot.get_file(document.file_id)
        await bot.download_file(remote.file_path, destination=destination)
    except Exception:
        batch['failed'] += 1
        LOGGER.exception('Document upload failed')
    else:
        batch['saved'] += 1
    finally:
        batch['active'] -= 1
        batch['last_finished'] = clock_time.monotonic()
    # Keep upload mode active for the remaining documents and subsequent batches.


@router.message(F.text)
async def text_message(message: Message, bot: Bot) -> None:
    track_message(message)
    user_id = message.from_user.id if message.from_user else None
    if not is_allowed(user_id):

        await deny_access(message, bot)
        return
    assert user_id is not None
    data = session(user_id)
    state = data.get("state")
    text = message.text or ""

    if text == "ZU Numbers":
        clear_interactive_state(data)
        await send_temporary(bot, message.chat.id, "ZU Numbers — общая книга номеров", PHONEBOOK.menu())
        return
    if text in {"Отчёты и инструкции", "Инструкции/Полезные файлы"}:
        clear_interactive_state(data)
        await send_temporary(bot, message.chat.id, "Инструкции/Полезные файлы", DOCUMENTS.menu(keyboard))
        return
    if text == "Планировщик":
        clear_interactive_state(data)
        await send_temporary(bot, message.chat.id, "Общий планировщик задач", SCHEDULER.menu())
        return
    if state in {"job_time", "job_first", "job_last"} and text not in {"MISP", "Настройки", "Напоминания"}:
        await SCHEDULER.text(message, bot, data)
        return
    if text == "MISP":
        clear_interactive_state(data)
        await send_temporary(bot, message.chat.id, "MISP", misp_menu_keyboard())
        return
    if text == "Напоминания":
        clear_interactive_state(data)
        await show_reminders_menu(bot, message.chat.id)
        return
    if text == "Настройки":
        clear_interactive_state(data)
        await send_temporary(
            bot,
            message.chat.id,
            "Безопасные настройки конфигурации",
            settings_keyboard(),
        )
        return
    if state and state.startswith("numbers_"):
        await PHONEBOOK.text(message, bot, data)
        return
    if state and state.startswith('gen_'):
        await REPORT_FLOW.text(message, bot, data)
        return
    if state == 'custom_comment':
        if not text.strip() or len(text) > 3000:
            await send_temporary(bot, message.chat.id, 'Введите комментарий от 1 до 3000 символов.')
            return
        data.update(custom_comment=text.strip(), selected_template='custom', state='choosing_template')
        await send_temporary(bot, message.chat.id, 'Ваш комментарий:\n' + text.strip() + '\n\nПодтвердить публикацию?', confirmation_keyboard())
        return
    for case_export in CASE_EXPORTS:
        if state in case_export.input_states:
            await case_export.text(message, bot, data)
            return
    if state in {"report_first", "report_last"}:
        try:
            if state == "report_first":
                parse_month(text)
                data.update(report_first=text.strip(), state="report_last")
                await send_temporary(bot, message.chat.id,
                    "Введите последний месяц включительно (ММ.ГГГГ). Для одного месяца повторите первый.",
                    keyboard([[("Отмена", "menu:misp")]]))
                return
            first, last = month_range(data["report_first"], text)
        except ValueError as exc:
            await send_temporary(bot, message.chat.id, str(exc))
            return
        data.update(state="report_confirm", report_dates=[first, last])
        await send_temporary(bot, message.chat.id,
            f"Выгрузить закрытые кейсы в Google за {first} — {last}?",
            keyboard([[("Выгрузить", "report:run")], [("Отмена", "menu:misp")]]))
        return
    if state == 'zu_case_id':
        if not re.fullmatch(r'\s*\d+(?:[\s,;]+\d+)*\s*', text):
            await send_temporary(bot, message.chat.id, 'Введите ID кейса или несколько ID через пробел.')
            return
        data.update(close_queue=parse_case_ids(text), close_index=0, state='choosing_template', case_scope='zu')
        await show_next_case(bot, message.chat.id, data)
        return
    if state == "awaiting_case_ids":
        identifiers = parse_case_ids(text)
        if not identifiers:
            await send_temporary(bot, message.chat.id, "Не найдено ни одного числового ID.")
            return
        unavailable = [value for value in identifiers if value not in data.get("available_case_ids", set())]
        if unavailable:
            await send_temporary(bot, message.chat.id, "Эти ID отсутствуют в списке: " + ", ".join(unavailable))
            return
        data.update(close_queue=identifiers, close_index=0, state="choosing_template")
        await show_next_case(bot, message.chat.id, data)
        return
    if state == "awaiting_setting_value":
        key = data.get("setting_key")
        if key not in SAFE_SETTINGS:
            data.pop("state", None)
            return
        label, validator = SAFE_SETTINGS[key]
        try:
            value = validator(text)
        except ValueError as exc:
            await send_temporary(bot, message.chat.id, f"Некорректное значение: {exc}")
            return
        set_key(str(ENV_PATH), key, value, quote_mode="auto")
        os.environ[key] = value
        data.pop("state", None)
        data.pop("setting_key", None)
        group = next((name for name, (_, keys) in SETTINGS_GROUPS.items() if key in keys), None)
        await send_temporary(bot, message.chat.id, f"Настройка «{label}» сохранена: {value}", settings_keyboard(group))
        return
    if state == "reminder_awaiting_text":
        reminder_text = text.strip()
        if not reminder_text:
            await send_temporary(bot, message.chat.id, "Текст напоминания не может быть пустым.")
            return
        if len(reminder_text) > 3000:
            await send_temporary(bot, message.chat.id, "Текст слишком длинный: максимум 3000 символов.")
            return
        data["reminder_text"] = reminder_text
        data["state"] = "reminder_awaiting_datetime"
        if data.get("reminder_mode") == "tomorrow":
            prompt_text = "Укажите время на завтра в формате ЧЧ:ММ. Например: 09:30"
        else:
            prompt_text = (
                "Укажите дату и время: ДД.ММ ЧЧ:ММ или ДД.ММ.ГГГГ ЧЧ:ММ.\n"
                "Например: 18.09 09:30"
            )
        prompt = await send_temporary(
            bot,
            message.chat.id,
            prompt_text,
            keyboard([[("Отмена", "reminder:menu")]]),
        )
        data["prompt_message_id"] = prompt.message_id
        return
    if state == "reminder_awaiting_datetime":
        try:
            if data.get("reminder_mode") == "tomorrow":
                clock = parse_clock(text)
                tomorrow = datetime.now(reminder_timezone()).date() + timedelta(days=1)
                run_at = datetime.combine(tomorrow, clock, reminder_timezone())
            else:
                run_at = ensure_future(parse_reminder_datetime(text))
        except ValueError as exc:
            await send_temporary(bot, message.chat.id, f"Некорректное время: {exc}")
            return
        async with REMINDER_LOCK:
            reminders = load_reminders()
            reminder_id = uuid4().int
            reminder = {
                "id": reminder_id,
                "user_id": user_id,
                "chat_id": message.chat.id,
                "text": data["reminder_text"],
                "run_at": run_at.isoformat(),
            }
            reminders.append(reminder)
            save_reminders(reminders)
        clear_reminder_state(data)
        await send_temporary(
            bot,
            message.chat.id,
            "Напоминание сохранено.\n\n" + format_reminder(reminder),
            reminders_menu_keyboard(),
        )
        return
    if state in {"reminder_edit_text", "reminder_edit_datetime"}:
        reminder_id = int(data.get("reminder_id", 0))
        try:
            if state == "reminder_edit_text":
                new_value: str | datetime = text.strip()
                if not new_value:
                    raise ValueError("текст не может быть пустым")
                if len(new_value) > 3000:
                    raise ValueError("максимум 3000 символов")
            else:
                new_value = ensure_future(parse_reminder_datetime(text))
        except ValueError as exc:
            await send_temporary(bot, message.chat.id, f"Некорректное значение: {exc}")
            return
        updated: dict[str, Any] | None = None
        async with REMINDER_LOCK:
            reminders = load_reminders()
            for reminder in reminders:
                if reminder["id"] == reminder_id:
                    if state == "reminder_edit_text":
                        reminder["text"] = new_value
                    else:
                        assert isinstance(new_value, datetime)
                        reminder["run_at"] = new_value.isoformat()
                        reminder["delivered_to"] = []
                    updated = reminder
                    break
            if updated:
                save_reminders(reminders)
        clear_reminder_state(data)
        if not updated:
            await send_temporary(bot, message.chat.id, "Напоминание уже не найдено.", reminders_menu_keyboard())
            return
        await send_temporary(
            bot,
            message.chat.id,
            "Напоминание обновлено.\n\n" + format_reminder(updated),
            keyboard([[('← К списку', 'reminder:list:0')]]),
        )
        return
    if re.fullmatch(r"\s*\d+(?:[\s,;]+\d+)*\s*", text):
        clear_interactive_state(data)
        data.update(close_queue=parse_case_ids(text), close_index=0, state="choosing_template")
        await show_next_case(bot, message.chat.id, data)
        return
    await send_temporary(bot, message.chat.id, "Используйте кнопки меню или отправьте ID кейсов.", main_menu_keyboard())


async def run_subprocess_script(script_name: str, *arguments: str) -> tuple[int, str]:
    process = await asyncio.create_subprocess_exec(
        sys.executable, '-u', str(BASE_DIR / script_name), *arguments,
        cwd=str(BASE_DIR), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        limit=1024 * 1024,
    )
    LOGGER.info('Script %s: запуск, PID %s', script_name, process.pid)
    stdout, stderr = [], []
    started = last_output = clock_time.monotonic()

    async def read_stream(stream, output, label):
        nonlocal last_output
        while line := await stream.readline():
            text = line.decode('utf-8', errors='replace')
            output.append(text)
            last_output = clock_time.monotonic()
            LOGGER.info('Script %s [%s]: %s', script_name, label, text.rstrip())

    async def heartbeat():
        while True:
            await asyncio.sleep(15)
            if clock_time.monotonic() - last_output >= 15:
                LOGGER.info('Script %s: выполняется %.0f сек.; ожидаем следующий вывод',
                            script_name, clock_time.monotonic() - started)

    readers = asyncio.gather(read_stream(process.stdout, stdout, 'stdout'),
                             read_stream(process.stderr, stderr, 'stderr'))
    pulse = asyncio.create_task(heartbeat())
    try:
        async def finish():
            await process.wait()
            await asyncio.shield(readers)
        await asyncio.wait_for(finish(), timeout=3600)
    except asyncio.TimeoutError:
        if process.returncode is None:
            process.kill()
        await process.wait()
        await readers
        LOGGER.error('Script %s: превышен лимит 1 час, процесс остановлен', script_name)
        return 124, "Процесс остановлен: превышен лимит 1 час."
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
        await readers
        pulse.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await pulse
    code = process.returncode or 0
    LOGGER.log(logging.ERROR if code else logging.INFO,
               'Script %s: завершён, код %s, %.1f сек.', script_name, code, clock_time.monotonic() - started)
    output = ''.join(stdout)
    if code and stderr:
        output += '\n' + ''.join(stderr)
    return code, output


async def execute_script_button(
    bot: Bot, chat_id: int, data: dict[str, Any], script_name: str,
    arguments: list[str], title: str,
) -> None:
    if data.get("task_running"):
        await send_temporary(bot, chat_id, "Другая задача уже выполняется.")
        return
    data["task_running"] = True
    try:
        if script_name != "3.py":
            await send_temporary(bot, chat_id, f"{title}: выполняется…")
        if script_name == "misp_closed_to_google.py":
            async with GOOGLE_EXPORT_LOCK:
                code, output = await run_subprocess_script(script_name, *arguments)
        else:
            code, output = await run_subprocess_script(script_name, *arguments)

        prefix = "Готово" if code == 0 else f"Ошибка, код {code}"
        for chunk in split_text((output.strip() or "Нет вывода") if code == 0 else f"{prefix}\n{output}"):
            await send_temporary(bot, chat_id, chunk)
        if script_name != "3.py":
            await send_temporary(bot, chat_id, "MISP", misp_menu_keyboard())
    finally:
        data["task_running"] = False


@router.callback_query()
async def callback_router(query: CallbackQuery, bot: Bot) -> None:
    await query.answer()
    if not query.message or not isinstance(query.message, Message):
        return
    if not is_allowed(query.from_user.id):
        await deny_access(query.message, bot)
        return
    data = session(query.from_user.id)
    action = query.data or ""
    chat_id = query.message.chat.id
    if data.get('publishing') and (action.startswith('close:') or action.startswith('template:')):
        return
    if action.startswith('gen:'):
        await REPORT_FLOW.callback(query, bot, data)
        return
    if action.startswith('settings:'):
        group = action.split(':', 1)[1]
        if group not in SETTINGS_GROUPS:
            return
        data.pop('state', None)
        data.pop('setting_key', None)
        description = {
            'misp': 'Лимит отчёта, фильтры кейсов, интервалы запросов и уведомления. Увеличение пауз снижает нагрузку на MISP.',
            'trellix': 'Максимальное время ожидания этапов браузера. URL, логин и пароль задаются в .env на компьютере бота.',
            'telegram': 'Срок хранения сообщений в чате и часовой пояс напоминаний.',
            'google': 'Название листа для выгрузки закрытых кейсов.',
        }[group]
        await edit_message(query.message, SETTINGS_GROUPS[group][0] + '\n' + description, settings_keyboard(group))
        return
    if action == 'docs:menu':
        data.pop('state', None)
        await edit_message(query.message, 'Инструкции/Полезные файлы', DOCUMENTS.menu(keyboard))
        return
    if action == 'docs:get' or action.startswith(('docs:get:', 'docs:list:')):
        clear_interactive_state(data)
        markup, files = await asyncio.to_thread(DOCUMENTS.listing, keyboard)
        await edit_message(query.message, f'Доступные файлы: {len(files)}', markup)
        return
    if action == 'docs:upload' or action.startswith('docs:upload:'):
        clear_interactive_state(data)
        data['state'] = 'docs_upload'
        await edit_message(query.message, 'Отправьте файл документом Telegram. Он будет доступен всем участникам бота.',
            keyboard([[('Отмена', 'docs:menu')]]))
        return
    if action.startswith('docs:delete:'):
        token = action.removeprefix('docs:delete:')
        path = await asyncio.to_thread(DOCUMENTS.resolve, token)
        if path is None:
            await edit_message(query.message, 'Файл уже удалён или недоступен.',
                keyboard([[('← К файлам', 'docs:get')]]))
            return
        await edit_message(query.message,
            f'Удалить файл «{path.name}» из общего списка для всех участников?',
            keyboard([[('🗑 Удалить', f'docs:confirm_delete:{token}')], [('Отмена', 'docs:get')]]))
        return
    if action.startswith('docs:confirm_delete:'):
        token = action.removeprefix('docs:confirm_delete:')
        try:
            name = await asyncio.to_thread(DOCUMENTS.delete, token)
        except OSError:
            LOGGER.exception('Document deletion failed')
            await edit_message(query.message, 'Не удалось удалить файл. Попробуйте ещё раз.',
                keyboard([[('← К файлам', 'docs:get')]]))
            return
        markup, files = await asyncio.to_thread(DOCUMENTS.listing, keyboard)
        text = (f'Файл «{name}» удалён из общего списка. Копия сохранена в корзине.'
                if name else 'Файл уже удалён или недоступен.')
        await edit_message(query.message, f'{text}\nДоступные файлы: {len(files)}', markup)
        return
    if action.startswith('docs:file:'):
        path = await asyncio.to_thread(DOCUMENTS.resolve, action.removeprefix('docs:file:'))
        if path is None:
            await query.answer('Файл не найден или недоступен', show_alert=True)
            return
        sent = await bot.send_document(chat_id, FSInputFile(path), caption=path.name)
        track_message(sent)
        return

    if action == 'zu:menu':
        clear_interactive_state(data)
        await edit_message(query.message, 'Кейсы ЗУ: просмотр и публикация комментариев', keyboard([
            [('Открытые кейсы по городу', 'zu:cities')],
            [('Открыть кейс по ID', 'zu:id')], [('← MISP', 'menu:misp')]]))
        return
    if action == 'zu:id':
        clear_interactive_state(data)
        data.update(state='zu_case_id', case_scope='zu')
        await edit_message(query.message, 'Введите ID открытого кейса ЗУ (можно несколько):',
                           keyboard([[('Отмена', 'zu:menu')]]))
        return
    if action == 'zu:cities':
        clear_interactive_state(data)
        await edit_message(query.message, 'Загрузка открытых кейсов ЗУ по городам…')
        try:
            data['zu_cities'] = await asyncio.to_thread(load_cities)
        except Exception:
            LOGGER.exception('ZU cities failed')
            await edit_message(query.message, 'Не удалось загрузить города. Подробности в журнале.',
                               keyboard([[('Повторить', 'zu:cities')], [('← Назад', 'zu:menu')]]))
            return
        rows = [[(city, f'zu:city:{i}')] for i, (city, _) in enumerate(data['zu_cities'])]
        await edit_message(query.message, 'Выберите город:' if rows else 'Открытых кейсов ЗУ нет.',
                           keyboard(rows + [[('← Назад', 'zu:menu')]]))
        return
    if action.startswith('zu:city:'):
        index = action.rsplit(':', 1)[-1]
        cities = data.get('zu_cities', [])
        if not index.isdigit() or int(index) >= len(cities):
            await edit_message(query.message, 'Список устарел. Обновите города.', keyboard([[('Города', 'zu:cities')]]))
            return
        city, cases = cities[int(index)]
        data.update(case_scope='zu', available_case_ids=set(cases), state='awaiting_case_ids')
        text = city + '\n' + '\n'.join(f'{i}. {key} — {cases[key]}'
            for i, key in enumerate(sorted(cases, key=int), 1))
        for chunk in split_text(text):
            await send_temporary(bot, chat_id, chunk)
        await send_temporary(bot, chat_id, 'Отправьте ID кейсов для просмотра и комментария.',
                             keyboard([[('← Города', 'zu:cities')], [('Отмена', 'zu:menu')]]))
        return
    if action.startswith("numbers:"):
        await PHONEBOOK.callback(query, bot, data)
        return
    for case_export in CASE_EXPORTS:
        if action == case_export.menu_action or action.startswith(case_export.callback_prefix):
            await case_export.callback(query, bot, data)
            return
    if action == "report:run":
        if data.get("state") != "report_confirm":
            return
        first, last = data["report_dates"]
        clear_interactive_state(data)
        await execute_script_button(bot, chat_id, data, "misp_closed_to_google.py",
            ["--from-date", first, "--to-date", last], f"Закрытые кейсы {first} — {last}")
        return
    if action.startswith("job:"):
        await SCHEDULER.callback(query, bot, data)
        return
    if action == "reminder:menu":
        clear_reminder_state(data)
        await edit_message(
            query.message,
            "Напоминания\nЧасовой пояс: " + reminder_timezone().key,
            reminders_menu_keyboard(),
        )
    elif action in {"reminder:create:tomorrow", "reminder:create:custom"}:
        mode = action.rsplit(":", 1)[-1]
        data.update(state="reminder_awaiting_text", reminder_mode=mode)
        await edit_message(
            query.message,
            "Введите текст напоминания:",
            keyboard([[("Отмена", "reminder:menu")]]),
        )
        data["prompt_message_id"] = query.message.message_id
    elif action.startswith("reminder:list:"):
        try:
            page = int(action.rsplit(":", 1)[-1])
        except ValueError:
            page = 0
        clear_reminder_state(data)

        await show_reminders_list(bot, chat_id, query.from_user.id, page)
    elif action.startswith("reminder:view:"):
        try:
            reminder_id = int(action.rsplit(":", 1)[-1])
        except ValueError:
            await query.answer("Некорректный ID", show_alert=True)
            return
        reminder = find_user_reminder(reminder_id, query.from_user.id)
        if not reminder:
            await edit_message(query.message, "Напоминание уже не найдено.", reminders_menu_keyboard())
            return
        clear_reminder_state(data)
        await edit_message(
            query.message,
            format_reminder(reminder),
            keyboard([
                [("✏️ Текст", f"reminder:edit_text:{reminder_id}"),
                 ("🕓 Дата/время", f"reminder:edit_datetime:{reminder_id}")],
                [("🗑 Удалить", f"reminder:delete:{reminder_id}")],
                [("← К списку", "reminder:list:0")],
            ]),
        )
    elif action.startswith("reminder:edit_text:"):
        reminder_id = int(action.rsplit(":", 1)[-1])
        reminder = find_user_reminder(reminder_id, query.from_user.id)
        if not reminder:
            await edit_message(query.message, "Напоминание уже не найдено.", reminders_menu_keyboard())
            return
        data.update(state="reminder_edit_text", reminder_id=reminder_id)
        await edit_message(
            query.message,
            f"Текущий текст:\n{reminder['text']}\n\nОтправьте новый текст:",
            keyboard([[("Отмена", f"reminder:view:{reminder_id}")]]),
        )
        data["prompt_message_id"] = query.message.message_id
    elif action.startswith("reminder:edit_datetime:"):
        reminder_id = int(action.rsplit(":", 1)[-1])
        reminder = find_user_reminder(reminder_id, query.from_user.id)
        if not reminder:
            await edit_message(query.message, "Напоминание уже не найдено.", reminders_menu_keyboard())
            return
        data.update(state="reminder_edit_datetime", reminder_id=reminder_id)
        await edit_message(
            query.message,
            "Текущее время: " + reminder_datetime(reminder).strftime("%d.%m.%Y %H:%M")
            + "\n\nОтправьте новые дату и время: ДД.ММ ЧЧ:ММ или ДД.ММ.ГГГГ ЧЧ:ММ:",
            keyboard([[("Отмена", f"reminder:view:{reminder_id}")]]),
        )
        data["prompt_message_id"] = query.message.message_id
    elif action.startswith("reminder:delete_confirm:"):
        reminder_id = int(action.rsplit(":", 1)[-1])
        deleted = False
        async with REMINDER_LOCK:
            reminders = load_reminders()
            remaining = [
                item for item in reminders
                if not (item["id"] == reminder_id)
            ]
            deleted = len(remaining) != len(reminders)
            if deleted:
                save_reminders(remaining)
        await edit_message(
            query.message,
            "Напоминание удалено." if deleted else "Напоминание уже не найдено.",
            reminders_menu_keyboard(),
        )
    elif action.startswith("reminder:delete:"):
        reminder_id = int(action.rsplit(":", 1)[-1])
        reminder = find_user_reminder(reminder_id, query.from_user.id)
        if not reminder:
            await edit_message(query.message, "Напоминание уже не найдено.", reminders_menu_keyboard())
            return
        await edit_message(
            query.message,
            "Удалить это напоминание?\n\n" + format_reminder(reminder),
            keyboard([
                [("Удалить", f"reminder:delete_confirm:{reminder_id}")],
                [("Отмена", f"reminder:view:{reminder_id}")],
            ]),
        )
    elif action.startswith("reminder:dismiss:"):
        await edit_message(query.message, "✅ Выполнено")

    elif action == "menu:main":
        clear_interactive_state(data)
        await show_main_menu(bot, chat_id)
    elif action == "menu:misp":
        for key in ("state", "setting_key", "prompt_message_id"):
            data.pop(key, None)
        await edit_message(query.message, "MISP", misp_menu_keyboard())
    elif action == "misp:close":
        await edit_message(query.message, "Подготовка списка кейсов…")
        await begin_close_flow(bot, chat_id, data)
    elif action == "misp:closed_google":
        clear_interactive_state(data)
        data["state"] = "report_first"
        await edit_message(query.message,
            "Closed Cases (Month)\nВыберите период от 1 до 12 месяцев.\n"
            "Введите первый месяц: ММ.ГГГГ, например 01.2026.",
            keyboard([[("Отмена", "menu:misp")]]))
    elif action == "misp:available_zu":
        await execute_script_button(bot, chat_id, data, "3.py", [], "Получение Available Cases (ZU)")
    elif action == "misp:settings":
        data.pop("state", None)
        data.pop("setting_key", None)
        await edit_message(query.message, "Настройки — выберите раздел", settings_keyboard())
    elif action == "notify:toggle":
        enabled = not env_bool("MISP_NOTIFICATION_ENABLED", True)
        value = "true" if enabled else "false"
        set_key(str(ENV_PATH), "MISP_NOTIFICATION_ENABLED", value, quote_mode="auto")
        os.environ["MISP_NOTIFICATION_ENABLED"] = value
        await edit_message(query.message, "MISP", misp_menu_keyboard())
    elif action.startswith("setting:"):
        key = action.removeprefix("setting:")
        if key not in SAFE_SETTINGS:
            await query.answer("Настройка недоступна", show_alert=True)
            return
        label, _ = SAFE_SETTINGS[key]
        data.update(state="awaiting_setting_value", setting_key=key)
        await edit_message(
            query.message,
            f"Настройка: {label}\nТекущее значение: {os.getenv(key, 'не задано')}\n\n"
            "Отправьте новое значение сообщением.",
            keyboard([[("Отмена", "misp:settings")]]),
        )
        data["prompt_message_id"] = query.message.message_id
    elif action == 'close:custom':
        if data.get('close_index', 0) >= len(data.get('close_queue', [])):
            return
        data.update(state='custom_comment')
        data.pop('selected_template', None)
        data.pop('custom_comment', None)
        await send_temporary(bot, chat_id, 'Введите свой комментарий:', keyboard([[("Отмена", "close:cancel")]]))
    elif action.startswith("template:"):
        choice = action.removeprefix("template:")
        queue = data.get("close_queue", [])
        index = data.get("close_index", 0)
        if choice not in RESPONSE_TEMPLATES or index >= len(queue):
            await edit_message(query.message, "Сессия выбора устарела. Начните заново.")
            return
        data["selected_template"] = choice
        data.pop('custom_comment', None)
        data['state'] = 'choosing_template'
        await edit_message(
            query.message,
            f"Кейс {queue[index]}\n\nВыбранный комментарий:\n{RESPONSE_TEMPLATES[choice]}\n\n"
            "Подтвердить публикацию?",
            confirmation_keyboard(),
        )
    elif action == "close:back_templates":
        data.pop('selected_template', None)
        data.pop('custom_comment', None)
        data['state'] = 'choosing_template'
        queue = data.get("close_queue", [])
        index = data.get("close_index", 0)
        if index >= len(queue):
            await edit_message(query.message, "Сессия выбора устарела. Начните заново.")
            return
        event_id = queue[index]
        try:
            card = await asyncio.to_thread(load_case, event_id, *(['zu'] if data.get('case_scope') == 'zu' else []))
        except Exception as exc:
            await edit_message(query.message, f"Не удалось загрузить кейс {event_id}: {exc}")
            return
        await edit_message(query.message, render_case_card(event_id, card), templates_keyboard())
    elif action == "close:confirm":
        queue = data.get("close_queue", [])
        index = data.get("close_index", 0)
        choice = data.get("selected_template")
        comment = data.get('custom_comment') if choice == 'custom' else RESPONSE_TEMPLATES.get(choice)
        if data.get('publishing'):
            return
        if index >= len(queue) or not comment:
            await edit_message(query.message, "Сессия выбора устарела. Начните заново.")
            return
        event_id = queue[index]
        data['publishing'] = True
        try:
            await edit_message(query.message, f"Публикация комментария в кейсе {event_id}…")
            result = await asyncio.to_thread(publish_case_comment, event_id, comment,
                                            *(['zu'] if data.get('case_scope') == 'zu' else []))
        except Exception as exc:
            await edit_message(
                query.message,
                f"Ошибка публикации в кейсе {event_id}: {exc}",
                keyboard([
                    [("Повторить", "close:confirm")],
                    [("Пропустить", "close:skip")],
                    [("Отмена", "close:cancel")],
                ]),
            )
            return
        finally:
            data.pop('publishing', None)
        result_text = (
            "Комментарий уже существовал — дубль не добавлен."
            if result == "already_exists" else "Комментарий опубликован."
        )
        data["close_index"] = index + 1
        data.pop("selected_template", None)
        data.pop('custom_comment', None)

        await send_temporary(bot, chat_id, f"Кейс {event_id}: {result_text}")
        await show_next_case(bot, chat_id, data)
    elif action == "close:skip":
        data.pop('custom_comment', None)
        data["close_index"] = data.get("close_index", 0) + 1
        data.pop("selected_template", None)

        await show_next_case(bot, chat_id, data)
    elif action == "close:cancel":
        data.pop('custom_comment', None)
        for key in (
            "state", "available_case_ids", "close_queue", "close_index",
            "selected_template", "prompt_message_id",
        ):
            data.pop(key, None)
        await edit_message(query.message, "Обработка отменена.", misp_menu_keyboard())
    elif action.startswith("notify:case:"):
        event_id = action.rsplit(":", 1)[-1]
        data.update(close_queue=[event_id], close_index=0, state="choosing_template", case_scope='ca')
        await show_next_case(bot, chat_id, data)


@router.message()
async def unsupported_message(message: Message, bot: Bot) -> None:
    track_message(message)
    if not is_allowed(message.from_user.id if message.from_user else None):

        await deny_access(message, bot)
        return

    await send_temporary(bot, message.chat.id, "Используйте кнопки меню или /start.", main_menu_keyboard())


async def dispatch_case_notifications(bot: Bot, events) -> None:
    current = {compact_text(event.get("id")): event for event in events if event.get("id")}
    state = load_state()
    new_ids = register_current_cases(state, set(current))
    pending = state.setdefault("notification_pending", {})
    for event_id in new_ids:
        event = current[event_id]
        pending[event_id] = {
            "text": "Новый открытый MISP-кейс\n"
                f"ID: {event_id}\nДата: {compact_text(event.get('date')) or '—'}\n"
                f"Описание: {compact_text(event.get('info')) or '—'}",
            "recipients": {str(chat): "pending" for chat in sorted(allowed_user_ids())},
        }
    # Persist new cases before the first network send.
    save_state(state)
    for event_id, entry in list(pending.items()):
        for chat, status in list(entry["recipients"].items()):
            if status != "pending" or int(chat) not in allowed_user_ids():
                continue
            # A crash/network timeout can leave delivery ambiguous. Do not send
            # it again automatically, as Telegram has no idempotency key.
            latest = load_state()
            latest["notification_pending"][event_id]["recipients"][chat] = "sending"
            save_state(latest)
            try:
                message = await bot.send_message(int(chat), entry["text"],
                    reply_markup=keyboard([[("Открыть кейс", f"notify:case:{event_id}")]]))
            except TelegramAPIError as exc:
                from aiogram.exceptions import TelegramNetworkError
                outcome = "uncertain" if isinstance(exc, TelegramNetworkError) else "pending"
                LOGGER.warning("Notification %s to %s: %s (%s)", event_id, chat, type(exc).__name__, outcome)
            else:
                outcome = "sent"
            latest = load_state()
            latest["notification_pending"][event_id]["recipients"][chat] = outcome
            save_state(latest)
            if outcome == "sent":
                track_message(message)
        latest = load_state()
        recipients = latest["notification_pending"][event_id]["recipients"]
        if all(status == "sent" or int(chat) not in allowed_user_ids() for chat, status in recipients.items()):
            latest["notification_pending"].pop(event_id)
            save_state(latest)


async def notification_loop(bot: Bot) -> None:
    await asyncio.sleep(5)
    while True:
        interval = env_int("MISP_NOTIFICATION_INTERVAL_SECONDS", 180, 120, 3600)
        if env_bool("MISP_NOTIFICATION_ENABLED", True) and allowed_user_ids():
            try:
                # Avoid concurrent report and background MISP polling.
                if not REPORT_FLOW.lock.locked() and not REPORT_FLOW.jobs:
                    async with REPORT_FLOW.lock:
                        events = await asyncio.to_thread(load_available_cases)
                    await dispatch_case_notifications(bot, events)
            except Exception as exc:
                LOGGER.warning("MISP notification poll failed: %s", exc)
        await asyncio.sleep(interval)


async def dispatch_due_reminders(bot: Bot) -> int:
    sent = 0
    async with REMINDER_LOCK:
        reminders = load_reminders()
        for reminder in list(reminders):
            if reminder_datetime(reminder) > datetime.now(reminder_timezone()):
                continue
            recipients = allowed_user_ids()
            delivered = set(reminder.get("delivered_to", []))
            for chat_id in sorted(recipients - delivered):
                try:
                    await send_temporary(bot, chat_id,
                        "⏰ Общее напоминание\n\n" + reminder["text"] + "\n\n" +
                        reminder_datetime(reminder).strftime("%d.%m.%Y %H:%M"))
                except TelegramAPIError as exc:
                    LOGGER.warning("Reminder delivery failed: %s", exc)
                    continue
                delivered.add(chat_id)
                reminder["delivered_to"] = sorted(delivered)
                save_reminders(reminders)
                sent += 1
            if recipients and recipients <= delivered:
                reminders.remove(reminder)
                save_reminders(reminders)
    return sent


async def reminder_loop(bot: Bot) -> None:
    while True:
        try:
            await dispatch_due_reminders(bot)
        except Exception as exc:
            LOGGER.warning("Reminder scheduler failed: %s", exc)
        await asyncio.sleep(env_int("TELEGRAM_REMINDER_CHECK_SECONDS", 15, 5, 300))


async def message_cleanup_loop(bot: Bot) -> None:
    while True:
        try:
            await cleanup_expired_messages(bot)
        except Exception:
            LOGGER.exception("Message cleanup failed")
        await asyncio.sleep(15)


async def main_async() -> None:
    load_dotenv(ENV_PATH)
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("в .env не указан TELEGRAM_BOT_TOKEN; создайте новый токен после /revoke")
    if not allowed_user_ids():
        LOGGER.warning(
            "TELEGRAM_ALLOWED_USER_IDS пуст: доступен только показ Telegram user ID; "
            "остальные функции заблокированы"
        )
    bot = Bot(token=token)
    dispatcher = Dispatcher()
    dispatcher.include_router(router)
    await bot.set_my_commands([BotCommand(command="menu", description="Главное меню")])
    await bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    await bot.delete_webhook(drop_pending_updates=False)
    notification_task = asyncio.create_task(notification_loop(bot), name="misp-notification-loop")
    cleanup_task = asyncio.create_task(message_cleanup_loop(bot), name="telegram-cleanup-loop")
    reminder_task = asyncio.create_task(reminder_loop(bot), name="telegram-reminder-loop")
    scheduler_task = asyncio.create_task(SCHEDULER.loop(bot), name="scheduled-tasks")
    try:
        await dispatcher.start_polling(bot, allowed_updates=dispatcher.resolve_used_update_types())
    finally:
        for task in (notification_task, cleanup_task, reminder_task, scheduler_task):
            task.cancel()
        for task in (notification_task, cleanup_task, reminder_task, scheduler_task):
            with contextlib.suppress(asyncio.CancelledError):
                await task


def main() -> None:
    try:
        asyncio.run(main_async())
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        print(f"Ошибка запуска Telegram-бота: {exc}")
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
