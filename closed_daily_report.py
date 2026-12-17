#!/usr/bin/env python3
"""Дневной отчёт MISP + Trellix; Excel создаётся с нуля."""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import tempfile
from collections import Counter
from datetime import datetime, time as datetime_time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.worksheet.table import Table, TableStyleInfo

from daily_report import ReportMisp, organization_matches, flatten_attributes
from trellix_report import collect_browser_stats, number, norm

BASE = Path(__file__).resolve().parent
LOG = logging.getLogger("closed_daily_report")


def timestamp(value, tz):
    if value is None or value == "":
        raise ValueError("Отсутствует время в данных источника")
    if isinstance(value, (int, float)) or str(value).isdigit():
        return datetime.fromtimestamp(float(value), tz)
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=tz)).astimezone(tz)


def published_time(event, tz):
    """Return MISP publication time; Event.timestamp is not used as fallback."""
    for key in ("published_at", "publish_timestamp", "published_date"):
        value = event.get(key)
        if value not in (None, ""):
            return timestamp(value, tz)
    return None


def posts(raw):
    if isinstance(raw, dict):
        if isinstance(raw.get("contents"), str) and organization_matches(raw):
            yield raw
        for value in raw.values():
            yield from posts(value)
    elif isinstance(raw, list):
        for value in raw:
            yield from posts(value)


def final_post(raw, end, tz):
    candidates = []
    for post in posts(raw):
        text = post["contents"].strip()
        if not text or norm(text).rstrip(" .,!;:") == "принято в работу":
            continue
        created = timestamp(post.get("date_created") or post.get("created"), tz)
        modified = timestamp(post.get("date_modified") or post.get("modified") or created.isoformat(), tz)
        # Не используем текст, изменённый уже после границы отчёта.
        if created <= end and modified <= end:
            candidates.append((created, int(post.get("id") or 0), text))
    return max(candidates, default=None)


def close_tag_time(logs, event_id, tag, tz):
    """Распознаёт подтверждённые attach/remove Event-тега из MISP LogsController."""
    actions = []
    for raw in logs:
        entry = raw.get("Log", raw)
        if entry.get("model") != "Event" or str(entry.get("model_id")) != str(event_id):
            continue
        if entry.get("action") != "tag":
            continue
        title = str(entry.get("title", ""))
        attach = re.fullmatch(r'Attached(?: local)? tag \(\d+\) "(.+)" to event \((\d+)\)', title)
        remove = re.fullmatch(r'Removed tag \(\d+\) "(.+)" from event \((\d+)\)', title)
        match = attach or remove
        if match and match[1] == tag and match[2] == str(event_id):
            actions.append((timestamp(entry.get("created"), tz), int(entry.get("id") or 0), bool(attach)))
    if not actions:
        return None
    latest = max(actions)
    return latest[0] if latest[2] else None


def reason_for(event, comment):
    for attr in flatten_attributes(event):
        if norm(attr.get("comment")) in {"причина закрытия", "closure reason"} and attr.get("value"):
            return str(attr["value"]), "Атрибут MISP"
    text = norm(comment)
    if any(word in text for word in ("нелегитимн", "нелегетимн", "не легитимн")):
        return "Подтверждённый инцидент", "По тексту комментария"
    if any(word in text for word in ("легитимн", "ложное срабатывание", "плановое сканирование")):
        return "Ложное срабатывание", "По тексту комментария"
    if any(word in text for word in ("удален", "заблокирован", "отклонен", "нелегитимн", "нелегетимн")):
        return "Подтверждённый инцидент", "По тексту комментария"
    return "Не определена", "Требует уточнения"


