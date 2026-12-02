#!/usr/bin/env python3
"""交付演示脚本：对正在运行的 API（默认 http://127.0.0.1:8000）跑完整业务剧情。

剧情：
  场景一  S2026001 老师暂选 R2→C21（看似满分覆盖），试算显示反而多补 40 学时；
          该暂选合规，确认成功。
  场景二  S2026002 先建旧试算（R1→C12），随后另一批确认占用其所需记录，
          再确认旧试算 → 409 整批退回，原有确认照旧。
  附加    混合批次一项无效 → 整批不写入；每生 16 条记录上限；重复记录拦截。
  修复回归 删课撞上创建（并发，无 500、暂选无效仍给基线与原因）；
          确认撞上查单（并发，查单始终 200、stale/valid 同时点）；
          回看旧单保留原清单与起算依据；一条高数记录绝不双算两门课。

用法：python scripts/demo.py [BASE_URL]
退出码 0 表示全部断言通过。
"""
from __future__ import annotations

import json
import sys
import threading
import time
import urllib.error
import urllib.request

BASE = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:8000"
FAILURES: list[str] = []


def check(cond: bool, msg: str) -> None:
    tag = "PASS" if cond else "FAIL"
    print(f"  [{tag}] {msg}")
    if not cond:
        FAILURES.append(msg)


def call(method: str, path: str, body=None):
    url = BASE + path
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            status = resp.status
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        status = exc.code
        raw = exc.read().decode("utf-8")
    try:
        payload = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        payload = raw
    print(f"\n>>> {method} {path} -> HTTP {status}")
    if body is not None:
        print("    请求: " + json.dumps(body, ensure_ascii=False))
    return status, payload


def show_plan(title: str, plan: dict) -> None:
    t = plan["totals"]
    print(f"  ▶ {title}：补修总学时 {t['makeup_hours']}，"
          f"补修课程 {t['makeup_course_count']} 门，"
          f"抵认 {t['recognized_hours']}/{t['required_hours']} 学时，"
          f"占用外校记录 {t['record_count_used']} 条")
    for it in plan["items"]:
        combo = f"{it['combo_id']} {it['combo_name']}" if it["combo_id"] else "（不抵认）"
        mark = {"confirmed": "已确认", "tentative": "暂选", "optimized": "自由最优", "none": "全补"}.get(
            it["status"], it["status"])
        print(f"      · [{mark}] {it['required_code']} {it['required_name']}："
              f"必修 {it['required_hours']} / 抵认 {it['recognized_hours']} / 补修 {it['makeup_hours']}"
              f"  ← {combo}")
    if not plan["makeup_list"]:
        print("      （补修清单为空：全部必修均被组合覆盖）")


def wait_for_health() -> None:
    print(f"等待服务就绪：{BASE}/health")
    for i in range(30):
        try:
            with urllib.request.urlopen(BASE + "/health", timeout=3) as resp:
                if resp.status == 200:
                    print("  服务已就绪。")
                    return
        except Exception:
            time.sleep(1)
    raise SystemExit("服务在 30 秒内未就绪，请先启动 API（docker compose up 或 uvicorn）")


