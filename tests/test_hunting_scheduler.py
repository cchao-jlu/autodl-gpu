import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import requests

import gpuhunter.data_object as data_object
from gpuhunter.autodl_client import AutodlClient, FailedError
from gpuhunter.data_object import Config
from gpuhunter.hunting_scheduler import HuntingScheduler, _next_fire
from gpuhunter.utils.shutdown import shutdown_at_from_type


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
        # cancel_plan clears _plan_active synchronously under the lock: the first
        # assertion must hold regardless of worker-thread timing, and it must
        # still hold after the worker has finished shutting down.
        self.scheduler.schedule("07:55")
        self.scheduler.cancel_plan()
        self.assertFalse(Config().load().schedule_enabled)
        self.assertFalse(self.scheduler.snapshot()[0])
        self.scheduler._thread.join(timeout=2)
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

    def test_wait_overshoot_still_fires_same_day(self):
        # Regression (container smoke, 2026-12-20): a real Event.wait wakes a few
        # milliseconds PAST the HH:MM instant; the loop must still fire today
        # instead of recomputing the target and rolling it to tomorrow.
        fired = threading.Event()
        wait_args = []
        self.now[0] = datetime.now().replace(
            hour=7, minute=54, second=57, microsecond=0).timestamp()

        def wait_advance(seconds):
            # Every wake overshoots the requested timeout by 50ms of fake time,
            # mirroring a real Event.wait returning late.
            wait_args.append(seconds)
            stopped = self.scheduler._plan_stop.is_set()
            if not stopped and not fired.is_set():
                self.now[0] += seconds + 0.05
            return stopped

        with patch.object(self.scheduler, "_run_round", side_effect=lambda: fired.set()), \
                patch.object(self.scheduler._plan_stop, "wait", side_effect=wait_advance):
            self.scheduler.schedule("07:55")
            self.assertTrue(
                fired.wait(timeout=2),
                "round did not fire although the wait woke past the fire instant")
            self.scheduler.cancel_plan()
            self.scheduler._thread.join(timeout=2)
        self.assertFalse(self.scheduler._thread.is_alive())
        # The first wait must target the full remaining time (3s to 07:55), not a chunk cap.
        self.assertAlmostEqual(wait_args[0], 3.0, places=6)
        self.scheduler._hunt.assert_not_called()

    def test_fast_round_does_not_refire_same_day(self):
        # A round finishing within the fired minute must not immediately re-fire:
        # after firing, the next target is tomorrow even if the clock barely moved.
        fired_count = []
        first_round_done = threading.Event()
        self.now[0] = datetime.now().replace(
            hour=7, minute=54, second=57, microsecond=0).timestamp()

        def round_once():
            fired_count.append(1)
            first_round_done.set()
            # A sub-second round: the clock deliberately does not advance here.

        def wait_advance(seconds):
            # Time advances only while approaching the fire instant; after the
            # mock round the fake clock freezes, so any refire must come from a
            # zero-remaining busy loop, not from waiting a real day.
            if self.scheduler._plan_stop.is_set() or first_round_done.is_set():
                return self.scheduler._plan_stop.is_set()
            self.now[0] += seconds
            return False

        with patch.object(self.scheduler, "_run_round", side_effect=round_once), \
                patch.object(self.scheduler._plan_stop, "wait", side_effect=wait_advance):
            self.scheduler.schedule("07:55")
            self.assertTrue(first_round_done.wait(timeout=2))
            # Give a refiring implementation time to re-enter the round.
            import time as time_module
            time_module.sleep(0.2)
            self.scheduler.cancel_plan()
            self.scheduler._thread.join(timeout=2)
        self.assertEqual(fired_count, [1], "round re-fired the same day")
        self.scheduler._hunt.assert_not_called()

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


