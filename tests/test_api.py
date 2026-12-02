"""端到端 API 测试：用临时 SQLite + TestClient，每个用例独立播种。"""
from __future__ import annotations

import threading

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "test_credit.db"))
    from app.main import app

    with TestClient(app) as c:
        yield c


def err(resp):
    return resp.json()["error"]


# ---------------------------------------------------------------- 基础

def test_health_docs_and_root(client):
    r = client.get("/health")
    assert r.status_code == 200 and r.json()["status"] == "ok"
    r = client.get("/docs")
    assert r.status_code == 200 and "swagger" in r.text.lower()
    r = client.get("/")
    assert r.json()["docs"] == "/docs"


def test_seed_data_shape(client):
    cat = client.get("/api/catalog").json()
    assert len(cat["required_courses"]) == 6
    combo_count = sum(len(c["combos"]) for c in cat["required_courses"])
    assert combo_count == 14
    assert len(cat["ext_courses"]) == 20

    s1 = client.get("/api/students/S2026001").json()
    assert s1["record_count"] == 8 and s1["max_records"] == 16
    assert {(g["required_course_id"], g["combo_id"]) for g in s1["recognitions"]} == {
        ("R3", "C31")
    }

    s2 = client.get("/api/students/S2026002").json()
    assert s2["record_count"] == 5
    assert {(g["required_course_id"], g["combo_id"]) for g in s2["recognitions"]} == {
        ("R3", "C31")
    }


# ---------------------------------------------------------------- 场景一数字

def test_trial_baseline_optimum_numbers(client):
    r = client.post("/api/trials", json={
        "student_id": "S2026001",
        "tentative": [{"required_course_id": "R2", "combo_id": "C21"}],
    })
    assert r.status_code == 201, r.text
    trial = r.json()
    cmp_ = trial["result"]["comparison"]
    base = trial["result"]["baseline"]
    with_t = trial["result"]["with_tentative"]

    assert cmp_["baseline_makeup_hours"] == 56
    assert cmp_["with_tentative_makeup_hours"] == 96
    assert cmp_["delta_makeup_hours"] == 40
    assert cmp_["tentative_causes_more"] is True
    assert trial["live_check"]["valid"] is True

    base_choice = {it["required_course_id"]: (it["combo_id"], it["makeup_hours"])
                   for it in base["items"]}
    assert base_choice["R1"] == ("C11", 16)   # r1 给 R1 部分抵认
    assert base_choice["R2"] == ("C22", 40)   # r2 给 R2 部分抵认
    assert base_choice["R4"] == ("C42", 0)    # 两条 CS 记录组合全覆盖
    assert base_choice["R3"] == ("C31", 0)   # 种子已确认，锁定

    tent_choice = {it["required_course_id"]: (it["combo_id"], it["makeup_hours"])
                   for it in with_t["items"]}
    assert tent_choice["R2"] == ("C21", 0)    # 老师暂选被强制
    assert tent_choice["R1"] == (None, 96)    # r1/r2 都被锁死，R1 全补


def test_empty_trial_equals_baseline(client):
    r = client.post("/api/trials", json={"student_id": "S2026001"})
    assert r.status_code == 201
    cmp_ = r.json()["result"]["comparison"]
    assert cmp_["delta_makeup_hours"] == 0


def test_trial_does_not_occupy_records(client):
    before = client.get("/api/students/S2026001").json()
    assert len(before["recognitions"]) == 1
    r = client.post("/api/trials", json={
        "student_id": "S2026001",
        "tentative": [{"required_course_id": "R2", "combo_id": "C21"}],
    })
    assert r.status_code == 201
    after = client.get("/api/students/S2026001").json()
    assert [g["combo_id"] for g in after["recognitions"]] == ["C31"]
    # 两次试算结论一致（试算无副作用）
    r2 = client.post("/api/trials", json={
        "student_id": "S2026001",
        "tentative": [{"required_course_id": "R2", "combo_id": "C21"}],
    })
    assert r2.json()["result"]["comparison"]["delta_makeup_hours"] == 40


