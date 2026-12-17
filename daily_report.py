#!/usr/bin/env python3
"""Ежедневный Excel-отчёт. Не публикует изменения в MISP и не переключает сеть."""
from __future__ import annotations

import argparse
import copy
import json
import logging
import os
import re
import tempfile
import threading
import time as clock
import warnings
from email.utils import parsedate_to_datetime
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from urllib3.exceptions import InsecureRequestWarning
from dotenv import load_dotenv
from openpyxl import load_workbook
from openpyxl.cell.cell import MergedCell
from openpyxl.styles import Alignment
from openpyxl.workbook.properties import CalcProperties

from misp_case_assistant import compact_text, flatten_attributes, normalize_events
from trellix_report import read_trellix_json, collect_browser_stats

BASE_DIR = Path(__file__).resolve().parent
SHEET = "Ежедневный отчёт"
LOG = logging.getLogger("daily_report")
CLOSED = {"закрыт", "закрыто", "closed", "close", "resolved"}
SUMMARY = {
    "closed": "Всего кейсов MISP закрыто",
    "zu": "Всего заявок ЗУ отработано",
    "ca": "Всего заявок ЦА отработано",
    "fixed": "Trellix зафиксировано",
    "blocked": "Trellix Blocked",
    "allowed": "Trellix Allowed (ложное срабатывание)",
    "deleted": "Trellix Deleted",
}


def norm(value):
    return compact_text(value).casefold().replace("ё", "е").rstrip(" :")


def case_id(value):
    value = str(value or "").strip().lstrip("'")
    if value.endswith(".0"):
        value = value[:-2]
    return value if re.fullmatch(r"\d{3,12}", value) else ""


def label_row(ws, label):
    for row in range(1, ws.max_row + 1):
        if norm(ws.cell(row, 1).value) == norm(label):
            return row
    raise ValueError(f"В шаблоне отсутствует строка: {label}")


def template_data(path):
    wb = load_workbook(path)
    if SHEET not in wb:
        raise ValueError(f"В шаблоне отсутствует лист {SHEET}")
    ws = wb[SHEET]
    match = re.search(r"(\d{2}\.\d{2}\.\d{2}(?:\d{2})?)", str(ws["A2"].value))
    if not match:
        raise ValueError("Не удалось определить дату предыдущего отчёта из A2")
    raw_date = match[1]
    previous = datetime.strptime(raw_date, "%d.%m.%Y" if len(raw_date) == 10 else "%d.%m.%y").date()
    boundary = label_row(ws, "Заявки ЗУ")
    for label in SUMMARY.values():
        label_row(ws, label)
    records, group, groups = {}, "", []
    for row in range(5, boundary):
        value = ws.cell(row, 1).value
        key = case_id(value)
        if key:
            if key in records:
                raise ValueError(f"Дублированный ID в шаблоне: {key}")
            records[key] = dict(id=key, status=str(ws.cell(row, 3).value or ""),
                reason=str(ws.cell(row, 4).value or ""), comment=str(ws.cell(row, 5).value or ""), group=group)
        elif compact_text(value):
            group = compact_text(value)
            if group not in groups:
                groups.append(group)
    return previous, records, groups


def status_tags(event):
    result = set()
    for tag in event.get("Tag", []) or []:
        name = tag.get("name", "") if isinstance(tag, dict) else str(tag)
        # Только status:type, не случайные слова из других таксономий.
        match = re.fullmatch(r'status:type="?([\w-]+)"?', norm(name))
        if match:
            result.add(match[1])
        elif norm(name) in {"open", "ongoing", "analysis", "analyses", "close", "closed", "info"}:
            result.add(norm(name))
    return result


