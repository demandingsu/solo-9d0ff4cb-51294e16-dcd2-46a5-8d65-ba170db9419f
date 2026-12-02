"""最省学时补修方案求解（纯计算，不碰数据库）。

问题：每门必修要么不抵认（补修全部必修学时），要么选一个认可组合；
每个组合占用若干外校记录，每条记录全局至多使用一次。
目标：最小化 Σ max(0, 必修学时 − 组合抵认学时)，即补修总学时。

学生外校记录最多 16 条，用记录子集位掩码 + 按必修课程顺序的 DP 即可精确求解
（状态数 ≤ 必修数 × 2^16）。已确认抵认与老师暂选作为锁定项先占用记录与学时，
DP 只优化其余必修。
"""
from __future__ import annotations

from functools import lru_cache
from typing import Any

MAX_RECORDS = 16


def make_option(
    combo_id: str | None,
    combo_name: str | None,
    item_ext_codes: list[str],
    record_by_code: dict[str, dict[str, Any]],
    required_hours: int,
) -> tuple[dict[str, Any] | None, list[str]]:
    """把一个组合的构件代码解析成该生当前记录上的方案选项。

    任一构件缺少对应记录则返回 (None, missing_codes)，该组合不可选。
    抵认学时按当前记录学时合计，并以必修学时封顶。
    """
    missing = [code for code in item_ext_codes if code not in record_by_code]
    if missing:
        return None, missing
    records = [record_by_code[code] for code in item_ext_codes]
    credited = min(required_hours, sum(int(r["hours"]) for r in records))
    return (
        {
            "combo_id": combo_id,
            "combo_name": combo_name,
            "record_ids": [int(r["id"]) for r in records],
            "credited_hours": credited,
            "makeup_hours": required_hours - credited,
        },
        [],
    )


def _mask(option: dict[str, Any], record_index: dict[int, int]) -> int:
    mask = 0
    for rid in option["record_ids"]:
        mask |= 1 << record_index[rid]
    return mask