def select_cases(events, start, end, source, log_tz, tag):
    rows, unknown, excluded = [], [], Counter()
    seen = set()
    sg = str(os.getenv("CASE_ASSISTANT_SHARING_GROUP_ID", "125"))
    for event in events:
        key = str(event.get("id", ""))
        if not key.isdigit() or key in seen:
            raise ValueError("Некорректный или повторный ID в снимке MISP")
        seen.add(key)
        tags = {t.get("name") if isinstance(t, dict) else t for t in event.get("Tag", [])}
        if tag not in tags or str(event.get("sharing_group_id")) != sg:
            excluded["Не закрыт / другая SG"] += 1
            continue
        post = None
        if source == "tag-log":
            if not isinstance(event.get("_logs"), list):
                raise ValueError(f"Для {key} отсутствует история события")
            closed = close_tag_time(event["_logs"], key, tag, log_tz)
        elif source == "comment":
            if "_discussion" not in event:
                raise ValueError(f"Для {key} отсутствует Discussion")
            post = final_post(event["_discussion"], end, log_tz)
            closed = post[0] if post else None
        elif source == "published":
            closed = published_time(event, log_tz)
            # Сначала проверяем границу публикации. Для старых событий Discussion
            # может не загружаться вовсе — они не должны ломать отбор текущего дня.
            if closed is not None and not start < closed <= end:
                excluded["Вне периода"] += 1
                continue
            if "_discussion" not in event:
                raise ValueError(f"Для {key} отсутствует Discussion")
            post = final_post(event["_discussion"], end, log_tz)
        else:
            raise ValueError(f"Неизвестный источник времени: {source}")
        if closed is None:
            unknown.append(key)
            continue
        if not start < closed <= end:
            excluded["Вне периода"] += 1
            continue
        if "_discussion" not in event:
            raise ValueError(f"Для {key} не получен комментарий Discussion")
        post = post or final_post(event["_discussion"], end, log_tz)
        comment = post[2] if post else ""
        reason, reason_source = reason_for(event, comment)
        rows.append(dict(id=key, status="Закрыт", closed_at=closed.astimezone(end.tzinfo).isoformat(),
            reason=reason, reason_source=reason_source, comment=comment or "Комментарий отсутствует",
            comment_at=post[0].astimezone(end.tzinfo).isoformat() if post else ""))
    return sorted(rows, key=lambda row: (row["closed_at"], int(row["id"]))), unknown, dict(excluded)


class ClosedMisp(ReportMisp):
    def get_json(self, path):
        return self.request_data("GET", path)

    def event_logs(self, key):
        result, seen_pages = [], set()
        for page in range(1, 10001):
            raw = self.get_json(f"/logs/event_index/{key}/page:{page}/limit:100")
            if not isinstance(raw, dict) or not isinstance(raw.get("Log"), list):
                raise ValueError("Неизвестный формат истории MISP: нужен ответ /logs/event_index с массивом Log")
            entries = raw["Log"]
            LOG.info("История ID %s: страница %s, записей %s; всего %s", key, page, len(entries), len(result) + len(entries))
            if not entries:
                return result
            signature = json.dumps(entries, sort_keys=True)
            if signature in seen_pages:
                raise ValueError(f"MISP повторяет страницу истории кейса {key}")
            seen_pages.add(signature)
            result.extend(entries)
            # Продолжаем до пустой страницы: сервер может ограничивать limit до 60.
        raise ValueError("Слишком много страниц истории MISP")

    def collect_closed(self, start, end, source, log_tz, tag, test_limit=None):
        # Не фильтруем Event.date/ timestamp: они не являются датой закрытия.
        if test_limit:
            LOG.warning("ТЕСТОВЫЙ РЕЖИМ: берём только %s самых новых закрытых кейсов; это не полный отчёт", test_limit)
            LOG.info("Этап 1/4: выборка последних закрытых кейсов; период комментариев %s — %s", start, end)
            ids = self.ids({"tags": tag}, max_ids=test_limit, order="id desc")
        else:
            LOG.info("Этап 1/4: сбор списка ВСЕХ текущих закрытых кейсов; период отчёта %s — %s", start, end)
            ids = self.ids({"tags": tag})
        LOG.info("Этап 2/4: проверка времени закрытия %s кейсов", len(ids))
        events = []
        for index, key in enumerate(sorted(ids, key=int, reverse=bool(test_limit)), 1):
            LOG.info("Проверка закрытия MISP %s/%s, ID %s", index, len(ids), key)
            found = self.search({"returnFormat": "json", "eventid": key, "includeEventTags": True})
            event = next((e for e in found if str(e.get("id")) == key), None)
            if event is None:
                raise ValueError(f"Кейс {key} исчез во время сбора")
            if source == "tag-log":
                event["_logs"] = self.event_logs(key)
                closed = close_tag_time(event["_logs"], key, tag, log_tz)
                if closed and start < closed <= end:
                    event["_discussion"] = self.discussion(key)
            elif source == "comment":
                event["_discussion"] = self.discussion(key)
            else:
                published = published_time(event, log_tz)
                if published and start < published <= end:
                    event["_discussion"] = self.discussion(key)
            events.append(event)
        return events