def organization_matches(post):
    target = str(os.getenv("REPORT_ORG_ID", "298"))
    target_name = norm(os.getenv("DISCUSSION_ORGANIZATION", "ОЦИБ ТОО Inova Tech"))
    def clean(value):
        return re.sub(r'[^\w]+', '', norm(value))
    def same_ociib(value):
        candidate = clean(value)
        target = clean(target_name)
        # MISP может возвращать кавычки, «ёлочки» или немного разный вариант
        # названия организации. Для нашей организации достаточно устойчивых
        # частей имени, а не полного совпадения строки.
        return candidate == target or ("оциб" in candidate and "inovatech" in candidate)
    nodes = [post]
    while nodes:
        node = nodes.pop()
        if not isinstance(node, dict):
            continue
        if str(node.get("org_id", "")) == target:
            return True
        if node.get("org_name") and same_ociib(node["org_name"]):
            return True
        for key in ("Org", "Organisation", "Organization"):
            org = node.get(key)
            if isinstance(org, dict) and (str(org.get("id")) == target or same_ociib(org.get("name"))):
                return True
        if isinstance(node.get("User"), dict):
            nodes.append(node["User"])
    return False


def discussion_comment(raw, tz):
    posts = []
    def walk(node):
        if isinstance(node, dict):
            if isinstance(node.get("contents"), str) and organization_matches(node):
                posts.append(node)
            for child in node.values():
                walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)
    walk(raw)
    def timestamp(post):
        value = post.get("date_modified") or post.get("date_created") or post.get("timestamp")
        if not value:
            return 0.0
        try:
            return float(value)
        except (TypeError, ValueError):
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            return (parsed if parsed.tzinfo else parsed.replace(tzinfo=tz)).timestamp()
    if not posts:
        return ""
    latest = max(posts, key=lambda p: (timestamp(p), int(p.get("id") or 0)))
    return latest["contents"].strip()


def build_records(events, old, groups, tz):
    records, skipped = [], {"without_comment": 0, "info": 0, "old_closed": 0, "other_group": 0}
    sg = str(os.getenv("CASE_ASSISTANT_SHARING_GROUP_ID", "125"))
    seen = set()
    for event in events:
        key = case_id(event.get("id"))
        if not key or key in seen:
            raise ValueError(f"Некорректный или повторяющийся ID MISP: {key}")
        seen.add(key)
        if str(event.get("sharing_group_id", "")) != sg:
            skipped["other_group"] += 1
            continue
        tags = status_tags(event)
        if "info" in tags:
            skipped["info"] += 1
            continue
        closed = bool(tags & {"close", "closed"})
        previous = old.get(key, {})
        if closed and norm(previous.get("status")) in CLOSED:
            skipped["old_closed"] += 1
            continue
        if "_discussion" not in event:
            raise ValueError(f"Нет подтверждённых данных Discussion для кейса {key}")
        comment = discussion_comment(event["_discussion"], tz)
        if not comment:
            skipped["without_comment"] += 1
            continue
        status = "Закрыт" if closed else ("В работе" if norm(comment).rstrip(" .,!;:") == "принято в работу" else "Ожидание")
        reason = "Ложное срабатывание" if any(word in norm(comment) for word in (
            "легитимн", "ложное срабатывание", "плановое сканирование", "исключение")) else "Подтверждённый инцидент"
        # Сохраняем ручную классификацию, когда сам комментарий не изменился.
        if norm(previous.get("comment")) == norm(comment) and previous.get("reason"):
            reason = previous["reason"]
        group = previous.get("group", "")
        for attribute in flatten_attributes(event):
            if norm(attribute.get("comment")) == "город":
                group = next((g for g in groups if norm(g) == norm(attribute.get("value"))), group)
        records.append(dict(id=key, status=status, reason=reason, comment=comment, group=group))
    missing = {key for key, record in old.items() if norm(record["status"]) not in CLOSED} - seen
    if missing:
        raise ValueError("Не получены прежние незакрытые кейсы: " + ", ".join(sorted(missing)))
    return sorted(records, key=lambda r: int(r["id"])), skipped


