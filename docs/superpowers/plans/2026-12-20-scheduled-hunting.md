# Scheduled Hunting（方案 A）Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 网页内选择"立刻开始 / 每天定时"蹲守；定时计划持久化、可取消、防重启复活、防并发付费操作；本机 conda 测试通过后交付 Dockerfile + 容器冒烟。

**Architecture:** 新增 `HuntingScheduler`（daemon 线程 + Lock/Event + snapshot 轮询，仿 `ResumeMonitor`）；蹲守轮复用 `try_to_create_instances(allow_host_shutdown=False)`（定时轮永不关宿主机）；定时/手动共享 `running.state` 文件实现互斥与停止；计划状态持久化于 `Config`。

**Tech Stack:** Python 3.11（conda env `autodl-hunter`），Gradio 4.19.2，stdlib threading/unittest（无新依赖），Docker（python:3.11-slim）。

**Spec:** `docs/superpowers/specs/2026-12-20-scheduled-hunting-design.md`（含 builder check 5 项决议）

## Global Constraints

- 不新增任何第三方运行时依赖；新测试用 `unittest`（仓库既有模式），命令 `python -m unittest discover -s tests -v`
- 线程安全：`HuntingScheduler` 所有状态读写经 `self._lock`
- 定时时间用本地时间；Docker 内 `TZ=Asia/Shanghai`
- 依赖版本按 `requirements-local.lock.txt` 锁定安装
- Windows 本地行为不变：默认监听 `127.0.0.1`、手动蹲守行为不变、手动模式保留"守到后关机"开关
- 付费操作互斥：手动蹲守 / 定时轮 / 套餐抢购任意两个不得并发
- 定时轮永不执行主机关机：`allow_host_shutdown=False`
- 仓库 git 身份：Task 1 中设置 repo-local `Karl <45032600@qq.com>`

## Review Focus

1. **取消计划后重启"复活"意外扣费** → Task 4 `test_cancel_plan_persists_disabled` + `test_restore_respects_cancelled`
2. **重启残留 `running.state` 永久卡死后续蹲守** → Task 4 `test_restore_clears_stale_running_state`
3. **凌晨一次网络抖动废掉整轮** → Task 5 `test_round_retries_on_request_exception`
4. **永久 API 错误（余额不足等）无限自旋** → Task 5 `test_round_stops_on_failed_error` + deadline 测试
5. **定时轮配置了"守到后关机"导致 NAS 宿主机/排程被杀** → Task 3 `test_after_finished_respects_allow_host_shutdown` + Task 5 `test_round_success`（断言 hunt 以 `allow_host_shutdown=False` 调用）

---

### Task 1: 环境与分支

**Files:** 无代码变更（git config 属仓库配置）

- [ ] **Step 1: 建功能分支并设置 git 身份**

```bash
cd /home/scalaview/projects/tools/autodl-gpu
git checkout -b feature/scheduled-hunting
git config user.name "Karl"
git config user.email "45032600@qq.com"
```

- [ ] **Step 2: 新建 conda 环境（Python 3.11，独立于系统 python）**

```bash
conda create -n autodl-hunter python=3.11 -y
conda run -n autodl-hunter pip install -r requirements-local.lock.txt
```

- [ ] **Step 3: 跑既有测试确认绿色基线**

Run: `conda run -n autodl-hunter python -m unittest discover -s tests -v`
Expected: 全部 PASS（0 failures, 0 errors）

---

### Task 2: Config 定时字段

**Files:**
- Modify: `gpuhunter/data_object.py`（`Config`，现有字段块 74–76 行附近）
- Test: `tests/test_hunting_scheduler.py`（本任务新建该文件，先只放 Config 测试）

**Interfaces:**
- Produces: `Config.schedule_enabled: bool = False`、`Config.schedule_time: str = "07:55"`、`Config.max_hunt_hours: int = 6`（后续所有任务按此名读写）

- [ ] **Step 1: Write the failing test**

```python
import tempfile
import unittest
from unittest.mock import patch

import gpuhunter.data_object as data_object
from gpuhunter.data_object import Config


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
```

- [ ] **Step 2: Run test to verify it fails**