def dashboard_snapshot(charts, captured_at, allow_drilldown=False):
    event_names = {
        norm(os.getenv("TRELLIX_EVENT_CHART_TITLE", "")),
        "описания событий угроз за последние 24 часа",
        "threat event descriptions in the last 24 hours",
    } - {""}
    candidates = [c for c in charts if any(name in norm(c.get("title")) for name in event_names)]
    if not candidates:
        # Без заголовков различаем категории угроз и группы System Tree.
        # Если обнаружены два графика угроз, не выбираем один наугад.
        candidates = [c for c in charts if not norm(c.get("title")) and any(
            any(word in norm(p.get("name") or p.get("category")) for word in
                ("not blocked", "не заблокировано", "infected file deleted", "зараженный файл удален", "detected and blocked"))
            for s in c.get("series", []) for p in s.get("points", []))]
    if len(candidates) != 1:
        descriptions = [c.get("title") or "без заголовка (" + ", ".join(
            str(p.get("name") or p.get("category") or "?")[:80]
            for s in c.get("series", []) for p in s.get("points", [])[:2]) + ")" for c in charts]
        raise ValueError("График категорий за 24 часа ещё не определён. Панели: " + ("; ".join(descriptions) or "ещё загружаются"))
    categories, labels = [], set()
    for series in candidates[0].get("series", []):
        for point in series.get("points", []):
            label = str(point.get("name") or point.get("category") or "").strip()
            if not label or norm(label) in labels:
                raise ValueError("В графике Trellix пустые или повторные категории")
            labels.add(norm(label))
            label_norm = norm(label)
            bucket = "Deleted" if any(x in label_norm for x in ("зараженный файл удален", "infected file deleted")) else (
                "Allowed" if any(x in label_norm for x in ("не заблокировано", "not blocked")) else "Blocked")
            categories.append(dict(name=label, count=number(point.get("y")), bucket=bucket))
    if not categories:
        raise ValueError("График Trellix пуст — это не подтверждённое нулевое значение")
    totals = {bucket: sum(c["count"] for c in categories if c["bucket"] == bucket) for bucket in ("Blocked", "Allowed", "Deleted")}
    total_names = {
        norm(os.getenv("TRELLIX_TOTAL_CHART_TITLE", "")),
        "события угроз за последние 2 недели",
        "threat events in the last 2 weeks",
    } - {""}
    total_charts = [c for c in charts if any(name in norm(c.get("title")) for name in total_names)]
    if not total_charts:
        total_charts = [c for c in charts if c is not candidates[0] and sum(
            isinstance(p.get("x"), (int, float)) and p["x"] >= 100_000_000_000
            for s in c.get("series", []) for p in s.get("points", [])) >= 5]
    if len(total_charts) != 1:
        raise ValueError("Нужен один график Trellix за 2 недели. Найдены: " + str([c.get("title") for c in charts]))
    dated = []
    available_dates = []
    for series in total_charts[0].get("series", []):
        for point in series.get("points", []):
            value = point.get("x", point.get("category"))
            try:
                millis = float(value)
            except (TypeError, ValueError):
                continue
            if millis >= 100_000_000_000:
                point_date = datetime.fromtimestamp(millis / 1000, captured_at.tzinfo).date()
                available_dates.append(point_date)
                if point_date == captured_at.date():
                    dated.append((millis, number(point.get("y"))))
    if allow_drilldown:
        if not available_dates:
            raise ValueError("На графике Trellix за 2 недели нет точек для перехода к списку инцидентов")
        fixed, needs_drilldown = None, True
    elif not dated:
        latest_date = max(available_dates).strftime("%d.%m.%Y") if available_dates else "не определена"
        raise ValueError(
            f"На графике Trellix за 2 недели ещё нет точки за {captured_at:%d.%m.%Y}; "
            f"последняя доступная дата: {latest_date}"
        )
    else:
        latest = max(item[0] for item in dated)
        fixed = sum(value for stamp, value in dated if stamp == latest)
        needs_drilldown = False
    return dict(captured_at=captured_at.isoformat(), window="Общее — список инцидентов за сегодня; категории — последние 24 часа",
        chart_title=candidates[0].get("title", ""), total_chart_title=total_charts[0].get("title", ""),
        categories=categories, total=fixed, _needs_drilldown=needs_drilldown,
        **totals, **{"Not blocked": totals["Allowed"]})