def test_compliant_worse_tentative_can_be_confirmed(client):
    r = client.post("/api/trials", json={
        "student_id": "S2026001",
        "tentative": [{"required_course_id": "R2", "combo_id": "C21"}],
    })
    tid = r.json()["trial_id"]
    c = client.post(f"/api/trials/{tid}/confirm")
    assert c.status_code == 201, c.text
    body = c.json()
    assert body["confirmed_count"] == 1
    assert body["confirmed"][0]["required_course_id"] == "R2"

    stu = client.get("/api/students/S2026001").json()
    conf = {g["required_course_id"]: g["combo_id"] for g in stu["recognitions"]}
    assert conf == {"R3": "C31", "R2": "C21"}

    # 重复确认被拒
    again = client.post(f"/api/trials/{tid}/confirm")
    assert again.status_code == 409 and err(again)["code"] == "TRIAL_ALREADY_CONFIRMED"


# ---------------------------------------------------------------- 整批原子性

def test_mixed_batch_one_invalid_rejects_all(client):
    # 先确认 R2→C21，占用 MATH-EXT-01
    t = client.post("/api/trials", json={
        "student_id": "S2026001",
        "tentative": [{"required_course_id": "R2", "combo_id": "C21"}],
    }).json()
    assert client.post(f"/api/trials/{t['trial_id']}/confirm").status_code == 201

    # 混合批：R1→C11 需要已被占用的 MATH-EXT-01（无效）；R4→C41 本身合法
    r = client.post("/api/confirmations", json={
        "student_id": "S2026001",
        "selections": [
            {"required_course_id": "R1", "combo_id": "C11"},
            {"required_course_id": "R4", "combo_id": "C41"},
        ],
    })
    assert r.status_code == 409
    e = err(r)
    assert e["code"] == "BATCH_INVALID"
    codes = [d["code"] for d in e["details"]["errors"]]
    assert "RECORD_ALREADY_USED" in codes
    # 合法项也没有写入；原有确认照旧
    stu = client.get("/api/students/S2026001").json()
    conf = {g["required_course_id"]: g["combo_id"] for g in stu["recognitions"]}
    assert conf == {"R3": "C31", "R2": "C21"}


def test_batch_internal_record_conflict_rejected(client):
    # R1→C12 与 R2→C21 都引用 MATH-EXT-01，同批互相冲突
    r = client.post("/api/confirmations", json={
        "student_id": "S2026002",
        "selections": [
            {"required_course_id": "R1", "combo_id": "C12"},
            {"required_course_id": "R2", "combo_id": "C21"},
        ],
    })
    assert r.status_code == 409
    codes = [d["code"] for d in err(r)["details"]["errors"]]
    assert "RECORD_CONFLICT_IN_BATCH" in codes
    stu = client.get("/api/students/S2026002").json()
    assert {g["required_course_id"] for g in stu["recognitions"]} == {"R3"}


def test_combo_mismatch_and_missing_record_flagged_at_trial(client):
    # C21 属于 R2，却暂选给 R1
    r = client.post("/api/trials", json={
        "student_id": "S2026001",
        "tentative": [{"required_course_id": "R1", "combo_id": "C21"}],
    })
    assert r.status_code == 201
    body = r.json()
    assert body["live_check"]["valid"] is False
    assert any(e["code"] == "COMBO_MISMATCH" for e in body["result"]["creation_errors"])
    assert body["result"]["with_tentative"] is None

    # C13 需要 MATH-EXT-03，该生没有这条记录
    r2 = client.post("/api/trials", json={
        "student_id": "S2026001",
        "tentative": [{"required_course_id": "R1", "combo_id": "C13"}],
    })
    assert any(e["code"] == "RECORD_MISSING"
               for e in r2.json()["result"]["creation_errors"])

    # 带着无效暂选直接确认 → 409
    tid = r2.json()["trial_id"]
    c = client.post(f"/api/trials/{tid}/confirm")
    assert c.status_code == 409 and err(c)["code"] == "BATCH_INVALID"


def test_unknown_student_and_combo_404(client):
    assert client.get("/api/students/NOPE").status_code == 404
    r = client.post("/api/confirmations", json={
        "student_id": "S2026001",
        "selections": [{"required_course_id": "R1", "combo_id": "C999"}],
    })
    assert r.status_code == 409 and err(r)["code"] == "BATCH_INVALID"


# ---------------------------------------------------------------- 旧试算冲突

