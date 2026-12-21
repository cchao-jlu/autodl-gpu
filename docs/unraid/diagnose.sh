#!/bin/bash
# gpu-hunter Unraid 网络排查脚本：在 Unraid 终端（或 SSH）上运行
# bash /mnt/user/appdata/gpu-hunter/diagnose.sh  （或拷贝到任意位置执行）
set -u
C=gpu-hunter
line="----------------------------------------"

echo "== 0. 容器状态 =="
docker ps --filter name=$C --format "table {{.Names}}\t{{.Status}}\t{{.Ports}}\t{{.Networks}}"
[ -z "$(docker ps -q --filter name=$C)" ] && { echo "!! 容器未在运行"; exit 1; }
echo "$line"

echo "== 1. 端口映射 =="
docker port $C || echo "!! 没有任何端口映射（多半是 Host Port/Container Port 填错或留空）"
echo "$line"

echo "== 2. 容器内自测（curl 127.0.0.1:7860）=="
docker exec $C python - <<'EOF' 2>/dev/null || docker exec $C sh -c "command -v curl >/dev/null && curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:7860/config || echo no-curl"
import urllib.request
print("HTTP", urllib.request.urlopen("http://127.0.0.1:7860/config", timeout=5).status)
EOF
echo
echo "$line"

echo "== 3. 宿主机自测（curl 127.0.0.1:7860）=="
code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 http://127.0.0.1:7860/config || echo fail)
echo "HTTP $code"
echo "$line"

echo "== 4. 局域网监听 =="
netstat -tlnp 2>/dev/null | grep 7860 || ss -tlnp | grep 7860 || echo "!! 7860 未在宿主机监听"
echo "$line"

echo "== 5. 防火墙 =="
if iptables -L INPUT -n 2>/dev/null | grep -q 7860; then
  echo "!! INPUT 链里有 7860 相关规则，可能被拦："
  iptables -L INPUT -n | grep 7860
else
  echo "INPUT 链无 7860 拦截规则"
fi
echo "$line"

echo "== 6. 从另一台设备访问 =="
echo "在局域网电脑浏览器打开: http://$(hostname -I 2>/dev/null | awk '{print $1}'):7860"
echo "$line"
echo "结论速查："
echo "  第 1 步无映射     → 模板里 Host Port/Container Port 填写有误"
echo "  第 2 步失败       → 应用问题（把输出贴给开发者）"
echo "  第 2 步成、3 步败 → Docker 端口映射故障：删掉容器用模板重建，确认 Network Type=bridge"
echo "  第 3 步成、外部败 → 防火墙/客户端与 NAS 不同网段问题"
