#!/usr/bin/env python3
"""Выгружает события MISP за период в Google Таблицу."""

from __future__ import annotations

import argparse
import html
import os
import sys
import time
import unicodedata
from datetime import date
from pathlib import Path
from typing import Any
from uuid import uuid4

import requests
import urllib3
from dotenv import load_dotenv

from zu_cases import cities_for, parse_sharing_group_id
from zu_export_files import (
    CASE_HEADERS, CASE_SCOPE_LABELS, CASE_STATUS_DESCRIPTIONS, CASE_STATUS_HEADERS, CaseExportSnapshot,
)


BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"

PAGE_SIZE = 100
MAX_RETRIES = 3
REQUEST_DELAY = 5
GOOGLE_BATCH_SIZE = 500
DEFAULT_DISCUSSION_REQUEST_DELAY = 2.0
SHEETS_SCOPE = "https://www.googleapis.com/auth/spreadsheets"

HEADERS = list(CASE_HEADERS)
CASE_STATUS_LABELS = {"open": "Открыт", "ongoing": "В работе", "closed": "Закрыт"}


def env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "да"}


def required_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"в .env не указано {name}")
    return value


def env_float(
    name: str,
    default: float,
    minimum: float,
    maximum: float,
) -> float:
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


def parse_iso_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f'неверная дата "{value}", ожидается формат ГГГГ-ММ-ДД'
        ) from exc


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Выгрузить события MISP за указанный диапазон "
            "дат и синхронизировать их с Google Таблицей."
        )
    )
    parser.add_argument(
        "--from-date",
        type=parse_iso_date,
        help="начало периода включительно, ГГГГ-ММ-ДД",
    )
    parser.add_argument(
        "--to-date",
        type=parse_iso_date,
        help="конец периода включительно, ГГГГ-ММ-ДД",
    )
    parser.add_argument('--scope', choices=['ca', 'zu'], default='ca', help='ЦА или ЗУ')
    parser.add_argument('--status', choices=(*CASE_STATUS_DESCRIPTIONS, 'close'), default='closed',
                        help='open, close, ongoing или all (все три статуса)')
    parser.add_argument('--misp-source', choices=['external', 'internal'], default='external',
                        help='источник MISP; internal доступен для локального снимка ЦА')
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--sharing-group-id', help='точный ID Sharing Group для ЗУ или снимка ЦА')
    group.add_argument('--all-sharing-groups', action='store_true',
                       help='собрать снимок без фильтра Sharing Group')
    checkpoint = parser.add_mutually_exclusive_group()
    checkpoint.add_argument("--save-zu-snapshot", type=Path, metavar="PATH",
                            help="собрать ЗУ из MISP и сохранить локальный снимок без Google")
    checkpoint.add_argument("--load-zu-snapshot", type=Path, metavar="PATH",
                            help="выгрузить сохранённый снимок ЗУ в Google без MISP")
    checkpoint.add_argument("--save-ca-snapshot", type=Path, metavar="PATH",
                            help="собрать ЦА из MISP и сохранить локальный снимок без Google")
    checkpoint.add_argument("--load-ca-snapshot", type=Path, metavar="PATH",
                            help="выгрузить сохранённый снимок ЦА в Google без MISP")
    args = parser.parse_args()
    if args.status == "close":
        args.status = "closed"

    if args.misp_source == "internal" and args.save_ca_snapshot is None:
        parser.error("--misp-source internal требует --save-ca-snapshot")
    if args.all_sharing_groups and args.save_ca_snapshot is None and args.save_zu_snapshot is None:
        parser.error("--all-sharing-groups требует --save-ca-snapshot или --save-zu-snapshot")
    if args.load_zu_snapshot is not None or args.load_ca_snapshot is not None:
        if any((args.from_date, args.to_date, args.sharing_group_id)) or args.status != "closed":
            parser.error("При загрузке снимка период, группа и статусы берутся из файла")
        return args
    if args.from_date is None or args.to_date is None:
        parser.error("Для сбора MISP требуются --from-date и --to-date")
    if args.from_date > args.to_date:
        parser.error("--from-date не может быть позже --to-date")
    if args.save_ca_snapshot is not None and args.scope != "ca":
        parser.error("--save-ca-snapshot требует --scope ca")
    if args.sharing_group_id is not None:
        if args.scope != "zu" and args.save_ca_snapshot is None:
            parser.error("--sharing-group-id доступен с --scope zu или --save-ca-snapshot")
        try:
            args.sharing_group_id = parse_sharing_group_id(args.sharing_group_id)
        except ValueError as exc:
            parser.error(str(exc))
    if args.save_zu_snapshot is not None and (
        args.scope != "zu" or not (args.sharing_group_id or args.all_sharing_groups)
    ):
        parser.error("--save-zu-snapshot требует --scope zu и --sharing-group-id или --all-sharing-groups")
    if args.status != 'closed' and not (args.save_ca_snapshot or args.save_zu_snapshot or args.sharing_group_id):
        parser.error("Выбор статуса требует сохранения снимка или --scope zu и --sharing-group-id")

    return args


