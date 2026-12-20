"""Daily scheduled hunting plan lifecycle: schedule, cancel, persist, restore, wait-until-fire.

The plan lifecycle mirrors ResumeMonitor's Lock/Event/daemon-thread skeleton. The
hunting round itself (`_run_round`) is implemented in a later task; today it is a
placeholder so the fire loop is testable end to end.
"""

import os
import re
import threading
import time
from collections import deque
from datetime import datetime, timedelta

from gpuhunter.commands.wait import try_to_create_instances
from gpuhunter.data_object import Config
from main import DATA_DIR, logger

TIME_PATTERN = r"^([01]\d|2[0-3]):([0-5]\d)$"


def _next_fire(now, time_text):
    """Next local timestamp matching today's HH:MM; rolls to tomorrow once the minute has passed."""
    hour, minute = (int(part) for part in time_text.split(":"))
    candidate = datetime.fromtimestamp(now).replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate.timestamp() < now:
        candidate += timedelta(days=1)
    return candidate.timestamp()


class HuntingScheduler:
    """One shared, cancellable daily plan per Hunter process; all state reads/writes under self._lock."""

    def __init__(self, clock=None, sleep_chunk=30.0, state_dir=None, hunt=None, package_is_active=None):
        self._clock = clock or time.time
        self._sleep_chunk = sleep_chunk
        self._state_dir = state_dir if state_dir is not None else DATA_DIR
        self._hunt = hunt or try_to_create_instances
        self._package_is_active = package_is_active
        self._lock = threading.Lock()
        self._plan_stop = threading.Event()
        self._plan_active = False
        self._round_active = False
        self._thread = None
        self._status = "尚未启用定时蹲守。"
        self._logs = deque(maxlen=200)

    def snapshot(self):
        with self._lock:
            return self._plan_active, self._round_active, self._status, "\n".join(self._logs)

    def _record(self, message):
        with self._lock:
            self._status = message
            self._logs.append(f"[{datetime.now():%H:%M:%S}] {message}")
        logger.info("[定时蹲守] %s", message)

    def schedule(self, time_text):
        if not isinstance(time_text, str) or not re.fullmatch(TIME_PATTERN, time_text):
            raise ValueError("定时时间格式须为 HH:MM，例如 07:55。")
        with self._lock:
            thread = self._thread
            if thread is not None and thread.is_alive():
                # An old worker is waiting or mid-round; ask it to stop and join it below.
                self._plan_stop.set()
            else:
                thread = None
        if thread is not None:
            thread.join(timeout=2)
        self._persist(True, time_text)
        self._record(f"已设定每日 {time_text} 开始蹲守。")
        self._start_worker(time_text)

    def cancel_plan(self):
        self._persist(False, None)
        self._record("已取消定时蹲守计划。")
        with self._lock:
            self._plan_stop.set()

    def restore(self):
        # Threads cannot survive a process restart; any leftover state file is stale.
        running_file = os.path.join(self._state_dir, "running.state")
        if os.path.exists(running_file):
            os.unlink(running_file)
        config = Config().load()
        if not config.schedule_enabled:
            self._record("定时蹲守未启用。")
            return
        time_text = config.schedule_time
        if not isinstance(time_text, str) or not re.match(TIME_PATTERN, time_text):
            self._record(f"已跳过无效的定时时间 {time_text!r}，请在设置中重新开启。")
            return
        hour, minute = (int(part) for part in time_text.split(":"))
        today_fire = datetime.fromtimestamp(self._clock()).replace(
            hour=hour, minute=minute, second=0, microsecond=0)
        if today_fire.timestamp() < self._clock():
            self._record(f"已错过今天 {time_text} 的蹲守，下次明天 {time_text}。")
        else:
            self._record(f"已恢复定时蹲守计划，下次今天 {time_text}。")
        self._persist(True, time_text)
        self._start_worker(time_text)

    def _persist(self, enabled, time_text):
        config = Config().load()
        config.schedule_enabled = enabled
        if time_text is not None:
            config.schedule_time = time_text
        config.save()

    def _start_worker(self, time_text):
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                # The stale worker ignored the join timeout; give the new plan its own event.
                self._plan_stop = threading.Event()
            else:
                # Reuse the event so callers holding a reference see the same handle.
                self._plan_stop.clear()
            self._plan_active = True
            self._thread = threading.Thread(target=self._run, args=(time_text,), daemon=True)
            try:
                self._thread.start()
            except Exception:
                self._plan_active = False
                raise

    def _run(self, time_text):
        stop = self._plan_stop
        try:
            while not stop.is_set():
                remaining = _next_fire(self._clock(), time_text) - self._clock()
                if remaining <= 0:
                    self._run_round()
                    # Recompute: the just-fired minute is past, so the next fire is tomorrow.
                    continue
                if stop.wait(min(remaining, self._sleep_chunk)):
                    return
            if stop is self._plan_stop:
                self._record("定时蹲守已停止。")
        except Exception as error:
            self._record(f"定时蹲守线程异常退出：{error}")
        finally:
            with self._lock:
                # A replaced worker must not clear the replacement plan's active flag.
                if stop is self._plan_stop:
                    self._plan_active = False

    def _run_round(self):
        raise NotImplementedError


hunting_scheduler = HuntingScheduler()