def test_old_trial_meets_conflict_and_existing_kept(client):
    # 1) 旧试算：S2026002 暂选 R1→C12（当时两条数学记录都空闲）
    t = client.post("/api/trials", json={
        "student_id": "S2026002",
        "tentative": [{"required_course_id": "R1", "combo_id": "C12"}],
    }).json()
    tid = t["trial_id"]
    assert t["live_check"]["valid"] is True

    # 2) 事后状态变化：另一批确认 R2→C21，占用 MATH-EXT-01
    r = client.post("/api/confirmations", json={
        "student_id": "S2026002",
        "selections": [{"required_course_id": "R2", "combo_id": "C21"}],
    })
    assert r.status_code == 201

    # 3) GET 旧试算可检出 stale + 冲突
    g = client.get(f"/api/trials/{tid}").json()
    assert g["live_check"]["stale"] is True
    assert g["live_check"]["valid"] is False
    assert any(e["code"] == "RECORD_ALREADY_USED" for e in g["live_check"]["errors"])

    # 4) 确认旧试算 → 整批退回
    c = client.post(f"/api/trials/{tid}/confirm")
    assert c.status_code == 409
    e = err(c)
    assert e["code"] == "BATCH_INVALID"
    assert any(d["code"] == "RECORD_ALREADY_USED" for d in e["details"]["errors"])

    # 5) 旧试算标记 conflict；R1 未写入；种子 R3 与新 R2 照旧
    assert client.get(f"/api/trials/{tid}").json()["status"] == "conflict"
    stu = client.get("/api/students/S2026002").json()
    conf = {g["required_course_id"]: g["combo_id"] for g in stu["recognitions"]}
    assert conf == {"R3": "C31", "R2": "C21"}


def test_old_trial_still_confirmable_if_state_unchanged(client):
    t = client.post("/api/trials", json={
        "student_id": "S2026002",
        "tentative": [{"required_course_id": "R4", "combo_id": "C41"}],
    }).json()
    c = client.post(f"/api/trials/{t['trial_id']}/confirm")
    assert c.status_code == 201, c.text
    stu = client.get("/api/students/S2026002").json()
    assert {g["required_course_id"] for g in stu["recognitions"]} == {"R3", "R4"}


# ---------------------------------------------------------------- 记录上限与维护

def test_record_limit_16_and_duplicate(client):
    assert client.post("/api/students", json={"id": "S900001", "name": "上限"}).status_code == 201
    codes = [c["code"] for c in client.get("/api/catalog").json()["ext_courses"]]
    assert len(codes) >= 17

    for code in codes[:15]:
        assert client.post("/api/students/S900001/records", json={"ext_code": code}).status_code == 201

    dup = client.post("/api/students/S900001/records", json={"ext_code": codes[0]})
    assert dup.status_code == 409 and err(dup)["code"] == "RECORD_DUPLICATE"

    assert client.post("/api/students/S900001/records",
                      json={"ext_code": codes[15]}).status_code == 201
    over = client.post("/api/students/S900001/records", json={"ext_code": codes[16]})
    assert over.status_code == 409 and err(over)["code"] == "RECORD_LIMIT"

    detail = client.get("/api/students/S900001").json()
    assert detail["record_count"] == 16


def test_unknown_ext_code_rejected(client):
    r = client.post("/api/students/S2026001/records", json={"ext_code": "NO-SUCH-CODE"})
    assert r.status_code == 400 and err(r)["code"] == "EXT_COURSE_NOT_FOUND"


def test_delete_record_protected_when_confirmed(client):
    stu = client.get("/api/students/S2026001").json()
    eng = next(r for r in stu["records"] if r["ext_code"] == "ENG-EXT-01")
    r = client.delete(f"/api/students/S2026001/records/{eng['id']}")
    assert r.status_code == 409 and err(r)["code"] == "RECORD_IN_USE"

    math2 = next(r for r in stu["records"] if r["ext_code"] == "MATH-EXT-02")
    d = client.delete(f"/api/students/S2026001/records/{math2['id']}")
    assert d.status_code == 200
    assert client.get("/api/students/S2026001").json()["record_count"] == 7


def test_reset_demo_restores_seed(client):
    client.post("/api/confirmations", json={
        "student_id": "S2026001",
        "selections": [{"required_course_id": "R6", "combo_id": "C61"}],
    })
    r = client.post("/api/admin/reset-demo")
    assert r.status_code == 200 and r.json()["reset"] is True
    stu = client.get("/api/students/S2026001").json()
    assert stu["record_count"] == 8
    assert {g["required_course_id"] for g in stu["recognitions"]} == {"R3"}


# ---------------------------------------------------------------- 修复回归：快照一致与并发竞态

def _record_id(client, student_id, ext_code):
    stu = client.get(f"/api/students/{student_id}").json()
    return next(r["id"] for r in stu["records"] if r["ext_code"] == ext_code)


