"""核心领域逻辑：原分录入、版本化补题、领题打乱、判分、查分。

设计要点：
* “当前版本”永远是该题位 ``version`` 最大的那一行，换题 = INSERT 一行，
  不更新/删除任何学生相关行，所以换题写入量与学生人数无关。
* 每次领题把打乱后的选项 id 顺序持久化到 ``claims.order_json``，
  提交时按这一行判分，服务重启不影响结果。
* ``answers`` 上的 ``UNIQUE(version_id, student_id)`` 保证每人每版只有
  一份答案；只有通过校验且在截止前的提交才会 INSERT。
"""
from __future__ import annotations

import json
import random
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Optional

from fastapi import HTTPException

from .db import iso, parse_dt, utcnow

PENDING = "pending_makeup"
CORRECT = "answered_correct"
WRONG = "answered_wrong"
ZERO = "zero_after_deadline"

STATUS_LABEL = {
    PENDING: "待补",
    CORRECT: "已答对",
    WRONG: "已答错",
    ZERO: "逾期未答，该题计零",
}


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def _r(value: Optional[float]) -> Optional[float]:
    """消除浮点累加尾差。"""
    if value is None:
        return None
    return round(float(value), 4)


def _dict(row: sqlite3.Row) -> dict[str, Any]:
    return {k: row[k] for k in row.keys()}


def _error(status: int, code: str, message: str, **extra: Any) -> None:
    detail: dict[str, Any] = {"code": code, "message": message}
    detail.update(extra)
    raise HTTPException(status_code=status, detail=detail)


@contextmanager
def read_snapshot(conn: sqlite3.Connection):
    """整份查分共用的“同一已提交状态 + 同一截止判定时刻”。

    * 显式开启 DEFERRED 读事务：第一条 SELECT 后即在 SQLite/WAL 上固定
      读快照，随后的原分、现版补题、作答、旧答、统计全部来自这同一个
      已提交状态，不会查到查询途中别人新提交的版本/答案/改分（杜绝串版）。
    * 进入时只取一次 ``utcnow()`` 并由调用方一直透传，整份结果（含全班
      每一个学生）按同一时刻判断截止，不会在截止点两侧给出混合状态。
    * WAL 模式下读事务不阻塞写：查分期间老师换题、学生交答、原分录入
      都可以正常落库。
    * 若调用方连接上已经有打开的事务（例如外层统一管理事务的测试夹具），
      则不重复 ``BEGIN/COMMIT``，直接共用外层快照，仅统一判定时刻。
    """
    if conn.in_transaction:
        yield utcnow()
        return

    conn.execute("BEGIN DEFERRED")
    now = utcnow()
    try:
        yield now
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def upsert_student(
    conn: sqlite3.Connection, student_id: str, name: Optional[str] = None
) -> None:
    now = iso(utcnow())
    conn.execute(
        """
        INSERT INTO students(student_id, name, created_at)
        VALUES (?, ?, ?)
        ON CONFLICT(student_id) DO UPDATE SET
            name = COALESCE(excluded.name, students.name)
        """,
        (student_id, name, now),
    )


# --------------------------------------------------------------------------- #
# 老师录入：名册 + 逐题原分
# --------------------------------------------------------------------------- #
def bulk_original_scores(conn: sqlite3.Connection, payload: Any) -> dict[str, Any]:
    q_count = 0
    s_count = 0
    score_count = 0
    now = iso(utcnow())

    if payload.questions:
        for q in payload.questions:
            conn.execute(
                """
                INSERT INTO quiz_questions(question_no, title, full_score, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(question_no) DO UPDATE SET
                    title=excluded.title,
                    full_score=excluded.full_score,
                    updated_at=excluded.updated_at
                """,
                (q.question_no, q.title, float(q.full_score), now),
            )
            q_count += 1

    if payload.records:
        for rec in payload.records:
            upsert_student(conn, rec.student_id, rec.name)
            s_count += 1
            for qno, score in rec.scores.items():
                conn.execute(
                    """
                    INSERT INTO original_scores(student_id, question_no, score, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(student_id, question_no) DO UPDATE SET
                        score=excluded.score,
                        updated_at=excluded.updated_at
                    """,
                    (rec.student_id, int(qno), float(score), now),
                )
                score_count += 1

    conn.commit()
    return {
        "saved_questions": q_count,
        "upserted_students": s_count,
        "saved_score_cells": score_count,
    }


