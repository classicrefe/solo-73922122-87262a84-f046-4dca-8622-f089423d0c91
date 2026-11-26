"""FastAPI 入口：补答 / 原分 / 查分 API，Swagger 位于 /docs。"""
from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI

from . import service
from .config import DB_PATH, SEED_DEMO
from .db import get_conn, init_db, iso, utcnow
from .schemas import (
    ClaimIn,
    MakeupVersionCreate,
    OriginalScoresBulkIn,
    StudentBulkIn,
    SubmissionIn,
)
from .seed import seed_demo_if_empty

TAGS_METADATA = [
    {"name": "0-系统", "description": "健康检查与入口"},
    {"name": "1-老师-原分", "description": "名册与逐题原分录入 / 查询"},
    {"name": "2-老师-补题版本", "description": "同一题位反复换题、版本、留档查询"},
    {"name": "3-学生-领题交答", "description": "领题号、打乱选项、按当次顺序判分"},
    {"name": "4-学生-查分", "description": "保留其余题原分，补题按现版计分，待补 / 计零"},
]


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    if SEED_DEMO:
        conn = sqlite3.connect(str(DB_PATH))
        conn.row_factory = sqlite3.Row
        try:
            seed_demo_if_empty(conn)
        finally:
            conn.close()
    yield


app = FastAPI(
    title="随堂测错题补答 API",
    description=(
        "随堂测一道单选题有误，全班只补这一题。\n\n"
        "- 老师录入**逐题原分**（学生每题原始得分 + 题面满分），SQLite 持久化原分 / 补题版本 / 领题 / 作答\n"
        "- 同一**题位**可反复换题，每次生成新版本，**题分、截止时间**每版单设\n"
        "- 每次**领题**独立打乱选项并返回唯一**领题号**，当次顺序落库，按当次顺序判分，重启不变\n"
        "- 每人每版只记录**截止前首份有效答案**（数据库唯一约束兜底）\n"
        "- 新版生效后旧版提交返回 `409 VERSION_SUPERSEDED`，已收旧答完整留档\n"
        "- 换题只需插入一行版本，**写入量与学生人数无关**\n"
        "- 查分保留其余题原分，补题按当前版本计分；截止前未答显示“待补”，超时计零\n\n"
        "演示流程：`GET /health` → `POST /api/makeup/claims`（S001）→ "
        "`POST /api/makeup/submissions` → `GET /api/students/S001/score`。"
    ),
    version="1.0.0",
    openapi_tags=TAGS_METADATA,
    lifespan=lifespan,
)


Conn = sqlite3.Connection


@app.get("/", tags=["0-系统"], summary="服务信息与文档入口")
def root() -> dict:
    return {
        "service": "makeup-quiz-api",
        "docs": "/docs",
        "openapi": "/openapi.json",
        "health": "/health",
        "now": iso(utcnow()),
    }


@app.get("/health", tags=["0-系统"], summary="健康检查（含 SQLite 可写性）")
def health(conn: Conn = Depends(get_conn)) -> dict:
    row = conn.execute("SELECT 1 AS ok").fetchone()
    return {
        "status": "ok" if row["ok"] == 1 else "degraded",
        "db_path": str(DB_PATH),
        "now": iso(utcnow()),
    }


# --------------------------------------------------------------------------- #
# 老师：名册与逐题原分
# --------------------------------------------------------------------------- #
@app.post(
    "/api/teacher/students",
    tags=["1-老师-原分"],
    summary="批量建立/ upsert 学生名册",
)
def create_students(
    payload: StudentBulkIn, conn: Conn = Depends(get_conn)
) -> dict:
    return service.bulk_create_students(conn, payload)


@app.get(
    "/api/teacher/students",
    tags=["1-老师-原分"],
    summary="查看学生名册",
)
def list_students(conn: Conn = Depends(get_conn)) -> list[dict]:
    return service.list_students(conn)


@app.put(
    "/api/teacher/original-scores",
    tags=["1-老师-原分"],
    summary="录入逐题原分（题面满分 + 每个学生每题原始得分，整体 upsert）",
)
def put_original_scores(
    payload: OriginalScoresBulkIn, conn: Conn = Depends(get_conn)
) -> dict:
    return service.bulk_original_scores(conn, payload)


