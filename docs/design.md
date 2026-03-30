# Script Registry 设计规格

## 概述

用 SQLite+FTS5 管理 Claude Code 生成的脚本，以**用户意图（intent）**为核心，自动关联对话来源、代码快照和版本差异，支持自然语言搜索。

## 核心数据模型

```
用户说了什么 (intent)  →  生成了什么脚本 (script)  →  和哪个脚本相似 (diff)
     ↓                        ↓                          ↓
"把lr调到0.005"         train_v39.py              "v39比v38多了SMOGN增强"
session: abc123         13KB Python
```

### 表结构

**scripts** — 脚本主表
| 字段 | 类型 | 说明 |
|------|------|------|
| id | INTEGER PK | 自增 |
| path | TEXT NOT NULL | 文件绝对路径 |
| name | TEXT NOT NULL | 文件名 |
| language | TEXT | py/sh/js/ts |
| content_snapshot | TEXT | 写入时的完整代码快照 |
| content_hash | TEXT | SHA256，用于检测变更 |
| created_at | TEXT | ISO8601 时间戳 |
| file_exists | INTEGER DEFAULT 1 | 文件是否仍存在 |

**intents** — 用户意图表（一等公民）
| 字段 | 类型 | 说明 |
|------|------|------|
| id | INTEGER PK | 自增 |
| script_id | INTEGER FK | 关联脚本 |
| session_id | TEXT | Claude 对话 ID |
| user_message | TEXT | 用户原始请求（触发脚本生成的最近一条） |
| purpose | TEXT | Claude 对脚本用途的一句话总结 |
| timestamp | TEXT | 消息时间 |

**script_diffs** — 相似脚本差异
| 字段 | 类型 | 说明 |
|------|------|------|
| id | INTEGER PK | 自增 |
| script_a_id | INTEGER FK | 脚本A |
| script_b_id | INTEGER FK | 脚本B |
| similarity | REAL | 0-1 相似度（difflib ratio） |
| diff_summary | TEXT | 自然语言差异描述 |
| unified_diff | TEXT | 标准 unified diff |

**script_lineage** — 版本谱系
| 字段 | 类型 | 说明 |
|------|------|------|
| child_id | INTEGER FK | 子版本 |
| parent_id | INTEGER FK | 父版本 |
| change_summary | TEXT | 变更摘要 |

**scripts_fts** — FTS5 全文索引
索引字段：name, user_message, purpose, diff_summary, content_snippet
tokenizer: trigram case_sensitive 0（支持中英文子串匹配）

## CLI 接口

```bash
sr register <file> [--intent "用户说的话"] [--purpose "一句话用途"] [--session SESSION_ID]
sr search "自然语言查询"          # FTS5 搜索，返回匹配脚本+意图+差异
sr list [--recent N] [--lang py]  # 列出脚本
sr show <id_or_name>              # 详情：意图+代码+相似脚本
sr diff <id1> <id2>               # 对比两个脚本（代码diff + 意图对比）
sr import-history                 # 从历史 session log 批量导入
sr check                          # 检查哪些已注册脚本的文件已被删除/修改
sr stats                          # 统计信息
```

## 自动注册机制

**Claude Code PostToolUse Hook**：
1. 检测 Write/Edit 操作的目标文件后缀为 .py/.sh/.js/.ts
2. 从环境变量 `$CLAUDE_SESSION_ID` 获取当前 session ID
3. 读取当前 session log，提取最近的 user message 作为 intent
4. 调用 `sr register` 注册脚本

**相似度自动检测**：
注册时自动与已有脚本比较文件名相似度（SequenceMatcher）。
相似度 > 0.6 的自动计算 unified diff 并存入 script_diffs。

## 历史导入

扫描 `~/.claude/projects/<project-dir>/*.jsonl`（自动检测最近活跃的项目目录）：
1. 解析每个 session log
2. 提取所有 `type=user` 消息和 `type=assistant` 中的 Write 工具调用
3. 对每个 Write(.py/.sh/.js/.ts)，关联最近的 user message
4. 写入 scripts + intents 表
5. 跨脚本计算相似度和 diff

## 存储估算

| 项目 | 500脚本 | 1000脚本 |
|------|---------|----------|
| 意图文本 | 171 KB | 342 KB |
| 代码快照 | 6.3 MB | 12.6 MB |
| Diff | 1.9 MB | 3.9 MB |
| FTS索引 | 1.9 MB | 3.9 MB |
| **总计** | **~10 MB** | **~21 MB** |

## 文件布局

```
script-registry/
├── sr.py               # CLI 主程序（单文件）
├── registry.db         # SQLite 数据库（gitignore）
├── SKILL.md            # Claude Code skill
├── hooks/
│   └── post-tool-register.sh  # 自动注册 Hook
└── docs/
    └── design.md       # 本文档
```