def _thread_conn(db_path):
    """每个工作线程独立连接（生产中每请求一连接），真实触发 SQLite 锁竞争。"""
    from app.db import connect
    return connect(db_path)


def test_trial_create_survives_concurrent_record_delete(tmp_path, monkeypatch):
    """删课撞上创建：并发删除暂选引用的记录，创建绝不抛错（旧版 KeyError→500），结论自洽。"""
    from app import service
    from app.db import connect, init_db
    from app.schemas import TrialCreate
    from app.seed import seed_database

    db_path = tmp_path / "race1.db"
    monkeypatch.setenv("DB_PATH", str(db_path))
    boot = connect(db_path)
    init_db(boot)
    seed_database(boot)
    boot.close()

    barrier = threading.Barrier(2)
    outcomes: list = []

    def create_trial():
        conn = _thread_conn(db_path)
        barrier.wait()
        try:
            for _ in range(20):
                try:
                    body = service.create_trial(conn, TrialCreate(
                        student_id="S2026001",
                        tentative=[{"required_course_id": "R2", "combo_id": "C21"}],
                    ))
                    outcomes.append(("trial", 201, body))
                except Exception as exc:  # noqa: BLE001
                    outcomes.append(("trial", "EXC", repr(exc)))
        finally:
            conn.close()

    def delete_record():
        conn = _thread_conn(db_path)
        barrier.wait()
        try:
            rid = next(r["id"] for r in service.student_detail(conn, "S2026001")["records"]
                       if r["ext_code"] == "MATH-EXT-01")
            for _ in range(20):
                try:
                    service.delete_record(conn, "S2026001", rid)
                    outcomes.append(("delete", 200, None))
                except Exception as exc:  # noqa: BLE001
                    # 记录首次删除成功后，后续重试只应得到业务 404（RECORD_NOT_FOUND），
                    # 绝不允许 KeyError/OperationalError 之类的 500
                    from app.errors import APIError
                    if isinstance(exc, APIError) and exc.code == "RECORD_NOT_FOUND":
                        outcomes.append(("delete", 404, None))
                    else:
                        outcomes.append(("delete", "EXC", repr(exc)))
        finally:
            conn.close()

    t1 = threading.Thread(target=create_trial)
    t2 = threading.Thread(target=delete_record)
    t1.start(); t2.start(); t1.join(); t2.join()

    # 并发阶段只断言健壮性：绝不允许非业务异常（旧版 KeyError→500 根因）或锁错误；
    # 试算创建全部成功，删除恰好成功一次（SQLite 写串行，不假设两者的先后时序）
    assert all(s != "EXC" for _, s, _ in outcomes), outcomes
    assert all(kind != "trial" or s == 201 for kind, s, _ in outcomes)
    assert sum(1 for kind, s, _ in outcomes if kind == "delete" and s == 200) == 1

    # 删除已落定后再确定性地建一张试算单：暂选失效，但基线清单与原因照常返回
    check_conn = _thread_conn(db_path)
    try:
        body = service.create_trial(check_conn, TrialCreate(
            student_id="S2026001",
            tentative=[{"required_course_id": "R2", "combo_id": "C21"}],
        ))
    finally:
        check_conn.close()
    assert body["live_check"]["valid"] is False
    assert body["result"]["with_tentative"] is None
    assert body["result"]["baseline"]["makeup_list"]
    assert any(e["code"] == "RECORD_MISSING"
               for e in body["result"]["creation_errors"])


def test_trial_query_keeps_snapshot_and_consistent_live_check(client):
    """回看旧试算：原清单/起算依据保留；stale 与 valid 同一时点、互不矛盾。"""
    t = client.post("/api/trials", json={
        "student_id": "S2026001",
        "tentative": [{"required_course_id": "R2", "combo_id": "C21"}],
    }).json()
    tid = t["trial_id"]
    assert t["base_state"]["record_count"] == 8
    assert len(t["base_state"]["records"]) == 8
    assert [c["combo_id"] for c in t["base_state"]["confirmed"]] == ["C31"]

    rid = _record_id(client, "S2026001", "MATH-EXT-01")
    assert client.delete(f"/api/students/S2026001/records/{rid}").status_code == 200

    g = client.get(f"/api/trials/{tid}").json()
    # 原清单与起算依据原样保留
    assert g["result"]["comparison"]["delta_makeup_hours"] == 40
    assert g["base_state"]["record_count"] == 8
    # stale 与 valid 来自同一快照：这里同时成立（状态已变且暂选已不可用）
    lc = g["live_check"]
    assert lc["stale"] is True and lc["valid"] is False
    assert any(e["code"] == "RECORD_MISSING" for e in lc["errors"])


