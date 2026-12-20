"""Daily scheduled hunting plan lifecycle and round execution.

The plan lifecycle (schedule, cancel_plan, persist, restore, stop_run) mirrors
ResumeMonitor's Lock/Event/daemon-thread skeleton. The daemon worker (`_run`)
waits until the configured HH:MM fires each day, then runs one synchronous
hunting round (`_run_round`) via try_to_create_instances. The round touches
running.state to mutually exclude manual hunts, caps itself at
config.max_hunt_hours, retries transient network errors, and stops on hard
failures while keeping the daily plan alive.
"""

import os
import re
import threading
import time
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path

import requests

from gpuhunter.autodl_client import FailedError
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


def _new_event():
    # Factory indirection so tests can patch the round's pacing event without
    # touching the worker's plan-stop event.
    return threading.Event()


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
            # Clear the flag synchronously instead of racing the worker's finally:
            # snapshot() right after cancel_plan() must deterministically report
            # the plan inactive (same guarantee the UI status poll relies on).
            self._plan_active = False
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
        if not isinstance(time_text, str) or not re.fullmatch(TIME_PATTERN, time_text):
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
            # Hold the fire target instead of recomputing it every wake-up: a real
            # Event.wait routinely returns milliseconds past the HH:MM instant, and
            # re-deriving the target from clock() then would roll it to tomorrow and
            # silently skip a full day. The target only advances after the round runs,
            # and always to the next HH:MM strictly after the fire instant, so a
            # sub-second round cannot re-fire the same day either.
            target = _next_fire(self._clock(), time_text)
            while not stop.is_set():
                remaining = target - self._clock()
                if remaining <= 0:
                    self._run_round()
                    # One round per day: base the next target on the fire instant
                    # (+1s grace past HH:MM:00), not on the post-round clock.
                    target = _next_fire(target + 1, time_text)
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

    def _missing_config_reason(self, config):
        # Mirrors the required fields enforced by app.py hunting_start; a scheduled
        # round must skip (not guess) when any of them is missing.
        if not config.web_token:
            return "缺少网页登录凭据，请先在设置中填写并验证。"
        if not config.gpu_type_names:
            return "未选择显卡型号，请在设置中配置后重试。"
        if not config.region_names:
            return "未选择地区，请在设置中配置后重试。"
        if not isinstance(config.instance_num, int) or not 1 <= config.instance_num <= 20:
            return "GPU 主机数量无效（须为 1-20），请在设置中修正。"
        if not config.image_category:
            return "未选择启动镜像，请在设置中配置后重试。"
        if config.image_category == "base" and not config.base_image_uuid \
                or config.image_category == "shared" and not config.shared_image_keyword \
                or config.image_category == "private" and not config.private_image_uuid:
            return "请选择镜像（当前镜像类别缺少对应的镜像字段）。"
        return None

    def _run_round(self):
        # Synchronous single round; runs on the worker thread in production and is
        # called directly by tests. cancel_plan must NOT interrupt a live round:
        # this method never checks self._plan_stop.
        config = Config().load()
        reason = self._missing_config_reason(config)
        if reason:
            self._record(f"配置不完整，跳过本轮蹲守：{reason}")
            return
        running_file = os.path.join(self._state_dir, "running.state")
        if os.path.exists(running_file):
            self._record("手动蹲守正在运行，跳过本轮。")
            return
        if self._package_is_active is not None and self._package_is_active():
            self._record("套餐抢购正在运行，跳过本轮蹲守。")
            return
        open(running_file, "a").close()
        with self._lock:
            self._round_active = True
        # Pace on a local event that cancel_plan never sets: sleeping on
        # self._plan_stop would return immediately once a cancel lands mid-round,
        # collapsing the retry interval into a zero-delay API-hammering loop.
        # cancel must not interrupt a live round — it also must not accelerate it.
        pace = _new_event()
        try:
            deadline = self._clock() + config.max_hunt_hours * 3600
            while True:
                try:
                    if self._hunt(allow_host_shutdown=False):
                        self._record("本轮蹲守成功创建实例。")
                        break
                except requests.RequestException as error:
                    # Transient network trouble: retry until the deadline caps us.
                    self._record(f"网络异常，稍后重试：{error}")
                except FailedError as error:
                    self._record(f"蹲守失败，已停止本轮（计划保留）：{error}")
                    break
                except Exception as error:
                    self._record(f"蹲守出现意外错误，已停止本轮：{error}")
                    break
                if not os.path.exists(running_file):
                    self._record("蹲守已被停止，本轮结束。")
                    break
                remaining = deadline - self._clock()
                if remaining <= 0:
                    self._record(f"已达到最长蹲守时间 {config.max_hunt_hours} 小时，本轮结束。")
                    break
                # stop_run() unlinks running.state; the round then exits at this
                # checkpoint on its next pass. pace.wait keeps the retry interval:
                # cancel_plan never sets it, so a mid-round cancel cannot shorten it.
                pace.wait(min(config.retry_interval_seconds, remaining))
        finally:
            with self._lock:
                self._round_active = False
            # stop_run() races on this file; unlink(missing_ok=True) keeps both sides safe.
            Path(running_file).unlink(missing_ok=True)

    def stop_run(self):
        # Idempotent: the running round exits at its next file/deadline checkpoint.
        # unlink(missing_ok=True) avoids a TOCTOU race with the round's finally block.
        running_file = os.path.join(self._state_dir, "running.state")
        Path(running_file).unlink(missing_ok=True)

hunting_scheduler = HuntingScheduler()
