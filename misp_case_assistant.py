#!/usr/bin/env python3
"""Интерактивный помощник для просмотра кейсов и публикации готовых ответов."""

from __future__ import annotations

import argparse
import html
import os
import shlex
import sys
import time
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any

import requests
import urllib3
from dotenv import load_dotenv


BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
RETRYABLE_HTTP_CODES = {429, 500, 502, 503, 504}

RESPONSE_TEMPLATES = {
    "1": "Подтверждено. Данная активность вызвано действиями легитимного ПО.",
    "2": "Отработано. Данный файл был удалён АВПО",
    "3": "Подтверждено. Данный файл был удалён действиями администратора.",
    "4": "Отработано. Данное действие было отклонено АВПО.",
}


def required_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"в .env не указано {name}")
    return value


def env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "да"}


def env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    raw_value = os.getenv(name, str(default)).strip()
    try:
        value = int(raw_value)
    except ValueError as exc:
        raise RuntimeError(f"{name} должен быть целым числом") from exc
    if not minimum <= value <= maximum:
        raise RuntimeError(
            f"{name} должен быть числом от {minimum} до {maximum}"
        )
    return value


def env_float(name: str, default: float, minimum: float, maximum: float) -> float:
    raw_value = os.getenv(name, str(default)).strip().replace(",", ".")
    try:
        value = float(raw_value)
    except ValueError as exc:
        raise RuntimeError(f"{name} должен быть числом") from exc
    if not minimum <= value <= maximum:
        raise RuntimeError(
            f"{name} должен быть числом от {minimum} до {maximum}"
        )
    return value


def compact_text(value: Any) -> str:
    return " ".join(str(value or "").split())


def normalized_text(value: Any) -> str:
    text = html.unescape(str(value or ""))
    return unicodedata.normalize("NFKC", text).casefold()


def response_preview(body: str, limit: int = 300) -> str:
    return compact_text(body)[:limit] or "пустой ответ"


def retry_after_seconds(response: requests.Response) -> float:
    value = response.headers.get("Retry-After", "").strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        return 0.0


def request_json(
    session: requests.Session,
    url: str,
    payload: dict[str, Any],
    verify_ssl: bool,
    max_retries: int,
    retry_delay: float,
) -> dict[str, Any]:
    last_error = "неизвестная ошибка"

    for attempt in range(1, max_retries + 1):
        retry_after = 0.0
        try:
            response = session.post(
                url,
                json=payload,
                verify=verify_ssl,
                timeout=(30, 180),
            )

            if response.status_code == 200:
                try:
                    data = response.json()
                except ValueError:
                    last_error = (
                        "HTTP 200, но вместо JSON получено: "
                        f"{response_preview(response.text)}"
                    )
                else:
                    if isinstance(data, dict):
                        return data
                    last_error = "MISP вернул JSON неожиданного формата"
            elif response.status_code == 403:
                raise RuntimeError(
                    "HTTP 403: MISP не принял API-ключ или недостаточно прав"
                )
            elif response.status_code in RETRYABLE_HTTP_CODES:
                if response.status_code == 429:
                    last_error = "HTTP 429: превышен лимит запросов MISP/nginx"
                    retry_after = retry_after_seconds(response)
                else:
                    last_error = (
                        f"HTTP {response.status_code}: "
                        f"{response_preview(response.text)}"
                    )
            else:
                raise RuntimeError(
                    f"HTTP {response.status_code}: {response_preview(response.text)}"
                )
        except requests.exceptions.RequestException as exc:
            last_error = str(exc)

        if attempt < max_retries:
            wait = max(retry_delay * attempt, retry_after)
            print(
                f"  Повтор {attempt + 1}/{max_retries} через {wait:g} сек. "
                f"Причина: {last_error}"
            )
            time.sleep(wait)

    raise RuntimeError(
        f"запрос не выполнен после {max_retries} попыток: {last_error}. "
        "Проверьте Ethernet-подключение к сети MISP"
    )


def normalize_events(data: dict[str, Any]) -> list[dict[str, Any]]:
    response = data.get("response", data)
    if isinstance(response, list):
        raw_events = response
    elif isinstance(response, dict):
        raw_events = response.get("Event", response.get("events", []))
    else:
        raw_events = []

    if isinstance(raw_events, dict):
        raw_events = [raw_events]
    if not isinstance(raw_events, list):
        raise RuntimeError("MISP вернул события в неожиданном формате")

    events: list[dict[str, Any]] = []
    for item in raw_events:
        if not isinstance(item, dict):
            continue
        event = item.get("Event")
        events.append(event if isinstance(event, dict) else item)
    return events


