import copy
import hashlib
import json
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from openpyxl import load_workbook

import daily_report as report
from trellix_report import calculate_stats, validate_stats

TEMPLATE = Path(__file__).parent / "report_29.09.2026.xlsx"
TZ = ZoneInfo("Asia/Almaty")


def event(key, status="open", comment="Принято в работу"):
    return dict(id=key, sharing_group_id="125", Tag=[{"name": f'status:type="{status}"'}],
        _discussion={"Post": [{"id": "1", "org_id": "298", "contents": comment, "date_created": "2026-09-30 10:00:00"}]})


class DailyReportTests(unittest.TestCase):
    def test_previous_closed_excluded_and_open_return_retained(self):
        old = {"123": dict(status="Закрыт"), "124": dict(status="Закрыт")}
        records, skipped = report.build_records([event("123", "close"), event("124")], old, [], TZ)
        self.assertEqual([r["id"] for r in records], ["124"])
        self.assertEqual(skipped["old_closed"], 1)

    def test_discussion_failure_is_not_empty_comment(self):
        broken = event("123")
        del broken["_discussion"]
        with self.assertRaisesRegex(ValueError, "Discussion"):
            report.build_records([broken], {}, [], TZ)

    def test_missing_old_active_case_aborts(self):
        with self.assertRaisesRegex(ValueError, "незакрытые"):
            report.build_records([], {"123": {"status": "В работе"}}, [], TZ)

    def test_latest_org_comment_and_manual_reason_preserved(self):
        source = event("123", "close", "Отработано. Данный объект удален АВПО.")
        source["_discussion"]["Post"].append(dict(id="2", org_id="1", contents="Чужой ответ", date_created="2026-10-01"))
        old = {"123": dict(status="Ожидание", comment="Отработано. Данный объект удален АВПО.", reason="Ложное срабатывание", group="Афины")}
        records, _ = report.build_records([source], old, ["Афины"], TZ)
        self.assertEqual(records[0]["reason"], "Ложное срабатывание")
        self.assertEqual(records[0]["group"], "Афины")

    def test_pagination_repeat_aborts(self):
        client = object.__new__(report.ReportMisp)
        client.page_size = 2
        with patch.object(client, "search", return_value=[{"id": "123"}, {"id": "124"}]):
            with self.assertRaisesRegex(ValueError, "повторяет"):
                client.ids({})

    def test_limited_ids_request_newest_only(self):
        client = object.__new__(report.ReportMisp)
        client.page_size = 100
        with patch.object(client, "search", return_value=[{"id": str(i)} for i in range(900, 890, -1)]) as search:
            ids = client.ids({"tags": "close"}, max_ids=10, order="id desc")
        self.assertEqual(ids, {str(i) for i in range(900, 890, -1)})
        payload = search.call_args.args[0]
        self.assertEqual((payload["limit"], payload["page"], payload["order"]), (10, 1, "id desc"))

    def test_limit_over_page_does_not_change_pagination_size(self):
        client = object.__new__(report.ReportMisp)
        client.page_size = 100
        def page(payload):
            offset = (payload['page']-1) * payload['limit']
            return [{'id': str(1000-i)} for i in range(offset, offset+payload['limit'])]
        with patch.object(client, 'search', side_effect=page) as search:
            ids = client.ids({}, max_ids=250, order='id desc')
        self.assertEqual(ids, {str(i) for i in range(751, 1001)})
        self.assertEqual([c.args[0]['limit'] for c in search.call_args_list], [100, 100, 100])

    @unittest.skipUnless(TEMPLATE.exists(), "Нужен пользовательский Excel-шаблон")
    def test_actual_template_growth_manual_fields_and_source_unchanged(self):
        digest = hashlib.sha256(TEMPLATE.read_bytes()).hexdigest()
        previous, _, groups = report.template_data(TEMPLATE)
        records = [dict(id=str(900000+i), status="Закрыт", reason="Ложное срабатывание", comment="=опасная формула", group="") for i in range(130)]
        records[-1]["group"] = "Афины"
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "report.xlsx"
            report.render_report(TEMPLATE, target, date(2026, 9, 30), previous, records, groups,
                validate_stats(dict(fixed=100, blocked=70, deleted=10), "original"))
            wb = load_workbook(target)
            ws = wb[report.SHEET]
            boundary = report.label_row(ws, "Заявки ЗУ")
            self.assertGreater(boundary, 103)
            self.assertEqual(ws.cell(report.label_row(ws, report.SUMMARY["closed"]), 7).value, 130)
            self.assertEqual(ws.cell(report.label_row(ws, report.SUMMARY["allowed"]), 7).value, 30)
            self.assertEqual(ws.cell(boundary+2, 2).value, None)
            self.assertEqual(ws.cell(boundary+2, 9).value, None)
            self.assertEqual(ws["AB5"].value, None)
            self.assertEqual(ws["E5"].data_type, "s")
            self.assertEqual(ws.cell(report.label_row(ws, "ИТОГО ЗУ"), 3).data_type, "f")
            # Отчёт пригоден как исходный для следующего дня.
            next_previous, next_records, next_groups = report.template_data(target)
            self.assertEqual(next_previous, date(2026, 9, 30))
            self.assertEqual(len(next_records), 130)
            self.assertEqual(next_groups, ["Афины"])
            report.render_report(target, Path(folder)/"next.xlsx", date(2026, 10, 1), next_previous, [], next_groups, None)
            wb.close()
        self.assertEqual(hashlib.sha256(TEMPLATE.read_bytes()).hexdigest(), digest)

    def test_trellix_zero_and_formula_modes(self):
        self.assertEqual(validate_stats(dict(fixed=0, blocked=0, deleted=0), "original")["allowed"], 0)
        self.assertEqual(validate_stats(dict(fixed=100, blocked=70, deleted=10), "separate-deleted")["allowed"], 20)
        with self.assertRaises(ValueError):
            validate_stats(dict(fixed=10, blocked=20, deleted=0), "original")

    def test_trellix_multiple_series_and_stale_chart(self):
        stamp = datetime(2026, 9, 30, tzinfo=TZ).timestamp()*1000
        charts = [dict(title="Описания событий угроз за последние 24 часа", series=[dict(points=[dict(name="Заблокировано", y=10)])]),
            dict(title="События угроз за последние 2 недели", series=[dict(points=[dict(x=stamp, y=15)]), dict(points=[dict(x=stamp, y=20)])])]
        self.assertEqual(calculate_stats(charts, date(2026, 9, 30))["fixed"], 35)
        with self.assertRaisesRegex(ValueError, "дате"):
            calculate_stats(charts, date(2026, 10, 1))

    def test_cli_offline(self):
        if not TEMPLATE.exists():
            self.skipTest("Нет шаблона")
        previous, old, _ = report.template_data(TEMPLATE)
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            snapshot = folder / "misp.json"
            snapshot.write_text(json.dumps(dict(report_date="2026-09-30", previous_report_date=previous.isoformat(),
                events=[event(key) for key, record in old.items() if report.norm(record["status"]) not in report.CLOSED])), encoding="utf-8")
            target = folder / "result.xlsx"
            report.main(["--input", str(TEMPLATE), "--output", str(target), "--date", "2026-09-30",
                "--misp-json", str(snapshot), "--skip-trellix", "--demo"])
            self.assertTrue(target.exists())


if __name__ == "__main__":
    unittest.main()