def get_original_scores(conn: sqlite3.Connection) -> dict[str, Any]:
    questions = [
        _dict(r)
        for r in conn.execute(
            "SELECT question_no, title, full_score FROM quiz_questions ORDER BY question_no"
        ).fetchall()
    ]
    rows = conn.execute(
        """
        SELECT o.student_id, s.name, o.question_no, o.score
        FROM original_scores o LEFT JOIN students s ON s.student_id = o.student_id
        ORDER BY o.student_id, o.question_no
        """
    ).fetchall()
    records: dict[str, Any] = {}
    for r in rows:
        rec = records.setdefault(
            r["student_id"],
            {"student_id": r["student_id"], "name": r["name"], "scores": {}},
        )
        rec["scores"][str(r["question_no"])] = r["score"]
    return {"questions": questions, "records": list(records.values())}


def list_students(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT student_id, name, created_at FROM students ORDER BY student_id"
    ).fetchall()
    return [_dict(r) for r in rows]


def bulk_create_students(conn: sqlite3.Connection, payload: Any) -> dict[str, Any]:
    for s in payload.students:
        upsert_student(conn, s.student_id, s.name)
    conn.commit()
    return {"upserted_students": len(payload.students)}


# --------------------------------------------------------------------------- #
# 补题版本
# --------------------------------------------------------------------------- #
def create_makeup_version(
    conn: sqlite3.Connection, payload: Any
) -> dict[str, Any]:
    if payload.correct_index >= len(payload.options):
        _error(
            400,
            "BAD_CORRECT_INDEX",
            f"correct_index={payload.correct_index} 超出选项数量 {len(payload.options)}",
        )

    options = [{"id": i, "text": text} for i, text in enumerate(payload.options)]

    # 与交答共用同一把 SQLite 写锁确定线性化顺序：
    # 拿锁后再算 MAX(version)+1，避免并发换题版本号竞争，也保证
    # “新版本落库”这个提交点与旧答插入提交点全序排列。
    conn.execute("BEGIN IMMEDIATE")
    try:
        # 时间戳在拿锁后取，使其与真实落库先后保持一致（避免等锁期间提前打点）
        now = iso(utcnow())
        row = conn.execute(
            "SELECT COALESCE(MAX(version), 0) + 1 AS next_version FROM makeup_versions WHERE slot=?",
            (payload.slot,),
        ).fetchone()
        next_version = row["next_version"]

        cur = conn.execute(
            """
            INSERT INTO makeup_versions
                (slot, version, stem, options_json, correct_option_id,
                 score, deadline, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                payload.slot,
                next_version,
                payload.stem,
                json.dumps(options, ensure_ascii=False),
                int(payload.correct_index),
                float(payload.score),
                iso(payload.deadline),
                now,
            ),
        )
        new_id = cur.lastrowid
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    return get_version_detail(conn, new_id)  # type: ignore[arg-type]


def _version_row(conn: sqlite3.Connection, version_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM makeup_versions WHERE id=?", (version_id,)
    ).fetchone()
    if row is None:
        _error(404, "VERSION_NOT_FOUND", f"补题版本 id={version_id} 不存在")
    return row  # type: ignore[return-value]


def current_version(conn: sqlite3.Connection, slot: int) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM makeup_versions WHERE slot=? ORDER BY version DESC LIMIT 1",
        (slot,),
    ).fetchone()


def resolve_slot(conn: sqlite3.Connection, slot: Optional[int]) -> int:
    if slot is not None:
        return slot
    rows = conn.execute("SELECT DISTINCT slot FROM makeup_versions").fetchall()
    slots = sorted(r["slot"] for r in rows)
    if not slots:
        _error(404, "NO_MAKEUP_QUESTION", "尚未布置任何补题，请老师先创建补题版本")
    if len(slots) > 1:
        _error(400, "SLOT_REQUIRED", f"存在多个补题位 {slots}，请显式指定 slot")
    return slots[0]


def version_dict(row: sqlite3.Row, *, teacher: bool) -> dict[str, Any]:
    d = _dict(row)
    options = json.loads(d.pop("options_json"))
    correct_id = d.pop("correct_option_id")
    d["options"] = options if teacher else [{"text": o["text"]} for o in options]
    if teacher:
        d["correct_option_id"] = correct_id
    d["score"] = _r(d["score"])
    return d


def get_version_detail(conn: sqlite3.Connection, version_id: int) -> dict[str, Any]:
    row = _version_row(conn, version_id)
    data = version_dict(row, teacher=True)
    counts = conn.execute(
        "SELECT COUNT(*) AS c FROM answers WHERE version_id=?", (version_id,)
    ).fetchone()["c"]
    claims = conn.execute(
        "SELECT COUNT(*) AS c FROM claims WHERE version_id=?", (version_id,)
    ).fetchone()["c"]
    data["answer_count"] = counts
    data["claim_count"] = claims
    data["is_current"] = (
        current_version(conn, row["slot"])["id"] == version_id
    )
    return data


def list_versions(conn: sqlite3.Connection, slot: Optional[int]) -> list[dict[str, Any]]:
    if slot is None:
        rows = conn.execute(
            "SELECT * FROM makeup_versions ORDER BY slot, version DESC"
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM makeup_versions WHERE slot=? ORDER BY version DESC",
            (slot,),
        ).fetchall()
    result = []
    for r in rows:
        d = version_dict(r, teacher=True)
        d["answer_count"] = conn.execute(
            "SELECT COUNT(*) AS c FROM answers WHERE version_id=?", (r["id"],)
        ).fetchone()["c"]
        cur = current_version(conn, r["slot"])
        d["is_current"] = cur is not None and cur["id"] == r["id"]
        result.append(d)
    return result


# --------------------------------------------------------------------------- #
# 领题：打乱选项并持久化当次顺序
# --------------------------------------------------------------------------- #
def issue_claim(
    conn: sqlite3.Connection, student_id: str, slot: Optional[int]
) -> dict[str, Any]:
    resolved_slot = resolve_slot(conn, slot)
    version = current_version(conn, resolved_slot)
    if version is None:
        _error(404, "NO_MAKEUP_QUESTION", f"题位 {resolved_slot} 还没有补题")

    now = utcnow()
    deadline = parse_dt(version["deadline"])
    if now > deadline:
        _error(
            409,
            "DEADLINE_PASSED",
            f"题位 {resolved_slot} 现版（v{version['version']}）截止时间 {version['deadline']} 已过，不能再领题",
            deadline=version["deadline"],
        )

    upsert_student(conn, student_id, None)

    options = json.loads(version["options_json"])
    order = [o["id"] for o in options]
    random.SystemRandom().shuffle(order)  # 每次领题独立真随机打乱

    claim_no = "CLM-" + secrets.token_hex(6).upper()
    conn.execute(
        """
        INSERT INTO claims(claim_no, slot, version_id, student_id, order_json, issued_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            claim_no,
            resolved_slot,
            version["id"],
            student_id,
            json.dumps(order),
            iso(now),
        ),
    )
    conn.commit()

    text_by_id = {o["id"]: o["text"] for o in options}
    issued_options = [
        {"letter": chr(ord("A") + i), "text": text_by_id[option_id]}
        for i, option_id in enumerate(order)
    ]

    existing = conn.execute(
        "SELECT * FROM answers WHERE version_id=? AND student_id=?",
        (version["id"], student_id),
    ).fetchone()

    return {
        "claim_no": claim_no,
        "slot": resolved_slot,
        "version": version["version"],
        "stem": version["stem"],
        "score": _r(version["score"]),
        "deadline": version["deadline"],
        "issued_at": iso(now),
        "options": issued_options,
        "letter_count": len(order),
        "already_answered_current_version": existing is not None,
        "first_answer": answer_dict(conn, existing) if existing else None,
        "tip": "请按本次发出的字母顺序作答；字母与本次领题号绑定，刷新或重新领题会重新打乱。",
    }


