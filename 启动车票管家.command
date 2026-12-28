#!/bin/bash
# 双击此文件即可启动「车票管家 · Qmail-Ticket」本地桌面 Web 应用

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR" || exit 1

# 如果车票管家已在运行（通过 /api/health 严格校验，避免其他程序占端口误判），直接打开浏览器
if [ -f /tmp/qmail-ticket-port ]; then
  RUNNING_PORT="$(cat /tmp/qmail-ticket-port 2>/dev/null)"
  if [ -n "$RUNNING_PORT" ] && curl -sf --max-time 1 "http://127.0.0.1:${RUNNING_PORT}/api/health" 2>/dev/null | grep -q '"qmail-ticket"'; then
    open "http://127.0.0.1:${RUNNING_PORT}"
    exit 0
  fi
fi

# 自动查找安装了 fitz (PyMuPDF) 和 PIL (Pillow) 的 Python 解释器
# 注意：Finder 双击 .command 时不会加载 ~/.zshrc，因此显式探测常见 Homebrew / 系统路径
PYTHON_BIN=""
for cand in \
  /opt/homebrew/opt/python@3.12/libexec/bin/python3 \
  /opt/homebrew/bin/python3.12 \
  /opt/homebrew/bin/python3.11 \
  /opt/homebrew/bin/python3.13 \
  /opt/homebrew/bin/python3 \
  /usr/local/bin/python3 \
  "$(which python3 2>/dev/null)" \
  /usr/bin/python3; do
  if [ -n "$cand" ] && [ -x "$cand" ] && "$cand" -c "import fitz, PIL" >/dev/null 2>&1; then
    PYTHON_BIN="$cand"
    break
  fi
done

if [ -z "$PYTHON_BIN" ]; then
  echo "错误：未找到已安装 PyMuPDF (fitz) 和 Pillow (PIL) 的 Python3 环境。"
  echo "请先运行: pip3 install PyMuPDF Pillow"
  read -r -p "按回车键关闭..."
  exit 1
fi

echo "使用 Python: $PYTHON_BIN"
echo "正在启动车票管家 Web 应用..."
"$PYTHON_BIN" -m qmail_ticket.web_server
EXIT_CODE=$?
if [ $EXIT_CODE -ne 0 ]; then
  echo "服务异常退出 (code=$EXIT_CODE)"
  read -r -p "按回车键关闭..."
fi
