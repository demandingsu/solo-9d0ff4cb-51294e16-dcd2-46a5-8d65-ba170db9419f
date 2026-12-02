"""FastAPI 入口：交换生返校选课 · 外校抵认补修试算 API。

启动：
    docker compose up --build        # 访问 http://localhost:8000/docs
本地开发：
    DB_PATH=./data/credit.db uvicorn app.main:app --reload
"""
from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.db import connect, init_db
from app.errors import APIError, api_error_handler
from app.routers.api import router as api_router
from app.seed import seed_database


@asynccontextmanager
async def lifespan(_: FastAPI):
    conn = connect()
    try:
        init_db(conn)
        counts = seed_database(conn)
        print(f"[startup] SQLite ready, seed counts: {counts}", flush=True)
    finally:
        conn.close()
    yield


app = FastAPI(
    title="交换生抵认与补修试算 API",
    description=(
        "教务老师在交换生返校选课前使用：SQLite 存储必修学时、各门必修认可的外校课组合、"
        "学生已修外校记录（每生最多 16 条）。每门必修只认一个组合，每条外校记录只用一次。\n\n"
        "试算沿用已确认抵认，比较「无老师暂选」与「带暂选」两种情形下最省学时的补修清单与学时差；"
        "试算不占用记录。合规的暂选即使增加补修学时也可确认；确认时按当前记录核对，"
        "一批中一项无效即整批退回，原有确认照旧。\n\n"
        "推荐演示路径：`POST /api/admin/reset-demo` → `POST /api/trials`（看 +40 学时）"
        "→ `POST /api/trials/{id}/confirm` → 对 S2026002 造冲突后确认旧试算（409）。"
    ),
    version="1.0.0",
    lifespan=lifespan,
    openapi_tags=[
        {"name": "抵认试算与确认", "description": "学生记录、目录、试算、整批确认与演示重置"},
    ],
)

app.add_exception_handler(APIError, api_error_handler)
app.include_router(api_router)


@app.get("/health", tags=["系统"], summary="健康检查")
def health():
    conn: sqlite3.Connection | None = None
    try:
        conn = connect()
        conn.execute("SELECT 1").fetchone()
        return {"status": "ok", "database": "sqlite", "docs": "/docs"}
    finally:
        if conn is not None:
            conn.close()


@app.get("/", tags=["系统"], summary="服务入口与演示指引")
def root():
    return {
        "service": "exchange-credit-recognition",
        "docs": "/docs",
        "redoc": "/redoc",
        "health": "/health",
        "demo_script": "python scripts/demo.py",
        "key_endpoints": {
            "catalog": "GET /api/catalog",
            "student": "GET /api/students/S2026001",
            "trial": "POST /api/trials",
            "confirm_trial": "POST /api/trials/{trial_id}/confirm",
            "confirm_batch": "POST /api/confirmations",
            "reset_demo": "POST /api/admin/reset-demo",
        },
    }