Run: `conda run -n autodl-hunter python -m unittest tests.test_hunting_scheduler -v`
Expected: FAIL（`AttributeError: schedule_enabled`）

- [ ] **Step 3: 在 `Config` 类字段区（`shutdown_hunter_after_finished` 之后）加 3 个字段**

- [ ] **Step 4: Run test to verify it passes** — 同 Step 2，Expected: OK

- [ ] **Step 5: Commit**

```bash
git add gpuhunter/data_object.py tests/test_hunting_scheduler.py
git commit -m "Add schedule config fields"
```

---

### Task 3: wait.py 支持禁用主机关机

**Files:**
- Modify: `gpuhunter/commands/wait.py`
- Test: `tests/test_wait_shutdown.py`（新建）

**Interfaces:**
- Produces: `after_finished(config, created_instance_names=None, allow_host_shutdown=True)`；`try_to_create_instances(allow_host_shutdown=True) -> bool`（内部转发给 `after_finished`）
- Consumes: 无（自包含）

- [ ] **Step 1: Write the failing test**

```python
import tempfile
import unittest
from unittest.mock import Mock, patch

import gpuhunter.data_object as data_object
from gpuhunter.commands.wait import after_finished, try_to_create_instances


class AfterFinishedShutdownTests(unittest.TestCase):
    def test_after_finished_respects_allow_host_shutdown(self):
        config = Mock(mail_notify=False, shutdown_hunter_after_finished=True)
        with patch("gpuhunter.commands.wait.os.system") as shutdown:
            after_finished(config, allow_host_shutdown=False)
        shutdown.assert_not_called()
        with patch("gpuhunter.commands.wait.os.system") as shutdown:
            after_finished(config, allow_host_shutdown=True)
        shutdown.assert_called_once_with("shutdown -h")

    def test_try_to_create_instances_forwards_allow_host_shutdown(self):
        with tempfile.TemporaryDirectory() as temp, \
                patch.object(data_object, "DATA_DIR", temp), \
                patch("gpuhunter.data_object.RegionList.update"), \
                patch("gpuhunter.autodl_client.get_running_instances", return_value=[{"uuid": "x"}]), \
                patch("gpuhunter.commands.wait.after_finished") as finished:
            try_to_create_instances(allow_host_shutdown=False)
        self.assertFalse(finished.call_args.kwargs["allow_host_shutdown"])
```

说明：`get_running_instances` 返回非空 → `instance_to_create_num == 0` → 走 `after_finished` 短路路径，不触网。

- [ ] **Step 2: Run test to verify it fails**

Run: `conda run -n autodl-hunter python -m unittest tests.test_wait_shutdown -v`
Expected: FAIL（`TypeError: unexpected keyword argument 'allow_host_shutdown'`）

- [ ] **Step 3: 改 `wait.py`**

- `after_finished` 加参数 `allow_host_shutdown=True`；关机分支改为 `if allow_host_shutdown and config.shutdown_hunter_after_finished:`
- `try_to_create_instances` 加参数 `allow_host_shutdown=True`，两处 `after_finished(config)` 调用改为 `after_finished(config, allow_host_shutdown=allow_host_shutdown)`
- CLI `main()` 不传该参数（默认 True，行为不变）

- [ ] **Step 4: Run test to verify it passes** — 同 Step 2，Expected: OK（2 tests）

- [ ] **Step 5: Commit**

```bash
git add gpuhunter/commands/wait.py tests/test_wait_shutdown.py
git commit -m "Allow disabling host shutdown in wait command"
```

---

### Task 4: HuntingScheduler 计划生命周期

**Files:**
- Create: `gpuhunter/hunting_scheduler.py`
- Modify: `tests/test_hunting_scheduler.py`（追加测试类）

