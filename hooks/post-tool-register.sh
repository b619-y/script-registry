#!/usr/bin/env bash
# PostToolUse Hook: 检测 Write/Edit 操作并自动注册到 Script Registry
#
# 环境变量（由 Claude Code 注入）:
#   TOOL_NAME — Write 或 Edit
#   TOOL_INPUT — JSON 格式的工具输入
#   CLAUDE_SESSION_ID — 当前会话 ID

set -euo pipefail

SR_DIR="$(cd "$(dirname "$0")/.." && pwd)"
SR_CMD="python3 ${SR_DIR}/sr.py"

# 只处理 Write 和 Edit
if [[ "${TOOL_NAME:-}" != "Write" && "${TOOL_NAME:-}" != "Edit" ]]; then
    exit 0
fi

# 从 TOOL_INPUT 提取 file_path
FILE_PATH=$(echo "${TOOL_INPUT:-}" | python3 -c "
import sys, json
try:
    data = json.load(sys.stdin)
    print(data.get('file_path', ''))
except:
    pass
" 2>/dev/null)

if [[ -z "$FILE_PATH" ]]; then
    exit 0
fi

# 检查文件后缀是否在追踪范围
EXT="${FILE_PATH##*.}"
case ".$EXT" in
    .py|.sh|.js|.ts|.jsx|.tsx|.html|.md|.css|.json|.yaml|.yml|.toml|.xml|.svg|.sql)
        ;;
    *)
        exit 0
        ;;
esac

# 排除 node_modules、.git、skill 文件等
case "$FILE_PATH" in
    */node_modules/*|*/.git/*|*/SKILL.md|*/.claude/*)
        exit 0
        ;;
esac

# 异步注册（不阻塞 Claude）
$SR_CMD register "$FILE_PATH" --session "${CLAUDE_SESSION_ID:-}" >/dev/null 2>&1 &

exit 0
