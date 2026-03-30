#!/usr/bin/env python3
"""Script Registry — 用 SQLite+FTS5 管理 Claude 生成的脚本，以用户意图为核心。"""

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import textwrap
from datetime import datetime, timezone
from difflib import SequenceMatcher, unified_diff
from pathlib import Path

def _detect_session_dir() -> Path:
    """自动检测 Claude Code session log 目录。

    Claude Code 将 session log 存储在 ~/.claude/projects/ 下，
    子目录名为工作目录路径（/ 替换为 -）。自动选择最近活跃的项目目录。
    """
    projects_dir = Path.home() / ".claude" / "projects"
    if not projects_dir.exists():
        return projects_dir
    # 找最近修改的项目目录（含 .jsonl 文件的）
    candidates = []
    for d in projects_dir.iterdir():
        if d.is_dir() and any(d.glob("*.jsonl")):
            latest = max(f.stat().st_mtime for f in d.glob("*.jsonl"))
            candidates.append((latest, d))
    if candidates:
        candidates.sort(reverse=True)
        return candidates[0][1]
    return projects_dir


# ── 配置（均可通过环境变量覆盖） ────────────────────────────────────────────
DB_PATH = Path(os.environ.get("SR_DB", str(Path(__file__).resolve().parent / "registry.db")))
SESSION_LOG_DIR = Path(os.environ.get("SR_SESSION_DIR", "")) if os.environ.get("SR_SESSION_DIR") else _detect_session_dir()
# 脚本类
SCRIPT_EXTENSIONS = {".py", ".sh", ".js", ".ts", ".jsx", ".tsx"}
# 文档/报告类
DOC_EXTENSIONS = {".html", ".md", ".css", ".json", ".yaml", ".yml", ".toml", ".xml", ".svg", ".sql"}
# 全部可追踪的文件类型
ALL_EXTENSIONS = SCRIPT_EXTENSIONS | DOC_EXTENSIONS
SIMILARITY_THRESHOLD = 0.6

# ── Database ──────────────────────────────────────────────────────────────────

def get_db():
    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA foreign_keys=ON")
    return db


def init_db():
    db = get_db()
    db.executescript("""
    CREATE TABLE IF NOT EXISTS scripts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        path TEXT NOT NULL,
        name TEXT NOT NULL,
        language TEXT,
        content_snapshot TEXT,
        content_hash TEXT,
        created_at TEXT NOT NULL,
        file_exists INTEGER DEFAULT 1
    );

    CREATE TABLE IF NOT EXISTS intents (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        script_id INTEGER NOT NULL REFERENCES scripts(id),
        session_id TEXT,
        user_message TEXT,
        purpose TEXT,
        timestamp TEXT
    );

    CREATE TABLE IF NOT EXISTS script_diffs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        script_a_id INTEGER NOT NULL REFERENCES scripts(id),
        script_b_id INTEGER NOT NULL REFERENCES scripts(id),
        similarity REAL,
        diff_summary TEXT,
        unified_diff TEXT
    );

    CREATE TABLE IF NOT EXISTS script_lineage (
        child_id INTEGER NOT NULL REFERENCES scripts(id),
        parent_id INTEGER NOT NULL REFERENCES scripts(id),
        change_summary TEXT,
        PRIMARY KEY (child_id, parent_id)
    );

    CREATE INDEX IF NOT EXISTS idx_scripts_name ON scripts(name);
    CREATE INDEX IF NOT EXISTS idx_scripts_path ON scripts(path);
    CREATE INDEX IF NOT EXISTS idx_intents_script ON intents(script_id);
    CREATE INDEX IF NOT EXISTS idx_intents_session ON intents(session_id);
    CREATE INDEX IF NOT EXISTS idx_diffs_a ON script_diffs(script_a_id);
    CREATE INDEX IF NOT EXISTS idx_diffs_b ON script_diffs(script_b_id);
    """)

    # FTS5 虚拟表 — trigram tokenizer 支持任意子串匹配（中英文均可，最少3字符）
    try:
        db.execute("""
        CREATE VIRTUAL TABLE scripts_fts USING fts5(
            script_id,
            name,
            user_message,
            purpose,
            diff_summary,
            content_snippet,
            tokenize='trigram case_sensitive 0'
        );
        """)
    except sqlite3.OperationalError:
        pass  # 已存在

    db.commit()
    db.close()