def test_trial_query_never_errors_under_concurrent_confirmation(tmp_path, monkeypatch):
    """确认撞上查单：并发确认与反复查单，查单始终成功，stale/valid 同时点判断。"""
    from app import service
    from app.db import connect, init_db
    from app.schemas import ConfirmBatchIn, TrialCreate
    from app.seed import seed_database

    db_path = tmp_path / "race2.db"
    monkeypatch.setenv("DB_PATH", str(db_path))
    boot = connect(db_path)
    init_db(boot)
    seed_database(boot)
    c0 = _thread_conn(db_path)
    tid = service.create_trial(c0, TrialCreate(
        student_id="S2026002",
        tentative=[{"required_course_id": "R1", "combo_id": "C12"}],
    ))["trial_id"]
    c0.close()

    barrier = threading.Barrier(2)
    query_results: list = []
    stop = threading.Event()

    def query_loop():
        conn = _thread_conn(db_path)
        barrier.wait()
        try:
            while not stop.is_set():
                try:
                    body = service.get_trial(conn, tid)
                    query_results.append(("ok", body))
                except Exception as exc:  # noqa: BLE001
                    query_results.append(("EXC", repr(exc)))
        finally:
            conn.close()

    def confirm_once():
        conn = _thread_conn(db_path)
        barrier.wait()
        try:
            return service.confirm_selections(conn, ConfirmBatchIn(
                student_id="S2026002",
                selections=[{"required_course_id": "R2", "combo_id": "C21"}],
            ))
        finally:
            conn.close()

    tq = threading.Thread(target=query_loop)
    tq.start()
    confirmed = confirm_once()
    stop.set()
    tq.join()

    assert confirmed["confirmed_count"] == 1
    assert query_results and all(kind == "ok" for kind, _ in query_results), query_results
    # 确认落定后的查单必然检出同一时点的过期与不可用
    last = query_results[-1][1]["live_check"]
    assert last["stale"] is True and last["valid"] is False
    assert any(e["code"] == "RECORD_ALREADY_USED" for e in last["errors"])
    # 原清单始终保留
    assert query_results[-1][1]["result"]["comparison"]["delta_makeup_hours"] == 24


def test_http_concurrent_delete_and_create_never_500(client):
    """HTTP 层并发：删课撞创建，任何请求都不得返回 5xx（含连接跨线程清理问题）。"""
    stu = client.get("/api/students/S2026001").json()
    rid = next(r["id"] for r in stu["records"] if r["ext_code"] == "MATH-EXT-01")
    barrier = threading.Barrier(2)
    statuses: list[tuple[str, int]] = []

    def create_loop():
        barrier.wait()
        for _ in range(15):
            r = client.post("/api/trials", json={
                "student_id": "S2026001",
                "tentative": [{"required_course_id": "R2", "combo_id": "C21"}],
            })
            statuses.append(("trial", r.status_code))

    def delete_loop():
        barrier.wait()
        for _ in range(15):
            r = client.delete(f"/api/students/S2026001/records/{rid}")
            statuses.append(("delete", r.status_code))

    t1 = threading.Thread(target=create_loop)
    t2 = threading.Thread(target=delete_loop)
    t1.start(); t2.start(); t1.join(); t2.join()

    assert all(s < 500 for _, s in statuses), statuses
    assert sum(1 for k, s in statuses if k == "delete" and s == 200) == 1
    # 删除落定后的新建试算单：暂选无效但仍 201 且给基线
    later = [client.post("/api/trials", json={
        "student_id": "S2026001",
        "tentative": [{"required_course_id": "R2", "combo_id": "C21"}],
    }).json()]
    assert later[0]["live_check"]["valid"] is False
    assert later[0]["result"]["with_tentative"] is None
    assert later[0]["result"]["baseline"]["makeup_list"]


