#!/bin/bash
# ROAN IDE icons: 主色 #4f46e5，标记 >_
# 用法: bash resources/icon-source/generate.sh  （需要 macOS sips/iconutil 生成 .icns；纯 Python 生成 PNG/ICO）
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(dirname "$(dirname "$SCRIPT_DIR")")"
python3 "$SCRIPT_DIR/generate-icons.py" "$PROJECT_DIR"