NAVY = "172D46"
TEAL = "087F8C"
LIGHT = "EAF4F5"
GRAY = "64748B"


def cell_text(cell, text):
    text = str(text)
    if len(text) > 32767:
        raise ValueError("Текст превышает предел ячейки Excel (32767 символов)")
    cell.value = text
    cell.data_type = "s"


def setup_sheet(ws, title, subtitle, widths):
    ws.sheet_view.showGridLines = False
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.orientation = "landscape"
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.tabColor = TEAL
    for column, width in widths.items():
        ws.column_dimensions[column].width = width
    end = len(widths)
    for row, text in ((1, title), (2, subtitle)):
        ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=end)
        cell = ws.cell(row, 1)
        cell_text(cell, text)
        cell.font = Font(name="Calibri", size=20 if row == 1 else 11, bold=row == 1, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor=NAVY)
        cell.alignment = Alignment(vertical="center", wrap_text=True)
        ws.row_dimensions[row].height = 38 if row == 1 else 32
    ws.freeze_panes = "A5"
    ws.oddFooter.center.text = "Страница &P из &N"


def table(ws, row, headers, values, name):
    for col, header in enumerate(headers, 1):
        c = ws.cell(row, col, header)
        c.font = Font(name="Calibri", bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor=TEAL)
        c.alignment = Alignment(wrap_text=True, vertical="center")
    ws.row_dimensions[row].height = 30
    for r, values_row in enumerate(values, row+1):
        for col, value in enumerate(values_row, 1):
            c = ws.cell(r, col)
            if isinstance(value, (int, float)):
                c.value = value
            else:
                cell_text(c, value)
            c.font = Font(name="Calibri", size=11, color=NAVY)
            c.fill = PatternFill("solid", fgColor="F1F6FA" if r % 2 else "FFFFFF")
            c.alignment = Alignment(vertical="top", wrap_text=True)
        max_lines = max((len(str(v))//max(10, int(ws.column_dimensions[ws.cell(r, col).column_letter].width)-3) + str(v).count("\n")+1 for col, v in enumerate(values_row, 1)), default=1)
        ws.row_dimensions[r].height = min(300, max(32, 16*max_lines))
    if values:
        from openpyxl.utils import get_column_letter
        t = Table(displayName=name, ref=f"A{row}:{get_column_letter(len(headers))}{row+len(values)}")
        t.tableStyleInfo = TableStyleInfo(name="TableStyleMedium2", showRowStripes=True)
        ws.add_table(t)
    else:
        ws.cell(row+1, 1, "Нет записей за выбранный период")
    ws.print_title_rows = f"1:{row}"


def create_workbook(output, start, end, rows, dashboard, unknown, excluded, source, *, ca_rows=None,
                    zu_rows=None, demo=False, test_limit=None, overwrite=False):
    ca_rows, zu_rows = ca_rows or [], zu_rows or []
    if output.exists() and not overwrite:
        raise FileExistsError(output)
    wb = Workbook()
    summary = wb.active
    summary.title = "Сводка"
    subtitle = f"{end:%d.%m.%Y}"
    title = "ОПЕРАЦИОННЫЙ ОТЧЁТ · СЕГОДНЯ" if not demo else "ДЕМО · ИСКУССТВЕННЫЕ ДАННЫЕ"
    if unknown:
        title += " · НЕПОЛНЫЕ ДАННЫЕ"
    if test_limit:
        title += " · ТЕСТОВАЯ ВЫБОРКА"
    setup_sheet(summary, title, subtitle, {chr(65+i): 15 for i in range(10)})
    summary.sheet_view.showZeros = True
    summary.row_dimensions[4].height = 28
    summary.row_dimensions[5].height = 56
    cards = [(1, "MISP · закрыто", len(rows)), (3, "Trellix · всего", dashboard["total"] if dashboard else "—"),
             (5, "Blocked", dashboard["Blocked"] if dashboard else "—"),
             (7, "Allowed", dashboard["Allowed"] if dashboard else "—"),
             (9, "Deleted", dashboard["Deleted"] if dashboard else "—")]
    for col, label, value in cards:
        summary.merge_cells(start_row=4, start_column=col, end_row=4, end_column=col+1)
        summary.merge_cells(start_row=5, start_column=col, end_row=5, end_column=col+1)
        summary.cell(4, col, label).font = Font(size=11, color=GRAY, bold=True)
        c = summary.cell(5, col, value)
        c.font = Font(size=30, color=TEAL, bold=True)
        c.fill = PatternFill("solid", fgColor=LIGHT)
        c.alignment = Alignment(horizontal="center", vertical="center")
    detail = wb.create_sheet("Кейсы MISP")
    setup_sheet(detail, "ЗАКРЫТЫЕ КЕЙСЫ MISP", subtitle, dict(A=8, B=15, C=15, D=23, E=65))
    time_heading = {"tag-log": "Время закрытия", "comment": "Время комментария", "published": "Время публикации"}[source]
    table(detail, 4, ["№", "ID", "Статус", time_heading, "Комментарий"],
        [[i, row["id"], row["status"], timestamp(row["closed_at"], end.tzinfo).strftime("%d.%m.%Y %H:%M:%S"), row["comment"]] for i,row in enumerate(rows,1)], "MispCases")
    trellix = wb.create_sheet("Trellix")
    setup_sheet(trellix, "TRELLIX · СОБЫТИЯ УГРОЗ", subtitle, dict(A=75, B=20, C=25))
    table(trellix, 4, ["Категория дашборда", "Количество", "Группа расчёта"],
        [[c["name"], c["count"], c["bucket"]] for c in dashboard["categories"]] if dashboard else [], "TrellixCategories")
    ca = wb.create_sheet("Заявки ЦА")
    setup_sheet(ca, "ЗАЯВКИ ЦА", subtitle, dict(A=8, B=25, C=25, D=80))
    table(ca, 4, ["№", "Кабинет", "Статус заявки", "Комментарий"],
        [[i, item["place"], item["status"], item["comment"]] for i, item in enumerate(ca_rows, 1)], "CaRequests")
    zu = wb.create_sheet("Заявки ЗУ")
    setup_sheet(zu, "ЗАЯВКИ ЗУ", subtitle, dict(A=8, B=30, C=25, D=80))
    table(zu, 4, ["№", "Город", "Статус заявки", "Комментарий"],
        [[i, item["place"], item["status"], item["comment"]] for i, item in enumerate(zu_rows, 1)], "ZuRequests")
    for ws in wb:
        ws.print_options.horizontalCentered = True
        ws.sheet_properties.outlinePr.summaryRight = False
        ws.print_area = ws.dimensions
    output.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".closed-report-", suffix=".xlsx", dir=output.parent)
    os.close(fd)
    try:
        wb.save(tmp)
        if output.exists() and not overwrite:
            raise FileExistsError(output)
        os.replace(tmp, output)
    finally:
        Path(tmp).unlink(missing_ok=True)
        wb.close()


def save_snapshot(path, data):
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)