def response_body_preview(body: str, limit: int = 300) -> str:
    """Убирает переводы строк и управляющие пробелы из HTML-ошибок nginx."""
    compact = " ".join(body.split())
    return compact[:limit] or "пустой ответ"


def request_json(
    session: requests.Session,
    url: str,
    payload: dict[str, Any],
    verify_ssl: bool,
) -> dict[str, Any]:
    last_error = "неизвестная ошибка"

    for attempt in range(1, MAX_RETRIES + 1):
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
                    preview = response_body_preview(response.text)
                    last_error = f"HTTP 200, но вместо JSON получено: {preview}"
                else:
                    if isinstance(data, dict):
                        return data
                    last_error = "MISP вернул JSON неожиданного формата"

            if response.status_code == 403:
                raise RuntimeError(
                    "HTTP 403: MISP не принял API-ключ или у пользователя "
                    "недостаточно прав"
                )

            if response.status_code == 429:
                last_error = "HTTP 429: слишком много запросов"
            elif response.status_code != 200:
                body = response_body_preview(response.text)
                last_error = f"HTTP {response.status_code}: {body}"

        except requests.exceptions.RequestException as exc:
            last_error = str(exc)

        if attempt < MAX_RETRIES:
            wait = REQUEST_DELAY * attempt
            print(f"  Повтор через {wait} сек. Причина: {last_error}")
            time.sleep(wait)

    raise RuntimeError(last_error)


def request_discussion_json(
    session: requests.Session,
    url: str,
    verify_ssl: bool,
) -> dict[str, Any]:
    last_error = "неизвестная ошибка"

    for attempt in range(1, MAX_RETRIES + 1):
        retry_after = 0.0
        try:
            response = session.get(
                url,
                verify=verify_ssl,
                timeout=(30, 180),
            )

            if response.status_code == 200:
                try:
                    data = response.json()
                except ValueError:
                    preview = response_body_preview(response.text)
                    last_error = f"HTTP 200, но вместо JSON получено: {preview}"
                else:
                    if isinstance(data, dict):
                        return data
                    last_error = "Discussion API вернул JSON неожиданного формата"

            # У события может не быть созданного обсуждения.
            if response.status_code == 404:
                return {}

            if response.status_code == 403:
                raise RuntimeError(
                    "HTTP 403: API-ключ не имеет доступа к Discussion события"
                )

            if response.status_code == 429:
                last_error = "HTTP 429: превышен лимит запросов MISP/nginx"
                retry_after_header = response.headers.get("Retry-After", "").strip()
                try:
                    retry_after = float(retry_after_header)
                except ValueError:
                    retry_after = 0.0
            elif response.status_code != 200:
                body = response_body_preview(response.text)
                last_error = f"HTTP {response.status_code}: {body}"

        except requests.exceptions.RequestException as exc:
            last_error = str(exc)

        if attempt < MAX_RETRIES:
            wait = max(REQUEST_DELAY * attempt, retry_after)
            print(f"  Повтор Discussion через {wait} сек. Причина: {last_error}")
            time.sleep(wait)

    raise RuntimeError(last_error)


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
        return []

    events: list[dict[str, Any]] = []
    for item in raw_events:
        if not isinstance(item, dict):
            continue
        event = item.get("Event")
        events.append(event if isinstance(event, dict) else item)
    return events