class ReportMisp:
    def __init__(self):
        self.url = os.getenv("MISP_URL", "").rstrip("/")
        key = os.getenv("MISP_KEY") or os.getenv("MISP_API_KEY")
        if not self.url or not key:
            raise ValueError("Укажите MISP_URL и MISP_KEY в .env")
        ssl = os.getenv("VERIFY_SSL", "true")
        self.verify = ssl.lower() not in {"false", "0", "no"} if ssl.lower() in {"true", "false", "0", "1", "yes", "no"} else ssl
        self.session = requests.Session()
        self.session.headers.update(Authorization=key, Accept="application/json")
        self.attempts = int(os.getenv("MISP_RETRY_ATTEMPTS", "5"))
        self.retry_delay = float(os.getenv("MISP_RETRY_SLEEP_SECONDS", "5"))
        self.delay = float(os.getenv("MISP_REQUEST_DELAY", "2"))
        self.page_size = int(os.getenv("REPORT_PAGE_SIZE", "100"))
        if not 1 <= self.page_size <= 1000 or not 1 <= self.attempts <= 10 or self.delay < 0 or self.retry_delay <= 0:
            raise ValueError("Некорректные настройки запросов MISP")
        if self.verify is False:
            warnings.filterwarnings("once", category=InsecureRequestWarning)
            LOG.warning("Проверка TLS-сертификата отключена (VERIFY_SSL=false); настройте доверенный CA. Это не ошибка 429.")
        LOG.info("MISP: пауза %.1f сек., попыток %s, базовая пауза повтора %.1f сек., размер страницы %s",
                 self.delay, self.attempts, self.retry_delay, self.page_size)

    def request_data(self, method, path, payload=None, allow_missing=False):
        context = path
        if payload:
            context += " page=%s eventid=%s" % (payload.get("page", "—"), payload.get("eventid", "—"))
        for attempt in range(1, self.attempts + 1):
            # Пауза применяется также после 404 и перед повторными запросами.
            clock.sleep(self.delay)
            started = clock.monotonic()
            done = threading.Event()
            def heartbeat():
                while not done.wait(15):
                    LOG.info("Ожидаем ответ MISP: %s; прошло %.0f сек.", context, clock.monotonic() - started)
            worker = threading.Thread(target=heartbeat, daemon=True)
            LOG.info("Запрос %s %s; попытка %s/%s", method, context, attempt, self.attempts)
            worker.start()
            response = None
            try:
                response = self.session.request(method, self.url + path, json=payload,
                    verify=self.verify, timeout=(30, 180))
            except requests.RequestException as exc:
                problem = type(exc).__name__
            finally:
                done.set()
                worker.join()
            if response is not None:
                LOG.info("Ответ HTTP %s: %s; %.1f сек.", response.status_code, context, clock.monotonic() - started)
                if allow_missing and response.status_code == 404:
                    return {}
                if response.status_code == 200:
                    try:
                        return response.json()
                    except ValueError:
                        raise ValueError(f"MISP вернул не JSON: {context}") from None
                problem = "HTTP %s" % response.status_code
                if response.status_code not in {429, 500, 502, 503, 504}:
                    raise RuntimeError(f"{problem}: {context}; запрос не повторяется")
            if attempt == self.attempts:
                raise RuntimeError(f"MISP: {context}; {problem}; исчерпаны {self.attempts} попыток, отчёт остановлен")
            wait = self.retry_delay * 2 ** (attempt - 1)
            if response is not None:
                value = response.headers.get("Retry-After", "")
                try:
                    retry_after = float(value)
                except ValueError:
                    try:
                        retry_after = parsedate_to_datetime(value).timestamp() - clock.time()
                    except (ValueError, TypeError, OverflowError):
                        retry_after = 0
                wait = max(wait, retry_after)
            LOG.warning("%s: %s; повтор %s/%s через %.1f сек.", problem, context, attempt + 1, self.attempts, wait)
            clock.sleep(wait)

    def search(self, payload):
        data = self.request_data("POST", "/events/restSearch", payload)
        if not isinstance(data, dict) or "response" not in data:
            raise ValueError("MISP restSearch вернул ответ без response")
        return normalize_events(data)

    def ids(self, filters, max_ids=None, order="id asc"):
        if max_ids is not None and max_ids < 1:
            raise ValueError("max_ids должен быть положительным")
        seen = set()
        for page in range(1, 10001):
            LOG.info("Список кейсов: запрашиваем страницу %s; собрано ID: %s", page, len(seen))
            page_limit = self.page_size if max_ids is None else min(self.page_size, max_ids)
            events = self.search(dict(returnFormat="json", metadata=True, sharinggroup=os.getenv(
                "CASE_ASSISTANT_SHARING_GROUP_ID", "125"), limit=page_limit, page=page, order=order, **filters))
            ids = {case_id(e.get("id")) for e in events}
            if "" in ids:
                raise ValueError("Некорректный ID в ответе MISP")
            if events and not ids - seen:
                raise ValueError("MISP повторяет страницу; отчёт не сформирован")
            seen |= ids
            LOG.info("Страница %s: получено %s кейсов; уникальных ID: %s", page, len(events), len(seen))
            if max_ids is not None and len(seen) >= max_ids:
                return set(sorted(seen, key=int, reverse=True)[:max_ids])
            if len(events) < page_limit:
                return seen
        raise ValueError("Превышен предел страниц MISP; отчёт не сформирован")

    def discussion(self, key):
        data = self.request_data("GET", "/threads/viewEvent/" + key, allow_missing=True)
        if not isinstance(data, (dict, list)) or (isinstance(data, dict) and data.get("errors")):
            raise ValueError("Некорректный ответ Discussion")
        return data

    def collect(self, old, since, today, tz):
        # Сверка текущего состояния: tag, дата события и изменения после предыдущего отчёта.
        ids = {key for key, row in old.items() if norm(row["status"]) not in CLOSED}
        for tag in {os.getenv("OPEN_TAG", 'status:type="open"'), 'status:type="ongoing"',
                    'status:type="analyses"', 'status:type="analysis"'}:
            ids |= self.ids({"tags": tag})
        ids |= self.ids({"date": [since.isoformat(), today.isoformat()]})
        ids |= self.ids({"timestamp": int(datetime.combine(since, time.min, tzinfo=tz).timestamp())})
        events = []
        for index, key in enumerate(sorted(ids, key=int), 1):
            LOG.info("MISP: %s/%s, ID %s", index, len(ids), key)
            result = self.search({"returnFormat": "json", "eventid": key, "includeEventTags": True})
            event = next((e for e in result if str(e.get("id")) == key), None)
            if event is None:
                raise ValueError(f"MISP не вернул кейс {key}; отчёт остановлен")
            event["_discussion"] = self.discussion(key)
            events.append(event)
        return events