**Interfaces:**
- Consumes: Task 2 的 `Config.schedule_enabled / schedule_time`
- Produces（Task 5、Task 6 依赖）:
  - `TIME_PATTERN = r"^([01]\d|2[0-3]):([0-5]\d)$"`
  - `class HuntingScheduler` 构造参数 `clock=None`（默认 `time.time`）、`sleep_chunk=30.0`、`state_dir=None`（默认 `main.DATA_DIR`，`running.state` 所在目录）、`hunt=None`（默认 `try_to_create_instances`）、`package_is_active=None`（默认无检查的可调用）
  - `schedule(time_text: str) -> None`：校验格式 → 写 `Config.schedule_enabled=True/schedule_time=time_text` → 起 daemon 线程跑 `_run`；已有线程则先 `_plan_stop.set()` + `join(2)` 再重启
  - `cancel_plan() -> None`：写 `Config.schedule_enabled=False`；`_plan_stop.set()`（不打断正在跑的轮次，轮次结束后线程退出）
  - `snapshot() -> (plan_active: bool, round_active: bool, status: str, logs: str)`：全读写经 `_lock`
  - `restore() -> None`：无条件 unlink `state_dir/running.state`（stale 清理）；若 `Config.schedule_enabled` 为真则 `schedule(Config.schedule_time)`，状态注明"已错过，下次明天 HH:MM"或当天
  - `_run()`：等待循环——`remaining = _next_fire(clock(), self._time) - clock()`；`remaining<=0` 时调 `self._run_round()`（本任务为 `raise NotImplementedError` 占位，Task 5 实现）；否则 `self._plan_stop.wait(min(remaining, sleep_chunk))`
  - `_next_fire(now: float, time_text: str) -> float`：模块级纯函数，今天 HH:MM 已过则返回明天
  - 模块级单例 `hunting_scheduler = HuntingScheduler()`（app.py 导入它）

- [ ] **Step 1: Write the failing tests**（追加到 `tests/test_hunting_scheduler.py`；测试一律 patch `gpuhunter.hunting_scheduler.logger` 与 `gpuhunter.data_object.DATA_DIR` 指向同一 tempdir；`state_dir` 显式传 tempdir）

