"""Daily scheduled hunting plan lifecycle and round execution.

The plan lifecycle (schedule, cancel_plan, persist, restore, stop_run) mirrors
ResumeMonitor's Lock/Event/daemon-thread skeleton. The daemon worker (`_run`)
waits until the configured HH:MM fires each day, then runs one synchronous
round via the slot's round function. The round touches running.state to
mutually exclude manual hunts, retries transient network errors, and stops on
hard failures while keeping the daily plan alive.

Scheduled-resume Task 1: the scheduler is generalized to two independent plan
slots sharing the same lifecycle skeleton. The "hunt" slot preserves the
reviewed single-slot behavior byte-for-byte at the public API level
(snapshot/schedule/cancel_plan/restore/stop_run and the private attributes the
tests bind to: _plan_stop, _thread, _run_round); the "resume" slot adds
schedule_resume/cancel_resume_plan/resume_snapshot with its round function
stubbed for Task 4.
"""

import os
import re
import threading
import time
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path

import requests

from gpuhunter.autodl_client import FailedError, get_default_client
from gpuhunter.commands.wait import try_to_create_instances
from gpuhunter.data_object import Config
from gpuhunter.instance_resume import ResumeAttempt
from gpuhunter.utils.shutdown import TIME_PATTERN, shutdown_at_from_type  # TIME_PATTERN re-exported (moved here from this module, Task 2)
from main import DATA_DIR, logger

HUNT_SLOT = "hunt"
RESUME_SLOT = "resume"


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


class _Slot:
    """One plan slot's private state; all reads/writes happen under HuntingScheduler._lock."""

    def __init__(self, idle_status):
        self.stop = threading.Event()
        self.plan_active = False
        self.round_active = False
        self.status = idle_status
        self.logs = deque(maxlen=200)
        self.thread = None