# ── Helpers ───────────────────────────────────────────────────────────────────

def sha256(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]


def detect_language(path: str) -> str:
    ext = Path(path).suffix.lower()
    return {
        ".py": "python", ".sh": "bash", ".js": "javascript",
        ".ts": "typescript", ".jsx": "react-jsx", ".tsx": "react-tsx",
        ".html": "html", ".md": "markdown", ".css": "css",
        ".json": "json", ".yaml": "yaml", ".yml": "yaml",
        ".toml": "toml", ".xml": "xml", ".svg": "svg", ".sql": "sql",
    }.get(ext, ext.lstrip("."))


def content_snippet(code: str, max_lines: int = 20) -> str:
    """提取代码前 N 行作为搜索摘要。"""
    lines = code.split("\n")[:max_lines]
    return "\n".join(lines)


def find_similar_scripts(db, name: str, content: str, exclude_id: int = None):
    """找到文件名或内容相似的已有脚本。"""
    results = []
    rows = db.execute("SELECT id, name, content_snapshot FROM scripts WHERE id != ?",
                       (exclude_id or -1,)).fetchall()
    for row in rows:
        # 文件名相似度
        name_sim = SequenceMatcher(None, name, row["name"]).ratio()
        # 内容相似度（取前 200 行比较，避免大文件太慢）
        a_lines = content.split("\n")[:200]
        b_lines = (row["content_snapshot"] or "").split("\n")[:200]
        content_sim = SequenceMatcher(None, a_lines, b_lines).ratio()
        # 综合相似度：内容权重更高
        combined = name_sim * 0.3 + content_sim * 0.7
        if combined >= SIMILARITY_THRESHOLD:
            diff_lines = list(unified_diff(
                b_lines, a_lines,
                fromfile=row["name"], tofile=name,
                lineterm=""
            ))
            results.append({
                "id": row["id"],
                "name": row["name"],
                "similarity": round(combined, 3),
                "unified_diff": "\n".join(diff_lines[:100]),  # 限制 diff 大小
            })
    return sorted(results, key=lambda x: -x["similarity"])


def extract_session_context(session_id: str):
    """从 session log 提取最近的 user message。"""
    if not session_id:
        return None, None
    log_file = SESSION_LOG_DIR / f"{session_id}.jsonl"
    if not log_file.exists():
        return None, None
    last_user_msg = None
    last_ts = None
    with open(log_file) as f:
        for line in f:
            try:
                obj = json.loads(line.strip())
            except (json.JSONDecodeError, ValueError):
                continue
            if obj.get("type") == "user":
                msg = obj.get("message", {}).get("content", "")
                if isinstance(msg, str) and msg and len(msg) < 2000:
                    # 跳过系统消息和 teammate 消息
                    if not msg.startswith("<teammate-message") and not msg.startswith("<task-notification"):
                        last_user_msg = msg
                        last_ts = obj.get("timestamp", "")
    return last_user_msg, last_ts


def update_fts(db, script_id: int):
    """更新 FTS 索引。"""
    script = db.execute("SELECT name FROM scripts WHERE id = ?", (script_id,)).fetchone()
    intents = db.execute("SELECT user_message, purpose FROM intents WHERE script_id = ?",
                          (script_id,)).fetchall()
    diffs = db.execute("""
        SELECT diff_summary FROM script_diffs
        WHERE script_a_id = ? OR script_b_id = ?
    """, (script_id, script_id)).fetchall()

    user_messages = " ".join(i["user_message"] or "" for i in intents)
    purposes = " ".join(i["purpose"] or "" for i in intents)
    diff_summaries = " ".join(d["diff_summary"] or "" for d in diffs)

    code = db.execute("SELECT content_snapshot FROM scripts WHERE id = ?",
                       (script_id,)).fetchone()
    snippet = content_snippet(code["content_snapshot"] or "", 30)

    # 删除旧记录再插入
    db.execute("DELETE FROM scripts_fts WHERE script_id = ?", (str(script_id),))
    db.execute("""
        INSERT INTO scripts_fts (script_id, name, user_message, purpose, diff_summary, content_snippet)
        VALUES (?, ?, ?, ?, ?, ?)
    """, (str(script_id), script["name"], user_messages, purposes, diff_summaries, snippet))