def extract_payload_type(event: dict[str, Any]) -> str:
    for attribute in event.get("Attribute", []) or []:
        if not isinstance(attribute, dict):
            continue
        if str(attribute.get("category", "")).strip().lower() == "payload type":
            return str(attribute.get("value", "")).strip()

    for misp_object in event.get("Object", []) or []:
        if not isinstance(misp_object, dict):
            continue
        for attribute in misp_object.get("Attribute", []) or []:
            if not isinstance(attribute, dict):
                continue
            if str(attribute.get("category", "")).strip().lower() == "payload type":
                return str(attribute.get("value", "")).strip()

    return ""


def nested_name(event: dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = event.get(key)
        if isinstance(value, dict) and value.get("name"):
            return str(value["name"]).strip()
    return ""


def normalized_text(value: Any) -> str:
    text = html.unescape(str(value or ""))
    text = unicodedata.normalize("NFKC", text).casefold()
    # Тип кавычек и пробелы не должны влиять на сравнение названия организации:
    # «Inova Tech», "Inova Tech" и Inova Tech считаются одним названием.
    return "".join(character for character in text if character.isalnum())


def extract_discussion_messages(
    data: dict[str, Any],
    organization_name: str,
) -> tuple[str, str]:
    response = data.get("response", data)
    if not isinstance(response, dict):
        return "", ""

    thread = response.get("Thread", response)
    if not isinstance(thread, dict):
        return "", ""

    posts = thread.get("Post", response.get("Post", []))
    if isinstance(posts, dict):
        posts = [posts]
    if not isinstance(posts, list):
        return "", ""

    expected_organization = normalized_text(organization_name)
    selected: list[tuple[str, str, str]] = []
    seen: set[str] = set()

    for item in posts:
        if not isinstance(item, dict):
            continue
        post = item.get("Post", item)
        if not isinstance(post, dict):
            continue

        organization = str(post.get("org_name", "")).strip()
        if not organization:
            user = item.get("User", post.get("User"))
            if isinstance(user, dict):
                organization = nested_name(user, "Organisation", "Organization")
        if normalized_text(organization) != expected_organization:
            continue

        message = str(post.get("contents", "")).strip()
        if not message:
            continue

        created = str(
            post.get("date_created", post.get("date_modified", ""))
        ).strip()
        post_id = str(post.get("id", "")).strip()
        identity = post_id or f"{created}\0{message}"
        if identity in seen:
            continue
        seen.add(identity)
        selected.append((created, post_id, message))

    selected.sort(key=lambda value: (value[0], value[1]))

    separator = "\n---\n"
    return (
        separator.join(message for _, _, message in selected),
        separator.join(created for created, _, _ in selected),
    )


def fetch_event_discussion(
    session: requests.Session,
    misp_url: str,
    event_id: str,
    organization_name: str,
    verify_ssl: bool,
) -> tuple[str, str]:
    url = f"{misp_url.rstrip('/')}/threads/viewEvent/{event_id}"
    data = request_discussion_json(session, url, verify_ssl)
    return extract_discussion_messages(data, organization_name)


def event_to_row(
    event: dict[str, Any],
    discussion_message: str,
    discussion_created: str,
) -> list[str] | None:
    event_id = str(event.get("id", "")).strip()
    if not event_id:
        return None

    return [
        event_id,
        str(event.get("date", "")).strip(),
        str(event.get("info", "")).strip(),
        extract_payload_type(event),
        discussion_message,
        discussion_created,
    ]


def fetch_closed_cases(
    session: requests.Session,
    misp_url: str,
    sharing_group_id: str,
    closed_tag: str,
    from_date: date,
    to_date: date,
    verify_ssl: bool,
    scope: str = 'ca',
) -> dict[str, dict[str, Any]]:
    return fetch_cases(session, misp_url, sharing_group_id, closed_tag, from_date, to_date,
                       verify_ssl, scope=scope)


def fetch_cases(
    session: requests.Session,
    misp_url: str,
    sharing_group_id: str | None,
    status_tag: str,
    from_date: date,
    to_date: date,
    verify_ssl: bool,
    scope: str = 'ca',
    *,
    exact_group: bool = False,
) -> dict[str, dict[str, Any]]:
    endpoint = f"{misp_url.rstrip('/')}/events/restSearch"
    cases: dict[str, dict[str, Any]] = {}
    exact_group = sharing_group_id is not None and (exact_group or (
        scope == 'zu' and not sharing_group_id.startswith('!')
    ))
    check_pages = exact_group or sharing_group_id is None
    excluded_group = sharing_group_id.removeprefix('!') if sharing_group_id is not None else None
    seen_pages: set[frozenset[str]] = set()
    page = 1

    while True:
        payload = {
            "returnFormat": "json",
            "tags": status_tag,
            "from": from_date.isoformat(),
            "to": to_date.isoformat(),
            "limit": PAGE_SIZE,
            "page": page,
            "metadata": False,
            "includeEventTags": True,
        }
        if sharing_group_id is not None:
            payload["sharinggroup"] = sharing_group_id
        if check_pages:
            payload["order"] = "id asc"

        print(f"Загрузка MISP: страница {page}")
        events = normalize_events(
            request_json(session, endpoint, payload, verify_ssl)
        )
        print(f"Страница {page}: получено {len(events)} кейсов")
        if not events:
            break
        if check_pages:
            page_ids = frozenset(str(event.get("id", "")) for event in events)
            if page_ids in seen_pages:
                raise RuntimeError("MISP повторно вернул ту же страницу кейсов.")
            seen_pages.add(page_ids)

        for event in events:
            event_id = str(event.get("id", "")).strip()
            if not event_id:
                continue
            if exact_group and str(event.get('sharing_group_id')) != sharing_group_id:
                continue
            if check_pages:
                try:
                    event_date = date.fromisoformat(str(event.get("date", "")))
                except ValueError as exc:
                    raise ValueError(f"Кейс MISP {event_id}: отсутствует корректная дата события.") from exc
                if not from_date <= event_date <= to_date:
                    continue
            elif scope == 'zu' and (
                str(event.get('sharing_group_id')) == excluded_group or not cities_for(event)
            ):
                continue
            cases[event_id] = event

        # MISP can cap a page below PAGE_SIZE; new export flows continue until an empty page.
        if not check_pages and len(events) < PAGE_SIZE:
            break

        page += 1
        time.sleep(REQUEST_DELAY)

    return cases


def matches_event_status(event: dict[str, Any], status: str, status_tags: dict[str, str]) -> bool:
    tags = event.get("Tag")
    if tags is None:
        return True  # Older responses can omit event tags; use the restSearch filter.
    names = {str(tag.get("name", "") if isinstance(tag, dict) else tag).casefold() for tag in tags}
    current = next((key for key in reversed(status_tags) if status_tags[key].casefold() in names), None)
    return current == status


def build_sheets_service(credentials_path: Path) -> Any:
    if not credentials_path.is_file():
        raise RuntimeError(f"файл ключа Google не найден: {credentials_path}")

    try:
        from google.oauth2.service_account import Credentials
        from googleapiclient.discovery import build
    except ImportError as exc:
        raise RuntimeError(
            "не установлены библиотеки Google API; выполните "
            "pip install -r requirements-google.txt"
        ) from exc

    credentials = Credentials.from_service_account_file(
        str(credentials_path),
        scopes=[SHEETS_SCOPE],
    )
    return build("sheets", "v4", credentials=credentials, cache_discovery=False)


def quote_sheet_name(sheet_name: str) -> str:
    return "'" + sheet_name.replace("'", "''") + "'"


def ensure_sheet(service: Any, spreadsheet_id: str, sheet_name: str) -> None:
    spreadsheet = service.spreadsheets().get(
        spreadsheetId=spreadsheet_id,
        fields="sheets.properties.title",
    ).execute()
    titles = {
        sheet.get("properties", {}).get("title")
        for sheet in spreadsheet.get("sheets", [])
    }

    if sheet_name not in titles:
        print(f'Создание листа "{sheet_name}"')
        service.spreadsheets().batchUpdate(
            spreadsheetId=spreadsheet_id,
            body={"requests": [{"addSheet": {"properties": {"title": sheet_name}}}]},
        ).execute()


def normalize_sheet_id(value: Any) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def read_existing_rows(
    service: Any,
    spreadsheet_id: str,
    sheet_name: str,
) -> tuple[dict[str, int], int]:
    quoted_sheet = quote_sheet_name(sheet_name)
    result = service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id,
        range=f"{quoted_sheet}!A2:A",
    ).execute()

    rows_by_id: dict[str, int] = {}
    duplicate_count = 0
    for index, values in enumerate(result.get("values", []), start=2):
        if not values:
            continue
        event_id = normalize_sheet_id(values[0])
        if not event_id:
            continue
        if event_id in rows_by_id:
            duplicate_count += 1
            continue
        rows_by_id[event_id] = index

    return rows_by_id, duplicate_count


