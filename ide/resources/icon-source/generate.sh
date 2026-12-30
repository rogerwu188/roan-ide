#!/bin/bash
# ROAN IDE icons: 深色底（#171826 → #090A10）+ 白色 R + 靛紫光标（#6F66FF），读作 R_
# 用法: bash resources/icon-source/generate.sh  （需要 Pillow 和 librsvg；Linux / macOS 均可生成全部成品，含 .icns）
# 指定解释器: PYTHON=/usr/bin/python3 bash resources/icon-source/generate.sh
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(dirname "$(dirname "$SCRIPT_DIR")")"
"${PYTHON:-python3}" "$SCRIPT_DIR/generate-icons.py" "$PROJECT_DIR"
