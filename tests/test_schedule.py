import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import call, patch
from urllib.error import HTTPError

from collector import loop, odds


SATURDAY = datetime(2026, 12, 12, 23, 47)
SUNDAY = SATURDAY.date() + timedelta(days=1)
SATURDAY_RACE = odds.ScheduledRace("2606050301", "中山", 1, "09:55")
SUNDAY_RACE = odds.ScheduledRace("2606050401", "中山", 1, "09:55")


def http_error(code):
    return HTTPError("https://www.jra.go.jp/", code, "calendar error", None, None)


class ScheduleDiscoveryTests(unittest.TestCase):
    def test_jra_error_conditional_on_monthly_calendar(self):
        for code in (403, 404):
            for meeting in ([], [{"name": "5回中山"}]):
                with self.subTest(code=code, meeting=meeting):
                    month = [{"month": "12", "data": [{"date": "13", "info": [{"race": meeting}]}]}]
                    with patch.object(odds, "fetch_html", side_effect=[http_error(code), json.dumps(month)]):
                        if meeting:
                            with self.assertRaises(HTTPError):
                                odds.discover_schedule(SUNDAY)
                        else:
                            self.assertEqual(odds.discover_schedule(SUNDAY), [])

    def test_jra_post_time_when_yahoo_has_no_time(self):
        daily = '''
        <table><caption class="simple"><div>5回中山4日</div></caption>
        <tr class="stakes"><th scope="row" class="num">1<span>レース</span></th>
        <td class="name">2歳未勝利</td><td class="time">9時55分</td></tr>
        </table>
        '''
        with patch.object(odds, "fetch_html", side_effect=[daily, "<p>出走前</p>"]):
            self.assertEqual(odds.discover_schedule(SUNDAY), [SUNDAY_RACE])
        with patch.object(odds, "fetch_html", side_effect=[daily, "1R<p>10:00</p>"]):
            [race] = odds.discover_schedule(SUNDAY)
            self.assertEqual(race.post_time, "10:00")


class CollectorTests(unittest.TestCase):
    def setUp(self):
        self.now = SATURDAY
        self.elapsed = 0.0
        self.sleeps = []
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.store = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.output = self.store / "github-output"
        stack.enter_context(patch.dict(os.environ, {"GITHUB_OUTPUT": str(self.output)}))
        stack.enter_context(patch.object(loop, "jst_now", side_effect=lambda: self.now))
        stack.enter_context(patch.object(loop.time, "monotonic", side_effect=lambda: self.elapsed))
        stack.enter_context(patch.object(loop.time, "sleep", side_effect=self.advance))
        self.log = stack.enter_context(redirect_stdout(io.StringIO()))

    def advance(self, seconds):
        self.sleeps.append(seconds)
        self.elapsed += seconds
        self.now += timedelta(seconds=seconds)

    def run_collector(self, *args):
        argv = ["collector.loop", "--store", str(self.store), "--no-push", *args]
        with patch.object(sys, "argv", argv):
            loop.main()

    def save_finalized_saturday(self):
        state_path = self.store / "odds/2026/state_20261212.json"
        state_path.parent.mkdir(parents=True)
        state_path.write_text(json.dumps({
            "schedule": [SATURDAY_RACE.__dict__],
            "finalized": [SATURDAY_RACE.yahoo_race_id],
            "last_capture": {},
        }), encoding="utf-8")

    def test_retries_schedule_after_http_error(self):
        with patch.object(loop, "discover_schedule", side_effect=[http_error(503), []]) as discover:
            self.run_collector("--race-date", SUNDAY.isoformat())
        self.assertEqual(discover.call_args_list, [call(SUNDAY), call(SUNDAY)])
        self.assertEqual(self.sleeps, [loop.SCHEDULE_RETRY_SEC])
        self.assertEqual(self.output.read_text(), "more=false\n")

    def test_persistent_http_error_fails_instead_of_reported_no_meetings(self):
        with patch.object(loop, "discover_schedule", side_effect=http_error(503)) as discover:
            with self.assertRaises(HTTPError):
                self.run_collector()
        self.assertEqual(discover.call_count, 3)
        self.assertEqual(self.sleeps, [loop.SCHEDULE_RETRY_SEC] * 2)
        self.assertNotIn("開催なし", self.log.getvalue())
        self.assertFalse(self.output.exists())

    def test_finalized_saturday_hands_off_then_collects_sunday(self):
        self.save_finalized_saturday()
        with patch.object(loop, "discover_schedule", side_effect=[[SUNDAY_RACE], [SUNDAY_RACE], []]) as discover:
            with patch.object(loop, "snapshot_race", return_value=([], True)) as snapshot:
                self.run_collector()
                self.assertEqual(self.output.read_text(), "more=true\n")
                self.assertEqual(self.now, datetime(2026, 12, 13, 5, 27))
                snapshot.assert_not_called()
                self.run_collector()
        self.assertEqual(discover.call_args_list, [call(SUNDAY), call(SUNDAY), call(SUNDAY + timedelta(days=1))])
        snapshot.assert_called_once()
        self.assertEqual(snapshot.call_args.kwargs["race_date"], SUNDAY)
        self.assertIn("07:25:00", self.log.getvalue())
        self.assertEqual(self.output.read_text(), "more=true\nmore=false\n")

    def test_no_meetings_today_waits_for_tomorrow(self):
        with patch.object(loop, "discover_schedule", side_effect=[[], [SUNDAY_RACE]]) as discover:
            self.run_collector("--max-minutes", "30")
        self.assertEqual(discover.call_args_list, [call(SATURDAY.date()), call(SUNDAY)])
        self.assertEqual(self.now, datetime(2026, 12, 13, 0, 17))
        self.assertEqual(self.output.read_text(), "more=true\n")

    def test_explicit_finalized_date_does_not_roll_over(self):
        self.save_finalized_saturday()
        with patch.object(loop, "discover_schedule") as discover:
            self.run_collector("--race-date", SATURDAY.date().isoformat())
        discover.assert_not_called()
        self.assertEqual(self.output.read_text(), "more=false\n")


if __name__ == "__main__":
    unittest.main()
