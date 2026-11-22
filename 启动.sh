#!/bin/bash
# 照片拼版打印工具启动脚本（双击运行）
cd "$(dirname "$0")"
exec python3 photo_nest.py "$@"