def chunks(values: list[Any], size: int) -> list[list[Any]]:
    return [values[index : index + size] for index in range(0, len(values), size)]


MONTH_COLORS = (
    'DDEBF7', 'E2F0D9', 'FFF2CC', 'FCE4D6', 'E4DFEC', 'DDEBF0',
    'F4CCCC', 'D9EAD3', 'CFE2F3', 'D9D2E9', 'FCE5CD', 'D0E0E3',
)
MONTH_RULE_MARKER = 'scripts_inova:case_month:v1'


def apply_month_colors(service: Any, spreadsheet_id: str, sheet_name: str,
                       column_count: int = len(HEADERS)) -> None:
    """Colour rows by event month (column B), including existing and future rows."""
    metadata = service.spreadsheets().get(
        spreadsheetId=spreadsheet_id,
        fields='sheets(properties(sheetId,title),conditionalFormats)',
    ).execute()
    sheet = next(s for s in metadata['sheets'] if s['properties']['title'] == sheet_name)
    sheet_id = sheet['properties']['sheetId']
    requests_body = []
    # Replace only our rules; leave user-created conditional formatting intact.
    for index, rule in reversed(list(enumerate(sheet.get('conditionalFormats', [])))):
        values = rule.get('booleanRule', {}).get('condition', {}).get('values', [])
        if any(MONTH_RULE_MARKER in value.get('userEnteredValue', '') for value in values):
            requests_body.append({'deleteConditionalFormatRule': {'sheetId': sheet_id, 'index': index}})
    for index, color in enumerate(MONTH_COLORS):
        # RAW exports contain ISO strings; support native Sheets dates as well.
        formula = (f'=AND(N("{MONTH_RULE_MARKER}")=0,$A2<>"",$B2<>"",'
                   f'IFERROR(IF(ISNUMBER($B2),MONTH($B2),VALUE(MID($B2,6,2))),0)={index + 1})')
        requests_body.append({'addConditionalFormatRule': {
            'index': index,
            'rule': {
                'ranges': [{'sheetId': sheet_id, 'startRowIndex': 1,
                            'startColumnIndex': 0, 'endColumnIndex': column_count}],
                'booleanRule': {
                    'condition': {'type': 'CUSTOM_FORMULA', 'values': [{'userEnteredValue': formula}]},
                    'format': {'backgroundColor': dict(zip(('red', 'green', 'blue'),
                        (int(color[i:i+2], 16) / 255 for i in (0, 2, 4))))},
                },
            },
        }})
    requests_body.append({'updateCells': {
        'range': {'sheetId': sheet_id, 'startRowIndex': 0, 'endRowIndex': 1,
                  'startColumnIndex': 1, 'endColumnIndex': 2},
        'rows': [{'values': [{'note': 'Цвет строки определяется месяцем даты события в столбце B. '
                            'Для каждого месяца свой цвет; одинаковые месяцы разных лет имеют одинаковый цвет.'}]}],
        'fields': 'note',
    }})
    print('Google Sheets: цветовая разметка строк по месяцу даты события', flush=True)
    service.spreadsheets().batchUpdate(
        spreadsheetId=spreadsheet_id, body={'requests': requests_body},
    ).execute()


