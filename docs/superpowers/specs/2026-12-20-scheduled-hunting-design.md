# 设计文档：Web 内“定时/立刻”蹲守（方案 A，应用内调度）

日期：2026-12-20
状态：已确认（builder check 完成，5 项决议已并入）

## 目的与动机

用户要在 Unraid NAS 上以 Docker 长期运行 AutoDL GPU Hunter，希望直接在网页里选择"立刻开始蹲守"或"每天定时自动蹲守"，而不是依赖容器外 cron。NAS 24 小时常开，蹲 GPU 释放潮的典型模式是"每天早上开蹲、晚上收"。

## 目标

- 网页蹲守标签页新增"启动方式"：立刻开始 / 每天定时（HH:MM）。
- 定时计划持久化到 `runtime/data/config.json`，服务重启后自动恢复。
- 正在定时蹲守和定时计划都能从网页一键取消，取消状态同样持久化（防重启"复活"造成意外扣费）。
- 定时触发时自动使用"当前页面保存的配置"开蹲，无需人工干预。
- 本机（conda 环境）测试通过后再写 Dockerfile。

## 非目标

- 不做"仅周几""每隔 N 小时""多时间点"等复杂排程（默认只做每天一个时间点；真需要再加）。
- 不做错过补跑：服务重启错过的时间点跳过，显示"已错过，下次 HH:MM"。
- 不改套餐抢购（package_ui）和蹲开机（resume_ui）的调度方式。
- 不引入 APScheduler 等新依赖（用标准库 threading 实现，与 ResumeMonitor/PackageMonitor 模式一致）。

## 反目标（做砸的标志）

- 取消定时后容器重启又自动开蹲（意外扣费）。
- 网页手动蹲守与定时蹲守同时跑，创建双份付费实例。
- 定时蹲守无法从网页停止，需要 docker exec kill。

## 现状与改造点（代码事实）

- `app.py` 的 `hunting_start`（417 行起）是 Gradio 生成器：点"开始蹲守"后循环跑在 HTTP 请求里，靠 `yield` 刷新 UI；关闭浏览器可能中断；`cancels=[hunting_job]` 停止（683 行）。靠 `runtime/data/running.state` 标记 + `demo.load(read_output_logs, every=1)` 轮询日志。
- `PackageMonitor`/`ResumeMonitor`（`package_hunt.py` / `instance_resume.py`）是现成模式：`threading.Lock` + `Event` + daemon 线程 + `snapshot()` + 界面 `demo.load(poll, every=2)` 轮询。
- 蹲守核心逻辑 `try_to_create_instances()`（`gpuhunter/commands/wait.py`）与 UI 无耦合，可直接被线程调用。
- 凭据失效抛 `AuthorizeFailed`；网络错误抛 `RequestException`；`wait.py` 的 `after_finished` 在成功后发邮件并按需 `os.system("shutdown -h")`（容器内应保持"不关机"）。

## 方案选择

- **A. 应用内调度线程（选定）**：新写 `HuntingScheduler`（每天 HH:MM），常驻 daemon 线程 sleep 到点触发。Windows 本地版与 Docker 版行为一致；取消、状态展示都在进程内；无新依赖。
- B. 网页写 crontab + 容器 supercronic：被否——cron 触发的 `main.py wait` 是独立进程，网页停止按钮对它无效，只能 docker exec kill；Windows 本地版无对应物。
- C. ofelia 调度容器：被否——多一个容器，Unraid 编辑 raw 标签不便，调度状态不进 UI。

## 设计

### 1. 新模块 `gpuhunter/hunting_scheduler.py`

仿 `ResumeMonitor` 风格：

