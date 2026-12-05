#!/bin/bash
# macOS 上可以直接雙擊這個檔案
cd "$(dirname "$0")" || exit 1
./install.sh
printf "\n按 Enter 關閉這個視窗…"
read -r _