```python
class ScheduleLifecycleTests(unittest.TestCase):
    # 辅助: setUp 建 tempdir、patch DATA_DIR 与 scheduler logger、
    #   实例化 HuntingScheduler(clock=fake, state_dir=tempdir, hunt=Mock())；
    #   addCleanup 里 cancel_plan() + 线程 join(timeout=2)

    def test_schedule_rejects_invalid_time(self):
        # "7:55" "25:00" "07:5" "abc" → ValueError；Config 未写入；无线程
    def test_schedule_persists_config_fields(self):
        # schedule("07:55") → Config().load().schedule_enabled is True, schedule_time=="07:55"
        # snapshot()[0] is True
    def test_reschedule_replaces_plan(self):
        # schedule("07:55") 后 schedule("08:30") → Config.schedule_time=="08:30"；旧线程退出（join 后不复活）
    def test_cancel_plan_persists_disabled(self):
        # schedule 后 cancel_plan() → Config().load().schedule_enabled is False；snapshot()[0] is False
    def test_cancel_exits_wait_promptly(self):
        # fake clock 固定不动（永不到点）；schedule 后 cancel_plan()；
        # self.scheduler._thread.join(timeout=2) 成功（is_alive() False）
    def test_next_fire_rolls_to_tomorrow(self):
        # _next_fire(now=08:00, "07:55") == 明天 07:55；_next_fire(now=07:00, "07:55") == 今天 07:55
    def test_waiting_thread_fires_at_time(self):
        # _run_round 打 Mock；fake clock 在 _plan_stop.wait patch 里推进跨过触发点
        # → _run_round 被调用（event.wait(timeout=2) 确认）；此后 cancel_plan 收尾
    def test_restore_clears_stale_running_state(self):
        # 在 tempdir 写 running.state → restore() → 文件不存在
    def test_restore_arms_enabled_plan(self):
        # Config 写 schedule_enabled=True, schedule_time="07:55"，clock=今天 08:00
        # → restore() → snapshot()[0] is True，status 含 "07:55"
    def test_restore_respects_cancelled(self):
        # Config 写 schedule_enabled=False → restore() → snapshot()[0] is False
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `conda run -n autodl-hunter python -m unittest tests.test_hunting_scheduler -v`
Expected: FAIL（ModuleNotFoundError: gpuhunter.hunting_scheduler）

- [ ] **Step 3: 实现 `gpuhunter/hunting_scheduler.py`**

- 头部 `from main import DATA_DIR, logger`（仓库既有模式）；`_run_round` 占位 `raise NotImplementedError`
- 等待循环与 `ResumeMonitor` 相同的 Lock/Event/daemon/snapshot 骨架；`_logs` 用 `deque(maxlen=200)`，记录格式 `[HH:MM:SS] message`
- `_next_fire` 用 `datetime` 本地时间计算

- [ ] **Step 4: Run tests to verify they pass** — 同 Step 2，Expected: 全部 OK

- [ ] **Step 5: 全量回归**

Run: `conda run -n autodl-hunter python -m unittest discover -s tests -v`
Expected: 既有测试无回归

- [ ] **Step 6: Commit**

```bash
git add gpuhunter/hunting_scheduler.py tests/test_hunting_scheduler.py
git commit -m "Add hunting scheduler plan lifecycle"
```

---

### Task 5: HuntingScheduler 轮次执行

**Files:**
- Modify: `gpuhunter/hunting_scheduler.py`（实现 `_run_round`、`stop_run`）
- Modify: `tests/test_hunting_scheduler.py`（追加测试类）

**Interfaces:**
- Consumes: Task 3 `try_to_create_instances(allow_host_shutdown=...)`；Task 4 的构造参数与 `_run` 骨架
- Produces（Task 6 依赖）:
  - `_run_round()`（同步执行一轮，测试直接调用，仿 `ResumeMonitor._run` 先例）：
    1. 重读 `Config().load()`；校验 `web_token` 非空、`gpu_type_names`/`region_names` 非空、`1<=instance_num<=20`、镜像字段按 `image_category` 存在（base→`base_image_uuid`、shared→`shared_image_keyword`、private→`private_image_uuid`）；任一缺失 → 记录原因、返回（跳过本轮，计划保留）
    2. 互斥：`state_dir/running.state` 存在 → 记录"手动蹲守正在运行，跳过本轮"并返回；`package_is_active and package_is_active()` → 同理
    3. touch `running.state`；`deadline = clock() + config.max_hunt_hours * 3600`
    4. 循环：`hunt(allow_host_shutdown=False)` → True → break；False → 若文件已不存在或超 deadline → break，否则 `wait(min(retry_interval_seconds, 剩余))`（`_plan_stop.wait`，不检查 `_plan_stop` 本身——取消计划不打断轮次）
    5. 异常：`RequestException` → 记录并按 retry_interval 重试（受 deadline 封顶）；`FailedError` → 记录原因、break（计划保留）；兜底 `Exception` → 记录、break
    6. `finally` unlink `running.state`
  - `stop_run()`：unlink `state_dir/running.state`（轮次在下次检查点退出）

- [ ] **Step 1: Write the failing tests**（同文件追加；hunt 用注入的 Mock；`_plan_stop.wait` patch 断言调用参数）

```python
class RoundExecutionTests(unittest.TestCase):
    # setUp 同上（tempdir、patch DATA_DIR、fake clock 可随调用推进）

    def test_round_success(self):
        # hunt.return_value=True；Config 填好必填字段
        # _run_round() → hunt 调用参数 allow_host_shutdown=False；
        # running.state 出现又消失；snapshot()[1] round_active 回到 False
    def test_round_skips_when_running_state_exists(self):
        # 预先 touch running.state → hunt 未被调用；status 记录跳过
    def test_round_skips_when_package_active(self):
        # package_is_active=lambda: True → hunt 未被调用
    def test_round_skips_on_missing_config(self):
        # 逐项清空 web_token/gpu_type_names/region_names/instance_num/镜像 → hunt 未被调用，status 含原因
    def test_round_retries_on_request_exception(self):
        # hunt.side_effect=[requests.ConnectionError(), True]，_plan_stop.wait patch 记录
        # → 第二次调用成功；wait 调用参数为 [config.retry_interval_seconds]
    def test_round_stops_on_failed_error(self):
        # hunt.side_effect=FailedError("余额不足") → hunt 仅调用一次；status 含 "余额不足"；running.state 已清
    def test_round_stops_at_deadline(self):
        # hunt 恒 False；fake clock 每次调用推进超过 max_hunt_hours → 循环结束；status 含 "最长"
    def test_stop_run_ends_round(self):
        # hunt side_effect 里 unlink running.state → 本轮结束后不再调用 hunt
    def test_cancel_during_round_lets_round_finish(self):
        # _run 线程 + _run_round 未 patch：真实轮次，hunt 阻塞在 Event 上
        # 到点触发后 cancel_plan() → 线程仍存活（is_alive True）
        # 放行 Event、hunt 返回 True → join(timeout=2) 后线程退出，snapshot()[0] is False
