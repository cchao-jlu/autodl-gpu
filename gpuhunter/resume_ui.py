"""Gradio controls for resuming an existing, stopped instance.

Scheduled-resume Task 5: adds the 启动方式 (now/daily) mode switch, the daily
schedule save/cancel handlers backed by HuntingScheduler's resume slot, and the
shutdown choice (SHUTDOWN_CHOICES incl. custom HH:MM) applied by whichever
path powers the instance on (manual monitor or scheduled round).
"""

import math
import re

import gradio as gr
from requests import RequestException

from gpuhunter.autodl_client import FailedError, get_default_client
from gpuhunter.data_object import Config
from gpuhunter.hunting_scheduler import hunting_scheduler
from gpuhunter.instance_resume import ResumeMonitor, instance_label
from gpuhunter.utils.shutdown import CUSTOM_CHOICE, SHUTDOWN_CHOICES, TIME_PATTERN

resume_monitor = ResumeMonitor()


def stopped_instance_choices():
    client = get_default_client()
    return [
        (instance_label(instance), instance["uuid"])
        for instance in client.list_instance("shutdown")
        if instance.get("status") == "shutdown" and instance.get("charge_type") == "payg"
        and isinstance(instance.get("req_gpu_amount"), int) and instance["req_gpu_amount"] > 0
    ]


