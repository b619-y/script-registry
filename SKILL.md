---
name: script-registry
description: 用 SQLite+FTS5 管理 Claude 生成的脚本/文件，以用户意图为核心，支持自然语言搜索
---

# Script Registry

管理 Claude 生成的脚本和文件的注册表。核心理念：**以用户说的话（intent）为一等公民**，脚本是意图的产物。

## CLI 位置

```bash
sr <command>
# 或: python3 /path/to/script-registry/sr.py <command>
```

## 常用命令

### 搜索（最常用）
```bash
sr search "训练脚本"          # 自然语言搜索
sr search "分治 Group1"      # 多关键词
sr search "周报生成"          # 搜意图/用途/文件名/代码
```

### 查看详情
```bash
sr show 78                    # 按 ID
sr show step12_22_train.py    # 按文件名
sr show 78 --code             # 含代码快照
```

### 对比两个脚本
```bash
sr diff 78 97                 # 显示意图对比 + 代码 diff
```

### 列出
```bash
sr list                       # 最近 20 个
sr list -n 50 --lang python   # 按语言过滤
```

### 手动注册
```bash
sr register /path/to/script.py --intent "用户请求" --purpose "一句话用途"
```

### 维护
```bash
sr check                      # 检查文件是否还存在
sr stats                      # 统计信息
sr import-history             # 从历史 session 重新导入
```

## 自动注册

已配置 PostToolUse Hook：每次 Claude Write/Edit 以下类型文件时自动注册：
- 脚本：.py .sh .js .ts .jsx .tsx
- 文档：.html .md .css .json .yaml .yml .toml .xml .svg .sql

自动提取当前 session 最近的 user message 作为 intent。

## 用户要求搜索脚本时

1. 用 `sr search "用户的描述"` 搜索
2. 展示结果时包含：文件名、意图原文、会话 ID、相似脚本
3. 如果用户想看代码，用 `sr show <id> --code`
4. 如果用户想对比，用 `sr diff <id1> <id2>`

## 数据库位置

`<script-registry>/registry.db` — SQLite 单文件，可通过 `SR_DB` 环境变量自定义路径
