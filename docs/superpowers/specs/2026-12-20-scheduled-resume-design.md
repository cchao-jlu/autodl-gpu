# 设计文档：蹲守开机定时排期 + 配置化定时关机

日期：2026-12-20
状态：已确认（需求方已确认每日循环语义、关机选项配置化、默认"今晚 23:59"）

## 目的与动机

NAS/Docker 无人值守场景下，用户需要"蹲守开机"（等待原主机空闲后自动开机已关机的按量实例）也支持每天定时触发，并在开机成功后为实例设置定时关机，形成"白天开机跑、深夜自动关"的每日循环。同时，手动"开始监控并自动开机"今天开机成功后什么都不设，容易忘关烧钱——定时关机选项对两个模式都开放。

## 目标

- 蹲守开机新增"立刻开始 / 每天定时 HH:MM"选择；定时计划持久化、可取消、重启恢复（与蹲守创建计划独立共存）。
- 定时关机选项配置化，枚举复用创建页：`今晚 23:59 / 8 小时 / 12 小时 / 24 小时 / 不关机 / 自定义 HH:MM`，默认 `今晚 23:59`；**手动开机和定时开机两个模式都显示**。选“自定义”时出现一个 `gr.Textbox("22:30")` 输入框（`TIME_PATTERN` 校验），关机时刻按当天/次日语义解释（见 §2）。
- 同样把**蹲守创建**（猎卡页）的定时关机选项扩为含“自定义 HH:MM”（与开机页同构：枚举 + 自定义输入框 + 共享解析函数），保持两页行为一致——需求方明确要求“蹲守和蹲守开机两个都可以设置”。
- 开机确认成功（`ResumeAttempt` 达到 done 且实例 status=running）后，按所选关机选项调用 `update_instance_shutdown`（`/api/v1/instance/timed/shutdown`，API 件现成）。
- 每日循环语义：到点时实例已在运行 → 跳过本轮（不重复开机、不改已有关机设置）并记录；已关机 → 走现有监控流程；凭据失效/配置缺失 → 停本轮、计划保留。
- 定时开机轮与现有付费操作互斥规则不变：与手动蹲守、套餐抢购通过 `running.state` 与 `package_is_active` 互斥；与每日蹲守创建计划**互不阻塞**（操作对象不同）。

## 非目标

- 不做"仅周几"或多时间点排程。
- 不为已运行的实例补设/覆盖定时关机（只在"我们开机成功"这一事件后设置；用户自行开机的实例不动）。
- 不改套餐抢购、蹲守创建的任何行为。

## 反目标（做砸的标志）

- 定时开机轮与手动蹲守/套餐并发造成双付费操作。
- 取消/重启语义与蹲守创建计划不一致（一个复活一个不复活）。
- 开机成功但定时关机设置失败且无提示，用户以为会自动关。
- 改坏现有手动"开始监控并自动开机"路径（现有 233 行测试必须保持绿色）。

## 现状与复用（代码事实）

- `HuntingScheduler`（`gpuhunter/hunting_scheduler.py`）：排期/取消/恢复/状态轮询骨架已在蹲守创建功能中落地并终审通过；轮次动作在 `_run_round`。改造方向：**参数化轮次**，让同一骨架驱动两个计划（创建轮 `_run_hunt_round`、开机轮 `_run_resume_round`），排期字段与状态行分开。
- `ResumeAttempt`（`gpuhunter/instance_resume.py:44`）：`step()` 状态机 waiting→confirming→done，done 即实例 running。
- `autodl_client.update_instance_shutdown(instance_uuid, shutdown_at)`：现成 API，创建流程已在用（`wait.py` 86–92 行：`shutdown_instance_today` → `end_of_day`；`shutdown_instance_after_hours` → `now + timedelta(hours=N)`）。
- `resume_ui.py`：现有手动机选（实例下拉/扫描间隔/最长等待分钟/费用确认/开始/停止/状态/日志）。
- `Config` 已有 `schedule_*`（蹲守创建）字段；开机计划用独立前缀字段，互不污染。

