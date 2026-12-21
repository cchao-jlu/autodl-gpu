# Scheduled Resume + Configurable Shutdown Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 蹲守开机支持每天定时触发；定时关机选项（含自定义 HH:MM）在蹲守创建页与蹲守开机页都可配置并在成功后真正生效。

**Architecture:** 把已终审的 `HuntingScheduler` 泛化为双槽位（hunt/resume 两个独立排期共用排期/取消/恢复/状态骨架）；开机轮次复用 `ResumeAttempt` 状态机 + `update_instance_shutdown` API；关机时刻解析统一到共享函数 `shutdown_at_from_type()`，蹲守创建（wait.py）与开机两处共用。

**Tech Stack:** Python 3.11（conda env `autodl-hunter`），Gradio 4.19.2，stdlib threading/unittest（无新依赖）。

**Spec:** `docs/superpowers/specs/2026-12-20-scheduled-resume-design.md`（含 builder check 4 项裁决）

## Global Constraints

- 不新增第三方运行时依赖；新测试用 `unittest`；命令 `conda run -n autodl-hunter python -m unittest discover -s tests -v`
- 线程安全：调度器所有共享状态读写经 `self._lock`
- 现有 102 项测试必须保持全绿（手动开机路径 233 行测试是不回归门卫）
- 付费操作互斥：定时开机轮与手动开机监控**双向**互斥；与手动蹲守/套餐经 `running.state`/`package_is_active` 互斥
- 开机成功后关机设置失败：显式记录"请到官网手动设置"，轮次仍按成功结束
- `AuthorizeFailed` 与 `TransientReadError` 永不被跳过逻辑吞掉（与上一功能的护栏语义一致）
- 仓库 git 身份：`Karl <45032600@qq.com>`；分支 `feature/scheduled-hunting` 上继续（本功能依赖其调度器）
- 自定义关机时刻语义：今天该时刻已过 → 顺延明天；非法输入回退"今晚 23:59"并警告；`不关机` → 不调 API

## Review Focus

1. 创建页选"自定义"但 wait.py 不认 → 落到不关机（反目标）→ Task 2 测试：custom 分支调用 `update_instance_shutdown` 且时刻正确
2. 自定义时刻跨天语义 → Task 2 测试：now=23:00 设 22:30 → 明天 22:30；now=21:00 → 今天 22:30
3. 手动监控与定时轮双向互斥 → Task 4 测试（两个方向）+ Task 5 UI 拒绝
4. 开机成功但关机 API 失败无提示 → Task 4 测试：update_instance_shutdown 抛错时记录"手动设置"提示且轮次成功
5. 实例已运行 → 完全不碰（不重开机、不改现有关机设置）→ Task 4 测试：power_on 与 update_instance_shutdown 均未被调

---

### Task 1: Config 字段 + 双槽调度器重构（纯结构，不改行为）

**Files:**
- Modify: `gpuhunter/data_object.py`（Config 新增 8 字段）
- Modify: `gpuhunter/hunting_scheduler.py`（泛化为双槽位）
- Test: `tests/test_hunting_scheduler.py`（追加）；现有调度器测试**必须不改动断言**通过

**Interfaces:**
- Produces（后续任务依赖，签名精确）:
  - Config 新字段：`resume_schedule_enabled=False`、`resume_schedule_time="07:00"`、`resume_instance_uuid=""`、`resume_interval_seconds=30`、`resume_shutdown_type="今晚 23:59"`、`resume_shutdown_custom=""`、`resume_max_wait_minutes=120`、`shutdown_instance_custom_time=""`
  - `HuntingScheduler` 公开 API 保持不变：`snapshot()/schedule/cancel_plan/restore/stop_run`（现有调用方 app.py 不需改）。内部把单例状态改为 `{slot: ...}` 字典结构：`self._slots = {"hunt": Slot(), "resume": Slot()}`，Slot 含 `enabled/time/plan_active/round_active/status/logs/_stop/thread`。`snapshot()` 返回 hunt 槽现状四元组**保持向后兼容**；新增 `resume_snapshot()` 返回 resume 槽四元组。
  - 新增公开方法（Task 4 实现 `_run_resume_round`，本任务占位 `NotImplementedError`）：`schedule_resume(time_text)`、`cancel_resume_plan()`；`restore()` 扩为恢复两个槽（hunt 用现有字段、resume 用 resume_* 字段）；stale `running.state` 清理仍只做一次。

