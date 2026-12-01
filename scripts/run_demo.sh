#!/usr/bin/env bash
# 端到端演示：生成十章示例 -> Mock 模型跑完整流水线 -> 打印术语演变树与统计。
set -euo pipefail
cd "$(dirname "$0")/.."

python3 -m wntrans.cli demo "$@"