def test_one_record_never_double_counted_across_trial_and_confirmation(client):
    """高数记录不得同时算给两门课：试算暂选占用后，另一门的确认必须被拒。"""
    # 试算暂选 R2→C21（占用 MATH-EXT-01），不写确认、不占记录
    t = client.post("/api/trials", json={
        "student_id": "S2026001",
        "tentative": [{"required_course_id": "R2", "combo_id": "C21"}],
    })
    assert t.status_code == 201
    stu = client.get("/api/students/S2026001").json()
    assert {g["required_course_id"] for g in stu["recognitions"]} == {"R3"}

    # 同批两门必修抢同一条高数记录 → 批内冲突，整批退回
    r = client.post("/api/confirmations", json={
        "student_id": "S2026001",
        "selections": [
            {"required_course_id": "R1", "combo_id": "C11"},
            {"required_course_id": "R2", "combo_id": "C21"},
        ],
    })
    assert r.status_code == 409
    codes = [e["code"] for e in err(r)["details"]["errors"]]
    assert "RECORD_CONFLICT_IN_BATCH" in codes

    # 先确认 R2→C21，再试 R1→C11：同一条记录的第二次使用被拒，绝不双算
    t2 = client.post("/api/trials", json={
        "student_id": "S2026001",
        "tentative": [{"required_course_id": "R2", "combo_id": "C21"}],
    }).json()
    assert client.post(f"/api/trials/{t2['trial_id']}/confirm").status_code == 201
    again = client.post("/api/confirmations", json={
        "student_id": "S2026001",
        "selections": [{"required_course_id": "R1", "combo_id": "C11"}],
    })
    assert again.status_code == 409
    assert any(e["code"] == "RECORD_ALREADY_USED"
               for e in err(again)["details"]["errors"])
    stu = client.get("/api/students/S2026001").json()
    assert {g["required_course_id"] for g in stu["recognitions"]} == {"R2", "R3"}


# ---------------------------------------------------------------- 求解器纯函数

def test_solver_prefers_global_optimum_over_greedy():
    from app.solver import build_plan

    courses = [
        {"id": "RA", "code": "A1", "name": "必修A", "required_hours": 96},
        {"id": "RB", "code": "B1", "name": "必修B", "required_hours": 80},
    ]
    r1, r2 = {"id": 1, "ext_code": "X1", "name": "外A", "hours": 80, "term": None}, \
             {"id": 2, "ext_code": "X2", "name": "外B", "hours": 40, "term": None}
    records_by_id = {1: r1, 2: r2}
    record_index = {1: 0, 2: 1}

    def opt(cid, name, rids, credit, makeup):
        return {"combo_id": cid, "combo_name": name, "record_ids": rids,
                "credited_hours": credit, "makeup_hours": makeup}

    options = {
        "RA": [opt("A-short", "A单", [1], 80, 16),
               opt("A-full", "A组合", [1, 2], 96, 0)],
        "RB": [opt("B-full", "B单", [1], 80, 0),
               opt("B-short", "B短", [2], 40, 40)],
    }
    plan = build_plan(courses, options, record_index, {}, {}, records_by_id)
    # 全局最优 = RA→A-short(补16) + RB→B-short(补40) = 56；
    # 贪婪地让 RB 抢 r1 全抵（0）会逼 RA 全补 96 → 96。
    assert plan["totals"]["makeup_hours"] == 56
    chosen = {it["required_course_id"]: it["combo_id"] for it in plan["items"]}
    assert chosen == {"RA": "A-short", "RB": "B-short"}

    # 锁定 RB→B-full（老师暂选）后只能 RA 全补
    locked = {"RB": options["RB"][0]}
    plan2 = build_plan(courses, options, record_index, locked,
                      {"RB": "tentative"}, records_by_id)
    assert plan2["totals"]["makeup_hours"] == 96


def test_solver_rejects_overlapping_locked_records():
    """锁定项之间共享记录（一条记录算两门课）必须显式报错，不得静默双算。"""
    import pytest as _pt
    from app.solver import build_plan

    courses = [
        {"id": "RA", "code": "A1", "name": "必修A", "required_hours": 96},
        {"id": "RB", "code": "B1", "name": "必修B", "required_hours": 80},
    ]
    r1 = {"id": 1, "ext_code": "X1", "name": "外A", "hours": 80, "term": None}
    records_by_id = {1: r1}
    record_index = {1: 0}

    def opt(cid, rids):
        return {"combo_id": cid, "combo_name": cid, "record_ids": rids,
                "credited_hours": 80, "makeup_hours": 0}

    options = {"RA": [opt("A", [1])], "RB": [opt("B", [1])]}
    with _pt.raises(ValueError, match="只能用于一门必修"):
        build_plan(courses, options, record_index,
                   {"RA": options["RA"][0], "RB": options["RB"][0]},
                   {"RA": "tentative", "RB": "tentative"}, records_by_id)