## 设计

### 1. 配置（`data_object.py` 新增 resume_* 字段 7 个 + 蹲守创建页 1 个）

```python
resume_schedule_enabled = False
resume_schedule_time = "07:00"
resume_instance_uuid = ""      # 定时开机的目标实例
resume_interval_seconds = 30    # 单轮扫描间隔（秒），保存时校验 10–600
resume_shutdown_type = "今晚 23:59"   # 枚举 + "自定义 HH:MM"
resume_shutdown_custom = ""        # 自定义关机时刻，仅 resume_shutdown_type == "自定义 HH:MM" 时生效
resume_max_wait_minutes = 120  # 单轮最长等待（分钟），沿用现有默认
```

### 2. 调度器（`hunting_scheduler.py`）

- `HuntingScheduler` 泛化为承载两个计划槽：`hunt`（现有）与 `resume`（新）。每个槽独立的 enabled/time/status/logs/线程；共用 `TIME_PATTERN`、`_next_fire`、`_new_event`、stale `running.state` 清理逻辑。
- 新增 `_run_resume_round()`（同步方法，测试直调，模式同 `_run_round`）：
  1. 重读 Config：校验 `web_token`、`resume_instance_uuid` 非空 → 缺失则记录跳过、返回。
  2. 互斥（builder-check Q1 裁决，双向）：定时开机轮触发时，若手动开机监控活跃（`resume_monitor.snapshot()[0]`）→ 跳过本轮并记录；手动"开始监控"时若定时开机轮活跃 → 拒绝提示。同一实例是最常见场景，不能豁免。此外照旧：`running.state` 存在 → 跳过；`_package_is_active()` → 跳过。
  3. touch `running.state`；deadline = clock() + resume_max_wait_minutes*60。
  4. 复用 `ResumeAttempt(instance_uuid)` 循环（沿用其状态机与 5 秒确认节奏）：done → 调 `update_instance_shutdown(uuid, 由 resume_shutdown_type 计算的 shutdown_at)` → 记录"已设今晚 23:59 关机" → break；`AuthorizeFailed`/`FailedError` → 记录停轮（计划保留）；瞬时读错误 → 重试；deadline 到 → 记录停轮。
  5. finally unlink `running.state`。
- 停止路径（builder-check Q3 裁决）：定时开机轮与蹲守共享 `running.state` 语义——蹲守页的"停止"按钮（unlink 该文件）可停掉开机轮；开机页"停止监控"同样接 resume 槽位的 stop_run。两个页面状态行文案写明当前是哪个计划在跑。
- 关机时间计算函数复用/提取 `wait.py` 现有逻辑为共享 helper：`end_of_day` 已在 `utils/helpers.py`；新写 `shutdown_at_from_type(type_text, now, custom_text=None)` 统一处理枚举 + 自定义：
  - `今晚 23:59` → `end_of_day(now)`（23:59:59）
  - `N 小时` → `now + timedelta(hours=N)`
  - `自定义 HH:MM`（`custom_text` 匹配 `TIME_PATTERN`，否则回退 `end_of_day(now)` 并记录警告）→ 今天该时刻；若已过（`<= now`）则顺延到**明天**同一时刻（“22:30”在 23:00 设置意味着明天 22:30，符合“往后找最近一个该时刻”直觉）
  - `不关机` → None，不调 API
  - 猪卡创建页与开机页共用此函数。
- 关机设置失败（API 拒绝）：记录"开机已成功，但定时关机设置失败，请到官网手动设置"，轮次仍算成功结束（开机是主目标）。

### 3. UI（`resume_ui.py`）

