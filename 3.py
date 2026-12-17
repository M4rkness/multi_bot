#!/usr/bin/env python3
"""Выводит текущие открытые MISP-кейсы, сгруппированные по городу."""

from __future__ import annotations

import os
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

import requests
import urllib3
from dotenv import load_dotenv


BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
RETRYABLE_HTTP_CODES = {429, 500, 502, 503, 504}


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


def response_preview(body: str, limit: int = 300) -> str:
    compact = " ".join(body.split())
    return compact[:limit] or "пустой ответ"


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
                    "HTTP 403: MISP не принял API-ключ или у пользователя "
                    "недостаточно прав"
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
                f"Причина: {last_error}", file=sys.stderr
            )
            time.sleep(wait)

    raise RuntimeError(
        f"запрос не выполнен после {max_retries} попыток: {last_error}"
    )


def normalize_attributes(data: dict[str, Any]) -> list[dict[str, Any]]:
    response = data.get("response", data)

    if isinstance(response, dict):
        raw_attributes = response.get("Attribute", response.get("attributes", []))
    elif isinstance(response, list):
        raw_attributes = response
    else:
        raw_attributes = []

    if isinstance(raw_attributes, dict):
        raw_attributes = [raw_attributes]
    if not isinstance(raw_attributes, list):
        raise RuntimeError("MISP вернул список атрибутов неожиданного формата")

    attributes: list[dict[str, Any]] = []
    for item in raw_attributes:
        if not isinstance(item, dict):
            continue
        wrapped_attribute = item.get("Attribute")
        if isinstance(wrapped_attribute, dict):
            attribute = dict(wrapped_attribute)
            if "Event" not in attribute and isinstance(item.get("Event"), dict):
                attribute["Event"] = item["Event"]
            attributes.append(attribute)
        else:
            attributes.append(item)
    return attributes


def fetch_all_attributes(
    session: requests.Session,
    misp_url: str,
    open_tag: str,
    excluded_sharing_group: str,
    city_comment: str,
    page_size: int,
    verify_ssl: bool,
    max_retries: int,
    retry_delay: float,
    page_delay: float,
) -> list[dict[str, Any]]:
    endpoint = f"{misp_url.rstrip('/')}/attributes/restSearch"
    page = 1
    attributes: list[dict[str, Any]] = []
    seen_attribute_ids: set[str] = set()

    while True:
        payload: dict[str, Any] = {
            "returnFormat": "json",
            "comment": city_comment,
            "category": "Attribution",
            "type": "text",
            "withAttachments": False,
            "tags": [open_tag],
            "limit": page_size,
            "page": page,
            "includeContext": True,
            "includeEventTags": True,
            "order": "event_id asc",
        }
        if excluded_sharing_group:
            payload["sharinggroup"] = f"!{excluded_sharing_group}"

        print(f"Загрузка MISP: страница {page}", file=sys.stderr)
        page_attributes = normalize_attributes(
            request_json(
                session=session,
                url=endpoint,
                payload=payload,
                verify_ssl=verify_ssl,
                max_retries=max_retries,
                retry_delay=retry_delay,
            )
        )
        if not page_attributes:
            break

        new_on_page = 0
        for attribute in page_attributes:
            attribute_id = str(attribute.get("id", "")).strip()
            identity = attribute_id or repr(
                (
                    attribute.get("event_id"),
                    attribute.get("value"),
                    attribute.get("comment"),
                )
            )
            if identity in seen_attribute_ids:
                continue
            seen_attribute_ids.add(identity)
            attributes.append(attribute)
            new_on_page += 1

        if len(page_attributes) >= page_size and new_on_page == 0:
            raise RuntimeError(
                "MISP повторно вернул ту же страницу; пагинация остановлена, "
                "чтобы не сформировать недостоверный результат"
            )
        if len(page_attributes) < page_size:
            break

        page += 1
        time.sleep(page_delay)

    return attributes


def normalized_label(value: Any) -> str:
    return " ".join(str(value or "").split()).casefold()


def event_sort_key(event_id: str) -> tuple[int, int | str]:
    try:
        return 0, int(event_id)
    except ValueError:
        return 1, event_id


