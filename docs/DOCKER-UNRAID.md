# Docker / Unraid 部署指南

本文介绍如何构建 `gpu-hunter` 镜像，并在 Unraid 上以容器方式运行 AutoDL GPU Hunter（含每天定时蹲守）。

## 镜像说明

- 基础镜像：`python:3.11-slim`
- 时区：`TZ=Asia/Shanghai`（定时蹲守按容器本地时间触发）
- 内置环境变量：`PYTHONUNBUFFERED=1`、`GRADIO_ANALYTICS_ENABLED=False`、`GRADIO_SERVER_NAME=0.0.0.0`
- 监听端口：`7860`（Gradio 网页界面）
- 运行目录：`/app/runtime/data`（配置持久化）、`/app/runtime/logs`（日志持久化）

## 一、构建镜像

在仓库根目录（与 `Dockerfile` 同级）执行：

```bash
docker build -t gpu-hunter:latest .
```

依赖按 `requirements-local.lock.txt` 锁定版本安装，构建需要联网下载基础镜像与依赖包。

### 导入到 Unraid

镜像不会发布到公共仓库，需导入到 Unraid：

```bash
# 在构建机上导出
docker save gpu-hunter:latest | gzip > gpu-hunter-latest.tar.gz

# 拷贝到 Unraid 后导入
docker load < /boot/gpu-hunter-latest.tar.gz
```

也可通过 Unraid 网页界面 Manually load the image 导入。

## 二、Unraid Add Container 参数

> 提示：仓库已提供 Docker Template（`docs/unraid/gpu-hunter.xml`）。若镜像已导入本机，Add Container → Template 选择 `gpu-hunter` 即可自动填充以下参数；手动配置时按下表填写。


在 Unraid 的 Docker 页面 → Add Container 中按以下参数配置：

| 参数 | 值 |
| --- | --- |
| Name | `gpu-hunter` |
| Repository | `gpu-hunter:latest`（模板已内置默认；按日期导入镜像时改成本次 tag，如 `gpu-hunter:20261220`） |
| Network Type | `bridge`（模板已内置默认；若显示 `None` 会导致无法访问，必须改回 `Bridge`） |
| Host Port 1 | `7860` → Container Port `7860`（TCP） |
| Host Path 1 | `/mnt/user/appdata/gpu-hunter/data` → Container Path `/app/runtime/data` |
| Host Path 2 | `/mnt/user/appdata/gpu-hunter/logs` → Container Path `/app/runtime/logs` |

说明：

- 先在 Unraid 上创建宿主机目录：`mkdir -p /mnt/user/appdata/gpu-hunter/{data,logs}`
- Web UI 默认只监听容器内 `0.0.0.0:7860`，经 bridge 端口映射从局域网访问：`http://<UNRAID-IP>:7860`
- 环境变量（时区、`GRADIO_SERVER_NAME` 等）已固化在镜像内，无需额外配置

## 三、首次配置流程

1. 浏览器打开 `http://<UNRAID-IP>:7860`
2. 在设置中粘贴 AutoDL 网页登录凭据（web_token），选择显卡型号、地区、镜像等蹲守配置
3. 保存配置后选择蹲守方式：
   - **立刻开始**：立即启动蹲守轮，可配合"守到后关机"
   - **每天定时**：设定 HH:MM 时间，到点自动开始蹲守，最长蹲守时间到后自动停止，计划保留次日继续
4. 定时计划持久化在 `/app/runtime/data/config.json`，容器重启后自动恢复（已取消的计划不会复活）

安全提示：

- 启用"每天定时"后，界面上的"守到后关机"开关会被隐藏；定时蹲守轮永远不会执行宿主机关机（Unraid NAS 不受影响）
- 定时蹲守、手动蹲守、套餐抢购三者互斥，任意时刻不会并发执行付费操作

## 四、定时开机（每日循环）

在 **🔄 蹲守开机** 页签可让工具每天在固定时间自动尝试为已关机的原实例开机（按容器本地时间触发）：

- **开机方式**：**立刻开始**为一次性开机监控；**每天定时**到设定 HH:MM 自动尝试开机，计划保留次日继续。定时计划持久化在 `/app/runtime/data/config.json`（`resume_schedule_*` 字段），容器重启后自动恢复，可在页面上"取消定时开机"；已取消的计划重启后不会复活。
- **定时关机选项**：立刻开始与每天定时两种方式都可选择实例定时关机（今晚 23:59 / 8 小时 / 12 小时 / 24 小时 / 不关机 / 自定义 HH:MM），在开机成功后自动设置，防止实例整夜运行产生费用。每日循环建议保持默认"今晚 23:59"。自定义时刻按今天计，当天已过则顺延明天（如 23:00 填 22:30 即明天 22:30）；输入非法时回退"今晚 23:59"并记录警告。
- **到点时实例已在运行**：本轮直接按成功结束，且仍会设置实例定时关机——每日循环即每晚自动关机，否则实例会一直运行下去。
- **关机设置失败**：开机成功但实例定时关机设置失败时，本轮日志提示"请到官网手动设置"，实例仍已开机，轮次按成功结束。
- **停止**：定时开机轮运行中，蹲守页"停止"和蹲守开机页"停止监控"都能停止本轮；已发出的开机请求仍可能完成，请以官网实例状态为准。
- **互斥**：定时开机轮与手动开机监控双向互斥，任一方运行时另一方启动会被拒绝并提示；与手动蹲守、套餐抢购的互斥规则相同，任意时刻不会并发执行付费操作。两个计划时间相近时（如定时开机 07:00 与定时蹲守 07:55），若一轮仍在运行，另一轮到点会跳过当天、次日再试。
