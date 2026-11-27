"""SQLite 连接、建表与时区时间工具。

所有时间在库中统一存为带时区的 ISO-8601 字符串（UTC，形如
``2026-11-26T12:00:00+00:00``），字符串可直接按时间先后比较。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from .config import DB_PATH

SCHEMA = """
-- 学生名册（领题 / 录入原分时也会自动建档）
CREATE TABLE IF NOT EXISTS students (
    student_id TEXT PRIMARY KEY,
    name       TEXT,
    created_at TEXT NOT NULL
);

-- 原试卷题位与满分等元信息（“逐题原分”的题面分值，可选录入）
CREATE TABLE IF NOT EXISTS quiz_questions (
    question_no    INTEGER PRIMARY KEY,   -- 题位，如第 3 题 -> 3
    title          TEXT,
    full_score     REAL NOT NULL,         -- 该题原满分
    updated_at     TEXT NOT NULL
);

-- 老师录入的“逐题原分”：每个学生每个题位原来拿到的分数
CREATE TABLE IF NOT EXISTS original_scores (
    student_id  TEXT NOT NULL,
    question_no INTEGER NOT NULL,
    score       REAL NOT NULL,            -- 该生该题原始得分（原分）
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (student_id, question_no)
);

-- 补题版本：同一题位(slot)每换一次题就 INSERT 一行新版本，
-- 题分(score)与截止时间(deadline)每版单设。换题只写这张表的一行。
CREATE TABLE IF NOT EXISTS makeup_versions (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    slot              INTEGER NOT NULL,
    version           INTEGER NOT NULL,   -- 该题位内从 1 递增
    stem              TEXT NOT NULL,
    options_json      TEXT NOT NULL,      -- [{"id":0,"text":"..."}, ...] 规范顺序
    correct_option_id INTEGER NOT NULL,
    score             REAL NOT NULL,      -- 本版单设题分
    deadline          TEXT NOT NULL,      -- 本版单设截止时间
    created_at        TEXT NOT NULL,
    UNIQUE (slot, version)
);

-- 领题号：每次领题一行，order_json 持久化“当次发出”的选项 id 顺序，
-- 第 i 个元素即学生看到的第 chr(65+i) 个字母。重启后顺序不变，判分不变。
CREATE TABLE IF NOT EXISTS claims (
    claim_no   TEXT PRIMARY KEY,
    slot       INTEGER NOT NULL,
    version_id INTEGER NOT NULL REFERENCES makeup_versions(id),
    student_id TEXT NOT NULL,
    order_json TEXT NOT NULL,
    issued_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_claims_student ON claims(student_id, slot);
CREATE INDEX IF NOT EXISTS idx_claims_version ON claims(version_id);

-- 作答：(version_id, student_id) 唯一，从数据库层面保证
-- “每人每版只记首份有效答案”。旧版本的行在换题后原样保留（留档）。
CREATE TABLE IF NOT EXISTS answers (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    version_id         INTEGER NOT NULL REFERENCES makeup_versions(id),
    slot               INTEGER NOT NULL,
    version            INTEGER NOT NULL,
    student_id         TEXT NOT NULL,
    claim_no           TEXT NOT NULL UNIQUE REFERENCES claims(claim_no),
    selected_letter    TEXT NOT NULL,
    selected_option_id INTEGER NOT NULL,
    is_correct         INTEGER NOT NULL,
    score              REAL NOT NULL,
    submitted_at       TEXT NOT NULL,
    UNIQUE (version_id, student_id)
);
CREATE INDEX IF NOT EXISTS idx_answers_student ON answers(student_id, slot);
CREATE INDEX IF NOT EXISTS idx_answers_version ON answers(version_id);
"""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    """统一转成 UTC ISO 字符串。"""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_dt(value: str | datetime) -> datetime:
    if isinstance(value, datetime):
        dt = value
    else:
        dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def init_db(db_path: Path | str | None = None) -> None:
    path = Path(db_path) if db_path else DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


def get_conn() -> Iterator[sqlite3.Connection]:
    """FastAPI 依赖：每请求一个连接。

    ``check_same_thread=False`` 是必要的：FastAPI/AnyIO 可能在不同的
    线程池工作线程中分别执行同步生成器依赖的进入、端点函数与清理退出；
    本连接始终只属于这一个请求，三个阶段被事件循环严格串行、不会并发
    使用，因此关闭 SQLite 的线程亲和检查是安全的。SQLite 自身的写锁
    （配合 ``busy_timeout``）负责跨请求/跨线程的写串行化。
    """
    conn = sqlite3.connect(str(DB_PATH), timeout=15, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=15000")
    try:
        yield conn
    finally:
        conn.close()
