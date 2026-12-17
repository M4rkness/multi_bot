import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from openpyxl import load_workbook
import closed_daily_report as report
from trellix_report import received_date

TZ = ZoneInfo("Asia/Almaty")
END = datetime(2026, 9, 30, 10, tzinfo=TZ)
START = END - timedelta(hours=24)
TAG = 'status:type="close"'


def log(key, when, attached=True):
    return dict(model="Event", model_id=key, action="tag", id="1", created=when.isoformat(),
        title=f'Attached tag (8) "{TAG}" to event ({key})' if attached else f'Removed tag (8) "{TAG}" from event ({key})')


def event(key="123", when=END-timedelta(hours=1)):
    return dict(id=key, sharing_group_id="125", Tag=[dict(name=TAG)], _logs=[log(key, when)],
        _discussion={"Post": [{"id": "1", "org_id": "298", "contents": "Отработано. Объект удален.", "date_created": when.isoformat()}]})


def charts():
    return [dict(title="Threat Event Descriptions in the Last 24 Hours", series=[dict(points=[
        dict(name="Заблокировано", y=70), dict(name="Зараженный файл удален", y=10), dict(name="НЕ заблокировано", y=20)
    ])]), dict(title="Threat Events in the Last 2 Weeks", series=[dict(points=[
        dict(x=(END-timedelta(days=1)).timestamp()*1000, y=400), dict(x=END.timestamp()*1000, y=336)
    ])])]