def normalize_discussion_posts(data):
    """Read supported Discussion envelopes without discarding post authors."""
    if isinstance(data, dict):
        if data.get('errors') or data.get('error'):
            raise ValueError('Discussion вернул ошибку API')
        if 'response' in data:
            return normalize_discussion_posts(data['response'])
        if 'Thread' in data:
            thread = data['Thread']
            if isinstance(thread, dict) and 'Post' in thread:
                return normalize_discussion_posts(thread['Post'])
            if 'Post' in data:
                return normalize_discussion_posts(data['Post'])
            if isinstance(thread, dict) and str(thread.get('post_count')) == '0':
                return []
            raise ValueError('В ответе Thread отсутствует список Post')
        if 'Post' in data:
            post = data['Post']
            if isinstance(post, dict) and 'contents' in post:
                # CakePHP associations may be siblings of Post.
                merged = dict(post)
                for key in ('User', 'Org', 'Organisation', 'Organization', 'org_id', 'org_name'):
                    if key in data and key not in merged:
                        merged[key] = data[key]
                return [merged]
            return normalize_discussion_posts(post)
        if isinstance(data.get('contents'), str):
            return [data]
    elif isinstance(data, list):
        result = []
        for item in data:
            result.extend(normalize_discussion_posts(item))
        return result
    raise ValueError('Неизвестная структура ответа Discussion')


