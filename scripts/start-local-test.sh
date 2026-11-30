#!/bin/sh
# 本地真实论文测试：Ctrl+C 同时停止 API 与 PDF 文件服务。
set -eu
cd "$(dirname "$0")/.."
.venv/bin/python -m http.server 8765 --bind 127.0.0.1 --directory local/real-paper-tests &
files_pid=$!
trap 'kill "$files_pid" 2>/dev/null || true' EXIT INT TERM
DATA_DIR="$PWD/local/runtime" ALLOW_PRIVATE_URLS=true .venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8080