# ── Commands ──────────────────────────────────────────────────────────────────

def cmd_register(args):
    """注册一个脚本到注册表。"""
    init_db()
    db = get_db()

    file_path = os.path.abspath(args.file)
    if not os.path.exists(file_path):
        print(f"错误: 文件不存在 {file_path}", file=sys.stderr)
        return 1

    name = os.path.basename(file_path)
    content = open(file_path).read()
    chash = sha256(content)

    # 检查是否已注册同路径同hash（避免重复）
    existing = db.execute(
        "SELECT id FROM scripts WHERE path = ? AND content_hash = ?",
        (file_path, chash)
    ).fetchone()
    if existing:
        print(f"已存在: {name} (id={existing['id']}, 内容未变)")
        # 但如果有新的 intent 仍然添加
        if args.intent:
            db.execute("""
                INSERT INTO intents (script_id, session_id, user_message, purpose, timestamp)
                VALUES (?, ?, ?, ?, ?)
            """, (existing["id"], args.session, args.intent, args.purpose,
                  datetime.now(timezone.utc).isoformat()))
            update_fts(db, existing["id"])
            db.commit()
            print(f"  新增 intent: {args.intent[:80]}")
        db.close()
        return 0

    # 检查同路径不同hash（文件更新）
    prev = db.execute(
        "SELECT id FROM scripts WHERE path = ? ORDER BY id DESC LIMIT 1",
        (file_path,)
    ).fetchone()

    # 插入脚本
    now = datetime.now(timezone.utc).isoformat()
    cur = db.execute("""
        INSERT INTO scripts (path, name, language, content_snapshot, content_hash, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
    """, (file_path, name, detect_language(file_path), content, chash, now))
    script_id = cur.lastrowid

    # 插入 intent
    intent_msg = args.intent
    intent_ts = now
    if not intent_msg and args.session:
        intent_msg, intent_ts = extract_session_context(args.session)
    if intent_msg:
        db.execute("""
            INSERT INTO intents (script_id, session_id, user_message, purpose, timestamp)
            VALUES (?, ?, ?, ?, ?)
        """, (script_id, args.session, intent_msg, args.purpose, intent_ts or now))

    # 建立 lineage（同路径的上一个版本）
    if prev:
        db.execute("""
            INSERT OR IGNORE INTO script_lineage (child_id, parent_id, change_summary)
            VALUES (?, ?, ?)
        """, (script_id, prev["id"], f"文件更新: {name}"))

    # 自动检测相似脚本
    similar = find_similar_scripts(db, name, content, exclude_id=script_id)
    for s in similar[:5]:  # 最多记录 5 个相似
        db.execute("""
            INSERT INTO script_diffs (script_a_id, script_b_id, similarity, unified_diff)
            VALUES (?, ?, ?, ?)
        """, (script_id, s["id"], s["similarity"], s["unified_diff"]))

    update_fts(db, script_id)
    db.commit()

    print(f"已注册: {name} (id={script_id})")
    if intent_msg:
        print(f"  意图: {intent_msg[:100]}")
    if similar:
        names = ", ".join(s["name"] + "({:.0%})".format(s["similarity"]) for s in similar[:3])
        print(f"  相似脚本: {names}")

    db.close()
    return 0


