"""演示与测试用种子数据。

场景设计（数字经过手工核对，见 DELIVERY.md）：
- S2026001 林晓：R1 高数(96) 与 R2 工程数学(80) 争抢 MATH-EXT-01/02 两条记录，
  自由最优补修 56 学时；老师若暂选「R2→C21（单门高数抵认，恰好覆盖 80 学时）」，
  会把 MATH-EXT-01 锁死，R1 只能全补 96，方案变为 96 学时（多补 40），
  但该暂选合规，仍允许确认。
- S2026002 陈晨：带一条种子已确认抵认 R3→C31；用于「旧试算事后遇到冲突」演示。
"""
from __future__ import annotations

import sqlite3
from typing import Any

EXT_COURSES: list[tuple[str, str, int]] = [
    ("MATH-EXT-01", "高等数学（外校）", 80),
    ("MATH-EXT-02", "概率统计（外校）", 40),
    ("MATH-EXT-03", "线性代数（外校）", 48),
    ("ENG-EXT-01", "大学英语（外校）", 64),
    ("ENG-EXT-02", "英语视听说（外校）", 32),
    ("CS-EXT-01", "C语言程序设计（外校）", 48),
    ("CS-EXT-02", "数据结构（外校）", 64),
    ("CS-EXT-03", "计算机导论（外校）", 32),
    ("PHY-EXT-01", "大学物理（外校）", 80),
    ("PHY-EXT-02", "物理实验（外校）", 16),
    ("POL-EXT-01", "思想道德与法治（外校）", 48),
    ("POL-EXT-02", "中国近现代史纲要（外校）", 32),
    ("CHEM-EXT-01", "大学化学（外校）", 48),
    ("BIO-EXT-01", "普通生物学（外校）", 40),
    ("ECO-EXT-01", "经济学原理（外校）", 48),
    ("MGMT-EXT-01", "管理学基础（外校）", 32),
    ("HIST-EXT-01", "世界文明史（外校）", 32),
    ("ART-EXT-01", "艺术鉴赏（外校）", 16),
    ("PSY-EXT-01", "心理学导论（外校）", 32),
    ("LAW-EXT-01", "法学概论（外校）", 32),
]

REQUIRED_COURSES: list[tuple[str, str, str, int]] = [
    ("R1", "MATH-101", "高等数学A", 96),
    ("R2", "MATH-201", "工程数学", 80),
    ("R3", "ENG-101", "大学英语", 64),
    ("R4", "CS-101", "程序设计基础", 64),
    ("R5", "PHY-101", "大学物理", 80),
    ("R6", "POL-101", "思想道德与法治", 48),
]

# combo_id -> (required_id, name, note, [ext_code, ...])
COMBOS: list[tuple[str, str, str, str, list[str]]] = [
    ("C11", "R1", "单门高等数学组合", "外校《高等数学》80 学时抵认", ["MATH-EXT-01"]),
    ("C12", "R1", "高数＋概率统计组合", "两门外校数学合计抵认 96 学时", ["MATH-EXT-01", "MATH-EXT-02"]),
    ("C13", "R1", "高数＋线性代数组合", "需另有外校线性代数记录", ["MATH-EXT-01", "MATH-EXT-03"]),
    ("C21", "R2", "高等数学单课抵认", "外校《高等数学》80 学时恰好覆盖工程数学", ["MATH-EXT-01"]),
    ("C22", "R2", "概率统计单课抵认", "40 学时，不足部分仍需补修", ["MATH-EXT-02"]),
    ("C23", "R2", "概率＋线代组合", "两门合计 88 学时可覆盖", ["MATH-EXT-02", "MATH-EXT-03"]),
    ("C31", "R3", "大学英语单课抵认", "外校大学英语 64 学时", ["ENG-EXT-01"]),
    ("C32", "R3", "英语＋视听说组合", "含视听说构件", ["ENG-EXT-01", "ENG-EXT-02"]),
    ("C41", "R4", "C语言单课抵认", "48 学时，差 16 学时", ["CS-EXT-01"]),
    ("C42", "R4", "C语言＋数据结构组合", "两门合计可覆盖 64 学时", ["CS-EXT-01", "CS-EXT-02"]),
    ("C51", "R5", "大学物理单课抵认", "外校大学物理 80 学时", ["PHY-EXT-01"]),
    ("C52", "R5", "物理＋实验组合", "含物理实验构件", ["PHY-EXT-01", "PHY-EXT-02"]),
    ("C61", "R6", "思修单课抵认", "48 学时", ["POL-EXT-01"]),
    ("C62", "R6", "思修＋近代史组合", "含近代史构件", ["POL-EXT-01", "POL-EXT-02"]),
]

STUDENTS: list[tuple[str, str]] = [
    ("S2026001", "林晓"),
    ("S2026002", "陈晨"),
]

