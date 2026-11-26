"""首次启动时的可选演示数据（MAKEUP_SEED_DEMO=1）。"""
from __future__ import annotations

import sqlite3
from datetime import timedelta

from .db import iso, utcnow


def seed_demo_if_empty(conn: sqlite3.Connection) -> bool:
    count = conn.execute("SELECT COUNT(*) AS c FROM students").fetchone()["c"]
    if count:
        return False

    now = utcnow()
    now_s = iso(now)

    students = [
        ("S001", "张三"),
        ("S002", "李四"),
        ("S003", "王五"),
        ("S004", "赵六"),
    ]
    for sid, name in students:
        conn.execute(
            "INSERT INTO students(student_id, name, created_at) VALUES (?,?,?)",
            (sid, name, now_s),
        )

    # 5 道随堂测，每题原满分 2 分；第 3 题是发现有误的单选题
    titles = {
        1: "第 1 题",
        2: "第 2 题",
        3: "第 3 题（原题有误，安排补答）",
        4: "第 4 题",
        5: "第 5 题",
    }
    for qno in range(1, 6):
        conn.execute(
            "INSERT INTO quiz_questions(question_no, title, full_score, updated_at)"
            " VALUES (?,?,?,?)",
            (qno, titles[qno], 2.0, now_s),
        )

    original = {
        "S001": [2, 2, 1, 2, 2],
        "S002": [2, 1, 0, 2, 1],
        "S003": [1, 2, 2, 2, 0],
        "S004": [2, 2, 1, 1, 2],
    }
    for sid, scores in original.items():
        for qno, score in enumerate(scores, start=1):
            conn.execute(
                "INSERT INTO original_scores(student_id, question_no, score, updated_at)"
                " VALUES (?,?,?,?)",
                (sid, qno, float(score), now_s),
            )

    # 补题第 1 版，截止时间为启动后 3 小时，方便在 /docs 直接演示
    options = [
        {"id": 0, "text": "list"},
        {"id": 1, "text": "dict"},
        {"id": 2, "text": "set"},
        {"id": 3, "text": "tuple"},
    ]
    import json

    conn.execute(
        """
        INSERT INTO makeup_versions(
            slot, version, stem, options_json, correct_option_id,
            score, deadline, created_at)
        VALUES (3, 1, ?, ?, 3, 5.0, ?, ?)
        """,
        (
            "下列哪个是 Python 中的不可变类型？（补题 v1）",
            json.dumps(options, ensure_ascii=False),
            iso(now + timedelta(hours=3)),
            now_s,
        ),
    )
    conn.commit()
    return True