def _hybrid_search(db, query: str, limit: int = 10):
    """混合搜索：FTS5 trigram（≥3字符子串匹配） + LIKE 兜底（短词）。

    trigram tokenizer 要求最少 3 字符匹配。对于 2 字中文（训练、分治）
    或 2 字符英文（lr），用 LIKE 补充搜索。结果去重合并。
    """
    import re
    seen_ids = set()
    results = []

    # 拆分查询为 token：中文长词自动切为 2 字 bigram
    raw_tokens = re.findall(r'[\u4e00-\u9fff]+|[a-zA-Z0-9_.\-]+', query)
    tokens = []
    for t in raw_tokens:
        if re.match(r'[\u4e00-\u9fff]', t) and len(t) > 2:
            # 中文长词拆为 2 字 bigram: "分治训练" → ["分治", "治训", "训练"]
            for i in range(len(t) - 1):
                tokens.append(t[i:i+2])
        else:
            tokens.append(t)
    tokens = list(dict.fromkeys(tokens))  # 去重保序

    # 策略1: FTS5 trigram — 对 ≥3 字符的 token 做子串匹配
    long_tokens = [t for t in tokens if len(t) >= 3]
    if long_tokens:
        fts_query = " OR ".join(f'"{t}"' for t in long_tokens)
        try:
            rows = db.execute("""
                SELECT f.script_id, f.name, f.user_message, f.purpose, rank
                FROM scripts_fts f
                WHERE scripts_fts MATCH ?
                ORDER BY rank
                LIMIT ?
            """, (fts_query, limit)).fetchall()
            for r in rows:
                sid = int(r["script_id"])
                if sid not in seen_ids:
                    seen_ids.add(sid)
                    results.append(sid)
        except Exception:
            pass

    # 策略2: LIKE 兜底 — 对所有 token（尤其短的）在 intents 和 scripts 表搜索
    for token in tokens:
        like = f"%{token}%"
        # 搜 intent
        rows = db.execute("""
            SELECT DISTINCT i.script_id FROM intents i
            WHERE i.user_message LIKE ? OR i.purpose LIKE ?
            LIMIT ?
        """, (like, like, limit)).fetchall()
        for r in rows:
            if r["script_id"] not in seen_ids:
                seen_ids.add(r["script_id"])
                results.append(r["script_id"])

        # 搜脚本名
        rows = db.execute("""
            SELECT id FROM scripts WHERE name LIKE ? LIMIT ?
        """, (like, limit)).fetchall()
        for r in rows:
            if r["id"] not in seen_ids:
                seen_ids.add(r["id"])
                results.append(r["id"])

    return results[:limit]


def cmd_search(args):
    """自然语言搜索脚本。"""
    init_db()
    db = get_db()
    query = args.query

    script_ids = _hybrid_search(db, query, args.limit)

    if not script_ids:
        print(f"未找到匹配「{query}」的脚本")
        db.close()
        return 0

    print(f"找到 {len(script_ids)} 个匹配:\n")
    for sid in script_ids:
        script = db.execute("SELECT * FROM scripts WHERE id = ?", (sid,)).fetchone()
        if not script:
            continue

        exists = "✓" if script["file_exists"] and os.path.exists(script["path"]) else "✗"
        print(f"  [{sid}] {exists} {script['name']}  ({script['language']})")
        print(f"      路径: {script['path']}")
        print(f"      时间: {script['created_at'][:19]}")

        # 显示 intent
        intents = db.execute(
            "SELECT user_message, session_id FROM intents WHERE script_id = ? ORDER BY id DESC LIMIT 1",
            (sid,)
        ).fetchone()
        if intents and intents["user_message"]:
            msg = intents["user_message"][:120]
            print(f"      意图: {msg}")
            if intents["session_id"]:
                print(f"      会话: {intents['session_id'][:12]}...")

        # 显示相似脚本
        diffs = db.execute("""
            SELECT script_b_id, similarity, diff_summary FROM script_diffs
            WHERE script_a_id = ? ORDER BY similarity DESC LIMIT 2
        """, (sid,)).fetchall()
        if diffs:
            for d in diffs:
                other = db.execute("SELECT name FROM scripts WHERE id = ?",
                                    (d["script_b_id"],)).fetchone()
                if other:
                    summary = f" — {d['diff_summary']}" if d["diff_summary"] else ""
                    print(f"      相似: {other['name']} ({d['similarity']:.0%}){summary}")

        print()

    db.close()
    return 0