@app.get(
    "/api/teacher/original-scores",
    tags=["1-老师-原分"],
    summary="查看已录入的逐题原分",
)
def get_original_scores(conn: Conn = Depends(get_conn)) -> dict:
    return service.get_original_scores(conn)


# --------------------------------------------------------------------------- #
# 老师：补题版本
# --------------------------------------------------------------------------- #
@app.post(
    "/api/teacher/makeup-versions",
    tags=["2-老师-补题版本"],
    summary="发布补题新版本（同一 slot 反复换题；单设题分与截止时间）",
    status_code=201,
)
def create_version(
    payload: MakeupVersionCreate, conn: Conn = Depends(get_conn)
) -> dict:
    return service.create_makeup_version(conn, payload)


@app.get(
    "/api/teacher/makeup-versions",
    tags=["2-老师-补题版本"],
    summary="查看补题版本列表（可按 slot 过滤，含作答数/是否现版）",
)
def list_versions(
    slot: int | None = None, conn: Conn = Depends(get_conn)
) -> list[dict]:
    return service.list_versions(conn, slot)


@app.get(
    "/api/teacher/makeup-versions/{version_id}",
    tags=["2-老师-补题版本"],
    summary="查看单个版本详情（老师视角，含正确项与规范选项 id）",
)
def version_detail(version_id: int, conn: Conn = Depends(get_conn)) -> dict:
    return service.get_version_detail(conn, version_id)


@app.get(
    "/api/teacher/answers",
    tags=["2-老师-补题版本"],
    summary="查看作答留档（可按 slot / version_id 过滤，旧版作答也在）",
)
def list_answers(
    slot: int | None = None,
    version_id: int | None = None,
    conn: Conn = Depends(get_conn),
) -> list[dict]:
    return service.list_answers(conn, slot, version_id)


@app.get(
    "/api/teacher/claims/{claim_no}",
    tags=["2-老师-补题版本"],
    summary="核查领题号：当次发出的选项顺序与对应正确字母",
)
def claim_detail(claim_no: str, conn: Conn = Depends(get_conn)) -> dict:
    return service.claim_detail(conn, claim_no)


# --------------------------------------------------------------------------- #
# 学生：领题 / 交答
# --------------------------------------------------------------------------- #
@app.post(
    "/api/makeup/claims",
    tags=["3-学生-领题交答"],
    summary="领题：服务重新打乱选项，返回领题号与本次字母顺序",
    status_code=201,
)
def create_claim(payload: ClaimIn, conn: Conn = Depends(get_conn)) -> dict:
    return service.issue_claim(conn, payload.student_id, payload.slot)


@app.post(
    "/api/makeup/submissions",
    tags=["3-学生-领题交答"],
    summary="凭领题号 + 所选字母交答（按当次发出顺序判分）",
    status_code=201,
)
def submit(payload: SubmissionIn, conn: Conn = Depends(get_conn)) -> dict:
    return service.submit_answer(conn, payload.claim_no, payload.letter)


# --------------------------------------------------------------------------- #
# 学生：查分
# --------------------------------------------------------------------------- #
@app.get(
    "/api/students/{student_id}/score",
    tags=["4-学生-查分"],
    summary="个人查分：其余题保留原分，补题按现版计分，含待补/计零状态",
)
def student_score(
    student_id: str, slot: int | None = None, conn: Conn = Depends(get_conn)
) -> dict:
    resolved = service.resolve_slot(conn, slot)
    return service.build_score(conn, student_id, resolved)


@app.get(
    "/api/students/{student_id}/makeup-archive",
    tags=["4-学生-查分"],
    summary="个人补答档案：每个版本的领题记录与作答（含被换掉的旧版）",
)
def student_archive(
    student_id: str, slot: int | None = None, conn: Conn = Depends(get_conn)
) -> dict:
    return service.student_archive(conn, student_id, slot)


@app.get(
    "/api/teacher/scores",
    tags=["4-学生-查分"],
    summary="全班查分表：逐人原分保留 + 现版补题状态/得分 + 待补人数统计",
)
def teacher_scores(
    slot: int | None = None, conn: Conn = Depends(get_conn)
) -> dict:
    return service.class_scores(conn, slot)