def shift_footer(ws, boundary, extra):
    if extra <= 0:
        return
    merged = [copy.copy(area) for area in ws.merged_cells.ranges]
    for area in merged:
        ws.unmerge_cells(str(area))
    heights = {i: copy.copy(d) for i, d in ws.row_dimensions.items() if i >= boundary}
    ws.insert_rows(boundary, extra)
    for i in sorted(heights, reverse=True):
        del ws.row_dimensions[i]
    for i, dimension in heights.items():
        dimension.index = i + extra
        ws.row_dimensions[i + extra] = dimension
    for area in merged:
        if area.min_row >= boundary:
            area.shift(row_shift=extra)
        elif area.max_row >= boundary:
            raise ValueError("Объединение ячеек пересекает границу таблицы кейсов")
        ws.merge_cells(str(area))


def text_cell(cell, value):
    cell.value = str(value)
    cell.data_type = "s"  # Комментарии из внешних систем не являются формулами Excel.


def render_report(template, output, day, previous, records, groups, stats, *, overwrite=False, demo=False):
    if output.resolve() == template.resolve():
        raise ValueError("Нельзя перезаписывать исходный шаблон")
    if output.exists() and not overwrite:
        raise FileExistsError(f"Файл уже существует: {output}")
    wb = load_workbook(template)
    ws = wb[SHEET]
    boundary = label_row(ws, "Заявки ЗУ")
    ordered = []
    for group in [""] + groups:
        rows = [r for r in records if r.get("group", "") == group]
        if group:
            ordered.append(group)
        ordered.extend(rows)
    if sum(isinstance(row, dict) for row in ordered) != len(records):
        raise ValueError("Неизвестная группа кейсов")
    # В данном шаблоне формул нет; при добавлении новых вручную требуется проверка ссылок.
    if any(c.data_type == "f" for row in ws for c in row):
        # Созданный этим скриптом отчёт содержит только итоговые формулы заявок.
        allowed = {"=COUNTA(B", "=COUNTA(G", '=COUNTIF(C', '=COUNTIF(H'}
        if any(c.data_type == "f" and not any(c.value.startswith(p) for p in allowed) for row in ws for c in row):
            raise ValueError("В шаблоне обнаружены неизвестные формулы: требуется проверка перед перемещением строк")
    extra = max(0, len(ordered) - (boundary - 5))
    shift_footer(ws, boundary, extra)
    boundary += extra
    for row in ws:
        for cell in row:
            if not isinstance(cell, MergedCell) and cell.column > 10:
                cell.value = None  # Убираем старый вспомогательный список в AB.
    styles = [copy.copy(ws.cell(5, col)._style) for col in range(1, 11)]
    for row in range(5, boundary):
        for col in range(1, 11):
            cell = ws.cell(row, col)
            if isinstance(cell, MergedCell):
                continue
            cell.value = None
            cell._style = copy.copy(styles[col-1])
    for row, record in enumerate(ordered, 5):
        if isinstance(record, str):
            text_cell(ws.cell(row, 1), record)
            continue
        ws.cell(row, 1, int(record["id"])).number_format = "0"
        for col, key in ((3, "status"), (4, "reason"), (5, "comment")):
            text_cell(ws.cell(row, col), record[key])
        ws.cell(row, 5).alignment = Alignment(wrap_text=True, vertical="top")
        ws.row_dimensions[row].height = min(180, max(18, 15 * (len(record["comment"]) // 65 + 1)))
    totals = label_row(ws, "ИТОГО ЗУ")
    first, last = boundary + 2, totals - 1
    for row in range(first, totals):
        for col in range(1, 11):
            cell = ws.cell(row, col)
            if not isinstance(cell, MergedCell):
                cell.value = None
    for col, label in ((1, "№"), (2, "Город"), (3, "Статус"), (4, "Комментарий")):
        ws.cell(boundary+1, col).value = label
    ws.cell(totals, 3, f"=COUNTA(B{first}:B{last})")
    ws.cell(totals, 8, f"=COUNTA(G{first}:G{last})")
    ws.cell(label_row(ws, SUMMARY["zu"]), 7, f'=COUNTIF(C{first}:C{last},"Выполнено")')
    ws.cell(label_row(ws, SUMMARY["ca"]), 7, f'=COUNTIF(H{first}:H{last},"Выполнено")')
    ws.cell(label_row(ws, SUMMARY["closed"]), 7, sum(r["status"] == "Закрыт" for r in records))
    for key in ("fixed", "blocked", "allowed", "deleted"):
        cell = ws.cell(label_row(ws, SUMMARY[key]), 7)
        cell.value = stats[key] if stats is not None else None
        cell.number_format = "0"
    ws["A2"] = "Дата отчёта: " + day.strftime("%d.%m.%y")
    if demo:
        ws["A1"] = "ТЕСТОВЫЙ ПРИМЕР — НЕ РАБОЧИЙ ОТЧЁТ"
    notes = next((row for row in range(1, ws.max_row+1) if "ПРИМЕЧАНИЯ" in str(ws.cell(row, 1).value)), None)
    if notes:
        for row in ws.iter_rows(min_row=notes+1, max_col=10):
            for cell in row:
                if not isinstance(cell, MergedCell):
                    cell.value = None
        ws.cell(notes+1, 1, ("ТЕСТОВЫЙ ПРИМЕР. " if demo else "") +
            f"MISP: изменения относительно отчёта {previous:%d.%m.%Y}; состояние на момент сбора.")
        ws.cell(notes+2, 1, "Заявки ЗУ/ЦА заполнить вручную. " +
            ("Trellix не получен: поля оставлены пустыми." if stats is None else "Trellix: снимок панели; Allowed = Fixed − Blocked" + (" − Deleted." if stats.get("allowed_mode") == "separate-deleted" else ".")))
    wb.calculation = CalcProperties(fullCalcOnLoad=True)
    ws.print_area = f"A1:J{(notes+3) if notes else ws.max_row}"
    output.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".report-", suffix=".xlsx", dir=output.parent)
    os.close(fd)
    try:
        wb.save(temporary)
        # Повторная проверка до замены; исходник никогда не используется как output.
        if output.exists() and not overwrite:
            raise FileExistsError(output)
        os.replace(temporary, output)
    finally:
        Path(temporary).unlink(missing_ok=True)
        wb.close()


def main(argv=None):
    load_dotenv(BASE_DIR / ".env")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True, help="Предыдущий Excel-отчёт")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--date", type=date.fromisoformat, help="Дата отчёта YYYY-MM-DD")
    parser.add_argument("--misp-json", type=Path, help="Сохранённый снимок MISP с полем _discussion")
    parser.add_argument("--save-misp", type=Path, help="Сохранить снимок после MISP для отдельного этапа Trellix")
    parser.add_argument("--wait-trellix", action="store_true", help="После MISP дождаться ручного подключения к сети Trellix/VPN")
    trellix = parser.add_mutually_exclusive_group()
    trellix.add_argument("--trellix-json", type=Path, help="Проверенные показатели или снимок графиков")
    trellix.add_argument("--skip-trellix", action="store_true", help="Явно оставить показатели Trellix пустыми")
    parser.add_argument("--allowed-mode", choices=["original", "separate-deleted"], default="original")
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--demo", action="store_true", help="Пометить тестовые данные в Excel")
    args = parser.parse_args(argv)
    tz = ZoneInfo(os.getenv("REPORT_TIMEZONE", os.getenv("TELEGRAM_TIMEZONE", "Asia/Almaty")))
    day = args.date or datetime.now(tz).date()
    previous, old, groups = template_data(args.input)
    if day <= previous:
        raise ValueError("Дата нового отчёта должна быть позже даты исходного")
    if not args.misp_json and day != datetime.now(tz).date():
        raise ValueError("Исторический отчёт требует --misp-json: текущий MISP не восстанавливает прошлый статус")
    output = args.output or args.input.parent / ("report_" + day.strftime("%d.%m.%Y") + ".xlsx")
    if output.resolve() == args.input.resolve() or (output.exists() and not args.overwrite):
        raise ValueError("Выберите новый выходной файл или явно укажите --overwrite")
    if args.misp_json:
        snapshot = json.loads(args.misp_json.read_text(encoding="utf-8"))
        if snapshot.get("report_date") != day.isoformat() or snapshot.get("previous_report_date") != previous.isoformat():
            raise ValueError("Даты снимка MISP не совпадают с периодом отчёта")
        events = snapshot["events"]
    else:
        client = ReportMisp()
        try:
            events = client.collect(old, previous, day, tz)
        finally:
            client.session.close()
    records, skipped = build_records(events, old, groups, tz)
    if args.save_misp:
        # Снимок содержит внутренние данные и комментарии; не перезаписываем существующие файлы.
        fd = os.open(args.save_misp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(dict(report_date=day.isoformat(), previous_report_date=previous.isoformat(), events=events),
                stream, ensure_ascii=False, indent=2)
    if args.wait_trellix and not args.skip_trellix and not args.trellix_json:
        input("MISP собран. Подключите сеть Trellix и VPN вручную, затем нажмите Enter: ")
    if args.skip_trellix:
        stats = None
    elif args.trellix_json:
        stats = read_trellix_json(args.trellix_json, day, args.allowed_mode)
    else:
        stats = collect_browser_stats(day, args.allowed_mode)
    render_report(args.input, output, day, previous, records, groups, stats, overwrite=args.overwrite, demo=args.demo)
    LOG.info("Пропущенные кейсы по правилам отчёта: %s", skipped)
    print(f"Сохранён отчёт: {output}\nКейсов: {len(records)}; закрытых: {sum(r['status']=='Закрыт' for r in records)}")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    try:
        main()
    except Exception as exc:
        LOG.error("Отчёт не сформирован: %s", exc)
        raise SystemExit(1)