- [ ] **Step 1: 写失败测试**（追加 `SchedulerDualSlotTests`）：Config 8 字段默认值与 JSON 往返；`resume_snapshot()` 空闲态 `(False, False, "...", "")`；`schedule_resume("08:30")` 写 `resume_schedule_enabled=True/resume_schedule_time` 且 `resume_snapshot()[0]` True；`cancel_resume_plan()` 落盘 False 且 `resume_snapshot()[0]` False（同步清标志——沿用上一个功能的 cancel 同步语义）；restore 恢复 resume 槽（enabled 时 armed、disabled 时不动）；**现有全部 20+9 项调度器测试不改一行全绿**（结构重构的回归门卫）
- [ ] **Step 2: Red 验证**：`conda run -n autodl-hunter python -m unittest tests.test_hunting_scheduler -v` → 新类 FAIL（AttributeError）、现有类 OK
- [ ] **Step 3: 实现双槽重构 + 8 字段**；`_run_round` 改名 `_run_hunt_round`（内部引用同步改），Slot 参数化 `_run(slot)`（held-target 循环逻辑逐行保留——两个墙钟回归测试必须继续通过）
- [ ] **Step 4: Green 验证**：模块测试全过；全量 `discover` 102+新增 全绿
- [ ] **Step 5: Commit** `git commit -m "Generalize scheduler to dual plan slots with resume config fields"`

### Task 2: 共享关机时刻解析 + wait.py 接入

**Files:**
- Create: `gpuhunter/utils/shutdown.py`
- Modify: `gpuhunter/commands/wait.py`、`gpuhunter/data_object.py`（无新字段，Task 1 已加 `shutdown_instance_custom_time`）
- Test: `tests/test_shutdown_calc.py`（新建）

**Interfaces:**
- Produces:
  - `SHUTDOWN_CHOICES = ["今晚 23:59", "8 小时", "12 小时", "24 小时", "不关机", "自定义 HH:MM"]`
  - `shutdown_at_from_type(type_text: str, now: datetime, custom_text: str = "") -> datetime | None`：`今晚 23:59`→`end_of_day(now)`；`N 小时`→`now+timedelta(hours=N)`；`自定义 HH:MM`→custom_text 经 `TIME_PATTERN` 校验（非法回退 end_of_day 并 warning）→ 今天该时刻、已过则明天；`不关机`/其他→None
  - `TIME_PATTERN` 从 `hunting_scheduler.py` 移到 `gpuhunter/utils/shutdown.py` 并由 hunting_scheduler re-export（避免循环导入；现有 import 不破）
  - `wait.py` 创建流程改用：`shutdown_at = shutdown_at_from_type(config.shutdown_instance_choice, now, config.shutdown_instance_custom_time)`——注意：wait.py 现有逻辑读 `shutdown_instance_today/after_hours` 两个布尔/整数。本任务在 `hunting_start`（app.py）侧新增把 Radio 选择（含自定义文本框值）解析写入 `shutdown_instance_today/after_hours/custom_time` 三字段的兼容映射：`"今晚 23:59"`→today=True；`"N 小时"`→after_hours=N；`"自定义 HH:MM"`→custom_time=文本。`wait.py` 的 shutdown_at 计算改为：custom_time 非空→`shutdown_at_from_type("自定义 HH:MM", now, custom_time)`；否则沿用现有两分支（用 `shutdown_at_from_type` 的枚举分支），行为对现有配置完全等价。