```python
class HuntingScheduler:
    # 状态: scheduled(已排期) / running(定时蹲守中) / idle(无计划) / cancelled
    # 字段: _lock, _stop(Event), _thread, _active, _logs(deque 200), _status
    def snapshot() -> (active, status, logs, plan_text)   # UI 轮询
    def schedule(daily_time: "HH:MM")                     # 写 config + 起线程
    def cancel_plan()                                     # 仅取消未来排期，不动正在跑的轮次
    def stop_run()                                       # 停止当前定时蹲守轮次（复用 hunting_stop 机制）
    def _run(self):                                       # daemon 线程：sleep 到点 → 校验配置 → 调 try_to_create_instances 循环
```

- 到点触发时先重读 `Config().load()`（拿到最新保存的凭据/显卡/地区/镜像/关机/邮件配置），复用 `hunting_start` 里**已有的校验逻辑**（显卡/地区/数量/镜像必填），校验失败则记录日志、跳过本轮，不抛异常。
- 蹲守中遇到网络类错误（`RequestException`、超时）：**有意与手动蹲守不同**——手动蹲守遇 `RequestException` 会整体停止，但无人值守的定时轮不应被凌晨一次网络抖动废掉整天计划，因此按 `retry_interval_seconds` 继续重试（`TransientReadError` 本就被 `try_to_create_instances` 内部吸收）。重试受 `max_hunt_hours` 封顶，不会无限自旋。
- 非瞬时的 `FailedError`（余额不足、API 拒绝等，非 `AuthorizeFailed`）与 `AuthorizeFailed` 同待遇：停本轮、计划保留、日志写明原因，等明天到点再试。
- 定时轮与手动蹲守**共享** `running.state` 标记：开始时 touch、结束/停止时 unlink，现有停止按钮、日志可见性、`check_hunting_status`、套餐拒绝逻辑全部免费复用。`stop_run()` 即 unlink `running.state`。服务启动时清除 stale `running.state`（蹲守线程不可能在重启后存活，残留标记会让所有后续蹲守永久跳过）。
- **单轮最长时长**：新配置项 `max_hunt_hours`（默认 6 小时，UI 可调 1–24）。到时停止本轮并记录"已达最长蹲守时长"，防止无人看时无限空转。成功创建完实例后正常走 `after_finished`（发邮件）自然结束。
- **定时轮强制禁用主机关机**：`try_to_create_instances` / `after_finished` 增加 `allow_host_shutdown=True` 参数（默认 True，手动行为不变），调度器传 False。`shutdown_hunter_after_finished` 的本意是"家用电脑彻夜蹲守成功后休眠省电"，与停止蹲守无关（成功后蹲守自行结束）；Docker 长期运行场景下执行它会杀掉每日排程，有害无益。UI 定时模式下隐藏"守到后将 Hunter 关机"开关。

### 2. 配置持久化（`data_object.py` 的 `Config`）

新增字段：

```python
schedule_enabled = False
schedule_time = "07:55"      # "HH:MM"
max_hunt_hours = 6            # 单轮最长蹲守时长
```

`schedule_enabled=True` 时服务启动即恢复计划（`app.py` 启动时若该字段为真则 `scheduler.schedule(...)`）。取消 = `schedule_enabled=False` 落盘。错过的时间点：启动时计算"今天的 HH:MM 是否已过"，已过则从明天的 HH:MM 开始，状态栏显示"已错过，下次明天 07:55"。

### 3. UI 改造（`app.py` 蹲守标签页）

```
启动方式： Radio[立刻开始 | 每天定时]
定时时间： Textbox("07:55")            ← 仅定时模式可见
最长蹲守： Slider(1–24h, 默认6)        ← 仅定时模式可见
状态行：   Markdown： 已排期：每天 07:55（下次 明天 07:55）[取消定时]
[ 🙈 开始蹲守 ]  ← 定时模式下文案变"保存定时计划"
[ 停止蹲守 ]     ← 仅 running 时可见
```