def group_cases_by_city(
    attributes: list[dict[str, Any]],
    city_comment: str,
) -> tuple[dict[str, dict[str, str]], dict[str, str], int]:
    city_events: dict[str, dict[str, str]] = defaultdict(dict)
    city_labels: dict[str, str] = {}
    skipped = 0
    expected_comment = normalized_label(city_comment)

    for attribute in attributes:
        if normalized_label(attribute.get("comment")) != expected_comment:
            skipped += 1
            continue

        city = " ".join(str(attribute.get("value", "")).split())
        event_id = str(attribute.get("event_id", "")).strip()
        if not city or not event_id:
            skipped += 1
            continue

        event = attribute.get("Event")
        event_date = "нет данных"
        if isinstance(event, dict) and event.get("date"):
            event_date = str(event["date"]).strip()

        city_key = normalized_label(city)
        city_labels.setdefault(city_key, city)
        city_events[city_key][event_id] = event_date

    return dict(city_events), city_labels, skipped


def print_report(
    city_events: dict[str, dict[str, str]],
    city_labels: dict[str, str],
    attribute_count: int,
    skipped: int,
) -> None:
    if not city_events:
        print("\nОткрытые кейсы с атрибутом «Город» не найдены.")
        return

    sorted_cities = sorted(
        city_events.items(),
        key=lambda item: (-len(item[1]), city_labels[item[0]].casefold()),
    )
    unique_event_ids: set[str] = set()

    print()
    for city_key, events in sorted_cities:
        print(city_labels[city_key])
        for number, (event_id, event_date) in enumerate(sorted(
            events.items(), key=lambda item: event_sort_key(item[0])
        ), 1):
            unique_event_ids.add(event_id)
            print(f"{number}. {event_id} - {event_date}")
        print()



def main() -> None:
    load_dotenv(ENV_PATH)

    try:
        misp_url = required_env("MISP_URL")
        misp_key = os.getenv("MISP_KEY", os.getenv("MISP_API_KEY", "")).strip()
        if not misp_key:
            raise RuntimeError("в .env не указано MISP_KEY")

        verify_ssl = env_bool("VERIFY_SSL", False)
        open_tag = os.getenv("OPEN_TAG", 'status:type="open"').strip()
        excluded_sharing_group = os.getenv(
            "EXCLUDE_SHARING_GROUP_ID", "125"
        ).strip()
        city_comment = os.getenv("CITY_ATTRIBUTE_COMMENT", "Город").strip()
        page_size = env_int("OPEN_CASES_PAGE_SIZE", 100, 1, 1000)
        max_retries = env_int("MISP_RETRY_ATTEMPTS", 5, 1, 10)
        retry_delay = env_float("MISP_RETRY_SLEEP_SECONDS", 5, 0.5, 300)
        page_delay = env_float("MISP_REQUEST_DELAY", 2, 0, 60)

        if not open_tag:
            raise RuntimeError("OPEN_TAG не может быть пустым")
        if not city_comment:
            raise RuntimeError("CITY_ATTRIBUTE_COMMENT не может быть пустым")
        if not verify_ssl:
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

        session = requests.Session()
        session.headers.update(
            {
                "Authorization": misp_key,
                "Accept": "application/json",
                "Content-Type": "application/json",
            }
        )

        attributes = fetch_all_attributes(
            session=session,
            misp_url=misp_url,
            open_tag=open_tag,
            excluded_sharing_group=excluded_sharing_group,
            city_comment=city_comment,
            page_size=page_size,
            verify_ssl=verify_ssl,
            max_retries=max_retries,
            retry_delay=retry_delay,
            page_delay=page_delay,
        )
        city_events, city_labels, skipped = group_cases_by_city(
            attributes, city_comment
        )

    except KeyboardInterrupt:
        print("\nОстановлено пользователем. Результат не сформирован.")
        sys.exit(130)
    except Exception as exc:
        print(f"\nОшибка: {exc}")
        print("Результат не сформирован, чтобы не показывать неполные данные.")
        sys.exit(1)
    finally:
        if "session" in locals():
            session.close()

    print_report(city_events, city_labels, len(attributes), skipped)


if __name__ == "__main__":
    main()