- [ ] **Step 1: 失败测试**：`shutdown_at_from_type` 六分支 + 跨天（now=23:00 设 22:30→明天 22:30；now=21:00→今天 22:30）+ 非法回退；wait.py 接线测试：custom_time="22:30" 时 `update_instance_shutdown` 收到正确 datetime（复用 `tests/test_wait_shutdown.py` 的 mock 模式）
- [ ] **Step 2: Red** → **Step 3: 实现**（新模块纯函数 + wait.py 改造 + TIME_PATTERN 迁移）→ **Step 4: Green + 全量回归**（102+ 已有全绿——wait.py 行为对旧配置等价是本任务的关键回归点）
- [ ] **Step 5: Commit** `git commit -m "Add shared shutdown time resolution and wire wait command custom shutdown"`

### Task 3: 蹲守创建页 UI：自定义关机

**Files:**
- Modify: `app.py`
- Test: 既有 `tests/test_web_auth.py` 模式（app 导入门卫）；本任务以全量回归 + import 冒烟为验收，无新单测（UI 接线由 Task 2 的解析函数单测 + Task 6 手动冒烟覆盖）

**Interfaces:**
- Consumes: Task 2 `SHUTDOWN_CHOICES`、`TIME_PATTERN`
- Produces（Task 6 冒烟引用）：`gr_shutdown_time_type` choices 扩为 `SHUTDOWN_CHOICES`；新组件 `gr_shutdown_custom_time = gr.Textbox(value="22:30", label="自定义关机时刻 (HH:MM)", visible=False)`（仅选"自定义"时显示）；`load_config` 回显 `config.shutdown_instance_custom_time`
- [ ] **Step 1: UI 组件 + 联动**：choices 扩枚举；Radio change → 自定义框显隐；hunting_start 签名加 `shutdown_custom_time` 参数（click inputs 同步加）；解析分支写 `config.shutdown_instance_custom_time`（自定义时）或清空；load_config 回显
- [ ] **Step 2: 验证**：全量回归 + `python -c "import app"` 冒烟（conda run）
- [ ] **Step 3: Commit** `git commit -m "Add custom shutdown time to hunt UI"`

### Task 4: 开机轮次 `_run_resume_round` + 手动监控关机钩子 + 双向互斥

**Files:**
- Modify: `gpuhunter/hunting_scheduler.py`（实现 Task 1 占位）
- Modify: `gpuhunter/instance_resume.py`（`ResumeMonitor` 增加可选 shutdown 设置；start 增加反向互斥检查）
- Test: `tests/test_hunting_scheduler.py`（追加 `ResumeRoundTests`）、`tests/test_instance_resume.py`（追加关机钩子测试）

**Interfaces:**
- Consumes: Task 1 双槽结构、Task 2 `shutdown_at_from_type`
- Produces:
  - `_run_resume_round()`（同步，测试直调）：校验（web_token/resume_instance_uuid）→ 跳过记录；互斥：`running.state` 存在→跳过、`_package_is_active()`→跳过、**手动监控活跃（注入 `resume_monitor_is_active` 可调用，app.py 接 `resume_monitor.snapshot()[0]`）→跳过**；touch running.state；deadline=clock()+resume_max_wait_minutes*60；循环复用 `ResumeAttempt.step`（interval 用 `resume_interval_seconds`，confirm 节奏沿用其内部 5s）；`state=="done"` → `update_instance_shutdown(uuid, shutdown_at_from_type(resume_shutdown_type, now, resume_shutdown_custom))` → 失败（FailedError）记录"开机成功但定时关机设置失败，请到官网手动设置"（轮次仍成功）→ break；`AuthorizeFailed/FailedError` → 停轮计划保留；瞬时读错误 → 重试；deadline → 停轮；finally unlink
  - `ResumeMonitor.start(instance_uuid, interval_seconds, wait_minutes, confirmed=False, shutdown_type=None, shutdown_custom="", scheduled_round_active=None)`：新可选参——shutdown_type 传入则在 `_run` 的 done 分支设关机（走共享解析，失败仅记录）；`scheduled_round_active` 传入则在 start 时检查、活跃则 `raise ValueError("请先停止定时开机轮。")`（反向互斥）
  - 定时轮触发前检查手动监控：轮次里第 2 步实现（方向一）；ResumeMonitor.start 拒绝（方向二）