```

- [ ] **Step 2: Run tests to verify they fail** — `python -m unittest tests.test_hunting_scheduler -v`，Expected: 新增用例 FAIL（NotImplementedError / 断言失败）

- [ ] **Step 3: 实现 `_run_round` 与 `stop_run`**（按 Interfaces 清单；镜像校验逻辑对应 `app.py` `hunting_start` 417–446 行的必填项，但读 `Config` 字段而非 UI 值）

- [ ] **Step 4: Run tests to verify they pass**

- [ ] **Step 5: 全量回归** — `python -m unittest discover -s tests -v`，Expected: 全绿

- [ ] **Step 6: Commit**

```bash
git add gpuhunter/hunting_scheduler.py tests/test_hunting_scheduler.py
git commit -m "Implement scheduled hunting round execution"
```

---

### Task 6: app.py UI 集成

**Files:**
- Modify: `app.py`

**Interfaces:**
- Consumes: `hunting_scheduler` 单例（`schedule/cancel_plan/snapshot/stop_run/restore`）、Task 2 `Config` 字段、Task 4 `TIME_PATTERN`
- Produces（Task 7 无依赖；部署文档引用这些 UI 名称）：`gr_hunt_mode`（Radio `[("立刻开始","now"),("每天定时","daily")]`，value="now"）、`gr_schedule_time`（Textbox "07:55"）、`gr_max_hunt_hours`（Slider 1–24 默认 6）、`gr_schedule_status`（Markdown）、`gr_schedule_cancel`（Button "取消定时"）

- [ ] **Step 1: 模块级接线**

- `from gpuhunter.hunting_scheduler import hunting_scheduler, TIME_PATTERN`，模块导入尾部（Blocks 构建前）调用 `hunting_scheduler.restore()`
- `demo.launch(server_name=os.environ.get("GRADIO_SERVER_NAME", "127.0.0.1"), share=False)` + 文件头 `import os`

- [ ] **Step 2: UI 组件**（蹲守按钮区 `gr_payg_actions` 上方，约 158 行前；新组件默认 `visible=False`）

- mode change 处理：daily → 显示 time/max_hours/cancel，隐藏 `gr_shutdown_hunter_after_success`；now → 反向
- `gr_charge_type.input` 的可见性列表（169–172 行）追加新组件（payg-only）

- [ ] **Step 3: hunting_start 扩展**（签名前置 `hunt_mode, schedule_time, max_hunt_hours` 三参；click 的 inputs 列表同步）

- daily 分支：复用既有全部校验 + `re.match(TIME_PATTERN, schedule_time)` 失败报"定时时间格式应为 HH:MM" → 全通过后 `config.max_hunt_hours = int(max_hunt_hours)`、`config.save()`、`hunting_scheduler.schedule(schedule_time)` → `yield` 一次状态更新（按钮/状态行），**不进入蹲守循环**
- now 分支：新增互斥——`hunting_scheduler.snapshot()[1]` 为 True 时报"请先停止定时蹲守"；其余行为原样
- 按钮文案随 mode change："🙈 开始蹲守" / "🗓 保存定时计划"

- [ ] **Step 4: 状态轮询与取消**

- `demo.load(scheduler_status, None, [gr_schedule_status, gr_schedule_cancel, gr_hunting_start_button, gr_hunting_stop_button], every=2)`：`scheduler_status()` 从 `hunting_scheduler.snapshot()` 拼 Markdown（"已排期：每天 07:55（下次 明天 07:55）" / "正在定时蹲守第 N 轮" / 空闲文案），running.state 决定 stop 按钮可见性
- `gr_schedule_cancel.click(hunting_scheduler.cancel_plan, ...)` 后刷新状态
- `load_config_outputs` 追加 4 个新组件（保存值回显：mode 由 `schedule_enabled` 映射、time、max_hours）
- `hunting_stop` 增加一行 `hunting_scheduler.stop_run()`（unlink 幂等，兼容两种轮次）

- [ ] **Step 5: 回归 + 冒烟**

Run: `conda run -n autodl-hunter python -m unittest discover -s tests -v` → 全绿

手动冒烟（WSL，`conda run -n autodl-hunter python app.py`，浏览器 `127.0.0.1:7860`）：
1. 立刻模式：开始蹲守 → 行为与改造前一致（可用假凭据验证报错路径，不真实开蹲）
2. 切"每天定时" → 输入 `HH:MM`=2 分钟后 → 保存 → 状态行显示已排期
3. 到点 → 状态行"正在定时蹲守"，"停止"按钮出现；点停止 → 轮次结束、running.state 消失
4. 保存定时 → 点"取消定时" → 状态行回空闲；Ctrl+C 重启 app → 计划未恢复
5. 保存定时 → Ctrl+C 重启 app → 状态行自动恢复"已排期"（凭据为空时到点只记录跳过，不崩溃）

- [ ] **Step 6: Commit**

```bash
git add app.py
git commit -m "Add scheduled hunting UI and wiring"
```

---

### Task 7: Dockerfile 与容器冒烟

**Files:**
- Create: `Dockerfile`、`.dockerignore`、`docs/DOCKER-UNRAID.md`

**Interfaces:**
- Consumes: Task 6 的 `GRADIO_SERVER_NAME` 环境变量、`runtime/data` 与 `runtime/logs` 目录约定
- Produces: 镜像 `gpu-hunter`（Unraid 部署文档引用）

- [ ] **Step 1: 写 `Dockerfile`**（要点逐行固定）

```dockerfile
FROM python:3.11-slim
ENV TZ=Asia/Shanghai PYTHONUNBUFFERED=1 \
    GRADIO_ANALYTICS_ENABLED=False GRADIO_SERVER_NAME=0.0.0.0