def cmd_list(args):
    """列出已注册脚本。"""
    init_db()
    db = get_db()

    where = "1=1"
    params = []
    if args.lang:
        where += " AND language = ?"
        params.append(args.lang)

    order = "id DESC"
    limit = args.recent or 20

    rows = db.execute(f"""
        SELECT s.id, s.name, s.path, s.language, s.created_at, s.file_exists,
               (SELECT user_message FROM intents WHERE script_id = s.id ORDER BY id DESC LIMIT 1) AS intent
        FROM scripts s
        WHERE {where}
        ORDER BY {order}
        LIMIT ?
    """, params + [limit]).fetchall()

    if not rows:
        print("注册表为空")
        db.close()
        return 0

    print(f"最近 {len(rows)} 个脚本:\n")
    for r in rows:
        exists = "✓" if r["file_exists"] and os.path.exists(r["path"]) else "✗"
        intent = r["intent"][:80] + "..." if r["intent"] and len(r["intent"]) > 80 else (r["intent"] or "")
        print(f"  [{r['id']:3d}] {exists} {r['name']:<35s} {r['language']:<10s} {r['created_at'][:10]}")
        if intent:
            print(f"        └─ {intent}")
    print()

    total = db.execute("SELECT COUNT(*) as c FROM scripts").fetchone()["c"]
    print(f"共 {total} 个脚本已注册")
    db.close()
    return 0


def cmd_show(args):
    """显示脚本详情。"""
    init_db()
    db = get_db()

    # 按 id 或 name 查找
    try:
        sid = int(args.target)
        script = db.execute("SELECT * FROM scripts WHERE id = ?", (sid,)).fetchone()
    except ValueError:
        script = db.execute("SELECT * FROM scripts WHERE name = ? ORDER BY id DESC LIMIT 1",
                             (args.target,)).fetchone()

    if not script:
        print(f"未找到: {args.target}", file=sys.stderr)
        return 1

    exists = os.path.exists(script["path"])
    print(f"=== {script['name']} (id={script['id']}) ===")
    print(f"路径:     {script['path']}")
    print(f"语言:     {script['language']}")
    print(f"注册时间: {script['created_at'][:19]}")
    print(f"内容hash: {script['content_hash']}")
    print(f"文件状态: {'存在' if exists else '已删除/移动'}")

    # 所有 intents
    intents = db.execute(
        "SELECT * FROM intents WHERE script_id = ? ORDER BY id", (script["id"],)
    ).fetchall()
    if intents:
        print(f"\n── 意图记录 ({len(intents)} 条) ──")
        for i in intents:
            print(f"  [{i['timestamp'][:19] if i['timestamp'] else '?'}] {i['user_message'][:200] if i['user_message'] else '(无)'}")
            if i["purpose"]:
                print(f"    用途: {i['purpose']}")
            if i["session_id"]:
                print(f"    会话: {i['session_id']}")

    # 版本谱系
    parents = db.execute("""
        SELECT p.id, p.name, l.change_summary
        FROM script_lineage l JOIN scripts p ON l.parent_id = p.id
        WHERE l.child_id = ?
    """, (script["id"],)).fetchall()
    children = db.execute("""
        SELECT c.id, c.name, l.change_summary
        FROM script_lineage l JOIN scripts c ON l.child_id = c.id
        WHERE l.parent_id = ?
    """, (script["id"],)).fetchall()
    if parents or children:
        print(f"\n── 版本谱系 ──")
        for p in parents:
            print(f"  ← 基于: [{p['id']}] {p['name']}  {p['change_summary'] or ''}")
        for c in children:
            print(f"  → 衍生: [{c['id']}] {c['name']}  {c['change_summary'] or ''}")

    # 相似脚本
    diffs = db.execute("""
        SELECT d.*, s.name AS other_name
        FROM script_diffs d JOIN scripts s ON d.script_b_id = s.id
        WHERE d.script_a_id = ?
        ORDER BY d.similarity DESC
    """, (script["id"],)).fetchall()
    if diffs:
        print(f"\n── 相似脚本 ──")
        for d in diffs:
            print(f"  {d['other_name']} (相似度 {d['similarity']:.0%})")
            if d["diff_summary"]:
                print(f"    {d['diff_summary']}")

    # 代码预览
    if args.code and script["content_snapshot"]:
        lines = script["content_snapshot"].split("\n")
        print(f"\n── 代码快照 ({len(lines)} 行) ──")
        for i, line in enumerate(lines[:50], 1):
            print(f"  {i:4d} │ {line}")
        if len(lines) > 50:
            print(f"  ... 省略 {len(lines) - 50} 行")

    db.close()
    return 0