```
启动方式： Radio[立刻开始 | 每天定时]
定时时间： Textbox("07:00")        ← 定时模式显示
定时关机： Radio[今晚 23:59|8小时|12小时|24小时|不关机|自定义 HH:MM]  ← 两模式都显示，默认 今晚 23:59
自定义时刻： Textbox("22:30")            ← 仅选“自定义”时显示（TIME_PATTERN 校验）
[ 🔄 开始监控并自动开机 ]  ← 定时模式下变"保存定时开机计划"
[ 停止监控 ]
状态行：  已排期：每天 07:00 开机（下次 明天 07:00）[取消定时开机]
```

- 定时保存走与手动相同的校验（实例已选、间隔 10–600、等待 1–1440、费用确认勾选）+ `TIME_PATTERN`；保存后**不立即监控**。
- 手动模式同样按所选关机选项在开机 done 后设置（新增行为，默认"今晚 23:59"防烧钱）。
- 轮询：现有 `demo.load(..., every=2)` 扩展输出状态行与取消按钮。

### 4. 定时轮与手动开机的双向互斥（builder-check Q1）

- 定时轮触发时手动监控活跃 → 跳过记录；手动开始时定时轮活跃 → 拒绝提示（写入 resume_ui 的 start 校验）。

### 5. 蹲守创建页同步扩展（builder-check Q2 裁决）

- 新增持久化字段 `shutdown_instance_custom_time = ""`；`hunting_start` 解析分支补"自定义 HH:MM"；`wait.py` 的关机时刻计算改用共享的 `shutdown_at_from_type()`（否则创建页选"自定义 22:30"会落到不关机——反目标）。
- UI：创建页关机 Radio 扩枚举 + 自定义输入框，与开机页同构。

### 6. app.py

- `load_config`/`load_config_outputs` 增加新字段回显（定时开机的 mode/time/shutdown/instance 由 resume_schedule_* 映射）。
- restore() 时两个槽位各自恢复（stale `running.state` 只清一次）。

## 方案选择

- **A. 泛化 HuntingScheduler 双槽（选定）**：复用已终审的排期/恢复/取消骨架，两计划行为天然一致；改动集中在轮次函数。
- B. 独立复制一个 ResumeScheduler 类：结构重复约 120 行，行为漂移风险（取消/恢复语义两边不一致）。
- C. 定时开机并入蹲守创建的计划槽：语义混淆（一个 HH:MM 触发两个不同操作，取消粒度错）。

## Review Focus

0. 自定义关机时刻的时间语义：已过则顺延到明天（测试：now=23:00 设“22:30”→ 明天 22:30；now=21:00 设“22:30”→ 今天 22:30）；非法输入回退今晚 23:59 并警告；两页（蹲守创建/蹲守开机）解析结果一致（共享函数单测）。
00. 手动开机监控与定时开机轮双向互斥（测试：双向各一——定时轮见手动活跃则跳过；手动 start 见定时轮活跃则拒）。
000. 蹲守创建页自定义关机真正落盘生效（测试：wait.py 在 custom 分支调用 update_instance_shutdown 且时刻正确，而非落到不关机）。

1. 开机成功但关机设置 API 失败 → 必须显式记录失败并保留轮次成功语义（测试：update_instance_shutdown 抛 FailedError）
2. 到点时实例已 running → 跳过且**不触碰**其现有关机设置（测试：power_on 与 update_instance_shutdown 均未被调）
3. 定时开机轮与手动蹲守/套餐互斥（测试：running.state 存在时跳过）
4. 取消定时开机计划后重启不复活（复用现有测试模式）
5. 手动开机路径行为不回归（现有 233 行 resume 测试全绿为门卫）

## 测试与部署

- 新测试：调度器开机轮约 6 个（跳过运行中/成功+关机/关机失败仍成功/凭据失效停轮/deadline/互斥）+ 配置往返 1 + UI 关机选项接线 2。
- 既有 102 项必须保持全绿。
- Dockerfile 不变（纯应用内功能）；`docs/DOCKER-UNRAID.md` 补一段定时开机说明。