def sync_rows(
    service: Any,
    spreadsheet_id: str,
    sheet_name: str,
    rows: list[list[str]],
    *,
    include_status: bool = False,
) -> tuple[int, int, int]:
    quoted_sheet = quote_sheet_name(sheet_name)
    headers = list(CASE_STATUS_HEADERS) if include_status else HEADERS
    last_column = "G" if include_status else "F"

    service.spreadsheets().values().update(
        spreadsheetId=spreadsheet_id,
        range=f"{quoted_sheet}!A1:{last_column}1",
        valueInputOption="RAW",
        body={"values": [headers]},
    ).execute()

    if not include_status:
        # Удаляем значения старых столбцов предыдущей структуры отчёта ЦА.
        service.spreadsheets().values().clear(
            spreadsheetId=spreadsheet_id,
            range=f"{quoted_sheet}!G:K",
            body={},
        ).execute()

    existing, duplicates = read_existing_rows(
        service, spreadsheet_id, sheet_name
    )
    updates: list[dict[str, Any]] = []
    additions: list[list[str]] = []

    for row in rows:
        event_id = row[0]
        row_number = existing.get(event_id)
        if row_number is None:
            additions.append(row)
        else:
            updates.append(
                {
                    "range": f"{quoted_sheet}!A{row_number}:{last_column}{row_number}",
                    "values": [row],
                }
            )

    for update_chunk in chunks(updates, GOOGLE_BATCH_SIZE):
        service.spreadsheets().values().batchUpdate(
            spreadsheetId=spreadsheet_id,
            body={"valueInputOption": "RAW", "data": update_chunk},
        ).execute()

    for addition_chunk in chunks(additions, GOOGLE_BATCH_SIZE):
        service.spreadsheets().values().append(
            spreadsheetId=spreadsheet_id,
            range=f"{quoted_sheet}!A:{last_column}",
            valueInputOption="RAW",
            insertDataOption="INSERT_ROWS",
            body={"values": addition_chunk},
        ).execute()

    apply_month_colors(service, spreadsheet_id, sheet_name, len(headers))
    return len(updates), len(additions), duplicates