def cmd_diff(args):
    """对比两个脚本。"""
    init_db()
    db = get_db()

    def resolve(target):
        try:
            return db.execute("SELECT * FROM scripts WHERE id = ?", (int(target),)).fetchone()
        except ValueError:
            return db.execute("SELECT * FROM scripts WHERE name = ? ORDER BY id DESC LIMIT 1",
                               (target,)).fetchone()

    a = resolve(args.a)
    b = resolve(args.b)
    if not a or not b:
        print("未找到指定脚本", file=sys.stderr)
        return 1

    # 意图对比
    intent_a = db.execute(
        "SELECT user_message FROM intents WHERE script_id = ? ORDER BY id DESC LIMIT 1",
        (a["id"],)
    ).fetchone()
    intent_b = db.execute(
        "SELECT user_message FROM intents WHERE script_id = ? ORDER BY id DESC LIMIT 1",
        (b["id"],)
    ).fetchone()

    print(f"=== 对比 ===\n")
    print(f"  A: [{a['id']}] {a['name']}  ({a['created_at'][:10]})")
    print(f"  B: [{b['id']}] {b['name']}  ({b['created_at'][:10]})")

    print(f"\n── 意图对比 ──")
    print(f"  A 意图: {(intent_a['user_message'] or '(无)')[:200] if intent_a else '(无)'}")
    print(f"  B 意图: {(intent_b['user_message'] or '(无)')[:200] if intent_b else '(无)'}")

    # 代码 diff
    a_lines = (a["content_snapshot"] or "").split("\n")
    b_lines = (b["content_snapshot"] or "").split("\n")
    sim = SequenceMatcher(None, a_lines[:200], b_lines[:200]).ratio()
    print(f"\n── 代码相似度: {sim:.0%} ──")

    diff_lines = list(unified_diff(
        a_lines, b_lines,
        fromfile=a["name"], tofile=b["name"],
        lineterm=""
    ))
    if diff_lines:
        print()
        for line in diff_lines[:80]:
            print(f"  {line}")
        if len(diff_lines) > 80:
            print(f"  ... 省略 {len(diff_lines) - 80} 行")
    else:
        print("  代码完全相同")

    db.close()
    return 0


def cmd_import_history(args):
    """从历史 session log 批量导入脚本。"""
    init_db()
    db = get_db()

    log_files = sorted(SESSION_LOG_DIR.glob("*.jsonl"), key=os.path.getmtime, reverse=True)
    if args.limit:
        log_files = log_files[:args.limit]

    total_imported = 0
    total_skipped = 0

    print(f"扫描 {len(log_files)} 个 session log...")

    for log_file in log_files:
        session_id = log_file.stem
        last_user_msg = None
        last_user_ts = None

        try:
            with open(log_file) as f:
                for line in f:
                    try:
                        obj = json.loads(line.strip())
                    except (json.JSONDecodeError, ValueError):
                        continue

                    # 追踪 user messages
                    if obj.get("type") == "user":
                        msg = obj.get("message", {}).get("content", "")
                        if isinstance(msg, str) and msg and len(msg) < 2000:
                            if not msg.startswith("<teammate-message") and not msg.startswith("<task-notification"):
                                last_user_msg = msg
                                last_user_ts = obj.get("timestamp", "")

                    # 检测 Write 脚本
                    if obj.get("type") == "assistant":
                        content = obj.get("message", {}).get("content", [])
                        if not isinstance(content, list):
                            continue
                        for block in content:
                            if not isinstance(block, dict):
                                continue
                            if block.get("type") != "tool_use":
                                continue
                            if block.get("name") != "Write":
                                continue

                            inp = block.get("input", {})
                            file_path = inp.get("file_path", "")
                            code = inp.get("content", "")

                            if not file_path or not code:
                                continue
                            if Path(file_path).suffix.lower() not in ALL_EXTENSIONS:
                                continue

                            name = os.path.basename(file_path)
                            chash = sha256(code)
                            ts = obj.get("timestamp", datetime.now(timezone.utc).isoformat())

                            # 去重
                            existing = db.execute(
                                "SELECT id FROM scripts WHERE path = ? AND content_hash = ?",
                                (file_path, chash)
                            ).fetchone()
                            if existing:
                                total_skipped += 1
                                continue

                            # 插入
                            cur = db.execute("""
                                INSERT INTO scripts (path, name, language, content_snapshot, content_hash, created_at, file_exists)
                                VALUES (?, ?, ?, ?, ?, ?, ?)
                            """, (file_path, name, detect_language(file_path), code, chash, ts,
                                  1 if os.path.exists(file_path) else 0))
                            script_id = cur.lastrowid

                            # 关联 intent
                            if last_user_msg:
                                db.execute("""
                                    INSERT INTO intents (script_id, session_id, user_message, timestamp)
                                    VALUES (?, ?, ?, ?)
                                """, (script_id, session_id, last_user_msg, last_user_ts or ts))

                            # lineage: 同路径上一个版本
                            prev = db.execute(
                                "SELECT id FROM scripts WHERE path = ? AND id < ? ORDER BY id DESC LIMIT 1",
                                (file_path, script_id)
                            ).fetchone()
                            if prev:
                                db.execute("""
                                    INSERT OR IGNORE INTO script_lineage (child_id, parent_id, change_summary)
                                    VALUES (?, ?, ?)
                                """, (script_id, prev["id"], f"文件更新: {name}"))

                            total_imported += 1

        except Exception as e:
            print(f"  跳过 {session_id}: {e}", file=sys.stderr)
            continue

    db.commit()

    # 批量计算相似度
    if total_imported > 0:
        print(f"\n导入完成: {total_imported} 个新脚本, {total_skipped} 个跳过(已存在)")
        print("正在计算相似度...")
        _compute_all_similarities(db)
        print("正在构建 FTS 索引...")
        _rebuild_fts(db)

    db.commit()
    db.close()

    print(f"\n完成! 共导入 {total_imported} 个脚本")
    return 0