def build_resume_tab(demo, is_token_ready):
    with gr.Tab("🔄 蹲守开机", visible=False) as resume_tab:
        gr.Markdown(
            "### 等待原主机空闲，自动开机\n"
            "选择一个已关机的普通按量实例，等待原主机有足够的空闲 GPU 后，自动开机并确认运行状态。"
            "保留原实例及磁盘数据。开机后按原实例计费规则收费；请在官网核对价格和定时关机设置。\n\n"
            "关闭网页后监控会继续，本机和 Hunter 服务需要保持运行；电脑休眠时无法扫描。"
            "本次任务完成后停止监控，服务重启后需手动重新开始。"
        )
        with gr.Row():
            instance = gr.Dropdown(label="已关机实例", choices=[], scale=8)
            refresh = gr.Button("刷新实例列表", scale=2)
        notice = gr.Markdown("点击“刷新实例列表”，选择需要开机的原实例。")
        mode = gr.Radio(
            choices=[("立刻开始", "now"), ("每天定时", "daily")],
            value="now",
            show_label=False,
            info="每天定时会在设定时间自动尝试开机，计划保留次日继续；保存定时计划不会立即开始监控。"
        )
        schedule_time = gr.Textbox(value="07:00", label="定时时间 (HH:MM)", visible=False)
        with gr.Row():
            interval = gr.Slider(10, 600, value=30, step=1, label="扫描间隔（秒）")
            duration = gr.Number(value=120, minimum=1, maximum=1440, precision=0, label="最长等待（分钟）")
        consent = gr.Checkbox(value=False, label="我确认自动开机后会产生实例运行费用")
        shutdown_type = gr.Radio(
            show_label=False,
            choices=SHUTDOWN_CHOICES,
            value="今晚 23:59",
            info="开机成功后自动设置实例定时关机，防止忘记关闭后产生费用；立刻开始与每天定时两种方式都生效。")
        shutdown_custom = gr.Textbox(
            value="22:30",
            label="自定义关机时刻 (HH:MM)",
            visible=False,
            scale=1)
        with gr.Row():
            start = gr.Button("🔄 开始监控并自动开机", variant="primary")
            stop = gr.Button("停止监控", variant="stop", interactive=False)
        schedule_status = gr.Markdown(visible=False)
        schedule_cancel = gr.Button("取消定时开机", size="sm", visible=False)
        error = gr.Markdown(visible=False, elem_classes=["error-message"])
        status = gr.Textbox(label="监控状态", value="尚未开始监控。", interactive=False)
        logs = gr.Textbox(label="开机监控日志", lines=8, interactive=False, autoscroll=True)

        def refresh_instances(ready):
            if not ready:
                return gr.Dropdown(choices=[], value=None), "请先验证网页登录凭据。", False
            try:
                choices = stopped_instance_choices()
                note = (f"找到 {len(choices)} 个已关机的普通按量实例，请按实例 ID 选择。" if choices
                        else "当前没有可监控的已关机普通按量实例。")
                return gr.Dropdown(choices=choices, value=None), note, False
            except FailedError as exc:
                return gr.Dropdown(choices=[], value=None), str(exc), False
            except RequestException:
                return gr.Dropdown(choices=[], value=None), "无法读取实例列表，请检查网络后刷新。", False

        def monitor_status():
            # Unified poll: manual monitor snapshot + resume-slot plan snapshot.
            active, message, content = resume_monitor.snapshot()
            plan_active, round_active, schedule_message, _logs = hunting_scheduler.resume_snapshot()
            occupied = active or round_active
            if round_active:
                schedule_markdown = gr.Markdown(visible=True, value=f"定时开机轮运行中：{schedule_message}")
            elif plan_active:
                schedule_markdown = gr.Markdown(visible=True, value=schedule_message)
            else:
                schedule_markdown = gr.Markdown(visible=False)
            return [message, content,
                    gr.Button(interactive=not occupied),
                    gr.Button(interactive=occupied),
                    gr.Dropdown(interactive=not occupied),
                    gr.Slider(interactive=not occupied),
                    gr.Number(interactive=not occupied),
                    gr.Button(interactive=not occupied),
                    gr.Checkbox(interactive=not occupied),
                    schedule_markdown,
                    # Cancel is only for a waiting plan; a live round is stopped
                    # via 停止监控 (stop_run) so cancel cannot race the round.
                    gr.Button(visible=plan_active and not round_active)]

        def update_mode(mode_choice):
            daily = mode_choice == "daily"
            return [gr.Textbox(visible=daily),
                    gr.Button(value="🗓 保存定时开机计划" if daily else "🔄 开始监控并自动开机")]

        def update_shutdown_visibility(shutdown_type_text):
            return gr.Textbox(visible=shutdown_type_text == CUSTOM_CHOICE)

        def save_schedule(uuid, seconds, minutes, confirmed, schedule_time_text,
                          shutdown_type_text, shutdown_custom_text):
            # Daily mode: validate like the manual path, persist the resume_* config
            # fields, and arm the scheduler plan — do NOT start monitoring now.
            error_messages = []
            if not isinstance(uuid, str) or not uuid:
                error_messages.append("请先刷新并选择一个已关机实例。")
            if confirmed is not True:
                error_messages.append("请确认自动开机后会产生实例运行费用。")
            try:
                interval = float(seconds)
                wait_minutes = float(minutes)
                if not (math.isfinite(interval) and 10 <= interval <= 600
                        and math.isfinite(wait_minutes) and 1 <= wait_minutes <= 1440):
                    raise ValueError
            except (TypeError, ValueError):
                error_messages.append("扫描间隔须为 10–600 秒，最长等待须为 1–1440 分钟。")
            schedule_time_text = (schedule_time_text or "").strip()
            if not re.fullmatch(TIME_PATTERN, schedule_time_text):
                error_messages.append("定时时间格式应为 HH:MM")
            if shutdown_type_text == CUSTOM_CHOICE \
                    and not re.fullmatch(TIME_PATTERN, (shutdown_custom_text or "").strip()):
                error_messages.append("自定义关机时刻格式应为 HH:MM")
            if hunting_scheduler.resume_snapshot()[1]:
                error_messages.append("请先停止正在运行的定时开机轮")
            if error_messages:
                return [gr.Markdown(visible=True, value="\n".join(f"- {m}" for m in error_messages)),
                        *monitor_status()]
            config = Config().load()
            config.resume_instance_uuid = uuid
            config.resume_interval_seconds = int(interval)
            config.resume_max_wait_minutes = int(wait_minutes)
            config.resume_shutdown_type = shutdown_type_text
            config.resume_shutdown_custom = (shutdown_custom_text or "").strip() \
                if shutdown_type_text == CUSTOM_CHOICE else ""
            config.save()
            # schedule_resume persists resume_schedule_enabled/time itself and
            # replaces any waiting plan (old worker stopped + joined inside).
            hunting_scheduler.schedule_resume(schedule_time_text)
            return [gr.Markdown(value="", visible=False), *monitor_status()]

        def start_monitor(uuid, seconds, minutes, confirmed, mode_choice,
                          schedule_time_text, shutdown_type_text, shutdown_custom_text):
            if mode_choice == "daily":
                return save_schedule(uuid, seconds, minutes, confirmed, schedule_time_text,
                                     shutdown_type_text, shutdown_custom_text)
            try:
                resume_monitor.start(uuid, seconds, minutes, confirmed,
                                     shutdown_type=shutdown_type_text,
                                     shutdown_custom=(shutdown_custom_text or "").strip(),
                                     # Direction 2 of the two-way mutex with the
                                     # scheduled resume round, checked in start().
                                     scheduled_round_active=lambda: hunting_scheduler.resume_snapshot()[1])
            except ValueError as exc:
                return [gr.Markdown(value=str(exc), visible=True), *monitor_status()]
            return [gr.Markdown(value="", visible=False), *monitor_status()]

        def stop_monitor():
            if hunting_scheduler.resume_snapshot()[1]:
                # A live scheduled round: unlink running.state; the round exits
                # at its next checkpoint (never sets slot.stop mid-round).
                hunting_scheduler.stop_run()
            else:
                resume_monitor.stop()
            return monitor_status()

        def cancel_schedule():
            hunting_scheduler.cancel_resume_plan()
            return monitor_status()

        def load_schedule_config():
            # One-shot echo of the persisted resume_* fields into the tab
            # (app.py's load_config cannot reach these locally-built components).
            config = Config().load()
            daily = bool(config.resume_schedule_enabled)
            shutdown_type_text = config.resume_shutdown_type \
                if config.resume_shutdown_type in SHUTDOWN_CHOICES else "今晚 23:59"
            return [
                gr.Radio(value="daily" if daily else "now"),
                gr.Textbox(value=config.resume_schedule_time or "07:00", visible=daily),
                gr.Radio(value=shutdown_type_text),
                gr.Textbox(value=config.resume_shutdown_custom or "22:30",
                           visible=shutdown_type_text == CUSTOM_CHOICE),
                gr.Button(value="🗓 保存定时开机计划" if daily else "🔄 开始监控并自动开机"),
            ]

        outputs = [status, logs, start, stop, instance, interval, duration, refresh, consent,
                   schedule_status, schedule_cancel]
        refresh.click(refresh_instances, [is_token_ready], [instance, notice, consent])
        is_token_ready.change(refresh_instances, [is_token_ready], [instance, notice, consent])
        instance.change(lambda: False, None, [consent], queue=False)
        mode.change(update_mode, [mode], [schedule_time, start], queue=False)
        shutdown_type.change(update_shutdown_visibility, [shutdown_type], [shutdown_custom], queue=False)
        start.click(start_monitor, [instance, interval, duration, consent, mode, schedule_time,
                                    shutdown_type, shutdown_custom],
                    [error, *outputs], queue=False)
        stop.click(stop_monitor, None, outputs, queue=False)
        schedule_cancel.click(cancel_schedule, None, outputs, queue=False)
        demo.load(load_schedule_config, None,
                  [mode, schedule_time, shutdown_type, shutdown_custom, start], show_progress="hidden")
        demo.load(monitor_status, None, outputs, every=2, show_progress="hidden")
    return resume_tab
