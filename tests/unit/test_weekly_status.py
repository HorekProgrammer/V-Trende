import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

from parser.weekly_status import (
    auxiliary_states,
    main,
    parse_latest_prepare,
    print_twitch_status,
    twitch_cache_progress,
)


class WeeklyStatusTests(unittest.TestCase):
    @patch("parser.weekly_status.connect")
    def test_auxiliary_stages_are_reported_from_saved_rows(self, connect):
        conn = MagicMock()
        connect.return_value.__enter__.return_value = conn
        conn.execute.side_effect = [
            MagicMock(fetchone=MagicMock(return_value=(84,))),
            MagicMock(fetchone=MagicMock(return_value=(196,))),
        ]

        self.assertEqual(
            auxiliary_states(date(2026, 11, 23)),
            {"whatstat": 84, "wordstat": 196},
        )

    def test_latest_running_prepare_is_detected(self):
        run = parse_latest_prepare(
            "[2026-11-08T22:00:00+03:00] prepare: запуск\n"
            "[2026-11-08T23:00:00+03:00] prepare: код 0\n"
            "[2026-11-15T22:00:05+03:00] prepare: запуск\n"
            "[vk] OK: сохранено\n"
        )
        self.assertIsNone(run.code)
        self.assertEqual(run.week.isoformat(), "2026-11-16")

    def test_errors_and_completion_are_reported(self):
        run = parse_latest_prepare(
            "[2026-11-15T22:00:05+03:00] prepare: запуск\n"
            "[twitch] ОШИБКА: формат изменился\n"
            "[2026-11-15T22:27:00+03:00] prepare: код 1\n"
        )
        self.assertEqual(run.code, 1)
        self.assertEqual(run.errors, (("twitch", "формат изменился"),))
        self.assertIsNotNone(run.finished_at)

    def test_twitch_in_progress_shows_source_week_cache_and_proxy(self):
        run = parse_latest_prepare(
            "[2026-12-06T21:00:08+03:00] prepare: запуск\n"
            "[twitch] запуск…\n"
            "TwitchTracker: switching to backup proxy (HTTP 429).\n"
            "TwitchTracker: retrying 7 channels after first pass.\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / "2026-11-30.json").write_text(json.dumps({"one": {}, "two": {}}), encoding="utf-8")
            (path / "2026-12-07.json").write_text("{}", encoding="utf-8")
            with patch("parser.weekly_status.TWITCH_CACHE_DIR", path), patch("builtins.print") as output:
                print_twitch_status(run, ("failed", "ошибка предыдущей попытки"), 0)
        report = "\n".join(call.args[0] for call in output.call_args_list)
        self.assertIn("Этап выполняется", report)
        self.assertIn("Кэш статистики исходной недели: 2 каналов", report)
        self.assertIn("запасной прокси (HTTP 429)", report)
        self.assertIn("Повтор после первого прохода: 7", report)
        self.assertNotIn("ошибка предыдущей попытки", report)

    def test_only_latest_attempt_supplies_twitch_failure_and_timings(self):
        run = parse_latest_prepare(
            "[2026-12-06T21:00:08+03:00] prepare: запуск\n"
            "TwitchTracker: switching to backup proxy (HTTP 429).\n"
            "[2026-12-06T21:15:08+03:00] prepare: запуск\n"
            "TwitchTracker: channel collection 11.2s "
            "(counts/cumulative worker time: fragments=10/8.2s, profile=2/4.0s)\n"
            "[twitch] ОШИБКА: таймаут\n"
            "[2026-12-06T21:16:08+03:00] prepare: код 1\n"
        )
        with patch("parser.weekly_status.twitch_cache_progress", return_value=None), patch("builtins.print") as output:
            print_twitch_status(run, ("success", None), 100)
        report = "\n".join(call.args[0] for call in output.call_args_list)
        self.assertIn("Сбой: таймаут", report)
        self.assertIn("В базе за целевую неделю: 100", report)
        self.assertIn("Запросы к профилям: 2, суммарно 4.0 с.", report)
        self.assertNotIn("HTTP 429", report)

    def test_corrupt_cache_does_not_break_status(self):
        run = parse_latest_prepare("[2026-12-06T21:00:08+03:00] prepare: запуск\n")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / "2026-11-30.json").write_text("{", encoding="utf-8")
            self.assertIsNone(twitch_cache_progress(run, path))

    @patch("parser.weekly_status.twitch_saved_channels", return_value=100)
    @patch("parser.weekly_status.auxiliary_states", return_value={"whatstat": 84, "wordstat": 196})
    @patch("parser.weekly_status.chart_states", return_value={"twitch": ("success", None)})
    def test_failed_attempt_cannot_be_reported_as_success_from_older_database_rows(self, *_):
        run = parse_latest_prepare(
            "[2026-12-06T21:00:08+03:00] prepare: запуск\n"
            "[twitch] ОШИБКА: таймаут\n"
            "[2026-12-06T21:16:08+03:00] prepare: код 1\n"
        )
        with patch("parser.weekly_status.latest_prepare", return_value=run), patch("builtins.print") as output:
            self.assertEqual(main([]), 1)
        report = "\n".join(call.args[0] for call in output.call_args_list)
        self.assertIn("Итог: сбор требует внимания.", report)


if __name__ == "__main__":
    unittest.main()
