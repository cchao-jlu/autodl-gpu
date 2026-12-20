"""Shared shutdown-time resolution tests (scheduled-resume Task 2).

Covers shutdown_at_from_type's branches (today / N hours / custom HH:MM with
rollover and invalid fallback / no shutdown), the TIME_PATTERN migration out
of hunting_scheduler, and wait.py's resolve_shutdown_at wiring precedence.
"""
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from gpuhunter.commands.wait import resolve_shutdown_at
from gpuhunter.data_object import Config
from gpuhunter.hunting_scheduler import TIME_PATTERN as SCHEDULER_TIME_PATTERN
from gpuhunter.utils.helpers import end_of_day
from gpuhunter.utils.shutdown import SHUTDOWN_CHOICES, TIME_PATTERN, shutdown_at_from_type


class ShutdownChoicesTests(unittest.TestCase):
    def test_choices_constant(self):
        self.assertEqual(
            SHUTDOWN_CHOICES,
            ["今晚 23:59", "8 小时", "12 小时", "24 小时", "不关机", "自定义 HH:MM"])

    def test_time_pattern_moved_and_reexported(self):
        # app.py and hunting_scheduler keep importing TIME_PATTERN from its old home.
        self.assertIs(SCHEDULER_TIME_PATTERN, TIME_PATTERN)
        self.assertEqual(TIME_PATTERN, r"^([01]\d|2[0-3]):([0-5]\d)$")


class ShutdownAtFromTypeTests(unittest.TestCase):
    def test_today_choice_returns_end_of_day(self):
        now = datetime(2026, 12, 20, 17, 0)
        self.assertEqual(shutdown_at_from_type("今晚 23:59", now), end_of_day(now))

    def test_hours_choice_adds_hours(self):
        now = datetime(2026, 12, 20, 17, 0)
        self.assertEqual(shutdown_at_from_type("8 小时", now), now + timedelta(hours=8))
        self.assertEqual(shutdown_at_from_type("24 小时", now), now + timedelta(hours=24))

    def test_custom_time_future_today(self):
        now = datetime(2026, 12, 20, 21, 0)
        self.assertEqual(
            shutdown_at_from_type("自定义 HH:MM", now, "22:30"),
            datetime(2026, 12, 20, 22, 30))

    def test_custom_time_past_rolls_to_tomorrow(self):
        now = datetime(2026, 12, 20, 23, 0)
        self.assertEqual(
            shutdown_at_from_type("自定义 HH:MM", now, "22:30"),
            datetime(2026, 12, 21, 22, 30))

    def test_custom_time_equal_now_rolls_to_tomorrow(self):
        now = datetime(2026, 12, 20, 22, 30)
        self.assertEqual(
            shutdown_at_from_type("自定义 HH:MM", now, "22:30"),
            datetime(2026, 12, 21, 22, 30))

    def test_custom_time_invalid_falls_back_to_end_of_day_with_warning(self):
        now = datetime(2026, 12, 20, 21, 0)
        with patch("gpuhunter.utils.shutdown.logger") as mock_logger:
            result = shutdown_at_from_type("自定义 HH:MM", now, "25:00")
        self.assertEqual(result, end_of_day(now))
        mock_logger.warning.assert_called_once()

    def test_custom_time_empty_falls_back_to_end_of_day_with_warning(self):
        now = datetime(2026, 12, 20, 21, 0)
        with patch("gpuhunter.utils.shutdown.logger") as mock_logger:
            result = shutdown_at_from_type("自定义 HH:MM", now, "")
        self.assertEqual(result, end_of_day(now))
        mock_logger.warning.assert_called_once()

    def test_no_shutdown_choice_returns_none(self):
        now = datetime(2026, 12, 20, 21, 0)
        self.assertIsNone(shutdown_at_from_type("不关机", now))
        self.assertIsNone(shutdown_at_from_type("未知选项", now))


class ResolveShutdownAtTests(unittest.TestCase):
    def _config(self, **overrides):
        config = Config()
        for key, value in overrides.items():
            setattr(config, key, value)
        return config

    def test_custom_time_takes_priority_over_other_branches(self):
        now = datetime(2026, 12, 20, 21, 0)
        config = self._config(shutdown_instance_today=False,
                              shutdown_instance_after_hours=8,
                              shutdown_instance_custom_time="22:30")
        self.assertEqual(resolve_shutdown_at(config, now), datetime(2026, 12, 20, 22, 30))

    def test_after_hours_branch(self):
        now = datetime(2026, 12, 20, 21, 0)
        config = self._config(shutdown_instance_today=False, shutdown_instance_after_hours=8)
        self.assertEqual(resolve_shutdown_at(config, now), now + timedelta(hours=8))

    def test_today_branch(self):
        now = datetime(2026, 12, 20, 21, 0)
        config = self._config()
        self.assertEqual(resolve_shutdown_at(config, now), end_of_day(now))

    def test_no_shutdown_config_returns_none(self):
        now = datetime(2026, 12, 20, 21, 0)
        config = self._config(shutdown_instance_today=False)
        self.assertIsNone(resolve_shutdown_at(config, now))


if __name__ == "__main__":
    unittest.main()