RUN apt-get update && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements-local.lock.txt .
RUN pip install --no-cache-dir -r requirements-local.lock.txt
COPY . .
EXPOSE 7860
CMD ["python", "-u", "app.py"]
```

`.dockerignore`：`.git/ runtime/ docs/ tests/ *.md .venv/`（保留 README.md 无害，可忽略）

- [ ] **Step 2: 构建镜像**

Run: `docker build -t gpu-hunter:dev .`
Expected: 构建成功，无网络外呼失败

- [ ] **Step 3: 容器冒烟**（WSL 宿主临时目录当卷）

```bash
mkdir -p /tmp/gpuhunter-smoke/{data,logs}
# data 目录预置 config.json: {"schedule_enabled": true, "schedule_time": "<2分钟后的HH:MM>"}
docker run -d --name gpu-hunter-smoke -p 127.0.0.1:7861:7860 \
  -v /tmp/gpuhunter-smoke/data:/app/runtime/data \
  -v /tmp/gpuhunter-smoke/logs:/app/runtime/logs gpu-hunter:dev
```

验证清单：
- `curl -s http://127.0.0.1:7861/config | grep AutoDL` → 标题匹配
- `docker exec gpu-hunter-smoke date` → 时区 CST (+0800)
- 容器日志出现"已排期"且到点后正确跳过（凭据为空，记录原因不崩溃）
- `docker restart gpu-hunter-smoke` → 计划恢复显示（持久化验证）
- 在 data 卷 touch 标记文件 → restart 后仍在（卷映射验证）

- [ ] **Step 4: 写 `docs/DOCKER-UNRAID.md`**：镜像构建/导入方式、Unraid Add Container 参数（Repository、Network bridge、Port 7860、Host Path `/mnt/user/appdata/gpu-hunter/{data,logs}` → Container Path `/app/runtime/{data,logs}`）、首次配置流程（浏览器进入 → 粘贴凭据 → 保存定时）

- [ ] **Step 5: 清理 + Commit**

```bash
docker rm -f gpu-hunter-smoke
git add Dockerfile .dockerignore docs/DOCKER-UNRAID.md
git commit -m "Add Dockerfile and Unraid deployment guide"
```