def _compute_all_similarities(db):
    """批量计算所有脚本之间的相似度。"""
    scripts = db.execute("SELECT id, name, content_snapshot FROM scripts").fetchall()
    count = 0
    for i, a in enumerate(scripts):
        for b in scripts[i+1:]:
            name_sim = SequenceMatcher(None, a["name"], b["name"]).ratio()
            # 只对文件名相似的做内容比较（节省时间）
            if name_sim < 0.4:
                continue
            a_lines = (a["content_snapshot"] or "").split("\n")[:200]
            b_lines = (b["content_snapshot"] or "").split("\n")[:200]
            content_sim = SequenceMatcher(None, a_lines, b_lines).ratio()
            combined = name_sim * 0.3 + content_sim * 0.7
            if combined >= SIMILARITY_THRESHOLD:
                # 检查是否已存在
                existing = db.execute(
                    "SELECT id FROM script_diffs WHERE script_a_id = ? AND script_b_id = ?",
                    (a["id"], b["id"])
                ).fetchone()
                if existing:
                    continue
                diff_lines = list(unified_diff(
                    a_lines, b_lines,
                    fromfile=a["name"], tofile=b["name"],
                    lineterm=""
                ))
                db.execute("""
                    INSERT INTO script_diffs (script_a_id, script_b_id, similarity, unified_diff)
                    VALUES (?, ?, ?, ?)
                """, (a["id"], b["id"], combined, "\n".join(diff_lines[:100])))
                count += 1
    print(f"  找到 {count} 对相似脚本")


def _rebuild_fts(db):
    """重建全部 FTS 索引。"""
    db.execute("DELETE FROM scripts_fts")
    scripts = db.execute("SELECT id FROM scripts").fetchall()
    for s in scripts:
        update_fts(db, s["id"])
    db.commit()
    print(f"  已索引 {len(scripts)} 个脚本")


def cmd_check(args):
    """检查已注册脚本的文件状态。"""
    init_db()
    db = get_db()
    rows = db.execute("SELECT id, name, path, file_exists FROM scripts").fetchall()

    changed = 0
    for r in rows:
        exists = os.path.exists(r["path"])
        if exists != bool(r["file_exists"]):
            db.execute("UPDATE scripts SET file_exists = ? WHERE id = ?",
                       (1 if exists else 0, r["id"]))
            status = "恢复" if exists else "已删除"
            print(f"  [{r['id']}] {r['name']}: {status}")
            changed += 1

    db.commit()
    db.close()
    if changed:
        print(f"\n更新了 {changed} 个脚本状态")
    else:
        print("所有脚本状态正常")
    return 0