def claim_detail(conn: sqlite3.Connection, claim_no: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM claims WHERE claim_no=?", (claim_no,)
    ).fetchone()
    if row is None:
        _error(404, "CLAIM_NOT_FOUND", f"领题号 {claim_no} 不存在")
    d = _dict(row)
    order = json.loads(row["order_json"])
    version = _version_row(conn, row["version_id"])
    options = json.loads(version["options_json"])
    text_by_id = {o["id"]: o["text"] for o in options}
    d["issued_options"] = [
        {"letter": chr(ord("A") + i), "option_id": oid, "text": text_by_id[oid]}
        for i, oid in enumerate(order)
    ]
    d["correct_letter"] = chr(ord("A") + order.index(version["correct_option_id"]))
    ans = conn.execute(
        "SELECT * FROM answers WHERE claim_no=?", (claim_no,)
    ).fetchone()
    d["answer"] = answer_dict(conn, ans) if ans else None
    return d


# --------------------------------------------------------------------------- #
# 作答判分
# --------------------------------------------------------------------------- #
def answer_dict(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    d = _dict(row)
    d.pop("id", None)
    d["is_correct"] = bool(d["is_correct"])
    d["score"] = _r(d["score"])
    # 依据该作答绑定的领题顺序，还原“当次发出”的正确字母
    claim = conn.execute(
        "SELECT order_json FROM claims WHERE claim_no=?", (row["claim_no"],)
    ).fetchone()
    if claim is not None:
        order = json.loads(claim["order_json"])
        version = _version_row(conn, row["version_id"])
        d["correct_letter_for_that_claim"] = chr(
            ord("A") + order.index(version["correct_option_id"])
        )
    return d


def _raise_superseded(
    conn: sqlite3.Connection,
    version: sqlite3.Row,
    current: Optional[sqlite3.Row],
    student_id: str,
) -> None:
    """旧版已被新版本替换：退回提交，并带回该生此前已留档的旧答。"""
    archived_row = conn.execute(
        "SELECT * FROM answers WHERE version_id=? AND student_id=?",
        (version["id"], student_id),
    ).fetchone()
    _error(
        409,
        "VERSION_SUPERSEDED",
        (
            f"题位 {version['slot']} 已启用新版本 v{current['version'] if current else '?'}，"
            f"v{version['version']} 的提交已关闭（退回）；此前收到的旧答保留留档，"
            "请按新版重新领题作答。"
        ),
        submitted_version=version["version"],
        current_version=current["version"] if current else None,
        archived_answer=answer_dict(conn, archived_row) if archived_row else None,
    )


def _classify_failed_insert(
    conn: sqlite3.Connection,
    version: sqlite3.Row,
    student_id: str,
    deadline_passed: bool,
) -> None:
    """条件 INSERT 落了 0 行（或唯一约束冲突）后，按既定语义给出准确错误。

    优先级与常规路径一致：已换版 VERSION_SUPERSEDED > 已有首份
    ALREADY_SUBMITTED > 已过截止 DEADLINE_PASSED。
    """
    current = current_version(conn, version["slot"])
    if current is None or current["id"] != version["id"]:
        _raise_superseded(conn, version, current, student_id)

    existing = conn.execute(
        "SELECT * FROM answers WHERE version_id=? AND student_id=?",
        (version["id"], student_id),
    ).fetchone()
    if existing is not None:
        _error(
            409,
            "ALREADY_SUBMITTED",
            "你在本版已有首份有效答案，系统只保留首份，后续提交不再记录。",
            first_answer=answer_dict(conn, existing),
        )

    if deadline_passed:
        _error(
            409,
            "DEADLINE_PASSED",
            f"本版截止时间 {version['deadline']} 已过，提交未记录；该补题将计零。",
            deadline=version["deadline"],
        )

    # 理论上不应到达：守卫未通过必属上述三种情形之一
    _error(409, "SUBMIT_REJECTED", "提交未被记录，请刷新后重试。")


def submit_answer(
    conn: sqlite3.Connection, claim_no: str, letter_raw: str
) -> dict[str, Any]:
    claim = conn.execute(
        "SELECT * FROM claims WHERE claim_no=?", (claim_no,)
    ).fetchone()
    if claim is None:
        _error(404, "CLAIM_NOT_FOUND", f"领题号 {claim_no} 不存在，请先领题")

    version = _version_row(conn, claim["version_id"])
    current = current_version(conn, version["slot"])

    # 1) 快速失败：读取时就已换版。检查与落库之间仍可能发生换版，
    #    那一类竞态由下面“单条条件 INSERT”的原子守卫权威拦截。
    if current is None or current["id"] != version["id"]:
        _raise_superseded(conn, version, current, claim["student_id"])

    # 2) 字母必须在“当次发出”的范围内；无效字母不落库、不占用首份资格
    letter = letter_raw.strip().upper()
    order = json.loads(claim["order_json"])
    idx = ord(letter) - ord("A")
    if not ("A" <= letter <= "Z") or idx < 0 or idx >= len(order):
        _error(
            400,
            "INVALID_LETTER",
            f"本次发出的可选字母为 A–{chr(ord('A') + len(order) - 1)}，收到 {letter_raw!r}",
            valid_letters=[chr(ord("A") + i) for i in range(len(order))],
        )

    # 3) 常规首份 / 截止校验（给出友好响应；最终仍以原子 INSERT 守卫为准）
    existing = conn.execute(
        "SELECT * FROM answers WHERE version_id=? AND student_id=?",
        (version["id"], claim["student_id"]),
    ).fetchone()
    if existing is not None:
        _error(
            409,
            "ALREADY_SUBMITTED",
            "你在本版已有首份有效答案，系统只保留首份，后续提交不再记录。",
            first_answer=answer_dict(conn, existing),
        )

    now = utcnow()
    deadline = parse_dt(version["deadline"])
    deadline_passed = now > deadline
    if deadline_passed:
        _error(
            409,
            "DEADLINE_PASSED",
            f"本版截止时间 {version['deadline']} 已过，提交未记录；该补题将计零。",
            deadline=version["deadline"],
        )

    selected_option_id = order[idx]
    is_correct = selected_option_id == version["correct_option_id"]
    score = _r(version["score"] if is_correct else 0.0)
    submitted_at = iso(now)

    # 4) 权威落库：把“仍是现版 + 未过截止 + 本版无首份”全部放进同一条
    #    INSERT ... SELECT ... WHERE 守卫。SQLite 单语句原子求值并在写锁内
    #    执行，check 与 insert 之间不再有可乘之机：
    #      * 新版本先提交 -> 守卫中的“现版 id”已变 -> 插入 0 行 -> 409 SUPERSEDED；
    #      * 本语句先拿到写锁 -> 守卫通过并插入旧答（=换题前收下，留档），
    #        换版事务只能等本事务提交后再发版；
    #      * 并发重复首份 -> NOT EXISTS 失败（或 UNIQUE 约束兜底）-> ALREADY。
    #    这里不提前 BEGIN IMMEDIATE，避免在 Python 段持有写锁与外部注入的
    #    换版动作形成互锁。
    try:
        cur = conn.execute(
            """
            INSERT INTO answers(
                version_id, slot, version, student_id, claim_no,
                selected_letter, selected_option_id, is_correct, score, submitted_at)
            SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
            WHERE
                -- 该领题号版本必须仍是本 slot 的现版
                ? = (
                    SELECT mv.id FROM makeup_versions mv
                    WHERE mv.slot = ?
                    ORDER BY mv.version DESC LIMIT 1
                )
                -- 仍在截止时刻（含）之前
                AND ? = 0
                -- 本生本版尚无答案
                AND NOT EXISTS (
                    SELECT 1 FROM answers a
                    WHERE a.version_id = ? AND a.student_id = ?
                )
            """,
            (
                version["id"],
                version["slot"],
                version["version"],
                claim["student_id"],
                claim_no,
                letter,
                selected_option_id,
                1 if is_correct else 0,
                score,
                submitted_at,
                # WHERE 守卫参数
                version["id"],
                version["slot"],
                1 if deadline_passed else 0,
                version["id"],
                claim["student_id"],
            ),
        )
        inserted = cur.rowcount
        if inserted == 1:
            conn.commit()
        else:
            # 0 行：守卫未通过。回滚本语句开启的写事务后按现状分类错误。
            conn.rollback()
            _classify_failed_insert(
                conn, version, claim["student_id"], deadline_passed
            )
    except HTTPException:
        raise
    except sqlite3.IntegrityError:
        # UNIQUE(version_id, student_id) / claim_no 并发兜底
        conn.rollback()
        _classify_failed_insert(
            conn, version, claim["student_id"], deadline_passed
        )

    row = conn.execute(
        "SELECT * FROM answers WHERE claim_no=?", (claim_no,)
    ).fetchone()
    return {
        "accepted": True,
        "message": "首份有效答案已记录",
        "answer": answer_dict(conn, row),
    }


def list_answers(
    conn: sqlite3.Connection,
    slot: Optional[int] = None,
    version_id: Optional[int] = None,
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM answers WHERE 1=1"
    params: list[Any] = []
    if slot is not None:
        sql += " AND slot=?"
        params.append(slot)
    if version_id is not None:
        sql += " AND version_id=?"
        params.append(version_id)
    sql += " ORDER BY slot, version, student_id"
    rows = conn.execute(sql, params).fetchall()
    return [answer_dict(conn, r) for r in rows]


# --------------------------------------------------------------------------- #
# 查分
# --------------------------------------------------------------------------- #
def _makeup_block(
    conn: sqlite3.Connection,
    student_id: str,
    slot: int,
    now: datetime,
) -> Optional[dict[str, Any]]:
    version = current_version(conn, slot)
    if version is None:
        return None

    ans = conn.execute(
        "SELECT * FROM answers WHERE version_id=? AND student_id=?",
        (version["id"], student_id),
    ).fetchone()

    # 截止判定只用整份结果共享的同一个 now，杜绝逐人取时跨截止点
    deadline_passed = now > parse_dt(version["deadline"])

    base = {
        "slot": slot,
        "version_id": version["id"],
        "current_version": version["version"],
        "stem": version["stem"],
        "question_score": _r(version["score"]),
        "deadline": version["deadline"],
    }

    if ans is not None:
        status = CORRECT if ans["is_correct"] else WRONG
        base.update(
            status=status,
            status_label=STATUS_LABEL[status],
            earned_score=_r(ans["score"]),
            selected_letter=ans["selected_letter"],
            submitted_at=ans["submitted_at"],
            graded_by="按该生当次领题发出的顺序判分",
        )
        base.update(
            {k: answer_dict(conn, ans)[k] for k in ("correct_letter_for_that_claim",)}
        )
    elif not deadline_passed:
        base.update(
            status=PENDING,
            status_label=STATUS_LABEL[PENDING],
            earned_score=None,
            selected_letter=None,
            submitted_at=None,
            hint="截止前尚未提交，显示“待补”；请尽快领题作答",
        )
    else:
        base.update(
            status=ZERO,
            status_label=STATUS_LABEL[ZERO],
            earned_score=0.0,
            selected_letter=None,
            submitted_at=None,
            hint="已过截止时间仍无当前版本的有效答案，该补题计零",
        )
    return base


def build_score(
    conn: sqlite3.Connection,
    student_id: str,
    slot: int,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """个人查分。

    单独调用且未传 ``now`` 时，自行开启一个只读一致快照并取统一时刻；
    全班查分则在外层 :func:`read_snapshot` 中传入同一个 ``now`` 反复调用
    :func:`_build_score`，保证整份班级结果同快照、同时刻。
    """
    if now is not None:
        return _build_score(conn, student_id, slot, now)
    with read_snapshot(conn) as snapshot_now:
        return _build_score(conn, student_id, slot, snapshot_now)


def get_student_score(
    conn: sqlite3.Connection, student_id: str, slot: Optional[int]
) -> dict[str, Any]:
    """API 入口：slot 解析与整份个人查分放在同一个一致快照内。"""
    with read_snapshot(conn) as now:
        resolved_slot = resolve_slot(conn, slot)
        return _build_score(conn, student_id, resolved_slot, now)


def _build_score(
    conn: sqlite3.Connection, student_id: str, slot: int, now: datetime
) -> dict[str, Any]:
    student = conn.execute(
        "SELECT * FROM students WHERE student_id=?", (student_id,)
    ).fetchone()
    if student is None:
        _error(404, "STUDENT_NOT_FOUND", f"学号 {student_id} 不在名册中")

    # 题位集合：题面元信息 + 该生实际有原分的题位
    q_rows = conn.execute(
        "SELECT * FROM quiz_questions ORDER BY question_no"
    ).fetchall()
    q_meta = {r["question_no"]: r for r in q_rows}
    score_rows = conn.execute(
        "SELECT question_no, score FROM original_scores WHERE student_id=?",
        (student_id,),
    ).fetchall()
    score_map = {r["question_no"]: r["score"] for r in score_rows}
    qnos = sorted(set(q_meta) | set(score_map))

    makeup = _makeup_block(conn, student_id, slot, now)

    items: list[dict[str, Any]] = []
    other_sum = 0.0
    for qno in qnos:
        meta = q_meta.get(qno)
        earned = _r(score_map[qno]) if qno in score_map else None
        item: dict[str, Any] = {
            "question_no": qno,
            "title": meta["title"] if meta else None,
            "full_score": _r(meta["full_score"]) if meta else None,
            "original_score": earned,
            "score_recorded": earned is not None,
        }
        if qno == slot:
            item["counted_in_total"] = False
            item["note"] = "原题位：原分保留留痕，但总分中由补题现版计分替换"
            item["makeup_current"] = makeup
        else:
            item["counted_in_total"] = True
            if earned is not None:
                other_sum += earned
        items.append(item)

    other_score = _r(other_sum)
    makeup_earned = makeup["earned_score"] if makeup else None
    total = _r(other_sum + (makeup_earned or 0.0))
    is_final = not (makeup is not None and makeup["status"] == PENDING)

    # 旧版本作答留档（不计入现版总分，仅可追溯）
    archived: list[dict[str, Any]] = []
    if makeup is not None:
        old_rows = conn.execute(
            """
            SELECT a.* FROM answers a
            JOIN makeup_versions m ON m.id = a.version_id
            WHERE a.student_id=? AND m.slot=?
            ORDER BY m.version DESC
            """,
            (student_id, slot),
        ).fetchall()
        for r in old_rows:
            ad = answer_dict(conn, r)
            if ad["version"] != makeup["current_version"]:
                archived.append(ad)

    return {
        "student_id": student_id,
        "name": student["name"],
        "slot": slot,
        "items": items,
        "other_questions_score": other_score,
        "makeup": makeup,
        "archived_makeup_answers": archived,
        "total_score": total,
        "score_final": is_final,
        "final_score": total if is_final else None,
        "total_note": (
            "其余题保留原分；补题按当前版本计分。待补期间总分以补题 0 分暂计且 score_final=false；"
            "截止后仍未答则补题正式计零。"
        ),
    }


def class_scores(conn: sqlite3.Connection, slot: Optional[int]) -> dict[str, Any]:
    # 整个班的结果共用同一个已提交快照和同一个截止判定时刻：
    # 循环途中其他请求换版/交答/改原分提交，都不会让这份结果串版。
    with read_snapshot(conn) as now:
        resolved_slot = resolve_slot(conn, slot)
        students = conn.execute(
            "SELECT student_id FROM students ORDER BY student_id"
        ).fetchall()
        rows = [
            _build_score(conn, s["student_id"], resolved_slot, now)
            for s in students
        ]
        summary = {
            "slot": resolved_slot,
            "student_count": len(rows),
            PENDING: sum(1 for r in rows if r["makeup"] and r["makeup"]["status"] == PENDING),
            CORRECT: sum(1 for r in rows if r["makeup"] and r["makeup"]["status"] == CORRECT),
            WRONG: sum(1 for r in rows if r["makeup"] and r["makeup"]["status"] == WRONG),
            ZERO: sum(1 for r in rows if r["makeup"] and r["makeup"]["status"] == ZERO),
        }
    return {"summary": summary, "students": rows}


def student_archive(
    conn: sqlite3.Connection, student_id: str, slot: Optional[int]
) -> dict[str, Any]:
    # 档案内各版本的 is_current / 作答 / 领题也取自同一快照，
    # 避免生成响应途中恰好换题造成自相矛盾。
    with read_snapshot(conn):
        student = conn.execute(
            "SELECT * FROM students WHERE student_id=?", (student_id,)
        ).fetchone()
        if student is None:
            _error(404, "STUDENT_NOT_FOUND", f"学号 {student_id} 不在名册中")
        resolved_slot = resolve_slot(conn, slot)
        versions = conn.execute(
            "SELECT * FROM makeup_versions WHERE slot=? ORDER BY version DESC",
            (resolved_slot,),
        ).fetchall()

        out_versions = []
        for v in versions:
            vd = version_dict(v, teacher=False)
            ans = conn.execute(
                "SELECT * FROM answers WHERE version_id=? AND student_id=?",
                (v["id"], student_id),
            ).fetchone()
            claims = conn.execute(
                "SELECT claim_no, issued_at FROM claims WHERE version_id=? AND student_id=? ORDER BY issued_at",
                (v["id"], student_id),
            ).fetchall()
            cur = current_version(conn, resolved_slot)
            vd["is_current"] = cur is not None and cur["id"] == v["id"]
            vd["answer"] = answer_dict(conn, ans) if ans else None
            vd["claims"] = [_dict(c) for c in claims]
            out_versions.append(vd)

        return {
            "student_id": student_id,
            "name": student["name"],
            "slot": resolved_slot,
            "versions": out_versions,
        }