def build_plan(
    courses: list[dict[str, Any]],
    options_by_req: dict[str, list[dict[str, Any]]],
    record_index: dict[int, int],
    locked: dict[str, dict[str, Any]],
    locked_status: dict[str, str],
    records_by_id: dict[int, dict[str, Any]],
) -> dict[str, Any]:
    """在锁定项（已确认 / 老师暂选）之上求全局最省补修清单。

    返回可直接序列化的 plan：items（每门必修一条）、makeup_list（需补修项）、
    totals 与求解元信息。
    """
    start_mask = 0
    locked_cost = 0
    # 防御性兜底：锁定项（已确认 + 老师暂选）之间不得共享外校记录，
    # 即「每条记录只用一次」在锁定层也必须成立；正常调用方已在整批校验中拦截，
    # 这里再拦一次，避免某条记录被同时算给两门必修（高数双算）。
    locked_owner: dict[int, str] = {}
    for req_id, opt in locked.items():
        for rid in opt["record_ids"]:
            if rid not in record_index:
                raise ValueError(
                    f"锁定项 {req_id}→{opt.get('combo_id')} 引用的记录 {rid} 已不在当前修课记录中"
                )
            owner = locked_owner.get(rid)
            if owner is not None:
                raise ValueError(
                    f"外校记录 {rid} 被锁定项 {owner} 与 {req_id} 同时引用，"
                    "每条外校记录只能用于一门必修"
                )
            locked_owner[rid] = req_id
    for req_id, opt in locked.items():
        start_mask |= _mask(opt, record_index)
        locked_cost += int(opt["makeup_hours"])

    free_courses = [c for c in courses if c["id"] not in locked]

    @lru_cache(maxsize=None)
    def dp(i: int, mask: int) -> tuple[int, tuple[dict[str, Any] | None, ...]]:
        """返回从第 i 门自由必修开始的最优 (补修学时, 每门选择)。

         tie-break：补修学时相同 → 占用记录更少 → 组合 id 字典序更小，
        保证结果确定、可复现。
        """
        if i == len(free_courses):
            return 0, ()
        course = free_courses[i]
        req_id = course["id"]
        candidates: list[tuple[int, dict[str, Any] | None, int]] = [
            (int(course["required_hours"]), None, 0)  # 不抵认
        ]
        for opt in options_by_req.get(req_id, []):
            om = _mask(opt, record_index)
            if om & mask == 0:  # 记录不冲突
                candidates.append((int(opt["makeup_hours"]), opt, om))

        best_key: tuple | None = None
        best_payload: tuple[int, tuple[dict[str, Any] | None, ...]] | None = None
        for local_cost, opt, om in candidates:
            suffix_cost, suffix_choices = dp(i + 1, mask | om)
            total_cost = local_cost + suffix_cost
            choices = (opt,) + suffix_choices
            used_count = sum(len(o["record_ids"]) for o in choices if o)
            id_sig = tuple((o["combo_id"] if o is not None else "") for o in choices)
            key = (total_cost, used_count, id_sig)
            if best_key is None or key < best_key:
                best_key = key
                best_payload = (total_cost, choices)
        assert best_payload is not None
        return best_payload

    extra_cost, choices = dp(0, start_mask)
    choice_by_req = {c["id"]: ch for c, ch in zip(free_courses, choices)}

    items: list[dict[str, Any]] = []
    for course in courses:
        req_id = course["id"]
        if req_id in locked:
            opt = locked[req_id]
            status = locked_status.get(req_id, "confirmed")
        else:
            opt = choice_by_req.get(req_id)
            status = "optimized" if opt is not None else "none"

        if opt is None:
            recognized = 0
            makeup = int(course["required_hours"])
            combo_id = combo_name = None
            used_records: list[dict[str, Any]] = []
        else:
            recognized = int(opt["credited_hours"])
            makeup = int(opt["makeup_hours"])
            combo_id = opt["combo_id"]
            combo_name = opt["combo_name"]
            used_records = [
                {
                    "record_id": rid,
                    "ext_code": records_by_id[rid]["ext_code"],
                    "ext_name": records_by_id[rid]["name"],
                    "hours": int(records_by_id[rid]["hours"]),
                    "term": records_by_id[rid].get("term"),
                }
                for rid in opt["record_ids"]
            ]

        items.append(
            {
                "required_course_id": req_id,
                "required_code": course["code"],
                "required_name": course["name"],
                "required_hours": int(course["required_hours"]),
                "status": status,
                "combo_id": combo_id,
                "combo_name": combo_name,
                "recognized_hours": recognized,
                "makeup_hours": makeup,
                "used_records": used_records,
            }
        )

    makeup_list = [
        {
            "required_course_id": it["required_course_id"],
            "required_code": it["required_code"],
            "required_name": it["required_name"],
            "required_hours": it["required_hours"],
            "recognized_hours": it["recognized_hours"],
            "makeup_hours": it["makeup_hours"],
            "combo_id": it["combo_id"],
            "combo_name": it["combo_name"],
        }
        for it in items
        if it["makeup_hours"] > 0
    ]

    total_required = sum(int(c["required_hours"]) for c in courses)
    total_recognized = sum(it["recognized_hours"] for it in items)
    total_makeup = locked_cost + extra_cost

    return {
        "items": items,
        "makeup_list": makeup_list,
        "totals": {
            "required_hours": total_required,
            "recognized_hours": total_recognized,
            "makeup_hours": total_makeup,
            "makeup_course_count": len(makeup_list),
            "record_count_used": sum(
                len(it["used_records"]) for it in items
            ),
        },
        "solver": {
            "max_records": MAX_RECORDS,
            "dp_states": dp.cache_info().currsize,
        },
    }


def compare_plans(baseline: dict[str, Any], with_tentative: dict[str, Any]) -> dict[str, Any]:
    """对比「无暂选自由最优」与「带老师暂选」两份方案。"""
    base_total = int(baseline["totals"]["makeup_hours"])
    tent_total = int(with_tentative["totals"]["makeup_hours"])
    delta = tent_total - base_total

    base_by_req = {it["required_course_id"]: it for it in baseline["items"]}
    diffs = []
    for it in with_tentative["items"]:
        bid = it["required_course_id"]
        b = base_by_req.get(bid)
        if b is None:
            continue
        if b["makeup_hours"] != it["makeup_hours"] or b["combo_id"] != it["combo_id"]:
            diffs.append(
                {
                    "required_course_id": bid,
                    "required_name": it["required_name"],
                    "baseline_combo_id": b["combo_id"],
                    "baseline_makeup_hours": b["makeup_hours"],
                    "tentative_combo_id": it["combo_id"],
                    "tentative_makeup_hours": it["makeup_hours"],
                    "makeup_delta": it["makeup_hours"] - b["makeup_hours"],
                }
            )

    return {
        "baseline_makeup_hours": base_total,
        "with_tentative_makeup_hours": tent_total,
        "delta_makeup_hours": delta,
        "tentative_causes_more": delta > 0,
        "tentative_improves": delta < 0,
        "equal_hours": delta == 0,
        "course_diffs": diffs,
    }