class RoundExecutionTests(unittest.TestCase):
    # Round tests call _run_round synchronously (the ResumeMonitor._run precedent):
    # hunt is an injected Mock, DATA_DIR/state_dir point at a tempdir, the fake clock
    # only moves when a test advances it.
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
        self.running_file = Path(self.tempdir, "running.state")

    def cleanup_scheduler(self):
        self.scheduler.cancel_plan()
        if self.scheduler._thread is not None:
            self.scheduler._thread.join(timeout=2)

    def write_valid_config(self, **overrides):
        fields = dict(
            web_token="test-web-token", gpu_type_names=["RTX 4090"], region_names=["华北区"],
            instance_num=1, image_category="base", base_image_uuid="test-base-uuid",
            shared_image_keyword="", private_image_uuid="",
            max_hunt_hours=6, retry_interval_seconds=30,
        )
        fields.update(overrides)
        config = Config()
        for key, value in fields.items():
            setattr(config, key, value)
        config.save()

    def test_round_success(self):
        # hunt is called exactly once with allow_host_shutdown=False; running.state
        # exists during the round and is gone afterwards; round_active returns False.
        self.write_valid_config()
        rounds = []
        def hunt(allow_host_shutdown):
            rounds.append((allow_host_shutdown, self.running_file.exists(), self.scheduler.snapshot()[1]))
            return True
        self.scheduler._hunt.side_effect = hunt
        self.scheduler._run_round()
        self.assertEqual(rounds, [(False, True, True)])
        self.assertFalse(self.running_file.exists())
        self.assertFalse(self.scheduler.snapshot()[1])

    def test_round_skips_when_running_state_exists(self):
        # A manual run holds running.state: skip without touching the file or hunting.
        self.write_valid_config()
        self.running_file.touch()
        self.scheduler._run_round()
        self.scheduler._hunt.assert_not_called()
        # Message must not attribute the holder to a manual hunt: the holder can
        # equally be the scheduled resume round (final-review Fix 2).
        self.assertIn("已有蹲守轮或定时开机轮正在运行，跳过本轮", self.scheduler.snapshot()[2])
        self.assertTrue(self.running_file.exists())

    def test_round_skips_when_package_active(self):
        # Package rush-buy owns the paid-operation mutex: skip the round entirely.
        self.write_valid_config()
        self.scheduler._package_is_active = lambda: True
        self.scheduler._run_round()
        self.scheduler._hunt.assert_not_called()
        self.assertIn("套餐抢购", self.scheduler.snapshot()[2])
        self.assertFalse(self.running_file.exists())

    def test_round_skips_on_missing_config(self):
        # Every required field is enforced per image_category before any hunt call.
        cases = [
            (dict(web_token=""), "网页登录凭据"),
            (dict(gpu_type_names=[]), "显卡型号"),
            (dict(region_names=[]), "地区"),
            (dict(instance_num=0), "主机数量"),
            (dict(instance_num=21), "主机数量"),
            (dict(image_category=""), "启动镜像"),
            (dict(image_category="base", base_image_uuid=""), "请选择镜像"),
            (dict(image_category="shared", shared_image_keyword=""), "请选择镜像"),
            (dict(image_category="private", private_image_uuid=""), "请选择镜像"),
        ]
        for overrides, expected in cases:
            with self.subTest(**overrides):
                self.write_valid_config(**overrides)
                self.scheduler._hunt.reset_mock()
                self.scheduler._run_round()
                self.scheduler._hunt.assert_not_called()
                self.assertIn(expected, self.scheduler.snapshot()[2])
                self.assertFalse(self.running_file.exists())

    def test_round_retries_on_request_exception(self):
        # A network blip must not kill the round: retry after retry_interval_seconds.
        # The round paces on a local event (created via the _new_event factory),
        # not on _plan_stop, so cancelling the plan cannot collapse the interval.
        self.write_valid_config()
        waits = []
        pace = Mock()
        pace.wait.side_effect = lambda seconds: waits.append(seconds) or False
        self.scheduler._hunt.side_effect = [requests.ConnectionError("网络中断"), True]
        with patch("gpuhunter.hunting_scheduler._new_event", return_value=pace, create=True):
            self.scheduler._run_round()
        self.assertEqual(self.scheduler._hunt.call_count, 2)
        self.scheduler._hunt.assert_called_with(allow_host_shutdown=False)
        self.assertEqual(waits, [30])

    def test_round_stops_on_failed_error(self):
        # A permanent API error (e.g. balance) must end the round, keep the plan,
        # surface the reason, and clear running.state.
        self.write_valid_config()
        self.scheduler._hunt.side_effect = FailedError("余额不足")
        self.scheduler._run_round()
        self.scheduler._hunt.assert_called_once_with(allow_host_shutdown=False)
        self.assertIn("余额不足", self.scheduler.snapshot()[2])
        self.assertFalse(self.running_file.exists())

    def test_round_stops_at_deadline(self):
        # Each hunt call burns more than max_hunt_hours of fake clock: the loop must
        # end after the first attempt without ever waiting.
        self.write_valid_config(max_hunt_hours=1)
        def burn_deadline_and_lose(allow_host_shutdown):
            self.now[0] += 4000  # > 1 * 3600
            return False
        self.scheduler._hunt.side_effect = burn_deadline_and_lose
        pace = Mock()
        with patch("gpuhunter.hunting_scheduler._new_event", return_value=pace, create=True):
            self.scheduler._run_round()
        self.assertEqual(self.scheduler._hunt.call_count, 1)
        pace.wait.assert_not_called()
        self.assertIn("最长", self.scheduler.snapshot()[2])
        self.assertFalse(self.running_file.exists())

    def test_stop_run_ends_round(self):
        # stop_run() unlinks running.state; the round exits at its next checkpoint
        # instead of hunting again. The loop must reach that checkpoint via the
        # local pace event (never waiting on _plan_stop).
        self.write_valid_config()

        def unlink_state_and_lose(allow_host_shutdown):
            self.running_file.unlink()  # simulates stop_run() from the UI thread
            return False

        self.scheduler._hunt.side_effect = unlink_state_and_lose
        self.scheduler._run_round()
        self.scheduler._hunt.assert_called_once()
        self.assertFalse(self.running_file.exists())

    def test_cancel_during_round_lets_round_finish(self):
        # Real worker thread, unpatched _run_round: cancel_plan() mid-round must not
        # interrupt the hunt; the round finishes and the plan reports inactive.
        self.write_valid_config()
        entered = threading.Event()
        release = threading.Event()
        def blocking_hunt(allow_host_shutdown):
            entered.set()
            release.wait(timeout=5)
            return True
        self.scheduler._hunt.side_effect = blocking_hunt
        # Fire time equals the fake now (08:00:00), so the worker enters _run_round
        # on its first loop pass without any wait.
        self.scheduler.schedule("08:00")
        thread = self.scheduler._thread
        self.assertTrue(entered.wait(timeout=2), "round did not start")
        self.scheduler.cancel_plan()
        self.assertTrue(thread.is_alive(), "cancel must not interrupt a running round")
        release.set()
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive())
        self.assertFalse(self.scheduler.snapshot()[0])

    def test_cancel_during_losing_round_keeps_retry_pacing(self):
        # Regression (final review Issue 1): cancel_plan() sets _plan_stop, which
        # _run_round used to sleep on for pacing. Once set, every wait returned
        # True immediately, collapsing the retry interval into a zero-delay
        # API-hammering loop. The round must pace on a local event that cancel
        # never touches, and cancel must not end a live losing round early.
        self.write_valid_config()
        hunt_calls = []
        entered = threading.Event()
        first_hunt_done = threading.Event()

        def losing_hunt(allow_host_shutdown):
            hunt_calls.append(allow_host_shutdown)
            if len(hunt_calls) == 1:
                entered.set()
                first_hunt_done.wait(timeout=5)
                return False
            # Second attempt: simulate stop_run() from the UI thread so the round
            # exits at its next checkpoint instead of looping to the deadline.
            self.running_file.unlink(missing_ok=True)
            return False

        self.scheduler._hunt.side_effect = losing_hunt
        pace_waits = []
        release_pace = threading.Event()

        def pace_wait(seconds):
            pace_waits.append(seconds)
            release_pace.wait(timeout=5)
            return False

        pace = Mock()
        pace.wait.side_effect = pace_wait
        with patch("gpuhunter.hunting_scheduler._new_event",
                   return_value=pace, create=True):
            # Fire time equals the fake now (08:00:00), so the worker enters
            # _run_round on its first loop pass without any wait.
            self.scheduler.schedule("08:00")
            thread = self.scheduler._thread
            self.assertTrue(entered.wait(timeout=2), "round did not start")
            self.scheduler.cancel_plan()
            self.assertTrue(thread.is_alive(), "cancel must not interrupt a live round")
            self.assertTrue(self.scheduler.snapshot()[1], "round must still be active after cancel")
            first_hunt_done.set()
            # The next pacing wait must target the full retry interval on the
            # local pace event, not a plan-stop event cancel already set.
            import time as time_module
            wait_deadline = time_module.monotonic() + 2
            while not pace_waits and time_module.monotonic() < wait_deadline:
                time_module.sleep(0.01)
            self.assertEqual(pace_waits, [30],
                             "round must pace on the retry interval after cancel")
            release_pace.set()
            thread.join(timeout=2)
        self.assertFalse(thread.is_alive(), "round must end at the stop_run checkpoint")
        self.assertEqual(hunt_calls, [False, False])
        self.scheduler._hunt.assert_called_with(allow_host_shutdown=False)