class ClosedDailyTests(unittest.TestCase):
    def test_interval_boundaries_and_old_recently_modified(self):
        old = event("100", START-timedelta(days=4))
        old["timestamp"] = int(END.timestamp())
        rows, unknown, excluded = report.select_cases([old, event("101", START), event("102", END), event("103", END+timedelta(seconds=1))], START, END, "tag-log", TZ, TAG)
        self.assertEqual([row["id"] for row in rows], ["102"])
        self.assertEqual(unknown, [])
        self.assertEqual(excluded["Вне периода"], 3)

    def test_tag_remove_and_reattach(self):
        logs = [log("123", START+timedelta(hours=1)), log("123", START+timedelta(hours=2), False)]
        self.assertIsNone(report.close_tag_time(logs, "123", TAG, TZ))
        logs.append(log("123", START+timedelta(hours=3)))
        self.assertEqual(report.close_tag_time(logs, "123", TAG, TZ), START+timedelta(hours=3))

    def test_attribute_tag_and_other_tag_are_not_closure(self):
        entry = log("123", END)
        entry["model"] = "Attribute"
        self.assertIsNone(report.close_tag_time([entry], "123", TAG, TZ))
        self.assertIsNone(report.close_tag_time([log("123", END)], "123", 'status:type="closed"', TZ))

    def test_comment_time_is_not_substitute_for_tag_history(self):
        record = event()
        record["_logs"] = []
        rows, unknown, _ = report.select_cases([record], START, END, "tag-log", TZ, TAG)
        self.assertEqual(rows, [])
        self.assertEqual(unknown, ["123"])
        rows, _, _ = report.select_cases([record], START, END, "comment", TZ, TAG)
        self.assertEqual(len(rows), 1)

    def test_closed_case_without_comment_is_not_lost(self):
        record = event()
        record["_discussion"] = {}
        rows, _, _ = report.select_cases([record], START, END, "tag-log", TZ, TAG)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["reason"], "Не определена")

    def test_negative_legitimate_is_not_false_positive(self):
        reason, _ = report.reason_for({}, "Нелегитимное событие. Хост изолирован.")
        self.assertEqual(reason, "Подтверждённый инцидент")

    def test_dashboard_same_window_total_and_separate_deleted(self):
        data = report.dashboard_snapshot(charts(), END)
        self.assertEqual((data["total"], data["Blocked"], data["Deleted"], data["Not blocked"]), (336,70,10,20))
        with self.assertRaises(ValueError):
            report.dashboard_snapshot(charts()*2, END)

    def test_dashboard_requires_today_point(self):
        stale = charts()
        stale[1]["series"][0]["points"] = [dict(x=(END-timedelta(days=1)).timestamp()*1000, y=400)]
        with self.assertRaisesRegex(ValueError, "ещё нет точки"):
            report.dashboard_snapshot(stale, END)

    def test_live_dashboard_requests_drilldown_even_with_today_point(self):
        data = report.dashboard_snapshot(charts(), END, allow_drilldown=True)
        self.assertIsNone(data["total"])
        self.assertTrue(data["_needs_drilldown"])

    def test_unnamed_system_tree_does_not_hide_threat_categories(self):
        data = charts()
        data[0]['title'] = ''
        data.append(dict(title='', series=[dict(points=[dict(name='My Organization', y=23000000)])]))
        result = report.dashboard_snapshot(data, END, allow_drilldown=True)
        self.assertEqual(result['Allowed'], 20)
        self.assertTrue(result['_needs_drilldown'])

    def test_two_unnamed_threat_charts_are_ambiguous(self):
        data = charts()
        data[0]['title'] = ''
        data.append(data[0].copy())
        with self.assertRaisesRegex(ValueError, 'ещё не определён'):
            report.dashboard_snapshot(data, END, allow_drilldown=True)

    def test_trellix_received_date_formats(self):
        expected = datetime(2026, 10, 2).date()
        self.assertEqual(received_date("10/2/26 11:42:01", "mdy"), expected)
        self.assertEqual(received_date("02.10.2026 11:42:01", "dmy"), expected)
        self.assertEqual(received_date("2026-10-02T11:42:01", "mdy"), expected)

    def test_manual_ca_and_zu_input(self):
        answers = iter(["да", "101", "Закрыта", "Готово", "нет", "да", "Алматы", "В работе", "Комментарий", "нет"])
        with patch("builtins.input", side_effect=lambda _: next(answers)):
            ca, zu = report.collect_manual_requests()
        self.assertEqual(ca, [dict(place="101", status="Закрыта", comment="Готово")])
        self.assertEqual(zu, [dict(place="Алматы", status="В работе", comment="Комментарий")])

    def test_log_pagination_repeats_are_rejected(self):
        client = object.__new__(report.ClosedMisp)
        with patch.object(client, "get_json", return_value={"Log": [log("123", END)]}):
            with self.assertRaisesRegex(ValueError, "повторяет"):
                client.event_logs("123")

    def test_test_limit_loads_only_newest_and_discussions(self):
        client = object.__new__(report.ClosedMisp)
        client.session = Mock()
        with patch.object(client, "ids", return_value={"900", "899"}) as ids, \
             patch.object(client, "search", side_effect=lambda payload: [{"id": payload["eventid"]}]), \
             patch.object(client, "discussion", return_value={"Post": []}) as discussion, \
             patch.object(client, "event_logs") as histories:
            events = client.collect_closed(START, END, "comment", TZ, TAG, test_limit=2)
        ids.assert_called_once_with({"tags": TAG}, max_ids=2, order="id desc")
        self.assertEqual([item["id"] for item in events], ["900", "899"])
        self.assertEqual(discussion.call_count, 2)
        histories.assert_not_called()

    def test_new_workbook_without_template_and_literal_comments(self):
        record = event()
        record["_discussion"]["Post"][0]["contents"] = '=HYPERLINK("https://example.com")'
        rows, unknown, excluded = report.select_cases([record], START, END, "tag-log", TZ, TAG)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/"new.xlsx"
            report.create_workbook(path, START, END, rows, report.dashboard_snapshot(charts(), END), unknown, excluded,
                "tag-log", ca_rows=[dict(place="101", status="Закрыта", comment="Готово")],
                zu_rows=[dict(place="Алматы", status="В работе", comment="Тест")], demo=True)
            wb = load_workbook(path)
            self.assertEqual(wb.sheetnames, ["Сводка", "Кейсы MISP", "Trellix", "Заявки ЦА", "Заявки ЗУ"])
            self.assertTrue(all(ws['A2'].value == '30.09.2026' for ws in wb))
            self.assertEqual(wb['Кейсы MISP']['E4'].value, 'Комментарий')
            self.assertFalse(any('ИТОГИ MISP' in str(c.value) for row in wb['Сводка'] for c in row))
            self.assertEqual(wb["Кейсы MISP"]["E5"].data_type, "s")
            self.assertEqual(wb["Сводка"]["A5"].value, 1)
            self.assertEqual(wb["Сводка"]["C5"].value, 336)
            self.assertEqual(wb["Сводка"].row_dimensions[5].height, 56)
            self.assertTrue(wb["Сводка"].sheet_view.showZeros)
            self.assertIn('A5:B5', [str(area) for area in wb['Сводка'].merged_cells.ranges])
            self.assertEqual(wb["Кейсы MISP"].freeze_panes, "A5")
            self.assertIn("MispCases", wb["Кейсы MISP"].tables)
            self.assertEqual(wb["Заявки ЦА"]["B5"].value, "101")
            self.assertEqual(wb["Заявки ЗУ"]["B5"].value, "Алматы")
            wb.close()
            with self.assertRaises(FileExistsError):
                report.create_workbook(path, START, END, [], None, [], {}, "tag-log")

    def test_offline_cli_period_and_filters(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict("os.environ", {"CASE_ASSISTANT_SHARING_GROUP_ID": "125", "CLOSED_TAG": TAG}):
            folder = Path(folder)
            misp = folder/"misp.json"
            trellix = folder/"trellix.json"
            day_start = END.replace(hour=0, minute=0, second=0, microsecond=0)
            snapshot = dict(start=day_start.isoformat(), end=END.isoformat(), closure_source="tag-log", closed_tag=TAG,
                sharing_group_id="125", misp_timezone="Asia/Almaty", events=[event()])
            misp.write_text(json.dumps(snapshot), encoding="utf-8")
            trellix.write_text(json.dumps(dict(captured_at=END.isoformat(), charts=charts())), encoding="utf-8")
            out = folder/"report.xlsx"
            report.main(["--misp-json", str(misp), "--trellix-json", str(trellix), "--output", str(out), "--demo"])
            self.assertTrue(out.exists())
            with self.assertRaisesRegex(ValueError, "период|Период"):
                report.main(["--misp-json", str(misp), "--end", START.isoformat(), "--skip-trellix", "--output", str(folder/"invalid.xlsx")])


if __name__ == "__main__":
    unittest.main()
