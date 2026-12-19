#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

find_python() {
  if [[ -x "${SCRIPT_DIR}/runtime/python/bin/python3" ]]; then
    printf '%s\n' "${SCRIPT_DIR}/runtime/python/bin/python3"
    return 0
  fi
  for cmd in python3 python; do
    if command -v "${cmd}" >/dev/null 2>&1; then
      command -v "${cmd}"
      return 0
    fi
  done
  return 1
}

PY_BIN="$(find_python)" || {
  echo "[错误] 未检测到 Python 3，请先安装 Python 3.10+。" >&2
  exit 1
}

echo "==> 正在优雅排空在途请求并停止 Antigravity x Gemini Web Stack..."
if "${PY_BIN}" "${SCRIPT_DIR}/tools/stack-ctl.py" stop --root "${SCRIPT_DIR}" "$@"; then
  echo "[OK] 服务已安全停止。可随时运行 ./start.sh 重新启动。"
else
  echo "[错误] 停止服务过程中出现异常，请手动检查进程状态。" >&2
  exit 1
fi