- 手动"立刻开始"：行为同现在（生成器循环），但加互斥检查——若定时蹲守正在跑，提示"请先停止定时蹲守"（与套餐互斥提示同款）。
- 定时蹲守启动后，`hunting_start` 的校验与保存逻辑复用：点"保存定时计划"时执行与"立刻开始"相同校验，全部通过后写入 `schedule_enabled/time` 并起调度线程；**不立刻开蹲**。
- 轮询：`demo.load(scheduler_status, every=2)` 更新状态行与按钮可见性；复用 `read_output_logs`（every=1）显示蹲守日志（定时与手动共用 output.log）。

### 4. 互斥规则（防双蹲/意外扣费）

- 定时触发时的互斥检查（顺序）：①手动蹲守正在跑（`running.state` 存在）→ 跳过本轮并记录；②套餐抢购正在跑（`package_monitor.snapshot()[0]`）→ 跳过本轮并记录。
- 反向互斥免费获得：套餐启动时若 `running.state` 存在（含定时轮）→ 现有拒绝逻辑自然生效，无需改动。
- 手动开蹲时若定时蹲守在跑（`running.state` 存在）：拒绝并列出停止入口。

### 5. Docker（本机测试通过后）

- `Dockerfile`：`python:3.11-slim` + `requirements-local.lock.txt`，装 tzdata，`ENV TZ=Asia/Shanghai`。
- 环境变量 `GRADIO_SERVER_NAME=0.0.0.0`，`app.py` 改 `server_name=os.environ.get("GRADIO_SERVER_NAME", "127.0.0.1")`（Windows 本地行为不变）。
- 卷：appdata/data → /app/runtime/data，appdata/logs → /app/runtime/logs。
- 容器内无 supercronic/cron——定时调度在应用进程内，容器只需跑 `app.py`（方案 A 的附带收益：Dockerfile 更简单）。
- 交付含**镜像构建 + 容器冒烟**：挂卷持久化、TZ 生效、`GRADIO_SERVER_NAME` 对外可访问、容器重启后定时计划恢复（WSL 内 Docker v29.2 可用）。

## Builder check 决议（2026-12-20）

1. 定时轮异常矩阵：网络类错误按 `retry_interval_seconds` 重试（有意偏离手动行为——无人值守不应被网络抖动废掉），非瞬时 `FailedError` 停轮留计划。
2. `running.state` 定时/手动共享 + 服务启动清理 stale 标记。
3. 与套餐抢购双向互斥（定时侧跳过并记录；套餐侧现有拒绝自然生效）。
4. 定时轮强制禁用主机关机（`allow_host_shutdown=False`），手动行为不变；UI 定时模式隐藏该开关。已与需求方确认：该开关的省电语义不适用于 Docker 长期运行。
5. Docker 构建与容器冒烟列入交付范围。

### 6. 测试（conda 环境，项目独立 env）

- 新建 conda env：`conda create -n autodl-hunter python=3.11 -y`，`pip install -r requirements-local.txt -r pytest`（版本用 lock 文件锁定）。
- 新增 `tests/test_hunting_scheduler.py`：
  - schedule → 时间到 → 调用 `try_to_create_instances`（mock client，fake clock）；
  - 校验失败跳过本轮不抛异常；
  - `AuthorizeFailed` 停轮但计划保留；
  - 取消后重启（重新 load Config）不恢复计划；
  - 互斥：手动蹲守中定时触发跳过；
  - `max_hunt_hours` 到时停止。
- 手动冒烟：WSL 里起服务，浏览器点一遍 立刻/定时/取消/停止 全流程。

## 约束

- 不新增第三方依赖。
- 线程安全：所有状态读写经 `_lock`（照抄 ResumeMonitor）。
- 定时时间用本地时间（容器 TZ=Asia/Shanghai），与"今晚 23:59 关机"的时间语义一致。

## 留给实现者的决定

- scheduler 线程内 sleep 粒度（建议 30s 醒一次查 `_stop`，取 min(剩余时间, 30s)）。
- 状态行文案与中文措辞。
- 测试 fake clock 的注入方式（构造参数 `clock=` 与 `sleep=`，同 `PackageTask(clock=time.time)` 先例）。