class SchedulerDualSlotTests(unittest.TestCase):
    # Scheduled-resume Task 1: the scheduler generalizes to two plan slots ("hunt"
    # keeps the reviewed single-slot behavior; "resume" is new, round stubbed).
    # These tests pin the new resume-slot API and the eight resume Config fields;
    # the untouched classes above remain the regression gate for hunt behavior.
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
        self.scheduler.cancel_resume_plan()
        for slot_thread in (self.scheduler._thread, self.scheduler._slots["resume"].thread):
            if slot_thread is not None:
                slot_thread.join(timeout=2)

    def write_config(self, **fields):
        config = Config()
        for key, value in fields.items():
            setattr(config, key, value)
        config.save()

    def test_resume_config_fields_defaults_and_roundtrip(self):
        # The eight new resume/shutdown fields carry usable defaults and survive a JSON roundtrip.
        self.assertFalse(Config().resume_schedule_enabled)
        self.assertEqual(Config().resume_schedule_time, "07:00")
        self.assertEqual(Config().resume_instance_uuid, "")
        self.assertEqual(Config().resume_interval_seconds, 30)
        self.assertEqual(Config().resume_shutdown_type, "今晚 23:59")
        self.assertEqual(Config().resume_shutdown_custom, "")
        self.assertEqual(Config().resume_max_wait_minutes, 120)
        self.assertEqual(Config().shutdown_instance_custom_time, "")
        config = Config()
        config.resume_schedule_enabled = True
        config.resume_schedule_time = "09:15"
        config.resume_instance_uuid = "u-123"
        config.resume_interval_seconds = 45
        config.resume_shutdown_type = "自定义"
        config.resume_shutdown_custom = "22:30"
        config.resume_max_wait_minutes = 60
        config.shutdown_instance_custom_time = "22:30"
        config.save()
        reloaded = Config().load()
        self.assertTrue(reloaded.resume_schedule_enabled)
        self.assertEqual(reloaded.resume_schedule_time, "09:15")
        self.assertEqual(reloaded.resume_instance_uuid, "u-123")
        self.assertEqual(reloaded.resume_interval_seconds, 45)
        self.assertEqual(reloaded.resume_shutdown_type, "自定义")
        self.assertEqual(reloaded.resume_shutdown_custom, "22:30")
        self.assertEqual(reloaded.resume_max_wait_minutes, 60)
        self.assertEqual(reloaded.shutdown_instance_custom_time, "22:30")

    def test_resume_snapshot_idle(self):
        # Fresh scheduler: resume slot idle, hunt slot untouched.
        self.assertEqual(self.scheduler.resume_snapshot(), (False, False, "尚未启用定时开机。", ""))
        self.assertEqual(self.scheduler.snapshot(), (False, False, "尚未启用定时蹲守。", ""))

    def test_schedule_resume_validates_time(self):
        # Same TIME_PATTERN gate as the hunt schedule; Config untouched, no worker started.
        for bad in ("7:55", "25:00", "07:5", "abc", "", "24:00"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.scheduler.schedule_resume(bad)
        self.assertFalse(Config().load().resume_schedule_enabled)
        self.assertIsNone(self.scheduler._slots["resume"].thread)
        self.assertFalse(self.scheduler.resume_snapshot()[0])

    def test_schedule_resume_persists_and_arms(self):
        # schedule_resume("08:30") persists the resume fields and arms only the resume slot;
        # the hunt slot and its config fields stay untouched.
        self.scheduler.schedule_resume("08:30")
        stored = Config().load()
        self.assertTrue(stored.resume_schedule_enabled)
        self.assertEqual(stored.resume_schedule_time, "08:30")
        self.assertFalse(stored.schedule_enabled)
        snapshot = self.scheduler.resume_snapshot()
        self.assertTrue(snapshot[0])
        self.assertIn("08:30", snapshot[2])
        self.assertFalse(self.scheduler.snapshot()[0])

    def test_cancel_resume_plan_persists_and_sync_clears(self):
        # Same cancel semantics as the hunt slot: the flag clears synchronously under
        # the lock, before the worker thread has necessarily finished shutting down.
        self.scheduler.schedule_resume("08:30")
        thread = self.scheduler._slots["resume"].thread
        self.assertTrue(self.scheduler.resume_snapshot()[0])
        self.scheduler.cancel_resume_plan()
        self.assertFalse(Config().load().resume_schedule_enabled)
        self.assertFalse(self.scheduler.resume_snapshot()[0])
        thread.join(timeout=2)
        self.assertFalse(self.scheduler.resume_snapshot()[0])

    def test_restore_arms_resume_slot_only_when_enabled(self):
        # Enabled resume config re-arms the resume slot; disabled leaves it alone.
        # The hunt slot is independent: it stays unarmed when only resume is enabled.
        self.write_config(resume_schedule_enabled=True, resume_schedule_time="07:55")
        self.scheduler.restore()
        snapshot = self.scheduler.resume_snapshot()
        self.assertTrue(snapshot[0])
        self.assertIn("07:55", snapshot[2])
        self.assertFalse(self.scheduler.snapshot()[0])
        self.scheduler.cancel_resume_plan()
        self.write_config(resume_schedule_enabled=False, resume_schedule_time="07:55")
        self.scheduler.restore()
        self.assertFalse(self.scheduler.resume_snapshot()[0])
        self.assertFalse(Config().load().resume_schedule_enabled)


def resume_instance(**changes):
    # Minimal Autodl instance payload accepted by ResumeAttempt.step (mirrors
    # the instance() helper in tests.test_instance_resume).
    return dict({
        "uuid": "test-original-instance", "machine_id": "test-original-host", "machine_alias": "测试机",
        "status": "shutdown", "charge_type": "payg", "req_gpu_amount": 1, "gpu_idle_num": 0,
        "start_mode": "gpu", "disk_health_status": "normal",
    }, **changes)


class ResumeRoundTests(unittest.TestCase):
    # Scheduled-resume Task 4: _run_resume_round runs synchronously like the hunt
    # round (RoundExecutionTests); the resume client is injected via the
    # resume_client_factory constructor kwarg.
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
        self.client = Mock(spec=AutodlClient)
        self.scheduler = HuntingScheduler(
            clock=lambda: self.now[0], state_dir=self.tempdir, hunt=Mock(),
            resume_client_factory=lambda: self.client,
        )
        self.addCleanup(self.cleanup_scheduler)
        self.running_file = Path(self.tempdir, "running.state")

    def cleanup_scheduler(self):
        self.scheduler.cancel_plan()
        self.scheduler.cancel_resume_plan()
        for slot_thread in (self.scheduler._thread, self.scheduler._slots["resume"].thread):
            if slot_thread is not None:
                slot_thread.join(timeout=2)

    def write_resume_config(self, **overrides):
        fields = dict(
            web_token="test-web-token", resume_instance_uuid="test-original-instance",
            resume_interval_seconds=30, resume_shutdown_type="今晚 23:59",
            resume_shutdown_custom="", resume_max_wait_minutes=120,
        )
        fields.update(overrides)
        config = Config()
        for key, value in fields.items():
            setattr(config, key, value)
        config.save()

    def test_resume_round_skips_when_running_state_exists(self):
        # Direction 1 of the mutex: a manual hunt holds running.state; the resume
        # round must skip without any API traffic and leave the file untouched.
        self.write_resume_config()
        self.running_file.touch()
        self.scheduler._run_resume_round()
        self.client.get_instance.assert_not_called()
        self.client.power_on_instance.assert_not_called()
        self.client.update_instance_shutdown.assert_not_called()
        self.assertIn("已有蹲守轮正在运行", self.scheduler.resume_snapshot()[2])
        self.assertTrue(self.running_file.exists())

    def test_resume_round_success_sets_instance_shutdown(self):
        # step() reports the instance already running: the round succeeds and books
        # the configured shutdown, then clears running.state and round_active.
        self.write_resume_config()
        self.client.get_instance.return_value = resume_instance(status="running")
        self.scheduler._run_resume_round()
        expected = shutdown_at_from_type("今晚 23:59", datetime.now(), "")
        self.client.update_instance_shutdown.assert_called_once_with(
            "test-original-instance", expected)
        self.assertIn("已设置实例定时关机", self.scheduler.resume_snapshot()[2])
        self.assertFalse(self.running_file.exists())
        self.assertFalse(self.scheduler.resume_snapshot()[1])

    def test_resume_round_reports_shutdown_api_failure_but_succeeds(self):
        # A failed shutdown booking must not fail the round: the power-on already
        # succeeded; the user is pointed at the web console instead.
        self.write_resume_config()
        self.client.get_instance.return_value = resume_instance(status="running")
        self.client.update_instance_shutdown.side_effect = FailedError("关机设置失败")
        self.scheduler._run_resume_round()
        self.assertIn("定时关机设置失败", self.scheduler.resume_snapshot()[2])
        self.assertFalse(self.running_file.exists())
        self.assertFalse(self.scheduler.resume_snapshot()[1])

    def test_resume_round_survives_shutdown_booking_network_error(self):
        # A network error during the booking call (raw requests.RequestException,
        # not FailedError) must not escape the round and kill the daily plan
        # thread: the round still succeeds, records the console pointer, clears
        # running.state, and leaves the plan armed.
        self.write_resume_config()
        self.client.get_instance.return_value = resume_instance(status="running")
        self.client.update_instance_shutdown.side_effect = requests.ConnectionError("网络断开")
        self.scheduler._run_resume_round()
        self.assertIn("开机成功", self.scheduler.resume_snapshot()[2])
        self.assertIn("请到官网手动设置", self.scheduler.resume_snapshot()[2])
        self.assertFalse(self.running_file.exists())
        self.assertFalse(self.scheduler.resume_snapshot()[1])

    def test_resume_round_skips_on_missing_config(self):
        # Web token and target instance are both required before any API traffic.
        for overrides, expected in (
            (dict(web_token=""), "网页登录凭据"),
            (dict(resume_instance_uuid=""), "要开机的实例"),
        ):
            with self.subTest(**overrides):
                self.write_resume_config(**overrides)
                self.client.reset_mock()
                self.scheduler._run_resume_round()
                self.client.get_instance.assert_not_called()
                self.assertIn("跳过本轮开机", self.scheduler.resume_snapshot()[2])
                self.assertIn(expected, self.scheduler.resume_snapshot()[2])
                self.assertFalse(self.running_file.exists())

    def test_resume_round_skips_when_manual_monitor_active(self):
        # Direction 1 again: a manual ResumeMonitor owns the instance; skip.
        self.write_resume_config()
        self.scheduler._resume_monitor_is_active = lambda: True
        self.scheduler._run_resume_round()
        self.client.get_instance.assert_not_called()
        self.assertIn("手动开机监控正在运行", self.scheduler.resume_snapshot()[2])
        self.assertFalse(self.running_file.exists())

    def test_resume_round_stops_at_deadline(self):
        # One scan that pushes the fake clock past resume_max_wait_minutes must end
        # the round at the deadline checkpoint without ever pacing a wait.
        self.write_resume_config()

        def read(_):
            self.now[0] += 121 * 60
            return resume_instance()

        self.client.get_instance.side_effect = read
        pace = Mock()
        with patch("gpuhunter.hunting_scheduler._new_event", return_value=pace, create=True):
            self.scheduler._run_resume_round()
        self.client.power_on_instance.assert_not_called()
        pace.wait.assert_not_called()
        self.assertIn("已达到最长等待", self.scheduler.resume_snapshot()[2])
        self.assertFalse(self.running_file.exists())

    def test_stop_run_ends_resume_round(self):
        # stop_run() unlinks running.state; the resume round exits at its next
        # checkpoint instead of scanning again, mirroring the hunt round
        # (RoundExecutionTests.test_stop_run_ends_round).
        self.write_resume_config()

        def unlink_state_and_read(_):
            self.running_file.unlink(missing_ok=True)  # simulates stop_run() from the UI thread
            # Push the fake clock past the deadline so a run without the
            # mid-loop checkpoint still terminates (at the deadline) quickly.
            self.now[0] += 121 * 60
            return resume_instance()

        self.client.get_instance.side_effect = unlink_state_and_read
        pace = Mock()
        with patch("gpuhunter.hunting_scheduler._new_event", return_value=pace, create=True):
            self.scheduler._run_resume_round()
        self.client.get_instance.assert_called_once()
        self.client.power_on_instance.assert_not_called()
        self.assertIn("已被停止", self.scheduler.resume_snapshot()[2])
        self.assertFalse(self.running_file.exists())


if __name__ == "__main__":
    unittest.main()
