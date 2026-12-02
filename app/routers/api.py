"""HTTP 路由：学生/记录、目录、试算、确认、演示重置。"""
from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends

from app.db import get_conn
from app.schemas import ConfirmBatchIn, RecordCreate, StudentCreate, TrialCreate
from app import service

router = APIRouter(prefix="/api", tags=["抵认试算与确认"])


# ---------------- 学生与已修记录 ----------------

@router.get("/students", summary="学生列表（含记录数/确认数）")
def list_students(conn: sqlite3.Connection = Depends(get_conn)):
    return {"students": service.list_students(conn)}


@router.post("/students", status_code=201, summary="新建学生")
def create_student(body: StudentCreate, conn: sqlite3.Connection = Depends(get_conn)):
    return service.create_student(conn, body.id, body.name)


@router.get("/students/{student_id}", summary="学生详情：外校记录 + 已确认抵认")
def student_detail(student_id: str, conn: sqlite3.Connection = Depends(get_conn)):
    return service.student_detail(conn, student_id)


@router.post(
    "/students/{student_id}/records",
    status_code=201,
    summary="添加一条外校修课记录（每生最多 16 条）",
)
def add_record(student_id: str, body: RecordCreate,
               conn: sqlite3.Connection = Depends(get_conn)):
    return service.add_record(conn, student_id, body)


@router.delete(
    "/students/{student_id}/records/{record_id}",
    summary="删除一条未被确认占用的外校记录",
)
def delete_record(student_id: str, record_id: int,
                  conn: sqlite3.Connection = Depends(get_conn)):
    return service.delete_record(conn, student_id, record_id)


# ---------------- 目录 ----------------

@router.get("/catalog", summary="必修学时、认可组合及外校课程目录")
def get_catalog(conn: sqlite3.Connection = Depends(get_conn)):
    return service.catalog(conn)


# ---------------- 试算 ----------------

@router.post(
    "/trials",
    status_code=201,
    summary="发起试算：沿用已确认抵认，对比有无老师暂选的最省补修清单与学时差",
)
def create_trial(body: TrialCreate, conn: sqlite3.Connection = Depends(get_conn)):
    return service.create_trial(conn, body)


@router.get("/trials/{trial_id}", summary="查看旧试算快照，并按当前记录做冲突复检")
def get_trial(trial_id: str, conn: sqlite3.Connection = Depends(get_conn)):
    return service.get_trial(conn, trial_id)


@router.post(
    "/trials/{trial_id}/confirm",
    status_code=201,
    summary="确认旧试算中的暂选：按当前记录整批核对，一项无效整批退回",
)
def confirm_trial(trial_id: str, conn: sqlite3.Connection = Depends(get_conn)):
    return service.confirm_trial(conn, trial_id)


# ---------------- 直接整批确认 ----------------

@router.post(
    "/confirmations",
    status_code=201,
    summary="直接提交一批抵认确认（同样按当前记录整批核对、事务写入）",
)
def confirm_batch(body: ConfirmBatchIn, conn: sqlite3.Connection = Depends(get_conn)):
    return service.confirm_selections(conn, body)


# ---------------- 演示辅助 ----------------

@router.post("/admin/reset-demo", summary="【演示】清空并重新播种标准演示数据")
def reset_demo(conn: sqlite3.Connection = Depends(get_conn)):
    from app.seed import reset_database
    return reset_database(conn)