# student_id -> [(ext_code, hours, term)]
RECORDS: dict[str, list[tuple[str, int, str]]] = {
    "S2026001": [
        ("MATH-EXT-01", 80, "2024-秋"),
        ("MATH-EXT-02", 40, "2025-春"),
        ("ENG-EXT-01", 64, "2024-秋"),
        ("CS-EXT-01", 48, "2025-春"),
        ("CS-EXT-02", 64, "2025-秋"),
        ("PHY-EXT-01", 80, "2024-秋"),
        ("PHY-EXT-02", 16, "2025-春"),
        ("POL-EXT-01", 48, "2025-秋"),
    ],
    "S2026002": [
        ("MATH-EXT-01", 80, "2024-秋"),
        ("MATH-EXT-02", 40, "2025-春"),
        ("ENG-EXT-01", 64, "2024-秋"),
        ("CS-EXT-01", 48, "2025-春"),
        ("PHY-EXT-01", 80, "2024-秋"),
    ],
}

# 种子已确认抵认：(student, required, combo, batch)
SEED_CONFIRMATIONS: list[tuple[str, str, str, str]] = [
    ("S2026001", "R3", "C31", "B-SEED-S001-0001"),
    ("S2026002", "R3", "C31", "B-SEED-S002-0001"),
]


def seed_database(conn: sqlite3.Connection) -> dict[str, int]:
    """幂等写入种子数据，并补上种子已确认抵认及其记录占用。"""
    cur = conn.cursor()
    for code, name, hours in EXT_COURSES:
        cur.execute(
            "INSERT OR IGNORE INTO ext_courses(code, name, hours) VALUES (?,?,?)",
            (code, name, hours),
        )
    for rid, code, name, hours in REQUIRED_COURSES:
        cur.execute(
            "INSERT OR IGNORE INTO required_courses(id, code, name, required_hours)"
            " VALUES (?,?,?,?)",
            (rid, code, name, hours),
        )
    for cid, rid, name, note, items in COMBOS:
        cur.execute(
            "INSERT OR IGNORE INTO combos(id, required_course_id, name, note)"
            " VALUES (?,?,?,?)",
            (cid, rid, name, note),
        )
        for ext_code in items:
            cur.execute(
                "INSERT OR IGNORE INTO combo_items(combo_id, ext_code) VALUES (?,?)",
                (cid, ext_code),
            )
    for sid, name in STUDENTS:
        cur.execute("INSERT OR IGNORE INTO students(id, name) VALUES (?,?)", (sid, name))
    for sid, recs in RECORDS.items():
        for ext_code, hours, term in recs:
            cur.execute(
                "INSERT OR IGNORE INTO student_records(student_id, ext_code, hours, term)"
                " VALUES (?,?,?,?)",
                (sid, ext_code, hours, term),
            )

    for sid, req_id, combo_id, batch_id in SEED_CONFIRMATIONS:
        exists = cur.execute(
            "SELECT 1 FROM recognitions WHERE student_id=? AND required_course_id=?",
            (sid, req_id),
        ).fetchone()
        if exists:
            continue
        cur.execute(
            "INSERT INTO recognitions(student_id, required_course_id, combo_id, batch_id)"
            " VALUES (?,?,?,?)",
            (sid, req_id, combo_id, batch_id),
        )
        rec_id = cur.lastrowid
        item_codes = [
            r[0]
            for r in cur.execute(
                "SELECT ext_code FROM combo_items WHERE combo_id=? ORDER BY id",
                (combo_id,),
            ).fetchall()
        ]
        for code in item_codes:
            row = cur.execute(
                "SELECT id FROM student_records WHERE student_id=? AND ext_code=?",
                (sid, code),
            ).fetchone()
            if row is not None:
                cur.execute(
                    "INSERT OR IGNORE INTO recognition_records"
                    "(recognition_id, record_id) VALUES (?,?)",
                    (rec_id, row[0]),
                )
    conn.commit()
    return {
        "ext_courses": len(EXT_COURSES),
        "required_courses": len(REQUIRED_COURSES),
        "combos": len(COMBOS),
        "students": len(STUDENTS),
        "records": sum(len(v) for v in RECORDS.values()),
        "seed_confirmations": len(SEED_CONFIRMATIONS),
    }


RESET_ORDER = [
    "trials",
    "recognition_records",
    "recognitions",
    "combo_items",
    "combos",
    "student_records",
    "required_courses",
    "ext_courses",
    "students",
]


def reset_database(conn: sqlite3.Connection) -> dict[str, Any]:
    """清空全部业务表并重新播种（演示脚本反复跑用）。"""
    for table in RESET_ORDER:
        conn.execute(f"DROP TABLE IF EXISTS {table}")
    from app.db import init_db

    init_db(conn)
    counts = seed_database(conn)
    return {"reset": True, "seeded": counts}