class HuntingScheduler:
    """Two independent daily plans (hunt/resume) per Hunter process; all state reads/writes under self._lock."""

    def __init__(self, clock=None, sleep_chunk=30.0, state_dir=None, hunt=None, package_is_active=None,
                 resume_client_factory=None, resume_monitor_is_active=None):
        self._clock = clock or time.time
        self._sleep_chunk = sleep_chunk
        self._state_dir = state_dir if state_dir is not None else DATA_DIR
        self._hunt = hunt or try_to_create_instances
        self._package_is_active = package_is_active
        # Scheduled-resume Task 4: resume-round client injection and the manual-monitor
        # side of the two-way mutex (None disables the check, e.g. in older tests).
        self._resume_client_factory = resume_client_factory
        self._resume_monitor_is_active = resume_monitor_is_active
        self._lock = threading.Lock()
        self._slots = {
            HUNT_SLOT: _Slot("尚未启用定时蹲守。"),
            RESUME_SLOT: _Slot("尚未启用定时开机。"),
        }

    # Backward-compatible private bindings: the reviewed tests (and cleanup
    # helpers) patch and join the hunt slot's worker through these names.
    @property
    def _plan_stop(self):
        return self._slots[HUNT_SLOT].stop

    @property
    def _thread(self):
        return self._slots[HUNT_SLOT].thread

    def snapshot(self):
        with self._lock:
            hunt = self._slots[HUNT_SLOT]
            return hunt.plan_active, hunt.round_active, hunt.status, "\n".join(hunt.logs)

    def resume_snapshot(self):
        with self._lock:
            resume = self._slots[RESUME_SLOT]
            return resume.plan_active, resume.round_active, resume.status, "\n".join(resume.logs)

    def _record_on(self, slot_name, message):
        slot = self._slots[slot_name]
        with self._lock:
            slot.status = message
            slot.logs.append(f"[{datetime.now():%H:%M:%S}] {message}")
        logger.info("[定时开机] %s" if slot_name == RESUME_SLOT else "[定时蹲守] %s", message)

    def _record(self, message):
        self._record_on(HUNT_SLOT, message)

    def schedule(self, time_text):
        if not isinstance(time_text, str) or not re.fullmatch(TIME_PATTERN, time_text):
            raise ValueError("定时时间格式须为 HH:MM，例如 07:55。")
        with self._lock:
            thread = self._slots[HUNT_SLOT].thread
            if thread is not None and thread.is_alive():
                # An old worker is waiting or mid-round; ask it to stop and join it below.
                self._slots[HUNT_SLOT].stop.set()
            else:
                thread = None
        if thread is not None:
            thread.join(timeout=2)
        self._persist_hunt(True, time_text)
        self._record(f"已设定每日 {time_text} 开始蹲守。")
        # Historical _run_round binding: instance-level test patches of that name
        # keep intercepting the hunt worker (class alias -> _run_hunt_round).
        self._start_worker(HUNT_SLOT, self._run_round, time_text)

    def cancel_plan(self):
        self._persist_hunt(False, None)
        self._record("已取消定时蹲守计划。")
        with self._lock:
            # Clear the flag synchronously instead of racing the worker's finally:
            # snapshot() right after cancel_plan() must deterministically report
            # the plan inactive (same guarantee the UI status poll relies on).
            self._slots[HUNT_SLOT].plan_active = False
            self._slots[HUNT_SLOT].stop.set()

    def schedule_resume(self, time_text):
        if not isinstance(time_text, str) or not re.fullmatch(TIME_PATTERN, time_text):
            raise ValueError("定时时间格式须为 HH:MM，例如 07:55。")
        with self._lock:
            thread = self._slots[RESUME_SLOT].thread
            if thread is not None and thread.is_alive():
                # An old worker is waiting or mid-round; ask it to stop and join it below.
                self._slots[RESUME_SLOT].stop.set()
            else:
                thread = None
        if thread is not None:
            thread.join(timeout=2)
        self._persist_resume(True, time_text)
        self._record_on(RESUME_SLOT, f"已设定每日 {time_text} 自动开机。")
        self._start_worker(RESUME_SLOT, self._run_resume_round, time_text)

    def cancel_resume_plan(self):
        self._persist_resume(False, None)
        self._record_on(RESUME_SLOT, "已取消定时开机计划。")
        with self._lock:
            # Same synchronous-clear guarantee as cancel_plan: resume_snapshot()
            # right after cancel_resume_plan() must deterministically report the
            # plan inactive.
            self._slots[RESUME_SLOT].plan_active = False
            self._slots[RESUME_SLOT].stop.set()

    def restore(self):
        # Threads cannot survive a process restart; any leftover state file is stale.
        running_file = os.path.join(self._state_dir, "running.state")
        if os.path.exists(running_file):
            os.unlink(running_file)
        config = Config().load()
        self._restore_slot(HUNT_SLOT, config.schedule_enabled, config.schedule_time)
        self._restore_slot(RESUME_SLOT, config.resume_schedule_enabled, config.resume_schedule_time)

    def _restore_slot(self, slot_name, enabled, time_text):
        if not enabled:
            self._record_on(slot_name, "定时蹲守未启用。" if slot_name == HUNT_SLOT else "定时开机未启用。")
            return
        if not isinstance(time_text, str) or not re.fullmatch(TIME_PATTERN, time_text):
            self._record_on(
                slot_name,
                f"已跳过无效的定时时间 {time_text!r}，请在设置中重新开启。")
            return
        hour, minute = (int(part) for part in time_text.split(":"))
        today_fire = datetime.fromtimestamp(self._clock()).replace(
            hour=hour, minute=minute, second=0, microsecond=0)
        if today_fire.timestamp() < self._clock():
            self._record_on(slot_name, f"已错过今天 {time_text} 的开机，下次明天 {time_text}。"
                            if slot_name == RESUME_SLOT else f"已错过今天 {time_text} 的蹲守，下次明天 {time_text}。")
        else:
            self._record_on(slot_name, f"已恢复定时开机计划，下次今天 {time_text}。"
                            if slot_name == RESUME_SLOT else f"已恢复定时蹲守计划，下次今天 {time_text}。")
        if slot_name == HUNT_SLOT:
            self._persist_hunt(True, time_text)
            self._start_worker(HUNT_SLOT, self._run_round, time_text)
        else:
            self._persist_resume(True, time_text)
            self._start_worker(RESUME_SLOT, self._run_resume_round, time_text)

    def _persist_hunt(self, enabled, time_text):
        config = Config().load()
        config.schedule_enabled = enabled
        if time_text is not None:
            config.schedule_time = time_text
        config.save()

    def _persist_resume(self, enabled, time_text):
        config = Config().load()
        config.resume_schedule_enabled = enabled
        if time_text is not None:
            config.resume_schedule_time = time_text
        config.save()

    def _start_worker(self, slot_name, round_fn, time_text):
        slot = self._slots[slot_name]
        with self._lock:
            if slot.thread is not None and slot.thread.is_alive():
                # The stale worker ignored the join timeout; give the new plan its own event.
                slot.stop = threading.Event()
            else:
                # Reuse the event so callers holding a reference see the same handle.
                slot.stop.clear()
            slot.plan_active = True
            slot.thread = threading.Thread(target=self._run, args=(slot_name, round_fn, time_text), daemon=True)
            try:
                slot.thread.start()
            except Exception:
                slot.plan_active = False
                raise

    def _run(self, slot_name, round_fn, time_text):
        stop = self._slots[slot_name].stop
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
                    round_fn()
                    # One round per day: base the next target on the fire instant
                    # (+1s grace past HH:MM:00), not on the post-round clock.
                    target = _next_fire(target + 1, time_text)
                    continue
                if stop.wait(min(remaining, self._sleep_chunk)):
                    return
            if stop is self._slots[slot_name].stop:
                self._record_on(slot_name, "定时开机已停止。" if slot_name == RESUME_SLOT else "定时蹲守已停止。")
        except Exception as error:
            self._record_on(slot_name,
                            f"定时开机线程异常退出：{error}" if slot_name == RESUME_SLOT
                            else f"定时蹲守线程异常退出：{error}")
        finally:
            with self._lock:
                # A replaced worker must not clear the replacement plan's active flag.
                if stop is self._slots[slot_name].stop:
                    self._slots[slot_name].plan_active = False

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

    def _run_hunt_round(self):
        # Renamed from _run_round (scheduled-resume Task 1 dual-slot refactor).
        # Synchronous single round; runs on the worker thread in production and is
        # called directly by tests. cancel_plan must NOT interrupt a live round:
        # this method never checks self._plan_stop.
        config = Config().load()
        reason = self._missing_config_reason(config)
        if reason:
            self._record(f"配置不完整，跳过本轮蹲守：{reason}")
            return
        running_file = os.path.join(self._state_dir, "running.state")
        if self._package_is_active is not None and self._package_is_active():
            self._record("套餐抢购正在运行，跳过本轮蹲守。")
            return
        # Atomic claim: "x" fails when the other round (or a manual hunt) created
        # the file between our checks and the create, so two rounds firing in the
        # same instant can never both pass an exists-check and run concurrently.
        try:
            open(running_file, "x").close()
        except FileExistsError:
            self._record("已有蹲守轮或定时开机轮正在运行，跳过本轮。")
            return
        with self._lock:
            self._slots[HUNT_SLOT].round_active = True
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
                self._slots[HUNT_SLOT].round_active = False
            # stop_run() races on this file; unlink(missing_ok=True) keeps both sides safe.
            Path(running_file).unlink(missing_ok=True)

    # Kept as an alias so instance-level patches of the historical name keep
    # routing into the hunt round during the dual-slot refactor window.
    _run_round = _run_hunt_round

    def _missing_resume_config_reason(self, config):
        # A scheduled resume round must skip (not guess) when either required
        # field is missing; the target instance is chosen once in settings.
        if not config.web_token:
            return "缺少网页登录凭据，请先在设置中填写并验证。"
        if not config.resume_instance_uuid:
            return "未指定要开机的实例，请在设置中选择后重试。"
        return None

    def _run_resume_round(self):
        # Scheduled-resume Task 4: synchronous single round driving the
        # ResumeAttempt state machine against the configured instance, then
        # booking the configured instance shutdown on success. Same mutual
        # exclusion and pacing rules as the hunt round: running.state is the
        # manual-hunt mutex, the local pace event is never touched by
        # cancel_resume_plan, and hard failures end the round but keep the plan.
        config = Config().load()
        reason = self._missing_resume_config_reason(config)
        if reason:
            self._record_on(RESUME_SLOT, f"配置不完整，跳过本轮开机：{reason}")
            return
        running_file = os.path.join(self._state_dir, "running.state")
        if self._package_is_active is not None and self._package_is_active():
            self._record_on(RESUME_SLOT, "套餐抢购正在运行，跳过本轮开机。")
            return
        if self._resume_monitor_is_active is not None and self._resume_monitor_is_active():
            self._record_on(RESUME_SLOT, "手动开机监控正在运行，跳过本轮开机。")
            return
        # Atomic claim: "x" fails when the other round (or a manual hunt) created
        # the file between our checks and the create, so two rounds firing in the
        # same instant can never both pass an exists-check and run concurrently.
        try:
            open(running_file, "x").close()
        except FileExistsError:
            self._record_on(RESUME_SLOT, "已有蹲守轮正在运行，跳过本轮开机。")
            return
        with self._lock:
            self._slots[RESUME_SLOT].round_active = True
        pace = _new_event()
        try:
            client = self._resume_client_factory() if self._resume_client_factory else get_default_client()
            deadline = self._clock() + config.resume_max_wait_minutes * 60
            attempt = ResumeAttempt(config.resume_instance_uuid)
            while True:
                try:
                    state, message = attempt.step(client)
                except requests.RequestException as error:
                    # Transient network trouble: retry until the deadline caps us.
                    self._record_on(RESUME_SLOT, f"网络异常，稍后重试：{error}")
                except FailedError as error:
                    self._record_on(RESUME_SLOT, f"开机失败，已停止本轮（计划保留）：{error}")
                    break
                except Exception as error:
                    self._record_on(RESUME_SLOT, f"开机出现意外错误，已停止本轮：{error}")
                    break
                else:
                    self._record_on(RESUME_SLOT, message)
                    if state == "done":
                        self._book_resume_shutdown(client, config)
                        break
                    if state == "stopped":
                        break
                # stop_run() unlinks running.state; the round then exits at this
                # checkpoint on its next pass (same semantics as the hunt round).
                if not os.path.exists(running_file):
                    self._record_on(RESUME_SLOT, "开机蹲守已被停止，本轮结束。")
                    break
                remaining = deadline - self._clock()
                if remaining <= 0:
                    self._record_on(RESUME_SLOT,
                                    f"已达到最长等待 {config.resume_max_wait_minutes} 分钟，本轮结束。")
                    break
                pace.wait(min(config.resume_interval_seconds, remaining))
        finally:
            with self._lock:
                self._slots[RESUME_SLOT].round_active = False
            # stop_run() races on this file; unlink(missing_ok=True) keeps both sides safe.
            Path(running_file).unlink(missing_ok=True)

    def _book_resume_shutdown(self, client, config):
        # Best-effort shutdown booking: the power-on already succeeded, so a
        # failed shutdown call must not fail the round — point at the web console.
        shutdown_at = shutdown_at_from_type(config.resume_shutdown_type, datetime.now(), config.resume_shutdown_custom)
        if shutdown_at is None:
            return
        try:
            client.update_instance_shutdown(config.resume_instance_uuid, shutdown_at)
        except (FailedError, requests.RequestException):
            self._record_on(RESUME_SLOT, "开机成功，但定时关机设置失败，请到官网手动设置。")
        else:
            self._record_on(RESUME_SLOT, f"已设置实例定时关机：{shutdown_at:%Y-%m-%d %H:%M}")

    def stop_run(self):
        # Idempotent: the running round exits at its next file/deadline checkpoint.
        # unlink(missing_ok=True) avoids a TOCTOU race with the round's finally block.
        running_file = os.path.join(self._state_dir, "running.state")
        Path(running_file).unlink(missing_ok=True)

hunting_scheduler = HuntingScheduler()