class MispClient:
    def __init__(self) -> None:
        self.base_url = required_env("MISP_URL").rstrip("/")
        self.api_key = os.getenv(
            "MISP_KEY", os.getenv("MISP_API_KEY", "")
        ).strip()
        if not self.api_key:
            raise RuntimeError("в .env не указано MISP_KEY")

        self.verify_ssl = env_bool("VERIFY_SSL", False)
        self.sharing_group_id = os.getenv(
            "CASE_ASSISTANT_SHARING_GROUP_ID", "125"
        ).strip()
        self.open_tag = os.getenv("OPEN_TAG", 'status:type="open"').strip()
        self.page_size = env_int("CASE_ASSISTANT_PAGE_SIZE", 100, 1, 1000)
        self.max_retries = env_int("MISP_RETRY_ATTEMPTS", 5, 1, 10)
        self.retry_delay = env_float(
            "MISP_RETRY_SLEEP_SECONDS", 5, 0.5, 300
        )
        self.page_delay = env_float("MISP_REQUEST_DELAY", 2, 0, 60)

        if not self.sharing_group_id:
            raise RuntimeError("CASE_ASSISTANT_SHARING_GROUP_ID не может быть пустым")
        if not self.open_tag:
            raise RuntimeError("OPEN_TAG не может быть пустым")
        if not self.verify_ssl:
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

        self.session = requests.Session()
        self.session.headers.update(
            {
                "Authorization": self.api_key,
                "Accept": "application/json",
                "Content-Type": "application/json",
            }
        )

    def close(self) -> None:
        self.session.close()

    def _search(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        data = request_json(
            session=self.session,
            url=f"{self.base_url}/events/restSearch",
            payload=payload,
            verify_ssl=self.verify_ssl,
            max_retries=self.max_retries,
            retry_delay=self.retry_delay,
        )
        return normalize_events(data)

    def available_cases(self) -> list[dict[str, Any]]:
        events_by_id: dict[str, dict[str, Any]] = {}
        page = 1

        while True:
            print(f"Загрузка доступных кейсов: страница {page}")
            events = self._search(
                {
                    "returnFormat": "json",
                    "sharinggroup": self.sharing_group_id,
                    "tags": self.open_tag,
                    "metadata": True,
                    "includeEventTags": True,
                    "limit": self.page_size,
                    "page": page,
                    "order": "id asc",
                }
            )
            if not events:
                break
            new_on_page = 0
            for event in events:
                event_id = compact_text(event.get("id"))
                if event_id and event_id not in events_by_id:
                    events_by_id[event_id] = event
                    new_on_page += 1
            if len(events) >= self.page_size and new_on_page == 0:
                raise RuntimeError(
                    "MISP повторно вернул ту же страницу; realtime-сканирование "
                    "остановлено, чтобы не зависнуть на пагинации"
                )
            if len(events) < self.page_size:
                break
            page += 1
            time.sleep(self.page_delay)

        return sorted(events_by_id.values(), key=event_sort_key)

    def get_case(self, event_id: str) -> dict[str, Any]:
        events = self._search(
            {
                "returnFormat": "json",
                "eventid": event_id,
                "sharinggroup": self.sharing_group_id,
                "tags": self.open_tag,
                "metadata": False,
                "includeEventTags": True,
                "limit": 1,
            }
        )
        for event in events:
            if compact_text(event.get("id")) == event_id:
                return event
        raise RuntimeError(
            f"открытый кейс {event_id} в Sharing Group "
            f"{self.sharing_group_id} не найден или недоступен"
        )

    def _get_json(self, url: str, not_found_empty: bool = False) -> dict[str, Any]:
        last_error = "неизвестная ошибка"
        self.discussion_retry_after = 0.0

        for attempt in range(1, self.max_retries + 1):
            retry_after = 0.0
            try:
                response = self.session.get(
                    url,
                    verify=self.verify_ssl,
                    timeout=(30, 180),
                )
                if response.status_code == 200:
                    try:
                        data = response.json()
                    except ValueError:
                        last_error = (
                            "HTTP 200, но вместо JSON получено: "
                            f"{response_preview(response.text)}"
                        )
                    else:
                        if not isinstance(data, (dict, list)):
                            raise RuntimeError("Некорректный формат ответа Discussion")
                        return data
                elif response.status_code == 404 and not_found_empty:
                    return {}
                elif response.status_code == 403:
                    raise RuntimeError(
                        "HTTP 403: API-ключ не имеет доступа к Discussion"
                    )
                elif response.status_code in RETRYABLE_HTTP_CODES:
                    if response.status_code == 429:
                        last_error = "HTTP 429: превышен лимит запросов MISP/nginx"
                        retry_after = retry_after_seconds(response)
                        self.discussion_retry_after = retry_after
                    else:
                        last_error = (
                            f"HTTP {response.status_code}: "
                            f"{response_preview(response.text)}"
                        )
                else:
                    raise RuntimeError(
                        f"HTTP {response.status_code}: "
                        f"{response_preview(response.text)}"
                    )
            except requests.exceptions.RequestException as exc:
                last_error = str(exc)

            if attempt < self.max_retries:
                wait = max(self.retry_delay * attempt, retry_after)
                print(f"  Повтор чтения Discussion через {wait:g} сек.")
                time.sleep(wait)

        raise RuntimeError(
            f"не удалось прочитать Discussion: {last_error}. "
            "Проверьте Ethernet-подключение"
        )

    def discussion_posts(self, event_id: str) -> list[dict[str, Any]]:
        data = self._get_json(
            f"{self.base_url}/threads/viewEvent/{event_id}",
            not_found_empty=False,
        )
        return normalize_discussion_posts(data)

    def discussion_contains(self, event_id: str, message: str) -> bool:
        expected = compact_text(message)
        return any(
            compact_text(post.get("contents")) == expected
            for post in self.discussion_posts(event_id)
        )

    def publish_comment(self, event_id: str, message: str) -> str:
        if self.discussion_contains(event_id, message):
            return "already_exists"

        url = f"{self.base_url}/posts/add/event/{event_id}"
        payload = {"Post": {"message": message}}
        last_error = "неизвестная ошибка"

        for attempt in range(1, self.max_retries + 1):
            retry_after = 0.0
            uncertain_result = False
            try:
                response = self.session.post(
                    url,
                    json=payload,
                    verify=self.verify_ssl,
                    timeout=(30, 180),
                    allow_redirects=False,
                )

                # PostsController сохраняет запись и перенаправляет на Discussion.
                if response.status_code in {302, 303}:
                    return "published"
                if response.status_code in {200, 201}:
                    if self.discussion_contains(event_id, message):
                        return "published"
                    last_error = (
                        "MISP ответил успешно, но сообщение не найдено в Discussion"
                    )
                    uncertain_result = True
                elif response.status_code == 403:
                    raise RuntimeError(
                        "HTTP 403: API-ключ не имеет права публиковать Discussion"
                    )
                elif response.status_code in RETRYABLE_HTTP_CODES:
                    if response.status_code == 429:
                        last_error = "HTTP 429: превышен лимит запросов MISP/nginx"
                        retry_after = retry_after_seconds(response)
                    else:
                        last_error = (
                            f"HTTP {response.status_code}: "
                            f"{response_preview(response.text)}"
                        )
                        uncertain_result = True
                else:
                    raise RuntimeError(
                        f"HTTP {response.status_code}: "
                        f"{response_preview(response.text)}"
                    )

            except requests.exceptions.RequestException as exc:
                last_error = str(exc)
                uncertain_result = True

            # При таймауте или 5xx POST мог сохраниться до обрыва ответа.
            if uncertain_result:
                try:
                    if self.discussion_contains(event_id, message):
                        return "published"
                except RuntimeError:
                    pass

            if attempt < self.max_retries:
                wait = max(self.retry_delay * attempt, retry_after)
                print(
                    f"  Повтор публикации {attempt + 1}/{self.max_retries} "
                    f"через {wait:g} сек. Причина: {last_error}"
                )
                time.sleep(wait)

        raise RuntimeError(
            f"комментарий не опубликован после {self.max_retries} попыток: "
            f"{last_error}"
        )


def event_sort_key(event: dict[str, Any]) -> tuple[int, int | str]:
    event_id = compact_text(event.get("id"))
    try:
        return 0, int(event_id)
    except ValueError:
        return 1, event_id


def flatten_attributes(event: dict[str, Any]) -> list[dict[str, Any]]:
    attributes: list[dict[str, Any]] = []
    for attribute in event.get("Attribute", []) or []:
        if isinstance(attribute, dict):
            copied = dict(attribute)
            copied["_source"] = "Event"
            attributes.append(copied)

    for misp_object in event.get("Object", []) or []:
        if not isinstance(misp_object, dict):
            continue
        object_name = compact_text(misp_object.get("name")) or "Object"
        for attribute in misp_object.get("Attribute", []) or []:
            if isinstance(attribute, dict):
                copied = dict(attribute)
                copied["_source"] = object_name
                attributes.append(copied)
    return attributes


def attribute_label(attribute: dict[str, Any]) -> str:
    return (
        compact_text(attribute.get("comment"))
        or compact_text(attribute.get("object_relation"))
        or "Без названия"
    )


def normalized_field_name(value: Any) -> str:
    return "".join(
        character
        for character in normalized_text(value)
        if character.isalnum()
    )


def unique_values(attributes: list[dict[str, Any]]) -> str:
    values: list[str] = []
    for attribute in attributes:
        value = compact_text(attribute.get("value"))
        if value and value not in values:
            values.append(value)
    return "; ".join(values) if values else "—"


def attributes_by_comment(
    attributes: list[dict[str, Any]],
    *comments: str,
) -> list[dict[str, Any]]:
    expected = {normalized_field_name(comment) for comment in comments}
    return [
        attribute
        for attribute in attributes
        if normalized_field_name(attribute.get("comment")) in expected
    ]


def format_occurrence_time(value: str) -> str:
    candidate = value.strip()
    if not candidate:
        return "—"
    try:
        parsed = datetime.fromisoformat(candidate.replace("Z", "+00:00"))
    except ValueError:
        return candidate
    return parsed.strftime("%H:%M:%S %d/%m/%Y")


def case_card_values(attributes: list[dict[str, Any]]) -> list[tuple[str, str]]:
    organization = unique_values(
        attributes_by_comment(attributes, "Наименование ГО")
    )
    if organization == "—":
        organization = unique_values(
            [
                attribute
                for attribute in attributes
                if normalized_field_name(attribute.get("type")) == "campaignname"
            ]
        )

    threat = unique_values(attributes_by_comment(attributes, "Угроза"))
    if threat == "—":
        threat = unique_values(
            [
                attribute
                for attribute in attributes
                if normalized_field_name(attribute.get("category")) == "payloadtype"
            ]
        )

    occurrence_attributes = attributes_by_comment(
        attributes,
        "Время возникновения",
    )
    occurrence_values: list[str] = []
    for attribute in occurrence_attributes:
        formatted = format_occurrence_time(
            compact_text(attribute.get("value"))
        )
        if formatted != "—" and formatted not in occurrence_values:
            occurrence_values.append(formatted)

    return [
        ("Наименование ГО", organization),
        ("Город", unique_values(attributes_by_comment(attributes, "Город"))),
        (
            "Пользователь",
            unique_values(attributes_by_comment(attributes, "Пользователь")),
        ),
        (
            "IP-адрес",
            unique_values(
                attributes_by_comment(
                    attributes,
                    "IP-адрес",
                    "IP-адрес пользователя",
                )
            ),
        ),
        (
            "Имя компьютера",
            unique_values(attributes_by_comment(attributes, "Имя компьютера")),
        ),
        (
            "Категория",
            unique_values(attributes_by_comment(attributes, "Категория")),
        ),
        ("Угроза", threat),
        (
            "Количество",
            unique_values(attributes_by_comment(attributes, "Количество")),
        ),
        (
            "Время возникновения",
            "; ".join(occurrence_values) if occurrence_values else "—",
        ),
    ]


def print_available_cases(events: list[dict[str, Any]], sharing_group_id: str) -> None:
    if not events:
        print(
            f"\nОткрытые кейсы Sharing Group {sharing_group_id} не найдены."
        )
        return

    print(f"\nДоступные открытые кейсы Sharing Group {sharing_group_id}:\n")
    for event in events:
        event_id = compact_text(event.get("id")) or "?"
        event_date = compact_text(event.get("date")) or "нет даты"
        info = compact_text(event.get("info")) or "без описания"
        print(f"{event_id:<10} {event_date:<12} {info}")
    print(f"\nВсего: {len(events)}")


def print_case(event: dict[str, Any], attributes: list[dict[str, Any]]) -> None:
    print("\n" + "=" * 78)
    print(f"MISP-кейс: {compact_text(event.get('id'))}")
    print("=" * 78)

    if not attributes:
        print("Атрибуты отсутствуют.")
        return

    for index, (label, value) in enumerate(case_card_values(attributes), start=1):
        print(f"{index}) {label}: {value}")


def choose_and_publish_template(client: MispClient, event_id: str) -> None:
    print("\nГотовые ответы:")
    for number, message in RESPONSE_TEMPLATES.items():
        print(f"{number}) {message}")
    print("0) Не публиковать комментарий")

    try:
        choice = input("\nВыберите ответ [0-4]: ").strip()
    except EOFError:
        print("\nПубликация отменена: нет интерактивного ввода.")
        return

    if choice == "0" or not choice:
        print("Публикация отменена.")
        return
    message = RESPONSE_TEMPLATES.get(choice)
    if message is None:
        print("Публикация отменена: нужно выбрать цифру от 0 до 4.")
        return

    print(f"\nБудет опубликовано в Discussion кейса {event_id}:")
    print(message)
    try:
        confirmation = input("Подтвердить публикацию? [да/нет]: ").strip().casefold()
    except EOFError:
        print("\nПубликация отменена: подтверждение не получено.")
        return
    if confirmation not in {"да", "д", "yes", "y"}:
        print("Публикация отменена.")
        return

    result = client.publish_comment(event_id, message)
    if result == "already_exists":
        print("Такой комментарий уже есть в Discussion — повтор не добавлен.")
    else:
        print("Комментарий успешно опубликован в Discussion.")


def show_case(client: MispClient, event_id: str) -> None:
    if not event_id.isdigit():
        raise RuntimeError("ID кейса должен состоять из цифр")
    event = client.get_case(event_id)
    attributes = flatten_attributes(event)
    print_case(event, attributes)
    choose_and_publish_template(client, event_id)


def run_command(
    client: MispClient,
    command: list[str],
) -> bool:
    if not command:
        return True
    action = command[0].casefold()
    if action in {"exit", "quit", "выход"}:
        return False
    if action in {"help", "помощь"}:
        print(
            "Команды:\n"
            "  available_cases  — список открытых кейсов Sharing Group 125\n"
            "  <ID>             — показать кейс и выбрать готовый ответ\n"
            "  case <ID>        — то же самое\n"
            "  exit             — выход"
        )
        return True
    if action == "available_cases":
        print_available_cases(client.available_cases(), client.sharing_group_id)
        return True
    if action == "case":
        if len(command) != 2:
            raise RuntimeError("использование: case <ID>")
        show_case(client, command[1])
        return True
    if len(command) == 1 and command[0].isdigit():
        show_case(client, command[0])
        return True
    raise RuntimeError("неизвестная команда; введите help")


def interactive_shell(client: MispClient) -> None:
    print("MISP Case Assistant. Введите help для списка команд.")
    while True:
        try:
            raw_command = input("misp> ").strip()
        except EOFError:
            print()
            return
        if not raw_command:
            continue
        try:
            command = shlex.split(raw_command)
            if not run_command(client, command):
                return
        except ValueError as exc:
            print(f"Ошибка команды: {exc}")
        except RuntimeError as exc:
            print(f"Ошибка: {exc}")


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Просмотр открытых кейсов Sharing Group 125 и публикация "
            "готового ответа в Discussion"
        )
    )
    parser.add_argument(
        "command",
        nargs="*",
        help="available_cases, case <ID> или просто <ID>",
    )
    return parser.parse_args()


def main() -> None:
    load_dotenv(ENV_PATH)
    args = parse_arguments()
    client: MispClient | None = None

    try:
        client = MispClient()
        if args.command:
            run_command(client, args.command)
        else:
            interactive_shell(client)
    except KeyboardInterrupt:
        print("\nОстановлено пользователем.")
        sys.exit(130)
    except Exception as exc:
        print(f"Ошибка: {exc}")
        sys.exit(1)
    finally:
        if client is not None:
            client.close()


if __name__ == "__main__":
    main()