def export_to_google(rows: list[list[str]], *, is_zu: bool, include_status: bool = False) -> None:
    spreadsheet_id = required_env("GOOGLE_SPREADSHEET_ID")
    sheet_name = required_env("GOOGLE_SHEET_NAME")
    zu_sheet_name = os.getenv("GOOGLE_ZU_SHEET_NAME", "").strip() or sheet_name + " — ЗУ"
    if is_zu:
        sheet_name = zu_sheet_name
        include_status = True
    elif include_status:
        ca_sheet_name = os.getenv("GOOGLE_CA_SHEET_NAME", "").strip() or "Кейсы ЦА"
        if ca_sheet_name.casefold() in {sheet_name.casefold(), zu_sheet_name.casefold()}:
            raise ValueError("GOOGLE_CA_SHEET_NAME должен отличаться от листов закрытых кейсов и ЗУ.")
        sheet_name = ca_sheet_name
    credentials_path = Path(required_env("GOOGLE_CREDENTIALS_FILE")).expanduser()
    if not credentials_path.is_absolute():
        credentials_path = BASE_DIR / credentials_path

    print(f"Этап 3/3: подключение к Google Sheets; подготовлено строк: {len(rows)}", flush=True)
    service = build_sheets_service(credentials_path)
    ensure_sheet(service, spreadsheet_id, sheet_name)
    print("Синхронизация строк Google Sheets…", flush=True)
    updated, added, duplicates = sync_rows(service, spreadsheet_id, sheet_name, rows, include_status=include_status)
    print(f"Обновлено в Google Таблице: {updated}")
    print(f"Добавлено в Google Таблицу: {added}")
    if duplicates:
        print(f"Предупреждение: повторяющихся ID в таблице: {duplicates}")