def ask_yes_no(prompt):
    while True:
        answer = input(prompt).strip().casefold()
        if answer in {"", "n", "no", "нет"}:
            return False
        if answer in {"y", "yes", "да", "д"}:
            return True
        print("Введите да или нет.")


def collect_manual_requests():
    result = {}
    for kind, place_label in (("ca", "Кабинет"), ("zu", "Город")):
        label = kind.upper()
        items = []
        if ask_yes_no(f"Есть заявки {label}? [да/нет]: "):
            while True:
                place = input(f"{place_label}: ").strip()
                status = input("Статус заявки: ").strip()
                comment = input("Комментарий: ").strip()
                if not place or not status:
                    print(f"{place_label} и статус обязательны; повторите запись.")
                    continue
                items.append(dict(place=place, status=status, comment=comment))
                if not ask_yes_no(f"Добавить ещё заявку {label}? [да/нет]: "):
                    break
        result[kind] = items
    return result["ca"], result["zu"]


def main(argv=None):
    load_dotenv(BASE / ".env")
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--output", type=Path)
    p.add_argument("--end", help="Конец периода ISO 8601, по умолчанию сейчас")
    p.add_argument("--closure-source", choices=["published", "tag-log", "comment"], default="published")
    p.add_argument("--allow-unverified", action="store_true", help="Разрешить неполный отчёт с явным списком неподтверждённых ID")
    p.add_argument("--misp-json", type=Path)
    p.add_argument("--save-misp", type=Path)
    t = p.add_mutually_exclusive_group()
    t.add_argument("--trellix-json", type=Path)
    t.add_argument("--skip-trellix", action="store_true")
    p.add_argument("--save-trellix", type=Path)
    p.add_argument("--wait-trellix", action="store_true")
    p.add_argument("--assume-vpn", action="store_true", help="Не спрашивать подтверждение VPN перед Trellix")
    p.add_argument("--skip-manual", action="store_true", help="Не спрашивать заявки ЦА и ЗУ")
    p.add_argument("--overwrite", action="store_true")
    p.add_argument("--demo", action="store_true")
    p.add_argument("--test-limit", type=int, metavar="N",
                   help="Тест: проверить только N самых новых закрытых кейсов (1–100); отчёт будет неполным")
    p.add_argument("--log-file", type=Path, help="Дополнительно записывать ход выполнения в файл (без ключей и содержимого кейсов)")
    args = p.parse_args(argv)
    if args.test_limit is not None and not 1 <= args.test_limit <= 100:
        p.error("--test-limit должен быть от 1 до 100")
    if args.test_limit and args.closure_source not in {"published", "comment"}:
        p.error("Для --test-limit используйте --closure-source published или comment")
    if args.log_file:
        fd = os.open(args.log_file, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
        handler = logging.StreamHandler(os.fdopen(fd, "a", encoding="utf-8"))
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s: %(message)s"))
        logging.getLogger().addHandler(handler)
    LOG.info("Запуск отчёта, PID %s", os.getpid())
    tz = ZoneInfo(os.getenv("REPORT_TIMEZONE", "Asia/Almaty"))
    log_tz = ZoneInfo(os.getenv("MISP_TIMEZONE", "UTC"))
    snapshot = json.loads(args.misp_json.read_text(encoding="utf-8")) if args.misp_json else None
    end = timestamp(args.end or (snapshot["end"] if snapshot else datetime.now(tz).isoformat()), tz)
    start = datetime.combine(end.date(), datetime_time.min, tzinfo=tz)
    if end > datetime.now(tz) + timedelta(minutes=1):
        raise ValueError("Конец периода не может быть в будущем")
    if args.end and not snapshot:
        raise ValueError("Для исторического периода нужен сохранённый --misp-json; API показывает текущие статусы")
    tag = os.getenv("CLOSED_TAG", 'status:type="close"')
    output = args.output or BASE / f"closed_report_{end:%Y-%m-%d_%H%M%S}.xlsx"
    if output.exists() and not args.overwrite:
        raise FileExistsError(output)
    if snapshot:
        # Старые локальные снимки могли быть созданы до перехода на published.
        # В демонстрационном/offline режиме сохраняем их явно указанный источник,
        # чтобы такие файлы оставались воспроизводимыми.
        if args.demo and snapshot.get("closure_source") and snapshot.get("closure_source") != args.closure_source:
            args.closure_source = snapshot["closure_source"]
        if timestamp(snapshot["start"], tz) != start or timestamp(snapshot["end"], tz) != end:
            raise ValueError("Период снимка MISP не совпадает с параметрами запуска")
        if snapshot.get("closure_source") != args.closure_source:
            raise ValueError("Источник времени снимка не совпадает с --closure-source")
        if snapshot.get("test_limit") != args.test_limit:
            raise ValueError("Тестовый лимит снимка не совпадает с --test-limit")
        if snapshot.get("closed_tag") != tag or snapshot.get("sharing_group_id") != os.getenv("CASE_ASSISTANT_SHARING_GROUP_ID", "125"):
            raise ValueError("Фильтры снимка MISP не совпадают с настройками")
        log_tz = ZoneInfo(snapshot["misp_timezone"])
        events = snapshot["events"]
    else:
        if not os.getenv("MISP_TIMEZONE"):
            raise ValueError("Укажите MISP_TIMEZONE (например Asia/Almaty или UTC) — часовой пояс дат в истории/Discussion MISP")
        client = ClosedMisp()
        try:
            events = client.collect_closed(start, end, args.closure_source, log_tz, tag, args.test_limit)
        finally:
            client.session.close()
    snapshot = dict(start=start.isoformat(), end=end.isoformat(), closure_source=args.closure_source,
        closed_tag=tag, sharing_group_id=os.getenv("CASE_ASSISTANT_SHARING_GROUP_ID", "125"),
        misp_timezone=str(log_tz), test_limit=args.test_limit, events=events)
    if args.save_misp:
        save_snapshot(args.save_misp, snapshot)
        LOG.info("Снимок MISP сохранён: %s", args.save_misp)
    rows, unknown, excluded = select_cases(events, start, end, args.closure_source, log_tz, tag)
    if unknown and args.test_limit:
        LOG.warning("В тестовой выборке без подходящего комментария: %s", ", ".join(unknown))
    if unknown and not args.allow_unverified and not args.test_limit:
        raise ValueError(f"Не подтверждено время закрытия {len(unknown)} кейсов: {', '.join(unknown[:20])}. "
            "Проверьте историю MISP. --allow-unverified разрешает только явно неполный отчёт.")
    dashboard = None
    LOG.info("Этап 3/4: MISP обработан, кейсов за период %s, неподтверждённых %s; Trellix%s",
             len(rows), len(unknown), " пропущен" if args.skip_trellix else "")
    if args.trellix_json:
        raw = json.loads(args.trellix_json.read_text(encoding="utf-8"))
        captured = timestamp(raw["captured_at"], tz)
        if abs((captured - end).total_seconds()) > 3600 and not args.test_limit:
            raise ValueError("Снимок Trellix отличается от конца периода MISP больше чем на час")
        dashboard = raw.get("dashboard") or dashboard_snapshot(raw["charts"], captured)
    elif not args.skip_trellix:
        if not args.assume_vpn:
            LOG.info("Ожидается подтверждение VPN перед открытием Trellix")
            if not ask_yes_no("MISP собран. VPN для Trellix подключён? [да/нет]: "):
                raise RuntimeError("Подключите VPN Trellix и запустите команду повторно с --misp-json сохранённого снимка")
        def process(charts):
            captured = datetime.now(tz)
            if abs((captured - end).total_seconds()) > 3600 and not args.test_limit:
                raise ValueError("Сбор Trellix сдвинулся более чем на час; создайте новый отчёт")
            if abs((captured - end).total_seconds()) > 3600:
                LOG.warning("Тестовый запуск: Trellix собирается позже MISP более чем на час")
            return dashboard_snapshot(charts, captured, allow_drilldown=True)
        dashboard = collect_browser_stats(end.date(), processor=process)
        if args.save_trellix:
            save_snapshot(args.save_trellix, dict(dashboard=dashboard, captured_at=dashboard["captured_at"]))
    if args.skip_manual or not sys.stdin.isatty():
        ca_rows, zu_rows = [], []
        if not args.skip_manual:
            LOG.warning("Терминал не интерактивный: ввод заявок ЦА/ЗУ пропущен")
    else:
        LOG.info("Ручной ввод заявок ЦА и ЗУ")
        ca_rows, zu_rows = collect_manual_requests()
    LOG.info("Этап 4/4: создание Excel %s", output)
    create_workbook(output, start, end, rows, dashboard, unknown, excluded,
        args.closure_source, ca_rows=ca_rows, zu_rows=zu_rows, demo=args.demo,
        test_limit=args.test_limit, overwrite=args.overwrite)
    print(f"Отчёт: {output}\nКейсов: {len(rows)}; неподтверждённых: {len(unknown)}")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
    try:
        main()
    except KeyboardInterrupt:
        LOG.warning("Остановлено пользователем (Ctrl+C). Сбор не завершён; частичный снимок MISP не сохраняется.")
        raise SystemExit(130)
    except Exception as exc:
        LOG.error("Отчёт не сформирован: %s", exc)
        raise SystemExit(1)
