"""请求模型（带 /docs 示例）。响应直接返回 dict，字段见 README。"""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field


class StudentIn(BaseModel):
    student_id: str = Field(..., min_length=1, examples=["S001"])
    name: Optional[str] = Field(None, examples=["张三"])


class StudentBulkIn(BaseModel):
    students: list[StudentIn]


class QuizQuestionIn(BaseModel):
    question_no: int = Field(..., ge=1, examples=[3], description="题位/题号")
    title: Optional[str] = Field(None, examples=["随堂测第 3 题（原题有误）"])
    full_score: float = Field(..., ge=0, examples=[2.0], description="该题原满分")


class OriginalScoreRecord(BaseModel):
    student_id: str = Field(..., examples=["S001"])
    name: Optional[str] = Field(None, examples=["张三"])
    # key 为题号（JSON 对象键天然是字符串，Pydantic 会转成 int），value 为原得分
    scores: dict[int, float] = Field(
        ..., examples=[{"1": 2, "2": 2, "3": 1, "4": 2, "5": 1.5}]
    )


class OriginalScoresBulkIn(BaseModel):
    questions: Optional[list[QuizQuestionIn]] = Field(
        None, description="原试卷题位 / 满分（可选，重复题位按 upsert 覆盖）"
    )
    records: Optional[list[OriginalScoreRecord]] = Field(
        None, description="全班学生逐题原分（可选，按 (学号, 题号) upsert）"
    )


class MakeupVersionCreate(BaseModel):
    slot: int = Field(3, ge=1, description="补的是哪个题位（同一题位反复换题）")
    stem: str = Field(
        ..., min_length=1, examples=["下列哪个是 Python 中的不可变类型？"]
    )
    options: list[str] = Field(
        ..., min_length=2, max_length=8,
        examples=[["list", "dict", "set", "tuple"]],
        description="规范顺序的选项文本；领题时服务会另行打乱",
    )
    correct_index: int = Field(
        ..., ge=0, examples=[3], description="正确项在 options 规范顺序中的下标（从 0 开始）"
    )
    score: float = Field(..., ge=0, examples=[5.0], description="本版单设题分")
    deadline: datetime = Field(
        ...,
        examples=["2026-11-27T18:00:00+08:00"],
        description="本版单设截止时间（ISO8601，可带时区；不带时区按 UTC）",
    )


class ClaimIn(BaseModel):
    student_id: str = Field(..., min_length=1, examples=["S001"])
    slot: Optional[int] = Field(
        None, ge=1, examples=[3], description="题位；系统中只有一个补题位时可省略"
    )


class SubmissionIn(BaseModel):
    claim_no: str = Field(..., min_length=4, examples=["CLM-EXAMPLE01"])
    letter: str = Field(
        ..., pattern=r"^[A-Za-z]$", examples=["C"],
        description="本次领题发出的选项字母（单个 A-Z）",
    )