- [ ] **Step 1: 失败测试**（两类共约 9 个）：调度器侧——跳过运行中实例（power_on 与 update_instance_shutdown 均未调）、成功+关机设置被调且时刻正确、关机失败仍成功+记录提示、凭据失效停轮、deadline 停轮、手动监控活跃跳过；ResumeMonitor 侧——shutdown_type 设置关机成功、shutdown API 失败仅记录、scheduled_round_active 拒绝启动
- [ ] **Step 2: Red** → **Step 3: 实现**（`_run_resume_round` + Monitor 扩展；mock 模式沿用 `tests/test_instance_resume.py` 既有 `Mock(spec=AutodlClient)`）→ **Step 4: Green + 全量回归**（现有 233 行 resume 测试不改断言全绿是硬门卫）→ **Step 5: Commit** `git commit -m "Implement scheduled resume round with configurable shutdown and two-way mutex"`

### Task 5: 蹲守开机 UI：定时排期 + 关机选项

**Files:**
- Modify: `gpuhunter/resume_ui.py`、`app.py`（restore 注入 + load_config 回显）

**Interfaces:**
- Consumes: Task 4 全部
- Produces（Task 6 冒烟引用）：`启动方式 Radio[立刻开始|每天定时]`、`定时时间 Textbox("07:00")`、`定时关机 Radio(SHUTDOWN_CHOICES, 默认今晚 23:59)`、`自定义关机时刻 Textbox`、状态行 Markdown、`取消定时开机` Button；手动与定时模式**都显示**关机 Radio
- [ ] **Step 1: resume_ui 重构**：现有 start_monitor 扩展签名（shutdown_type/shutdown_custom/scheduled_round_active 经闭包注入）；新增 mode 联动、schedule/cancel 处理器（校验同手动 + TIME_PATTERN；保存后不立即监控）、状态行轮询并入现有 every=2
- [ ] **Step 2: app.py 接线**：`hunting_scheduler.resume_monitor_is_active = lambda: resume_monitor.snapshot()[0]`；`resume_monitor` 的 `scheduled_round_active = lambda: hunting_scheduler.resume_snapshot()[1]`；load_config 回显 resume_* 字段映射
- [ ] **Step 3: 验证**：全量回归 + import 冒烟
- [ ] **Step 4: Commit** `git commit -m "Add scheduled resume UI with configurable shutdown"`

### Task 6: 文档 + 手动冒烟准备

**Files:**
- Modify: `docs/DOCKER-UNRAID.md`（补定时开机段落）、`README.md`（功能列表一句）、`LOCAL-SETUP.md`（新字段说明一句）

- [ ] **Step 1: 三处文档更新**（定时开机循环、自定义关机语义、两页行为一致）
- [ ] **Step 2: 全量回归最后跑一次**（全部任务完成态）
- [ ] **Step 3: Commit** `git commit -m "Document scheduled resume and custom shutdown"`
- [ ] **Step 4: 通知操作者手动测试**（清单见下，控制器负责，不派子代理）

手动冒烟清单（操作者执行）：
1. 蹲守创建页：选"自定义 HH:MM"→ 出现输入框；填 22:30 保存（无凭据报错路径即可）→ 重启后回显
2. 蹲守开机页：选"每天定时"07:00 + 关机"今晚 23:59"→ 保存 → 状态行"已排期"；取消 → 重启不复活；再排期 → 重启恢复
3. 定时开机轮运行中：蹲守页"停止"能停掉它；开机页"停止监控"也能；手动"开始监控"被拒（提示先停止定时轮）
4. 真实触发一轮（可选，需有效凭据）：07:00 开机成功 → 实例定时关机已设
