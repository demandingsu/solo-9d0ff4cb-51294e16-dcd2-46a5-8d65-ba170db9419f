"""业务服务层：当前状态装载、整批校验、试算编排与确认事务。

关键规则落实：
- 试算只读当前记录与已确认抵认，结果落 trials 表但绝不写 recognition_records；
- 试算单的创建与查询在**单一数据库快照（单事务）**内完成状态装载、整批核对、
  两份补修清单与起算依据指纹，杜绝「试算途中记录被删」造成的快照缝隙（旧版会 500）；
- 确认时一律按「当前记录」重新校验；一批中任一项无效 → 抛 BATCH_INVALID，
  不插入任何 recognition，原有确认原样保留（整批事务）；
- 已确认抵认不可被新批次覆盖（每门必修只认一个组合）。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from contextlib import contextmanager
from typing import Any

from app.errors import APIError, bad_request, conflict, not_found
from app.schemas import ConfirmBatchIn, RecordCreate, TrialCreate
from app.solver import MAX_RECORDS, build_plan, compare_plans, make_option


# ---------------------------------------------------------------- 事务管理

@contextmanager
def snapshot(conn: sqlite3.Connection):
    """只读快照事务：事务内所有 SELECT 看到同一个一致时点。

    SQLite 默认为 deferred 事务，首个 SELECT 即获取共享锁；事务期间其他连接
    无法写入，从而保证「同一份已提交的修课记录和已确认抵认」贯穿整个试算/复检。
    """
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN")
    try:
        yield conn
    finally:
        conn.rollback()  # 只读事务：回滚即释放，不改变任何数据


@contextmanager
def write_tx(conn: sqlite3.Connection):
    """立即写事务：先拿 RESERVED 锁再读再写，保证「读取当前状态→整批写入」同事务。"""
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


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


def _occupied_from_state(recognitions: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    """从已装载的确认列表构造占用映射（与状态装载共用同一份数据，不再回库）。"""
    occ: dict[int, dict[str, Any]] = {}
    for g in recognitions:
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
    """装载求解所需的全部当前状态。

    本函数只在调用方提供的事务/快照内运行，返回后整份状态即该事务的一致时点快照，
    后续核对与求解一律复用本字典，不再回库重新查询。
    """
    raw_records = fetch_records(conn, student_id)
    records = [_record_view(r) for r in raw_records]
    records_by_id = {r["id"]: r for r in records}
    record_by_code = {r["ext_code"]: r for r in records}
    record_index = {rid: i for i, rid in enumerate(sorted(records_by_id))}

    courses = fetch_courses(conn)
    course_by_id = {c["id"]: c for c in courses}
    combo_defs = fetch_combo_defs(conn)

    options_by_req: dict[str, list[dict[str, Any]]] = {c["id"]: [] for c in courses}
    for cid, combo in combo_defs.items():
        course = course_by_id[combo["required_course_id"]]
        opt, _missing = make_option(
            cid, combo["name"], combo["items"], record_by_code, int(course["required_hours"])
        )
        if opt is not None:
            options_by_req[combo["required_course_id"]].append(opt)

    # 已确认抵认只装载一次：锁定项、占用映射、起算依据与指纹全部复用这份数据
    recognitions = fetch_recognitions(conn, student_id)

    # 已确认抵认作为锁定项（以 recognition_records 中实际占用的记录为准）
    locked: dict[str, dict[str, Any]] = {}
    locked_status: dict[str, str] = {}
    for g in recognitions:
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
        "recognitions": recognitions,
        "occupied": _occupied_from_state(recognitions),
    }


def state_fingerprint_from_state(state: dict[str, Any]) -> str:
    """对**已装载的一致状态**计算指纹（记录 + 确认 + 确认占用）。

    与试算/复检使用同一份内存状态，保证「过期提示」与「暂选是否仍可用」
    是按同一时点的当前状态判断的；规范化结构与旧 SQL 版本完全一致，旧单指纹可直接比对。
    """
    recs = sorted(
        (
            (r["id"], r["ext_code"], int(r["hours"]), r.get("term"))
            for r in state["records"]
        ),
        key=lambda x: x[0],
    )
    confs = sorted(
        (
            (g["required_course_id"], g["combo_id"], g["batch_id"])
            for g in state["recognitions"]
        ),
        key=lambda x: x[0],
    )
    used: list[tuple[Any, ...]] = []
    for g in state["recognitions"]:
        for r in g["used_records"]:
            used.append((int(r["record_id"]), g["required_course_id"], g["combo_id"]))
    used.sort(key=lambda x: x[0])
    canonical = json.dumps(
        {
            "records": [tuple(r) for r in recs],
            "confirmations": [tuple(c) for c in confs],
            "usage": [tuple(u) for u in used],
        },
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def state_fingerprint(conn: sqlite3.Connection, student_id: str) -> str:
    """当前记录 + 确认占用的指纹（内部在快照事务内装载一次状态）。"""
    with snapshot(conn):
        return state_fingerprint_from_state(state_for_planning(conn, student_id))


def base_state_from_state(state: dict[str, Any]) -> dict[str, Any]:
    """构造试算单保存的「起算依据」：同一时点的修课记录快照与已确认抵认快照。

    暂选核对、基线/带暂选两份补修清单与本依据全部来自同一份 state，
    回看旧单时可据此还原创建时点并与当前状态对比。
    """
    return {
        "fingerprint": state_fingerprint_from_state(state),
        "record_count": len(state["records"]),
        "records": [
            {
                "id": r["id"],
                "ext_code": r["ext_code"],
                "name": r["name"],
                "hours": int(r["hours"]),
                "term": r.get("term"),
            }
            for r in sorted(state["records"], key=lambda r: r["id"])
        ],
        "confirmed": [
            {
                "required_course_id": g["required_course_id"],
                "required_name": g["required_name"],
                "combo_id": g["combo_id"],
                "batch_id": g["batch_id"],
                "record_ids": [int(r["record_id"]) for r in g["used_records"]],
                "record_ext_codes": [r["ext_code"] for r in g["used_records"]],
            }
            for g in sorted(state["recognitions"], key=lambda g: g["required_course_id"])
        ],
    }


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
    state: dict[str, Any],
    selections: list[dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """按**给定的一致状态快照**核对一批暂选/确认项（纯函数，不回库）。

    返回 (resolved, errors)：resolved 以 required_course_id 为键，
    每项含 combo_id 与求解选项 option；errors 非空时整批不可确认。
    调用方负责先在事务内用 state_for_planning 装载 state。
    """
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


def batch_invalid_error(errors: list[dict[str, Any]], state: dict[str, Any],
                        student_id: str, trial_id: str | None = None) -> APIError:
    return conflict(
        "BATCH_INVALID",
        "本批抵认存在无效项，已整批退回；未写入任何确认，原有确认照旧",
        details={
            "trial_id": trial_id,
            "student_id": student_id,
            "error_count": len(errors),
            "errors": errors,
            "existing_confirmations": state["recognitions"],
        },
    )


# ---------------------------------------------------------------- 试算

def run_comparison(state: dict[str, Any],
                   resolved: dict[str, dict[str, Any]] | None,
                   errors: list[dict[str, Any]]) -> dict[str, Any]:
    """在**同一份 state 快照**上产出基线与带暂选两份补修清单。

    暂选核对（resolved/errors）、基线清单、带暂选清单因此严格共用同一时点的
    修课记录与已确认抵认；暂选无效（errors 非空）时仍照常给出基线清单与原因，
    with_tentative/comparison 置空。
    """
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
    selections = [s.model_dump() for s in payload.tentative]

    # 单一写事务：状态装载 → 暂选核对 → 两份清单 → 起算依据 → 落库，全程同一时点。
    # 事务持有期间其他连接的删记录/确认写入会被阻塞，杜绝中途删课导致的 500 与双算。
    with write_tx(conn):
        fetch_student(conn, student_id)
        state = state_for_planning(conn, student_id)
        resolved, errors = validate_selections(state, selections)
        result = run_comparison(state, resolved if not errors else None, errors)
        result["creation_errors"] = errors
        base_state = base_state_from_state(state)

        trial_id = "T-" + uuid.uuid4().hex[:12].upper()
        conn.execute(
            "INSERT INTO trials(id, student_id, status, tentative_json, result_json,"
            " base_state_json) VALUES (?,?,'draft',?,?,?)",
            (
                trial_id, student_id,
                json.dumps(selections, ensure_ascii=False),
                json.dumps(result, ensure_ascii=False),
                json.dumps(base_state, ensure_ascii=False),
            ),
        )
    return get_trial(conn, trial_id)


def get_trial(conn: sqlite3.Connection, trial_id: str, *, recheck: bool = True) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM trials WHERE id=?", (trial_id,)).fetchone()
    if row is None:
        raise not_found("TRIAL_NOT_FOUND", f"试算单 {trial_id} 不存在")
    trial = dict(row)
    tentative = json.loads(trial["tentative_json"])
    result = json.loads(trial["result_json"])
    base_state = json.loads(trial["base_state_json"])

    # 复检同样在单一快照内完成：stale（指纹）与 valid（暂选核对）取自同一份当前状态，
    # 两者的时点严格一致；回看时 result/base_state 始终返回创建时保存的原清单与依据。
    with snapshot(conn):
        live: dict[str, Any] = {
            "base_fingerprint": base_state.get("fingerprint"),
        }
        if recheck and trial["status"] != "confirmed":
            state = state_for_planning(conn, trial["student_id"])
            current_fp = state_fingerprint_from_state(state)
            live["current_fingerprint"] = current_fp
            live["stale"] = current_fp != live["base_fingerprint"]
            _resolved, live_errors = validate_selections(state, tentative)
            live["valid"] = not live_errors
            live["errors"] = live_errors
        else:
            live["current_fingerprint"] = state_fingerprint(
                conn, trial["student_id"]
            )
            live["stale"] = live["current_fingerprint"] != live["base_fingerprint"]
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
    """在调用方已开启的写事务内整批写入；不在此处自开/提交事务。"""
    batch_id = "B-" + uuid.uuid4().hex[:12].upper()
    created: list[dict[str, Any]] = []
    try:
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
    selections = [s.model_dump() for s in payload.selections]
    # 立即写事务：先锁定再装载当前状态、整批核对、写入，全部同一事务同一时点
    with write_tx(conn):
        fetch_student(conn, student_id)
        state = state_for_planning(conn, student_id)
        resolved, errors = validate_selections(state, selections)
        if errors:
            raise batch_invalid_error(errors, state, student_id)
        return apply_batch(conn, student_id, resolved)


class _TrialConflict(Exception):
    """内部信号：整批确认无效，需在外层回滚后把试算单标记为 conflict。"""

    def __init__(self, api_error: APIError, trial_id: str):
        super().__init__(api_error.message)
        self.api_error = api_error
        self.trial_id = trial_id


def _confirm_trial(conn: sqlite3.Connection, trial_id: str) -> dict[str, Any]:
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

    # 确认时按当前记录重新核对（不复用试算快照结论）；核对与写入在同一立即写事务内
    with write_tx(conn):
        state = state_for_planning(conn, student_id)
        resolved, errors = validate_selections(state, selections)
        if errors:
            # 试算单置 conflict 属于试算元数据，不属于被退回的确认批；
            # 先构造错误让外层写事务整体回滚（不写入任何 recognition），
            # 回滚后用独立事务标记 conflict，原有确认照旧。
            pending_error = batch_invalid_error(
                errors, state, student_id, trial_id=trial_id
            )
            raise _TrialConflict(pending_error, trial_id)
        return apply_batch(conn, student_id, resolved, trial_id=trial_id)


def confirm_trial(conn: sqlite3.Connection, trial_id: str) -> dict[str, Any]:
    try:
        return _confirm_trial(conn, trial_id)
    except _TrialConflict as exc:
        with write_tx(conn):  # 外层事务已回滚，独立提交试算单状态
            conn.execute(
                "UPDATE trials SET status='conflict' WHERE id=?", (exc.trial_id,)
            )
        raise exc.api_error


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
        with write_tx(conn):
            conn.execute("INSERT INTO students(id, name) VALUES (?,?)", (student_id, name))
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
    # 单事务内完成「目录核对 → 上限计数 → 插入」，并通过写锁与试算快照互斥
    with write_tx(conn):
        fetch_student(conn, student_id)
        ext = conn.execute("SELECT code, name, hours FROM ext_courses WHERE code=?",
                           (payload.ext_code,)).fetchone()
        if ext is None:
            raise bad_request(
                "EXT_COURSE_NOT_FOUND",
                f"外校课程目录中没有代码 {payload.ext_code}；请先在目录中登记或使用已有代码",
                details={"known_codes": [r[0] for r in conn.execute(
                    "SELECT code FROM ext_courses ORDER BY code")]},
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
                "INSERT INTO student_records(student_id, ext_code, hours, term)"
                " VALUES (?,?,?,?)",
                (student_id, payload.ext_code, hours, payload.term),
            )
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
    # 写事务先拿锁：与正在进行的试算快照互斥，避免「试算途中删记录」造成快照缝隙
    with write_tx(conn):
        row = conn.execute(
            "SELECT * FROM student_records WHERE id=? AND student_id=?",
            (record_id, student_id),
        ).fetchone()
        if row is None:
            raise not_found(
                "RECORD_NOT_FOUND",
                f"记录 {record_id} 不属于学生 {student_id} 或不存在",
            )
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
