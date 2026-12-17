import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock, patch

from trellix_report import drilldown_summary, wait_drilldown_count


PAGE = '''Dashboards
Threat Events in the Last 2 Weeks -> October 2, 2026
Event Received Time
Event ID
10/2/26 12:05:14 AM GMT+05:00
1092
Actions
549 items
Back
Close'''


class DrilldownTests(unittest.TestCase):
    def test_screen_total_not_visible_row_count(self):
        self.assertEqual(drilldown_summary(PAGE, date(2026, 10, 2)), 549)

    def test_old_selection_never_used_for_today(self):
        with self.assertRaisesRegex(RuntimeError, '2026-10-02.*2026-10-05'):
            drilldown_summary(PAGE, date(2026, 10, 5))

    def test_missing_header_or_counter_waits(self):
        self.assertIsNone(drilldown_summary('549 items', date(2026, 10, 2)))
        self.assertIsNone(drilldown_summary(PAGE.replace('549 items', ''), date(2026, 10, 2)))

    def test_zero_and_thousands(self):
        for value, expected in [('0', 0), ('1,549', 1549), ('1\u00a0549', 1549)]:
            self.assertEqual(drilldown_summary(PAGE.replace('549', value), date(2026, 10, 2)), expected)

    def test_conflicting_totals_rejected(self):
        with self.assertRaisesRegex(RuntimeError, 'неоднозначен'):
            drilldown_summary(PAGE + '\n120 items', date(2026, 10, 2))

    def test_nested_frame_returns_to_report(self):
        driver = Mock()
        driver.window_handles = ['main']
        driver.find_elements.side_effect = lambda *args: ['frame']
        states = iter([{'text': ''}, {'text': ''}, {'text': PAGE}])
        driver.execute_script.side_effect = lambda *args: next(states, {'text': PAGE})
        ticks = [0]
        with patch('trellix_report.time.monotonic', side_effect=lambda: ticks[0]), patch(
                'trellix_report.time.sleep', side_effect=lambda _: ticks.__setitem__(0, ticks[0]+1)):
            count = wait_drilldown_count(driver, SimpleNamespace(CSS_SELECTOR='css'), date(2026, 10, 2), {'main'})
        self.assertEqual(count, 549)
        self.assertEqual(driver.switch_to.parent_frame.call_count, 2)
        self.assertGreaterEqual(ticks[0], 10)

    def run_sequence(self, states, expected=138, timeout='30'):
        driver = Mock()
        driver.window_handles = ['main']
        driver.find_elements.return_value = []
        ticks = [0]
        driver.execute_script.side_effect = lambda *args: states[min(ticks[0], len(states)-1)]
        with patch.dict('os.environ', {'TRELLIX_DRILLDOWN_WAIT': timeout}), patch(
                'trellix_report.time.monotonic', side_effect=lambda: ticks[0]), patch(
                'trellix_report.time.sleep', side_effect=lambda _: ticks.__setitem__(0, ticks[0]+1)):
            return wait_drilldown_count(driver, SimpleNamespace(CSS_SELECTOR='css'), date(2026, 10, 2),
                                       {'main'}, expected_count=expected), ticks[0]

    def test_loading_zero_then_real_total(self):
        states = [{'text': PAGE.replace('549 items', '0 items')}] * 12
        states += [{'text': PAGE.replace('549 items', '138 items')}] * 6
        count, elapsed = self.run_sequence(states)
        self.assertEqual(count, 138)
        self.assertGreaterEqual(elapsed, 17)

    def test_busy_nonzero_and_changing_count_are_not_accepted(self):
        states = [{'text': PAGE, 'busy': True}] * 12
        states += [{'text': PAGE.replace('549 items', '100 items')}] * 3
        states += [{'text': PAGE.replace('549 items', '138 items')}]
        count, elapsed = self.run_sequence(states)
        self.assertEqual(count, 138)
        self.assertGreaterEqual(elapsed, 20)

    def test_permanent_zero_against_nonzero_point_aborts(self):
        with self.assertRaisesRegex(RuntimeError, 'не подтверждены'):
            self.run_sequence([{'text': PAGE.replace('549 items', '0 items')}], timeout='15')

    def test_confirmed_empty_result_allowed(self):
        count, elapsed = self.run_sequence([{'text': PAGE.replace('549 items', '0 items')+'\nNo records'}], expected=0)
        self.assertEqual(count, 0)
        self.assertGreaterEqual(elapsed, 10)


if __name__ == '__main__':
    unittest.main()