def main() -> int:
    wait_for_health()

    # /docs 可访问
    try:
        with urllib.request.urlopen(BASE + "/docs", timeout=5) as resp:
            docs_html = resp.read().decode("utf-8", errors="replace")
        check(resp.status == 200 and "swagger" in docs_html.lower(), "GET /docs 返回 Swagger UI")
    except Exception as exc:  # noqa: BLE001
        check(False, f"GET /docs 可访问：{exc}")

    # 0. 重置标准演示数据，保证可重复
    status, data = call("POST", "/api/admin/reset-demo")
    check(status == 200 and data.get("reset") is True, "重置演示数据成功")
    print("    播种计数：" + json.dumps(data.get("seeded", {}), ensure_ascii=False))

    # ============================================================
    # 场景一：老师暂选导致多补课（合规但更差，仍可确认）
    # ============================================================
    print("\n" + "=" * 78)
    print("场景一：S2026001 林晓 —— 暂选 R2→C21（单门高数抵认，表面满分覆盖）")
    print("=" * 78)

    status, stu = call("GET", "/api/students/S2026001")
    check(status == 200, "读取 S2026001 详情")
    print(f"    外校记录 {stu['record_count']}/{stu['max_records']} 条；"
          f"已有确认 {[g['required_course_id'] + '→' + g['combo_id'] for g in stu['recognitions']]}")

    body = {"student_id": "S2026001",
            "tentative": [{"required_course_id": "R2", "combo_id": "C21"}]}
    status, trial = call("POST", "/api/trials", body)
    check(status == 201, "创建试算单成功")
    tid1 = trial["trial_id"]
    print(f"    试算单 {tid1}；创建时暂选校验错误：{trial['result']['creation_errors']}")
    check(trial["live_check"]["valid"] is True, "暂选 R2→C21 当前合规（记录存在且未被占用）")

    res = trial["result"]
    cmp_ = res["comparison"]
    print("\n  --- 无老师暂选：全局最省学时方案（沿用已确认 R3→C31）---")
    show_plan("基线", res["baseline"])
    print("\n  --- 带老师暂选 R2→C21：其余课程继续最优 ---")
    show_plan("带暂选", res["with_tentative"])

    print(f"\n  学时差：带暂选 {cmp_['with_tentative_makeup_hours']} - "
          f"基线 {cmp_['baseline_makeup_hours']} = {cmp_['delta_makeup_hours']} 学时")
    for d in cmp_["course_diffs"]:
        print(f"    课程差异 {d['required_code'] if 'required_code' in d else d['required_course_id']} "
              f"{d['required_name']}：{d['baseline_combo_id']} 补修 {d['baseline_makeup_hours']} → "
              f"{d['tentative_combo_id']} 补修 {d['tentative_makeup_hours']} "
              f"(Δ{d['makeup_delta']:+d})")

    check(cmp_["baseline_makeup_hours"] == 56, "基线最省补修 = 56 学时（R1→C11 补16 + R2→C22 补40）")
    check(cmp_["with_tentative_makeup_hours"] == 96, "带暂选补修 = 96 学时（R1 被锁死只能全补 96）")
    check(cmp_["delta_makeup_hours"] == 40, "学时差 = +40（暂选导致多补 40 学时）")
    check(cmp_["tentative_causes_more"] is True, "标记 tentative_causes_more=true")

    # 试算不占记录
    status, stu2 = call("GET", "/api/students/S2026001")
    check({g["required_course_id"] for g in stu2["recognitions"]} == {"R3"},
          "试算后 S2026001 仍只有种子确认 R3（试算不占记录）")

    # 合规的更差暂选也能确认
    status, confirmed = call("POST", f"/api/trials/{tid1}/confirm")
    check(status == 201 and confirmed["confirmed_count"] == 1,
          "合规但增加补修的暂选确认成功（201，1 项）")
    print("    确认结果：" + json.dumps(confirmed, ensure_ascii=False))

    status, stu3 = call("GET", "/api/students/S2026001")
    conf_map = {g["required_course_id"]: g["combo_id"] for g in stu3["recognitions"]}
    check(conf_map == {"R3": "C31", "R2": "C21"},
          f"确认后 S2026001 抵认态为 {conf_map}")
    status, t1again = call("GET", f"/api/trials/{tid1}")
    check(t1again["status"] == "confirmed", "试算单状态已置为 confirmed")
    status, dup = call("POST", f"/api/trials/{tid1}/confirm")
    check(status == 409 and dup["error"]["code"] == "TRIAL_ALREADY_CONFIRMED",
          "重复确认同一试算被拒（409 TRIAL_ALREADY_CONFIRMED）")

    # ============================================================
    # 场景二：旧试算遇到冲突
    # ============================================================
    print("\n" + "=" * 78)
    print("场景二：S2026002 陈晨 —— 旧试算 T_old（R1→C12）事后遇到记录冲突")
    print("=" * 78)

    status, stu = call("GET", "/api/students/S2026002")
    seed_conf = {g["required_course_id"]: g["combo_id"] for g in stu["recognitions"]}
    check(seed_conf == {"R3": "C31"}, f"初始已有种子确认 {seed_conf}（原有确认）")
    print(f"    外校记录 {[r['ext_code'] for r in stu['records']]}")

    status, told = call("POST", "/api/trials", {
        "student_id": "S2026002",
        "tentative": [{"required_course_id": "R1", "combo_id": "C12"}],
    })
    check(status == 201, "旧试算创建成功（当时 R1→C12 所需 MATH-EXT-01/02 均空闲）")
    tid_old = told["trial_id"]
    old_cmp = told["result"]["comparison"]
    print(f"    旧试算 {tid_old}：基线补修 {old_cmp['baseline_makeup_hours']}，"
          f"带暂选 {old_cmp['with_tentative_makeup_hours']}，Δ{old_cmp['delta_makeup_hours']:+d}")
    check(told["live_check"]["valid"] is True, "旧试算创建时暂选合规")

    # 事后状态变化：另一批确认 R2→C21，占用旧试算需要的 MATH-EXT-01
    status, newconf = call("POST", "/api/confirmations", {
        "student_id": "S2026002",
        "selections": [{"required_course_id": "R2", "combo_id": "C21"}],
    })
    check(status == 201, "期间另一批确认 R2→C21 成功（占用 MATH-EXT-01）")

    status, told_now = call("GET", f"/api/trials/{tid_old}")
    lc = told_now["live_check"]
    print(f"    旧试算复检：stale={lc['stale']} valid={lc['valid']} "
          f"fingerprint {lc['base_fingerprint']} → {lc['current_fingerprint']}")
    for e in lc["errors"]:
        print(f"      冲突预检：[{e['code']}] {e['message']}")
    check(lc["stale"] is True and lc["valid"] is False, "GET 旧试算已能检出状态过期与冲突")
    check(any(e["code"] == "RECORD_ALREADY_USED" for e in lc["errors"]),
          "冲突原因包含 RECORD_ALREADY_USED（MATH-EXT-01 已被 R2→C21 占用）")

    status, reject = call("POST", f"/api/trials/{tid_old}/confirm")
    check(status == 409 and reject["error"]["code"] == "BATCH_INVALID",
          "确认旧试算被整批退回（HTTP 409 BATCH_INVALID）")
    err_codes = [e["code"] for e in reject["error"]["details"]["errors"]]
    print("    退回明细错误码：" + json.dumps(err_codes, ensure_ascii=False))
    print("    退回信息：" + reject["error"]["message"])
    check("RECORD_ALREADY_USED" in err_codes, "退回明细含 RECORD_ALREADY_USED")
    check(reject["error"]["details"]["trial_id"] == tid_old, "退回响应带旧试算 id")

    status, stu = call("GET", "/api/students/S2026002")
    now_conf = {g["required_course_id"]: g["combo_id"] for g in stu["recognitions"]}
    print(f"    冲突后 S2026002 确认态：{now_conf}")
    check(now_conf == {"R3": "C31", "R2": "C21"},
          "旧试算的 R1→C12 未写入；种子 R3 与期间 R2 确认均照旧保留")
    status, told_final = call("GET", f"/api/trials/{tid_old}")
    check(told_final["status"] == "conflict", "旧试算状态标记为 conflict")

    # ============================================================
    # 附加：混合批次一项无效 → 整批退回，合法项也不写入
    # ============================================================
    print("\n" + "=" * 78)
    print("附加：S2026001 混合批次 [R1→C11（记录已被占用，无效）, R4→C41（合法）]")
    print("=" * 78)
    status, mixed = call("POST", "/api/confirmations", {
        "student_id": "S2026001",
        "selections": [
            {"required_course_id": "R1", "combo_id": "C11"},
            {"required_course_id": "R4", "combo_id": "C41"},
        ],
    })
    check(status == 409 and mixed["error"]["code"] == "BATCH_INVALID",
          "混合批次被拒（409 BATCH_INVALID）")
    codes = [e["code"] for e in mixed["error"]["details"]["errors"]]
    print("    错误码：" + json.dumps(codes, ensure_ascii=False))
    check("RECORD_ALREADY_USED" in codes, "R1→C11 因 MATH-EXT-01 被 R2 占用而无效")
    status, stu = call("GET", "/api/students/S2026001")
    final_conf = {g["required_course_id"]: g["combo_id"] for g in stu["recognitions"]}
    check(final_conf == {"R3": "C31", "R2": "C21"},
          f"整批回退后合法的 R4→C41 也未写入（当前确认态 {final_conf}）")

    # ============================================================
    # 附加：16 条外校记录上限
    # ============================================================
    print("\n" + "=" * 78)
    print("附加：每生最多 16 条外校记录")
    print("=" * 78)
    sid = "S900001"
    call("POST", "/api/students", {"id": sid, "name": "上限测试生"})
    status, cat = call("GET", "/api/catalog")
    codes = [c["code"] for c in cat["ext_courses"]]
    check(len(codes) >= 17, f"外校目录至少 17 个代码（实际 {len(codes)}），可测上限")

    ok = 0
    for i, code in enumerate(codes[:15]):
        st, _ = call("POST", f"/api/students/{sid}/records", {"ext_code": code})
        if st == 201:
            ok += 1
    check(ok == 15, f"前 15 条记录添加成功（{ok}/15）")

    st, dup = call("POST", f"/api/students/{sid}/records", {"ext_code": codes[0]})
    check(st == 409 and dup["error"]["code"] == "RECORD_DUPLICATE",
          "同一外校课程代码重复添加被拒（RECORD_DUPLICATE）")

    st, _ = call("POST", f"/api/students/{sid}/records", {"ext_code": codes[15]})
    check(st == 201, "第 16 条记录添加成功（达到上限）")

    st, over = call("POST", f"/api/students/{sid}/records", {"ext_code": codes[16]})
    check(st == 409 and over["error"]["code"] == "RECORD_LIMIT",
          "第 17 条被拒（409 RECORD_LIMIT，最多 16 条）")
    print("    上限拦截信息：" + over["error"]["message"])

    # ============================================================
    # 修复回归 A：删课撞上创建（并发，旧版会 500）
    # ============================================================
    print("\n" + "=" * 78)
    print("修复回归 A：并发「删 MATH-EXT-01」撞上「创建 R2→C21 试算单」")
    print("=" * 78)
    # 先重置，保证 S2026001 的 MATH-EXT-01 记录存在
    call("POST", "/api/admin/reset-demo")
    _, stu = call("GET", "/api/students/S2026001")
    math_rid = next(r["id"] for r in stu["records"] if r["ext_code"] == "MATH-EXT-01")

    race_status: list[tuple[str, int]] = []
    barrier = threading.Barrier(2)

    def race_create():
        barrier.wait()
        for _ in range(15):
            st, body = call("POST", "/api/trials", {
                "student_id": "S2026001",
                "tentative": [{"required_course_id": "R2", "combo_id": "C21"}],
            })
            race_status.append(("trial", st))

    def race_delete():
        barrier.wait()
        for _ in range(15):
            st, _ = call("DELETE", f"/api/students/S2026001/records/{math_rid}")
            race_status.append(("delete", st))

    ta = threading.Thread(target=race_create)
    tb = threading.Thread(target=race_delete)
    ta.start(); tb.start(); ta.join(); tb.join()

    non_5xx = [s for _, s in race_status if s < 500]
    check(len(non_5xx) == len(race_status),
          f"并发 {len(race_status)} 次请求全部无 5xx（实际 5xx 数 "
          f"{sum(1 for _, s in race_status if s >= 500)}）")
    delete_200 = sum(1 for k, s in race_status if k == "delete" and s == 200)
    check(delete_200 == 1, f"删除恰好成功一次（实际 {delete_200} 次），其余为业务 404")

    # 删除落定后的试算单：暂选无效，但基线清单与原因照常返回
    st, invalid_trial = call("POST", "/api/trials", {
        "student_id": "S2026001",
        "tentative": [{"required_course_id": "R2", "combo_id": "C21"}],
    })
    check(st == 201 and invalid_trial["live_check"]["valid"] is False,
          "记录删除后新建试算单返回 201 且标记暂选无效（不 500）")
    check(invalid_trial["result"]["with_tentative"] is None
          and bool(invalid_trial["result"]["baseline"]["makeup_list"]),
          "暂选无效时照常给出基线补修清单")
    check(any(e["code"] == "RECORD_MISSING"
              for e in invalid_trial["result"]["creation_errors"]),
          "无效原因包含 RECORD_MISSING")

    # ============================================================
    # 修复回归 B：确认撞上查单（并发，查单始终可读、同时点判断）
    # ============================================================
    print("\n" + "=" * 78)
    print("修复回归 B：并发「确认 R2→C21」撞上「反复回看旧试算 R1→C12」")
    print("=" * 78)
    call("POST", "/api/admin/reset-demo")
    _, told = call("POST", "/api/trials", {
        "student_id": "S2026002",
        "tentative": [{"required_course_id": "R1", "combo_id": "C12"}],
    })
    tid_race = told["trial_id"]
    base_delta = told["result"]["comparison"]["delta_makeup_hours"]
    check(told["base_state"]["record_count"] == 5
          and len(told["base_state"]["records"]) == 5,
          "试算单起算依据保存完整修课记录快照（5 条）")

    seen: list[dict] = []
    stop = threading.Event()
    barrier2 = threading.Barrier(2)

    def query_loop():
        barrier2.wait()
        while not stop.is_set():
            st, body = call("GET", f"/api/trials/{tid_race}")
            if st == 200:
                seen.append(body)

    def confirm_race():
        barrier2.wait()
        st, body = call("POST", "/api/confirmations", {
            "student_id": "S2026002",
            "selections": [{"required_course_id": "R2", "combo_id": "C21"}],
        })
        return st, body

    tq = threading.Thread(target=query_loop)
    tq.start()
    st_conf, conf_body = confirm_race()
    stop.set()
    tq.join()

    check(st_conf == 201 and conf_body["confirmed_count"] == 1, "并发确认 R2→C21 成功")
    check(bool(seen), f"并发期间查到 {len(seen)} 次试算单，全部 HTTP 200（无 500）")
    final_view = seen[-1]
    lc = final_view["live_check"]
    check(lc["stale"] is True and lc["valid"] is False,
          "确认落定后查单：stale=true 且 valid=false（同一时点判断，互不矛盾）")
    check(any(e["code"] == "RECORD_ALREADY_USED" for e in lc["errors"]),
          "复检原因包含 RECORD_ALREADY_USED")
    check(final_view["result"]["comparison"]["delta_makeup_hours"] == base_delta,
          f"回看保留创建时原清单（学时差仍为 {base_delta}，未被当前状态改写）")
    check(final_view["base_state"]["record_count"] == 5,
          "回看保留创建时的起算依据（5 条记录快照）")

    # ============================================================
    # 修复回归 C：一条高数记录绝不双算两门课
    # ============================================================
    print("\n" + "=" * 78)
    print("修复回归 C：MATH-EXT-01 不得同时算给 R1 与 R2")
    print("=" * 78)
    st, double = call("POST", "/api/confirmations", {
        "student_id": "S2026002",
        "selections": [
            {"required_course_id": "R1", "combo_id": "C11"},
            {"required_course_id": "R2", "combo_id": "C21"},
        ],
    })
    check(st == 409 and "RECORD_CONFLICT_IN_BATCH"
          in [e["code"] for e in double["error"]["details"]["errors"]],
          "同批两门必修抢同一条高数记录 → 409 批内冲突，整批退回")
    _, stu_s2 = call("GET", "/api/students/S2026002")
    check({g["required_course_id"] for g in stu_s2["recognitions"]} == {"R3", "R2"},
          "双算被拦后确认态不变（仅种子 R3 与上一步 R2）")

    # ============================================================
    print("\n" + "=" * 78)
    if FAILURES:
        print(f"演示完成，但有 {len(FAILURES)} 项断言失败：")
        for f in FAILURES:
            print("  - " + f)
        return 1
    print("全部演示断言通过 ✅  （两个规定场景 + 整批退回 + 16 条上限均符合预期）")
    print("=" * 78)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
