"""业务服务层：当前状态装载、整批校验、试算编排与确认事务。

关键规则落实：
- 试算只读当前记录与已确认抵认，结果落 trials 表但绝不写 recognition_records；
- 确认时一律按「当前记录」重新校验；一批中任一项无效 → 抛 BATCH_INVALID，
  不插入任何 recognition，原有确认原样保留（整批事务）；
- 已确认抵认不可被新批次覆盖（每门必修只认一个组合）。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from typing import Any

from app.errors import APIError, bad_request, conflict, not_found
from app.schemas import ConfirmBatchIn, RecordCreate, TrialCreate
from app.solver import MAX_RECORDS, build_plan, compare_plans, make_option


# ---------------------------------------------------------------- 状态装载

def fetch_student(conn: sqlite3.Connection, student_id: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM students WHERE id=?", (student_id,)).fetchone()
    if row is None:
        raise not_found("STUDENT_NOT_FOUND", f"学号 {student_id} 不存在")
    return dict(row)


def fetch_records(conn: sqlite3.Connection, student_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT r.id, r.student_id, r.ext_code, r.hours, r.term, r.created_at,
               e.name AS ext_name, e.hours AS catalog_hours
        FROM student_records r
        JOIN ext_courses e ON e.code = r.ext_code
        WHERE r.student_id = ?
        ORDER BY r.id
        """,
        (student_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def _record_view(r: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": r["id"],
        "student_id": r["student_id"],
        "ext_code": r["ext_code"],
        "name": r.get("ext_name") or r["ext_code"],
        "hours": int(r["hours"]),
        "term": r.get("term"),
        "created_at": r.get("created_at"),
    }


def fetch_courses(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, code, name, required_hours FROM required_courses ORDER BY id"
    ).fetchall()
    return [dict(r) for r in rows]


def fetch_combo_defs(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    combos: dict[str, dict[str, Any]] = {}
    rows = conn.execute("SELECT id, required_course_id, name, note FROM combos ORDER BY id").fetchall()
    for row in rows:
        items = [
            r[0]
            for r in conn.execute(
                "SELECT ext_code FROM combo_items WHERE combo_id=? ORDER BY id",
                (row["id"],),
            ).fetchall()
        ]
        combos[row["id"]] = {
            "id": row["id"],
            "required_course_id": row["required_course_id"],
            "name": row["name"],
            "note": row["note"],
            "items": items,
        }
    return combos


def fetch_recognitions(conn: sqlite3.Connection, student_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT g.id, g.student_id, g.required_course_id, g.combo_id,
               g.batch_id, g.confirmed_at,
               c.name AS combo_name, q.code AS required_code, q.name AS required_name
        FROM recognitions g
        JOIN combos c ON c.id = g.combo_id
        JOIN required_courses q ON q.id = g.required_course_id
        WHERE g.student_id = ?
        ORDER BY g.id
        """,
        (student_id,),
    ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        rec_rows = conn.execute(
            """
            SELECT rr.record_id, r.ext_code, r.hours, e.name AS ext_name, r.term
            FROM recognition_records rr
            JOIN student_records r ON r.id = rr.record_id
            JOIN ext_courses e ON e.code = r.ext_code
            WHERE rr.recognition_id = ?
            ORDER BY rr.record_id
            """,
            (row["id"],),
        ).fetchall()
        item["used_records"] = [dict(r) for r in rec_rows]
        result.append(item)
    return result


def occupied_map(conn: sqlite3.Connection, student_id: str) -> dict[int, dict[str, Any]]:
    """record_id -> 占用它的已确认抵认摘要。"""
    occ: dict[int, dict[str, Any]] = {}
    for g in fetch_recognitions(conn, student_id):
        for rec in g["used_records"]:
            occ[int(rec["record_id"])] = {
                "recognition_id": g["id"],
                "required_course_id": g["required_course_id"],
                "required_name": g["required_name"],
                "combo_id": g["combo_id"],
                "combo_name": g["combo_name"],
                "batch_id": g["batch_id"],
            }
    return occ


def state_for_planning(conn: sqlite3.Connection, student_id: str) -> dict[str, Any]:
    """装载求解所需的全部当前状态。"""
    raw_records = fetch_records(conn, student_id)
    records = [_record_view(r) for r in raw_records]
    records_by_id = {r["id"]: r for r in records}
    record_by_code = {r["ext_code"]: r for r in records}
    record_index = {rid: i for i, rid in enumerate(sorted(records_by_id))}

    courses = fetch_courses(conn)
    course_by_id = {c["id"]: c for c in courses}
    combo_defs = fetch_combo_defs(conn)

    options_by_req: dict[str, list[dict[str, Any]]] = {c["id"]: [] for c in courses}
    combo_meta: dict[str, dict[str, Any]] = {}
    for cid, combo in combo_defs.items():
        course = course_by_id[combo["required_course_id"]]
        opt, _missing = make_option(
            cid, combo["name"], combo["items"], record_by_code, int(course["required_hours"])
        )
        combo_meta[cid] = combo
        if opt is not None:
            options_by_req[combo["required_course_id"]].append(opt)

    # 已确认抵认作为锁定项（以 recognition_records 中实际占用的记录为准）
    locked: dict[str, dict[str, Any]] = {}
    locked_status: dict[str, str] = {}
    for g in fetch_recognitions(conn, student_id):
        course = course_by_id[g["required_course_id"]]
        rids = [int(r["record_id"]) for r in g["used_records"]]
        credit = min(
            int(course["required_hours"]),
            sum(int(records_by_id[rid]["hours"]) for rid in rids if rid in records_by_id),
        )
        locked[g["required_course_id"]] = {
            "combo_id": g["combo_id"],
            "combo_name": g["combo_name"],
            "record_ids": rids,
            "credited_hours": credit,
            "makeup_hours": int(course["required_hours"]) - credit,
        }
        locked_status[g["required_course_id"]] = "confirmed"

    return {
        "courses": courses,
        "course_by_id": course_by_id,
        "combo_defs": combo_defs,
        "options_by_req": options_by_req,
        "records": records,
        "records_by_id": records_by_id,
        "record_by_code": record_by_code,
        "record_index": record_index,
        "locked": locked,
        "locked_status": locked_status,
        "recognitions": fetch_recognitions(conn, student_id),
        "occupied": occupied_map(conn, student_id),
    }


def state_fingerprint(conn: sqlite3.Connection, student_id: str) -> str:
    """当前记录 + 确认占用的指纹，用于识别「旧试算」是否过期。"""
    recs = conn.execute(
        "SELECT id, ext_code, hours, term FROM student_records WHERE student_id=? ORDER BY id",
        (student_id,),
    ).fetchall()
    confs = conn.execute(
        "SELECT required_course_id, combo_id, batch_id FROM recognitions"
        " WHERE student_id=? ORDER BY required_course_id",
        (student_id,),
    ).fetchall()
    used = conn.execute(
        """
        SELECT rr.record_id, g.required_course_id, g.combo_id
        FROM recognition_records rr
        JOIN recognitions g ON g.id = rr.recognition_id
        WHERE g.student_id=? ORDER BY rr.record_id
        """,
        (student_id,),
    ).fetchall()
    canonical = json.dumps(
        {
            "records": [tuple(r) for r in recs],
            "confirmations": [tuple(r) for r in confs],
            "usage": [tuple(r) for r in used],
        },
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------- 校验

def _err(code: str, message: str, *, req_id=None, combo_id=None, **extra) -> dict[str, Any]:
    d: dict[str, Any] = {"code": code, "message": message}
    if req_id is not None:
        d["required_course_id"] = req_id
    if combo_id is not None:
        d["combo_id"] = combo_id
    d.update(extra)
    return d


def validate_selections(
    conn: sqlite3.Connection,
    student_id: str,
    selections: list[dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """按当前记录核对一批暂选/确认项。

    返回 (resolved, errors)：resolved 以 required_course_id 为键，
    每项含 combo_id 与求解选项 option；errors 非空时整批不可确认。
    """
    state = state_for_planning(conn, student_id)
    courses = state["course_by_id"]
    combo_defs = state["combo_defs"]
    record_by_code = state["record_by_code"]
    occupied = state["occupied"]

    resolved: dict[str, dict[str, Any]] = {}
    errors: list[dict[str, Any]] = []
    seen_req: set[str] = set()
    batch_owner: dict[int, str] = {}

    for idx, sel in enumerate(selections):
        req_id = sel.get("required_course_id")
        combo_id = sel.get("combo_id")
        where = f"selections[{idx}]"

        course = courses.get(req_id) if req_id else None
        if course is None:
            errors.append(
                _err("REQUIRED_NOT_FOUND", f"{where}：必修课程 {req_id!r} 不存在",
                     req_id=req_id, combo_id=combo_id)
            )
            continue

        if req_id in seen_req:
            errors.append(
                _err("DUPLICATE_REQUIRED",
                     f"必修 {req_id}（{course['name']}）在同一批中出现多次；每门必修只认一个组合",
                     req_id=req_id, combo_id=combo_id)
            )
        seen_req.add(req_id)

        if req_id in state["locked"]:
            cur = state["locked"][req_id]
            errors.append(
                _err("REQUIRED_ALREADY_CONFIRMED",
                     f"必修 {req_id}（{course['name']}）已有确认抵认 {cur['combo_id']}，"
                     "原有确认照旧，不能在新批次中覆盖",
                     req_id=req_id, combo_id=combo_id,
                     existing_combo_id=cur["combo_id"])
            )

        combo = combo_defs.get(combo_id) if combo_id else None
        if combo is None:
            errors.append(
                _err("COMBO_NOT_FOUND", f"{where}：认可组合 {combo_id!r} 不存在",
                     req_id=req_id, combo_id=combo_id)
            )
            continue
        if combo["required_course_id"] != req_id:
            errors.append(
                _err("COMBO_MISMATCH",
                     f"组合 {combo_id} 属于必修 {combo['required_course_id']}，"
                     f"不能用于 {req_id}",
                     req_id=req_id, combo_id=combo_id,
                     combo_required_course_id=combo["required_course_id"])
            )
            continue

        opt, missing = make_option(
            combo_id, combo["name"], combo["items"],
            record_by_code, int(course["required_hours"]),
        )
        if missing:
            errors.append(
                _err("RECORD_MISSING",
                     f"组合 {combo_id}（{combo['name']}）缺少该生的外校记录：{', '.join(missing)}",
                     req_id=req_id, combo_id=combo_id, missing_ext_codes=missing)
            )
            continue

        bad_usage = False
        for rid in opt["record_ids"]:
            rec = state["records_by_id"][rid]
            if rid in occupied:
                owner = occupied[rid]
                errors.append(
                    _err(
                        "RECORD_ALREADY_USED",
                        f"外校记录 {rec['ext_code']}（{rec['name']}）已被确认抵认 "
                        f"{owner['required_course_id']}→{owner['combo_id']} 占用，"
                        "每条外校记录只能使用一次",
                        req_id=req_id, combo_id=combo_id,
                        record_id=rid, ext_code=rec["ext_code"],
                        existing_usage=owner,
                    )
                )
                bad_usage = True
            if rid in batch_owner:
                errors.append(
                    _err(
                        "RECORD_CONFLICT_IN_BATCH",
                        f"外校记录 {rec['ext_code']} 在本批中同时被 "
                        f"{batch_owner[rid]} 与 {req_id} 的组合引用",
                        req_id=req_id, combo_id=combo_id,
                        record_id=rid, ext_code=rec["ext_code"],
                        other_required_course_id=batch_owner[rid],
                    )
                )
                bad_usage = True
            batch_owner[rid] = req_id

        if not bad_usage:
            resolved[req_id] = {
                "required_course_id": req_id,
                "combo_id": combo_id,
                "option": opt,
            }

    return resolved, errors


def batch_invalid_error(errors: list[dict[str, Any]], conn: sqlite3.Connection,
                        student_id: str, trial_id: str | None = None) -> APIError:
    return conflict(
        "BATCH_INVALID",
        "本批抵认存在无效项，已整批退回；未写入任何确认，原有确认照旧",
        details={
            "trial_id": trial_id,
            "student_id": student_id,
            "error_count": len(errors),
            "errors": errors,
            "existing_confirmations": fetch_recognitions(conn, student_id),
        },
    )


# ---------------------------------------------------------------- 试算

def _run_comparison(conn: sqlite3.Connection, student_id: str,
                    resolved: dict[str, dict[str, Any]] | None,
                    errors: list[dict[str, Any]]) -> dict[str, Any]:
    state = state_for_planning(conn, student_id)
    baseline = build_plan(
        state["courses"], state["options_by_req"], state["record_index"],
        state["locked"], state["locked_status"], state["records_by_id"],
    )
    if errors or resolved is None:
        return {"baseline": baseline, "with_tentative": None, "comparison": None}

    locked = dict(state["locked"])
    locked_status = dict(state["locked_status"])
    for req_id, item in resolved.items():
        locked[req_id] = item["option"]
        locked_status[req_id] = "tentative"
    with_tentative = build_plan(
        state["courses"], state["options_by_req"], state["record_index"],
        locked, locked_status, state["records_by_id"],
    )
    return {
        "baseline": baseline,
        "with_tentative": with_tentative,
        "comparison": compare_plans(baseline, with_tentative),
    }


def create_trial(conn: sqlite3.Connection, payload: TrialCreate) -> dict[str, Any]:
    student_id = payload.student_id
    fetch_student(conn, student_id)
    selections = [s.model_dump() for s in payload.tentative]

    resolved, errors = validate_selections(conn, student_id, selections)
    result = _run_comparison(conn, student_id, resolved if not errors else None, errors)
    result["creation_errors"] = errors

    trial_id = "T-" + uuid.uuid4().hex[:12].upper()
    base_state = {
        "fingerprint": state_fingerprint(conn, student_id),
        "record_count": len(fetch_records(conn, student_id)),
        "confirmed": [
            {"required_course_id": g["required_course_id"], "combo_id": g["combo_id"],
             "batch_id": g["batch_id"]}
            for g in fetch_recognitions(conn, student_id)
        ],
    }
    conn.execute(
        "INSERT INTO trials(id, student_id, status, tentative_json, result_json, base_state_json)"
        " VALUES (?,?, 'draft', ?, ?, ?)",
        (
            trial_id, student_id,
            json.dumps(selections, ensure_ascii=False),
            json.dumps(result, ensure_ascii=False),
            json.dumps(base_state, ensure_ascii=False),
        ),
    )
    conn.commit()
    return get_trial(conn, trial_id)


def get_trial(conn: sqlite3.Connection, trial_id: str, *, recheck: bool = True) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM trials WHERE id=?", (trial_id,)).fetchone()
    if row is None:
        raise not_found("TRIAL_NOT_FOUND", f"试算单 {trial_id} 不存在")
    trial = dict(row)
    tentative = json.loads(trial["tentative_json"])
    result = json.loads(trial["result_json"])
    base_state = json.loads(trial["base_state_json"])

    live: dict[str, Any] = {
        "current_fingerprint": state_fingerprint(conn, trial["student_id"]),
        "base_fingerprint": base_state.get("fingerprint"),
    }
    live["stale"] = live["current_fingerprint"] != live["base_fingerprint"]
    if recheck and trial["status"] != "confirmed":
        _resolved, live_errors = validate_selections(conn, trial["student_id"], tentative)
        live["valid"] = not live_errors
        live["errors"] = live_errors
    else:
        live["valid"] = None
        live["errors"] = []

    return {
        "trial_id": trial["id"],
        "student_id": trial["student_id"],
        "status": trial["status"],
        "created_at": trial["created_at"],
        "confirmed_at": trial["confirmed_at"],
        "tentative": tentative,
        "base_state": base_state,
        "result": result,
        "live_check": live,
    }


# ---------------------------------------------------------------- 确认

def apply_batch(conn: sqlite3.Connection, student_id: str,
                resolved: dict[str, dict[str, Any]], trial_id: str | None = None) -> dict[str, Any]:
    batch_id = "B-" + uuid.uuid4().hex[:12].upper()
    created: list[dict[str, Any]] = []
    try:
        with conn:  # 整批一个事务：任一插入失败则全部回滚
            for req_id, item in resolved.items():
                cur = conn.execute(
                    "INSERT INTO recognitions(student_id, required_course_id, combo_id, batch_id)"
                    " VALUES (?,?,?,?)",
                    (student_id, req_id, item["combo_id"], batch_id),
                )
                recognition_id = cur.lastrowid
                for rid in item["option"]["record_ids"]:
                    conn.execute(
                        "INSERT INTO recognition_records(recognition_id, record_id)"
                        " VALUES (?,?)",
                        (recognition_id, rid),
                    )
                created.append({
                    "recognition_id": recognition_id,
                    "required_course_id": req_id,
                    "combo_id": item["combo_id"],
                    "record_ids": item["option"]["record_ids"],
                })
            if trial_id is not None:
                conn.execute(
                    "UPDATE trials SET status='confirmed',"
                    " confirmed_at=datetime('now','localtime') WHERE id=?",
                    (trial_id,),
                )
    except sqlite3.IntegrityError as exc:  # 唯一约束兜底（并发/竞态）
        raise conflict(
            "BATCH_CONFLICT",
            f"确认写入时与当前记录冲突，整批已退回，原有确认不变：{exc}",
        ) from exc

    return {
        "batch_id": batch_id,
        "student_id": student_id,
        "trial_id": trial_id,
        "confirmed_count": len(created),
        "confirmed": created,
        "message": "整批确认成功；试算本身不占记录，此刻起相关外校记录被正式占用",
    }


def confirm_selections(conn: sqlite3.Connection, payload: ConfirmBatchIn) -> dict[str, Any]:
    student_id = payload.student_id
    fetch_student(conn, student_id)
    selections = [s.model_dump() for s in payload.selections]
    resolved, errors = validate_selections(conn, student_id, selections)
    if errors:
        raise batch_invalid_error(errors, conn, student_id)
    return apply_batch(conn, student_id, resolved)


def confirm_trial(conn: sqlite3.Connection, trial_id: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM trials WHERE id=?", (trial_id,)).fetchone()
    if row is None:
        raise not_found("TRIAL_NOT_FOUND", f"试算单 {trial_id} 不存在")
    if row["status"] == "confirmed":
        raise conflict(
            "TRIAL_ALREADY_CONFIRMED",
            f"试算单 {trial_id} 已确认，不能重复确认；如需新抵认请发起新试算",
            details={"trial_id": trial_id},
        )

    student_id = row["student_id"]
    selections = json.loads(row["tentative_json"])

    # 确认时按当前记录重新核对（不复用试算快照结论）
    resolved, errors = validate_selections(conn, student_id, selections)
    if errors:
        conn.execute("UPDATE trials SET status='conflict' WHERE id=?", (trial_id,))
        conn.commit()
        raise batch_invalid_error(errors, conn, student_id, trial_id=trial_id)

    return apply_batch(conn, student_id, resolved, trial_id=trial_id)


# ---------------------------------------------------------------- 学生与记录

def list_students(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT s.id, s.name, s.created_at,
               (SELECT COUNT(*) FROM student_records r WHERE r.student_id=s.id) AS record_count,
               (SELECT COUNT(*) FROM recognitions g WHERE g.student_id=s.id) AS recognition_count
        FROM students s ORDER BY s.id
        """
    ).fetchall()
    return [dict(r) for r in rows]


def create_student(conn: sqlite3.Connection, student_id: str, name: str) -> dict[str, Any]:
    try:
        conn.execute("INSERT INTO students(id, name) VALUES (?,?)", (student_id, name))
        conn.commit()
    except sqlite3.IntegrityError:
        raise conflict("STUDENT_EXISTS", f"学号 {student_id} 已存在")
    return fetch_student(conn, student_id)


def student_detail(conn: sqlite3.Connection, student_id: str) -> dict[str, Any]:
    student = fetch_student(conn, student_id)
    records = [_record_view(r) for r in fetch_records(conn, student_id)]
    recognitions = fetch_recognitions(conn, student_id)
    return {
        "student": student,
        "max_records": MAX_RECORDS,
        "record_count": len(records),
        "records": records,
        "recognitions": recognitions,
        "rules": {
            "max_external_records": MAX_RECORDS,
            "one_combo_per_required_course": True,
            "each_record_used_once": True,
            "trial_does_not_occupy_records": True,
        },
    }


def add_record(conn: sqlite3.Connection, student_id: str, payload: RecordCreate) -> dict[str, Any]:
    fetch_student(conn, student_id)
    ext = conn.execute("SELECT code, name, hours FROM ext_courses WHERE code=?",
                       (payload.ext_code,)).fetchone()
    if ext is None:
        raise bad_request(
            "EXT_COURSE_NOT_FOUND",
            f"外校课程目录中没有代码 {payload.ext_code}；请先在目录中登记或使用已有代码",
            details={"known_codes": [r[0] for r in conn.execute("SELECT code FROM ext_courses ORDER BY code")]},
        )
    count = conn.execute(
        "SELECT COUNT(*) AS c FROM student_records WHERE student_id=?", (student_id,)
    ).fetchone()["c"]
    if count >= MAX_RECORDS:
        raise conflict(
            "RECORD_LIMIT",
            f"每名学生最多 {MAX_RECORDS} 条外校修课记录，该生已有 {count} 条，不能再添加",
            details={"max_records": MAX_RECORDS, "current_count": count},
        )
    hours = payload.hours if payload.hours is not None else int(ext["hours"])
    try:
        cur = conn.execute(
            "INSERT INTO student_records(student_id, ext_code, hours, term) VALUES (?,?,?,?)",
            (student_id, payload.ext_code, hours, payload.term),
        )
        conn.commit()
    except sqlite3.IntegrityError as exc:
        raise conflict(
            "RECORD_DUPLICATE",
            f"该生已存在外校课程 {payload.ext_code} 的记录（同一课程代码只保留一条）",
        ) from exc
    row = conn.execute(
        """
        SELECT r.id, r.student_id, r.ext_code, r.hours, r.term, r.created_at,
               e.name AS ext_name
        FROM student_records r JOIN ext_courses e ON e.code=r.ext_code
        WHERE r.id=?
        """,
        (cur.lastrowid,),
    ).fetchone()
    return _record_view(dict(row))


def delete_record(conn: sqlite3.Connection, student_id: str, record_id: int) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM student_records WHERE id=? AND student_id=?",
        (record_id, student_id),
    ).fetchone()
    if row is None:
        raise not_found("RECORD_NOT_FOUND", f"记录 {record_id} 不属于学生 {student_id} 或不存在")
    used = conn.execute(
        """
        SELECT g.required_course_id, g.combo_id, g.batch_id
        FROM recognition_records rr
        JOIN recognitions g ON g.id = rr.recognition_id
        WHERE rr.record_id=?
        """,
        (record_id,),
    ).fetchall()
    if used:
        raise conflict(
            "RECORD_IN_USE",
            "该外校记录已被确认抵认占用，不能删除（原有确认照旧）",
            details=[dict(r) for r in used],
        )
    conn.execute("DELETE FROM student_records WHERE id=?", (record_id,))
    conn.commit()
    return {"deleted_record_id": record_id, "student_id": student_id}


def catalog(conn: sqlite3.Connection) -> dict[str, Any]:
    ext = [dict(r) for r in conn.execute(
        "SELECT code, name, hours FROM ext_courses ORDER BY code"
    ).fetchall()]
    courses = []
    for c in fetch_courses(conn):
        combos = []
        for cid, combo in fetch_combo_defs(conn).items():
            if combo["required_course_id"] != c["id"]:
                continue
            items = []
            for code in combo["items"]:
                er = conn.execute(
                    "SELECT code, name, hours FROM ext_courses WHERE code=?", (code,)
                ).fetchone()
                items.append(dict(er) if er else {"code": code, "name": code, "hours": None})
            combos.append({**{k: combo[k] for k in ("id", "name", "note")}, "items": items})
        courses.append({**c, "combos": combos})
    return {"ext_courses": ext, "required_courses": courses}
