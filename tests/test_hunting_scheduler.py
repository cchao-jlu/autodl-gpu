import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from datetime import time as dt_time
from pathlib import Path
from unittest.mock import Mock, patch

import gpuhunter.data_object as data_object
from gpuhunter.data_object import Config
from gpuhunter.hunting_scheduler import HuntingScheduler, _next_fire


class ConfigScheduleFieldsTests(unittest.TestCase):
    def test_defaults_and_roundtrip(self):
        self.assertFalse(Config().schedule_enabled)
        self.assertEqual(Config().schedule_time, "07:55")
        self.assertEqual(Config().max_hunt_hours, 6)
        with tempfile.TemporaryDirectory() as temp:
            with patch.object(data_object, "DATA_DIR", temp):
                config = Config()
                config.schedule_enabled = True
                config.schedule_time = "09:30"
                config.max_hunt_hours = 12
                config.save()
                reloaded = Config().load()
        self.assertTrue(reloaded.schedule_enabled)
        self.assertEqual(reloaded.schedule_time, "09:30")
        self.assertEqual(reloaded.max_hunt_hours, 12)


class ScheduleLifecycleTests(unittest.TestCase):
    # setUp: tempdir + patch DATA_DIR (data_object) and scheduler logger to it;
    # scheduler built with fake clock / explicit state_dir / Mock hunt.
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.tempdir = self.temp.name
        data_patcher = patch.object(data_object, "DATA_DIR", self.tempdir)
        data_patcher.start()
        self.addCleanup(data_patcher.stop)
        logger_patcher = patch("gpuhunter.hunting_scheduler.logger")
        logger_patcher.start()
        self.addCleanup(logger_patcher.stop)
        self.now = [datetime.now().replace(hour=8, minute=0, second=0, microsecond=0).timestamp()]
        self.scheduler = HuntingScheduler(
            clock=lambda: self.now[0], state_dir=self.tempdir, hunt=Mock(),
        )
        self.addCleanup(self.cleanup_scheduler)

    def cleanup_scheduler(self):
        self.scheduler.cancel_plan()
        if self.scheduler._thread is not None:
            self.scheduler._thread.join(timeout=2)

    def write_config(self, **fields):
        config = Config()
        for key, value in fields.items():
            setattr(config, key, value)
        config.save()

    def test_schedule_rejects_invalid_time(self):
        # "7:55" "25:00" "07:5" "abc" -> ValueError; Config untouched; no thread started.
        for bad in ("7:55", "25:00", "07:5", "abc", "07:55 ", "", "24:00"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.scheduler.schedule(bad)
        self.assertFalse(Config().load().schedule_enabled)
        self.assertIsNone(self.scheduler._thread)
        self.assertFalse(self.scheduler.snapshot()[0])

    def test_schedule_persists_config_fields(self):
        # schedule("07:55") persists enabled flag + time; snapshot reports the plan active.
        self.scheduler.schedule("07:55")
        stored = Config().load()
        self.assertTrue(stored.schedule_enabled)
        self.assertEqual(stored.schedule_time, "07:55")
        snapshot = self.scheduler.snapshot()
        self.assertTrue(snapshot[0])
        self.assertIn("07:55", snapshot[2])

    def test_reschedule_replaces_plan(self):
        # schedule("07:55") then schedule("08:30"): Config shows 08:30, old thread exits.
        self.scheduler.schedule("07:55")
        first_thread = self.scheduler._thread
        self.assertTrue(first_thread.is_alive())
        self.scheduler.schedule("08:30")
        self.assertEqual(Config().load().schedule_time, "08:30")
        self.assertIsNot(self.scheduler._thread, first_thread)
        first_thread.join(timeout=2)
        self.assertFalse(first_thread.is_alive())
        self.assertTrue(self.scheduler.snapshot()[0])

    def test_cancel_plan_persists_disabled(self):
        # schedule then cancel_plan: Config disabled, snapshot plan_active False.
        self.scheduler.schedule("07:55")
        self.scheduler.cancel_plan()
        self.assertFalse(Config().load().schedule_enabled)
        self.assertFalse(self.scheduler.snapshot()[0])

    def test_cancel_exits_wait_promptly(self):
        # Fake clock frozen (never fires); cancel must interrupt the wait so the
        # thread joins well within the timeout instead of sleeping to the fire time.
        with patch.object(self.scheduler._plan_stop, "wait", wraps=self.scheduler._plan_stop.wait):
            self.scheduler.schedule("07:55")
            self.assertTrue(self.scheduler._thread.is_alive())
            self.scheduler.cancel_plan()
            self.scheduler._thread.join(timeout=2)
        self.assertFalse(self.scheduler._thread.is_alive())

    def test_next_fire_rolls_to_tomorrow(self):
        # 08:00 + "07:55" -> tomorrow 07:55; 07:00 + "07:55" -> today 07:55.
        now_0800 = datetime.now().replace(hour=8, minute=0, second=0, microsecond=0)
        now_0700 = now_0800.replace(hour=7)
        expected_tomorrow = (now_0800 + timedelta(days=1)).replace(hour=7, minute=55)
        expected_today = now_0700.replace(hour=7, minute=55)
        self.assertEqual(_next_fire(now_0800.timestamp(), "07:55"), expected_tomorrow.timestamp())
        self.assertEqual(_next_fire(now_0700.timestamp(), "07:55"), expected_today.timestamp())

    def test_waiting_thread_fires_at_time(self):
        # The patched _plan_stop.wait advances the fake clock across the fire point
        # and returns False (not stopped) so the loop continues and _run_round fires.
        fired = threading.Event()
        def wait_advance(seconds):
            # Advance past the fire point and report "not stopped" so the loop fires;
            # honor a real stop once cancel_plan sets the event.
            stopped = self.scheduler._plan_stop.is_set()
            if not stopped and not fired.is_set():
                self.now[0] += seconds
            return stopped
        with patch.object(self.scheduler, "_run_round", side_effect=lambda: fired.set()), \
                patch.object(self.scheduler._plan_stop, "wait", side_effect=wait_advance) as wait:
            self.scheduler.schedule("07:55")
            self.assertTrue(fired.wait(timeout=2), "_run_round was not invoked at fire time")
            self.assertGreater(wait.call_count, 0)
            # A real round takes time; move the clock past the fired minute (next fire = tomorrow)
            # so cancel is not swallowed by an immediate refire.
            self.now[0] += 120
            self.scheduler.cancel_plan()
            self.scheduler._thread.join(timeout=2)
        self.assertFalse(self.scheduler._thread.is_alive())
        self.scheduler._hunt.assert_not_called()  # round execution lands in Task 5, not the lifecycle

    def test_restore_clears_stale_running_state(self):
        # A leftover running.state from a previous process must be removed on restore.
        stale = Path(self.tempdir, "running.state")
        stale.touch()
        self.scheduler.restore()
        self.assertFalse(stale.exists())

    def test_restore_arms_enabled_plan(self):
        # Persisted enabled plan is re-armed; status mentions the configured time.
        self.write_config(schedule_enabled=True, schedule_time="07:55")
        self.scheduler.restore()
        snapshot = self.scheduler.snapshot()
        self.assertTrue(snapshot[0])
        self.assertIn("07:55", snapshot[2])

    def test_restore_respects_cancelled(self):
        # A cancelled plan (enabled=False) must not resurrect on restart.
        self.write_config(schedule_enabled=False, schedule_time="07:55")
        self.scheduler.restore()
        self.assertFalse(self.scheduler.snapshot()[0])
        self.assertFalse(Config().load().schedule_enabled)


if __name__ == "__main__":
    unittest.main()
