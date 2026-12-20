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

在 Unraid 的 Docker 页面 → Add Container 中按以下参数配置：

| 参数 | 值 |
| --- | --- |
| Name | `gpu-hunter` |
| Repository | `gpu-hunter:latest` |
| Network Type | `bridge` |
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