def cmd_stats(args):
    """显示统计信息。"""
    init_db()
    db = get_db()

    total = db.execute("SELECT COUNT(*) as c FROM scripts").fetchone()["c"]
    with_intent = db.execute("""
        SELECT COUNT(DISTINCT script_id) as c FROM intents WHERE user_message IS NOT NULL
    """).fetchone()["c"]
    languages = db.execute("""
        SELECT language, COUNT(*) as c FROM scripts GROUP BY language ORDER BY c DESC
    """).fetchall()
    similar_pairs = db.execute("SELECT COUNT(*) as c FROM script_diffs").fetchone()["c"]
    existing = db.execute("SELECT COUNT(*) as c FROM scripts WHERE file_exists = 1").fetchone()["c"]
    sessions = db.execute("SELECT COUNT(DISTINCT session_id) as c FROM intents WHERE session_id IS NOT NULL").fetchone()["c"]

    # DB size
    db_size = os.path.getsize(DB_PATH) if DB_PATH.exists() else 0

    print(f"=== Script Registry 统计 ===\n")
    print(f"  脚本总数:       {total}")
    print(f"  有意图记录:     {with_intent}")
    print(f"  文件仍存在:     {existing}")
    print(f"  关联会话数:     {sessions}")
    print(f"  相似脚本对:     {similar_pairs}")
    print(f"  数据库大小:     {db_size / 1024:.0f} KB")
    print(f"\n  语言分布:")
    for l in languages:
        print(f"    {l['language'] or '未知':<12s} {l['c']}")

    db.close()
    return 0


# ── CLI ───────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        prog="sr",
        description="Script Registry — 用自然语言管理 Claude 生成的脚本"
    )
    sub = parser.add_subparsers(dest="command")

    # register
    p = sub.add_parser("register", aliases=["reg", "r"], help="注册脚本")
    p.add_argument("file", help="脚本文件路径")
    p.add_argument("--intent", "-i", help="用户意图/请求原文")
    p.add_argument("--purpose", "-p", help="脚本用途一句话")
    p.add_argument("--session", "-s", help="Claude session ID")

    # search
    p = sub.add_parser("search", aliases=["s", "find"], help="自然语言搜索")
    p.add_argument("query", help="搜索关键词")
    p.add_argument("--limit", "-n", type=int, default=10, help="最大结果数")

    # list
    p = sub.add_parser("list", aliases=["ls", "l"], help="列出脚本")
    p.add_argument("--recent", "-n", type=int, default=20, help="显示最近N个")
    p.add_argument("--lang", help="按语言过滤")

    # show
    p = sub.add_parser("show", help="显示脚本详情")
    p.add_argument("target", help="脚本ID或文件名")
    p.add_argument("--code", "-c", action="store_true", help="显示代码快照")

    # diff
    p = sub.add_parser("diff", help="对比两个脚本")
    p.add_argument("a", help="脚本A的ID或文件名")
    p.add_argument("b", help="脚本B的ID或文件名")

    # import-history
    p = sub.add_parser("import-history", aliases=["import"], help="从历史session导入")
    p.add_argument("--limit", "-n", type=int, help="只扫描最近N个session")

    # check
    sub.add_parser("check", help="检查文件状态")

    # stats
    sub.add_parser("stats", help="统计信息")

    args = parser.parse_args()
    if not args.command:
        parser.print_help()
        return 1

    cmd_map = {
        "register": cmd_register, "reg": cmd_register, "r": cmd_register,
        "search": cmd_search, "s": cmd_search, "find": cmd_search,
        "list": cmd_list, "ls": cmd_list, "l": cmd_list,
        "show": cmd_show,
        "diff": cmd_diff,
        "import-history": cmd_import_history, "import": cmd_import_history,
        "check": cmd_check,
        "stats": cmd_stats,
    }
    return cmd_map[args.command](args)


if __name__ == "__main__":
    sys.exit(main() or 0)
