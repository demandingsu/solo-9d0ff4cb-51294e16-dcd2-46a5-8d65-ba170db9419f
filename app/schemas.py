"""请求/响应的 Pydantic 模型。"""
from __future__ import annotations

from pydantic import BaseModel, Field


class StudentCreate(BaseModel):
    id: str = Field(min_length=1, max_length=32, examples=["S2026003"])
    name: str = Field(min_length=1, max_length=64, examples=["周明"])


class RecordCreate(BaseModel):
    ext_code: str = Field(min_length=1, max_length=32, examples=["MATH-EXT-01"])
    hours: int | None = Field(default=None, gt=0, le=1000, examples=[80],
                              description="成绩单学时；省略时取外校目录标准学时")
    term: str | None = Field(default=None, max_length=32, examples=["2025-春"])


class SelectionIn(BaseModel):
    required_course_id: str = Field(examples=["R2"])
    combo_id: str = Field(examples=["C21"])


class TrialCreate(BaseModel):
    student_id: str = Field(examples=["S2026001"])
    tentative: list[SelectionIn] = Field(
        default_factory=list,
        max_length=16,
        description="老师的暂选组合；可为空（仅做自由最优试算）",
    )


class ConfirmBatchIn(BaseModel):
    student_id: str = Field(examples=["S2026001"])
    selections: list[SelectionIn] = Field(min_length=1, max_length=16)