def main() -> None:
    load_dotenv(ENV_PATH)
    args = parse_arguments()
    is_zu = args.scope == 'zu'
    ca_snapshot = args.save_ca_snapshot is not None
    save_snapshot = args.save_zu_snapshot or args.save_ca_snapshot
    load_snapshot = args.load_zu_snapshot or args.load_ca_snapshot
    include_status = is_zu or ca_snapshot
    if args.status == 'all':
        statuses = tuple(CASE_STATUS_LABELS)
    elif args.status == 'both':
        statuses = ('open', 'closed')
    else:
        statuses = (args.status,)
    title = "Opened or Closed Cases ZU (Month)" if is_zu else "Closed Cases (Month)"
    if ca_snapshot:
        title = "Opened or Closed Cases CA (Month)"
    try:
        if load_snapshot is not None:
            scope = "ca" if args.load_ca_snapshot is not None else "zu"
            snapshot = CaseExportSnapshot.load(load_snapshot, scope=scope)
            print(f"Сохранённая выгрузка {CASE_SCOPE_LABELS[scope]}: {snapshot.from_date} — {snapshot.to_date}; "
                  f"Sharing Group: {snapshot.sharing_group_id or 'без фильтра'}; кейсов: {len(snapshot.rows)}", flush=True)
            if scope == "ca":
                export_to_google(snapshot.rows, is_zu=False, include_status=True)
            else:
                export_to_google(snapshot.rows, is_zu=True)
            print("Готово.")
            return

        print(f"{title}: запуск; период {args.from_date} — {args.to_date}", flush=True)
        if args.misp_source == "internal":
            misp_url = required_env("MISP_URL_INTERNAL")
            misp_key = os.getenv("MISP_KEY_INTERNAL", "").strip() or os.getenv("MISP_KEY_INTERAL", "").strip()
            if not misp_key:
                raise RuntimeError("в .env не указано MISP_KEY_INTERNAL (или MISP_KEY_INTERAL)")
        else:
            misp_url = required_env("MISP_URL")
            misp_key = required_env("MISP_KEY")

        verify_ssl = env_bool("VERIFY_SSL", False)
        if args.all_sharing_groups:
            sharing_group_id = None
        elif args.sharing_group_id:
            sharing_group_id = args.sharing_group_id
        elif is_zu:
            excluded = os.getenv('EXCLUDE_SHARING_GROUP_ID', '125').strip()
            if not excluded:
                raise ValueError('Для ЗУ необходимо указать EXCLUDE_SHARING_GROUP_ID')
            sharing_group_id = '!' + excluded
        elif args.misp_source == "internal":
            sharing_group_id = parse_sharing_group_id(required_env("SHARING_GROUP_ID_INTERNAL"))
        else:
            sharing_group_id = os.getenv("SHARING_GROUP_ID", "125").strip()
            if ca_snapshot:
                sharing_group_id = parse_sharing_group_id(sharing_group_id)
        print(f"Sharing Group: {sharing_group_id or 'без фильтра'}", flush=True)
        status_tags = {
            'open': os.getenv("OPEN_TAG", 'status:type="open"').strip(),
            'ongoing': os.getenv("ONGOING_TAG", 'status:type="ongoing"').strip(),
            'closed': os.getenv("CLOSED_TAG", 'status:type="close"').strip(),
        }
        if any(not status_tags[status] for status in statuses):
            raise ValueError("Теги выбранных статусов (OPEN_TAG / ONGOING_TAG / CLOSED_TAG) не могут быть пустыми.")
        discussion_organization = os.getenv(
            "DISCUSSION_ORGANIZATION",
            os.getenv("MESSAGE_ORGANIZATION", 'ОЦИБ ТОО "Inova Tech"'),
        ).strip()
        discussion_request_delay = env_float(
            "DISCUSSION_REQUEST_DELAY",
            DEFAULT_DISCUSSION_REQUEST_DELAY,
            0.2,
            60.0,
        )

        if not verify_ssl:
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

        api_headers = {
            "Authorization": misp_key,
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        session = requests.Session()
        session.headers.update(api_headers)

        print("Этап 1/3: сбор кейсов MISP", flush=True)
        cases: dict[str, tuple[dict[str, Any], str]] = {}
        check_event_status = (save_snapshot is not None or bool(args.sharing_group_id)) and args.status != "both"
        for status in statuses:
            print(f"Статус: {CASE_STATUS_LABELS[status]}", flush=True)
            found = fetch_cases(
                session=session,
                misp_url=misp_url,
                sharing_group_id=sharing_group_id,
                status_tag=status_tags[status],
                from_date=args.from_date,
                to_date=args.to_date,
                verify_ssl=verify_ssl,
                scope=args.scope,
                exact_group=ca_snapshot,
            )
            for event_id, event in found.items():
                if check_event_status and not matches_event_status(event, status, status_tags):
                    continue
                # При пересечении результатов закрытый статус приоритетнее ongoing и open.
                cases[event_id] = event, status

        if not cases:
            print("\nКейсы с выбранным статусом за указанный период не найдены.")
            return

        sorted_ids = sorted(cases, key=int)
        rows: list[list[str]] = []
        print(f"Этап 2/3: чтение Discussion для {len(sorted_ids)} кейсов", flush=True)
        events_with_discussion = 0
        # Не отправляем первый GET сразу после последней страницы restSearch.
        time.sleep(discussion_request_delay)
        for index, event_id in enumerate(sorted_ids, start=1):
            event, status = cases[event_id]
            print(
                f"Загрузка Discussion: {index}/{len(sorted_ids)} "
                f"(событие {event_id})"
            )
            discussion_message, discussion_created = fetch_event_discussion(
                session=session,
                misp_url=misp_url,
                event_id=event_id,
                organization_name=discussion_organization,
                verify_ssl=verify_ssl,
            )
            if discussion_message:
                events_with_discussion += 1
            row = event_to_row(
                event,
                discussion_message,
                discussion_created,
            )
            if row is not None:
                if include_status:
                    row.append(CASE_STATUS_LABELS[status])
                rows.append(row)
            if index < len(sorted_ids):
                time.sleep(discussion_request_delay)

        if save_snapshot is not None:
            snapshot = CaseExportSnapshot(
                key=uuid4().hex, from_date=args.from_date.isoformat(), to_date=args.to_date.isoformat(),
                status=args.status, sharing_group_id=sharing_group_id, rows=rows, scope=args.scope,
                source=args.misp_source,
            )
            snapshot.save(save_snapshot)
            print(f"Контрольная точка {CASE_SCOPE_LABELS[args.scope]} сохранена: {len(rows)} строк.", flush=True)
        else:
            export_to_google(rows, is_zu=is_zu)

    except KeyboardInterrupt:
        print("\nОстановлено пользователем.")
        sys.exit(130)
    except Exception as exc:
        print(f"\nОшибка: {exc}")
        sys.exit(1)

    print("\nГотово.")
    print(f"Период: {args.from_date} — {args.to_date}")
    print(f"Найдено в MISP: {len(cases)}")
    if include_status:
        for status in statuses:
            count = sum(case_status == status for _, case_status in cases.values())
            print(f"  {CASE_STATUS_LABELS[status]}: {count}")
    print(f"Кейсов с сообщениями нужной организации: {events_with_discussion}")


if __name__ == "__main__":
    main()
