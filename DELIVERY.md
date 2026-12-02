# 交付报告：试算单创建/查询一致性修复（外校抵认补修试算 API）

交付时间：2026-12-02　工作区：`/workspace`（git 分支 `main`，基线提交 `6b02cc8`；本轮改动均在工作区，未提交）

## 1. 题目问题与根因

题面描述的两类现象，复现后定位到同一类根因——**一次试算/复检内多次独立读库，状态在请求中途被改写，
各步骤看到的不是同一时点的数据**：

| 现象 | 根因（修复前） | 后果 |
|---|---|---|
| 试算途中删掉暂选用到的记录，可能报 500 | `create_trial` 先 `validate_selections`（读库 A）再 `_run_comparison`（内部又 `state_for_planning` 读库 B）；两步之间记录被删，B 中 `record_index` 已无该 id，而暂选 option 仍持旧 id，`build_plan` 里 `records_by_id[rid]` 抛 `KeyError`（实测 `KeyError: 1`）→ 未被业务异常包装 → HTTP 500 | 删课撞创建 500 |
| 试算有时把同一条高数同时算给两门课 | 锁定项（已确认 + 暂选）合并到 `build_plan` 时只按位或掩码，不检查锁定项之间是否共享记录；跨请求的确认/暂选一旦在快照缝隙里变化，同一记录可进入两门必修的锁定集（实测 `MATH-EXT-01` 同时出现在 R1、R2 的暂选项里，求解器不报错） | 一条记录双算 |
| 过期提示与暂选是否可用可能时点不一致 | `get_trial` 里指纹（一次读库）与 `validate_selections`（再读一次库）分两次查询 | `stale` 与 `valid` 可能基于不同状态 |
| 单上「起算依据」信息不足 | 旧 `base_state` 只存指纹、记录数与确认摘要，不含完整修课记录快照 | 无法在回看时还原创建时点 |

修复前缺陷复现脚本（工作区外 `/tmp/gsb-repro/repro_before.py`）真实输出：

```
[repro1] 复现 500 根因：KeyError: 1
[repro2] 重叠锁定未被拦截，暂选项占用记录 = [('MATH-EXT-01',), ('MATH-EXT-01',)] （MATH-EXT-01 被两门课同时使用）
```

## 2. 修复内容

### 2.1 单一数据库快照贯穿试算/复检（核心）

`app/service.py` 新增两个事务上下文：

- `snapshot(conn)`：只读 deferred 事务，事务内全部 SELECT 处于同一快照、持共享锁，
  期间其他连接的写入被阻塞，结束即回滚释放（只读，不改数据）。
- `write_tx(conn)`：`BEGIN IMMEDIATE` 立即写事务，先拿 RESERVED 锁再读再写，提交/回滚由上下文负责。

改造后的关键路径**全程只装载一次状态、之后只复用内存 state，不再回库**：

- `create_trial`：在单个 `write_tx` 内依次完成
  「`state_for_planning` 装载 → `validate_selections` 暂选核对 → `run_comparison` 产出基线与带暂选
  两份清单 → `base_state_from_state` 起算依据 → 插入 trials 表」。暂选核对、两份清单、起算依据
  严格来自同一份已提交的修课记录与已确认抵认。
- `get_trial`：在单个 `snapshot` 内同时计算指纹与暂选复检，`live_check.stale` 与
  `live_check.valid` 取自同一时点；回看返回的 `result`/`base_state` 永远是创建时保存的原清单与依据。
- `confirm_selections` / `confirm_trial`：核对与整批写入放进同一个 `write_tx`；
  试算单置 `conflict` 属于试算元数据、不属于被退回的确认批，改为外层事务回滚后用独立事务提交
  （内部信号 `_TrialConflict`），保证「一项无效整批退回、原有确认照旧」且旧单状态正确落库。
- `add_record` / `delete_record` / `create_student`：统一纳入 `write_tx`，
  与试算快照互斥；删记录在记录已不存在时返回业务 404 `RECORD_NOT_FOUND`，不会 500。

### 2.2 校验/求解改为纯函数复用同一 state

- `validate_selections(state, selections)`：签名由传连接改为传已装载 state，整批核对不再回库。
- `run_comparison(state, ...)`：替代旧 `_run_comparison(conn, ...)`，基线与带暂选清单在同一 state 上求解；
  **暂选无效时仍照常返回基线 `makeup_list` 与 `creation_errors` 原因**，`with_tentative/comparison` 置 null。
- `state_fingerprint_from_state(state)`：指纹直接对内存 state 计算，规范化 JSON 结构与旧 SQL 版
  逐字段对齐（实测同一数据两版指纹完全相同，旧试算单可继续比对，无数据迁移）。
- `base_state_from_state(state)`：起算依据扩充为创建时点的完整修课记录快照（id/代码/名称/学时/学期）
  与已确认抵认快照（含占用记录 id 与外校课程代码）+ 指纹 + 计数。
- `state_for_planning` 内已确认抵认只查询一次，锁定项、占用映射、指纹、起算依据全部复用这份数据，
  顺带消除了原先每生 N+1 次的占用查询。

### 2.3 求解层兜底：禁止锁定项共享记录

`app/solver.py` 的 `build_plan` 在合并锁定掩码前逐记录检查：同一 `record_id` 若被两个锁定项
（已确认/暂选）引用，或锁定项引用了已不存在的记录，立即抛 `ValueError` 而不是静默双算。
正常业务路径已由整批校验（`RECORD_CONFLICT_IN_BATCH` / `RECORD_ALREADY_USED`）拦截，
此守卫是深度防御，对应单元测试 `test_solver_rejects_overlapping_locked_records`。

### 2.4 连接生命周期：修复并发下被掩盖成 500 的业务错误

真实 HTTP 并发压测时暴露一个连接层问题：FastAPI/Starlette 用线程池执行同步端点，
依赖 `get_conn` 的清理 `conn.close()` 可能被调度到与建连不同的工作线程；sqlite3 默认
`check_same_thread=True` 会在此刻抛 `sqlite3.ProgrammingError`，把已经正确生成的业务 4xx
（如并发删记录的 `RECORD_NOT_FOUND`）掩盖成 HTTP 500。本服务每请求一个连接、从不跨请求共享，
并发安全由 SQLite 锁与 service 层事务保证，因此在 `app/db.py` 的 `connect()` 中设置
`check_same_thread=False`（附注释说明口径），业务错误得以按原状态码返回，连接仍由请求依赖正常关闭。

### 2.4 不变的业务口径

- 试算只写 `trials` 表，全仓只有确认路径 `apply_batch` 写 `recognition_records`——**试算仍不占用记录**。
- 每门必修一个组合、每条记录只用一次、更差但合规的暂选可确认、整批原子退回、16 条上限等规则与错误码保持不变。
- 数据库表结构、API 路径与请求/响应主体字段保持兼容（`base_state` 为增量字段，旧字段不删）。

## 3. 实测结果（均为本轮真实执行）

### 3.1 自动化测试：23 passed（原 17 个全保留 + 新增 6 个）

命令：`PYTHONPATH=/tmp/gsb-libs:/workspace python3 -m pytest tests/ -v`
存档：`docs/pytest-run.txt`。新增用例：

| 用例 | 覆盖点 |
|---|---|
| `test_trial_create_survives_concurrent_record_delete` | 20 轮双线程「删 MATH-EXT-01」撞「建 R2→C21 试算」：无任何非业务异常/无 5xx，删除恰好成功一次；删除落定后确定性地再建一单，暂选无效但基线清单与 `RECORD_MISSING` 原因照常返回 |
| `test_trial_query_keeps_snapshot_and_consistent_live_check` | 删记录后回看旧单：原清单（Δ40）与起算依据（8 条记录快照）保留；`stale=true` 与 `valid=false` 同一时点成立 |
| `test_trial_query_never_errors_under_concurrent_confirmation` | 确认撞查单（service 层每线程独立连接）：查单全程成功，确认落定后 `stale/valid` 同时点翻转，原清单 Δ24 不变 |
| `test_http_concurrent_delete_and_create_never_500` | **真实 HTTP 层**双线程并发删/建：任何请求都不返回 5xx（含连接跨线程清理），删除恰好成功一次，删后新单 201 且给基线 |
| `test_one_record_never_double_counted_across_trial_and_confirmation` | 同批双算 → 409 `RECORD_CONFLICT_IN_BATCH`；先确认 R2 再认 R1 → 409 `RECORD_ALREADY_USED`，确认态不被污染 |
| `test_solver_rejects_overlapping_locked_records` | 求解器对重叠锁定项显式 `ValueError` |

并发用例分两层：service 层用「每线程独立连接 + 真实文件 SQLite」触发数据库锁竞争；
HTTP 层经 TestClient 走完整请求/依赖生命周期（`check_same_thread=False` 后稳定无 500）。
全部并发用例已连续压测 15 轮无抖动（并发阶段只断言健壮性与最终一致状态，不依赖线程调度时序）。

### 3.2 端到端演示：47 条断言全 PASS，退出码 0

以与容器 `CMD` 完全相同的 `uvicorn app.main:app --host 127.0.0.1 --port 8000`
（`DB_PATH` 指向独立目录）起真实 HTTP 服务，运行 `python3 scripts/demo.py`，
存档 `docs/demo-run.txt`。脚本在原有两个规定场景之外新增三段修复回归：

- 回归 A 删课撞创建（并发 30 次请求）：连续 3 轮演示服务端日志均无 5xx、无 Traceback；
  单轮状态码统计约为 `200/201/404/409` 四类，其中 404 均为记录删除成功后的重复删除业务响应。
- 回归 B 确认撞查单（并发查单 + 一次确认）：查单全程 200，确认后
  `stale=true, valid=false`、原因 `RECORD_ALREADY_USED`，原清单学时差 24 与起算依据 5 条记录快照不变。
- 回归 C 双算拦截：同批 R1→C11 与 R2→C21 抢 `MATH-EXT-01` → 409 整批退回，确认态不变。

原规定场景数字未回归：场景一基线 56 / 带暂选 96 / Δ+40、更差暂选 201 确认、重复确认 409；
场景二旧试算事后冲突 → 409 `BATCH_INVALID`、状态 `conflict`、原有确认照旧。

### 3.3 指纹兼容与容器式初始化

- 内联旧 SQL 指纹算法与新内存实现对同一库比对：`73336b9a133749ac == 73336b9a133749ac`，旧单无缝可比。
- 以全新 `DB_PATH` 起第二个实例（8001 端口）模拟容器内空 `/data`：自动建目录、建表、播种成功
  （2 学生各 8/5 条记录、各 1 条种子确认），启动日志无异常。
- `GET /docs` → 200 Swagger UI；`GET /openapi.json` 列出 12 个路径；`/health` → 200。
- `docker-compose.yml` 经 PyYAML 解析：服务 `credit-api`、`8000:8000`、`DB_PATH=/data/credit.db`、
  卷 `./data:/data`、healthcheck 齐全；Dockerfile `CMD` 即本轮实测启动命令。

## 4. 怎么复现

```bash
# 有 Docker 的环境（验收推荐）
docker compose up --build
# 浏览器打开 http://localhost:8000/docs，按 README 第三节点击；或另开终端：
python3 scripts/demo.py            # 自动重置并跑完全部场景与修复回归，退出码 0

# 无 Docker 的环境（本轮实测方式；本机无 pip/venv，依赖装在独立目录 /tmp/gsb-libs）
PYTHONPATH=/tmp/gsb-libs:/workspace python3 -m uvicorn app.main:app --port 8000 &
python3 scripts/demo.py
PYTHONPATH=/tmp/gsb-libs:/workspace python3 -m pytest tests/ -v
```

## 5. 改动文件清单

| 文件 | 改动 |
|---|---|
| `app/service.py` | 新增 `snapshot`/`write_tx` 事务上下文；状态只装载一次并全链路复用；指纹/起算依据改为基于内存 state；试算创建、查单、确认、记录增删全部纳入单事务；冲突单状态独立事务落库 |
| `app/db.py` | `connect()` 增加 `check_same_thread=False`，修复线程池跨线程关闭连接把业务 4xx 掩盖成 500 的问题（每请求独立连接，并发仍由 SQLite 锁保证） |
| `app/solver.py` | `build_plan` 增加锁定项共享记录/失效记录的显式拦截（防双算兜底） |
| `tests/test_api.py` | 17 → 23 个用例，新增删课撞创建（service + HTTP 两层）、确认撞查单、回看快照一致性、双算拦截、求解器守卫 6 个回归用例 |
| `scripts/demo.py` | 新增修复回归 A/B/C 三段并发与快照剧情（断言由 30+ 增至 47 条） |
| `README.md` | 更新规则摘要、API 一览、手工演示路径与「单一快照一致性」口径说明 |
| `docs/demo-run.txt`、`docs/pytest-run.txt` | 替换为本轮真实输出存档 |

未改动：`app/schemas.py`、`app/errors.py`、`app/seed.py`、`app/main.py`、
`app/routers/api.py`、`Dockerfile`、`docker-compose.yml`、`requirements.txt`、`pytest.ini`。

## 6. 余项与已知限制（如实说明）

1. **本沙箱仍无 Docker 守护进程**（无 `docker`/`podman`、无 `/var/run/docker.sock`），
   未能实跑 `docker compose up`；已用与容器 `CMD` 相同的 uvicorn 命令起真实 HTTP 服务、
   用全新 `DB_PATH` 模拟容器初始化、解析校验 compose YAML 与 healthcheck，全部 API 剧情经真实 HTTP 验证。
2. **并发模型依赖 SQLite 单库锁**：当前为 rollback journal（`PRAGMA journal_mode=delete`），
   写事务串行、读快照在写期间等待；连接 `timeout=15s`。高并发教务低频操作足够，
   若未来改成 WAL 或多进程部署，需复测锁等待（事务边界与唯一约束兜底逻辑不变）。
3. 并发测试分两层编排：service 层用每线程独立连接验证数据库锁竞争与业务正确性，
   HTTP 层经 TestClient 验证完整请求/依赖生命周期；`check_same_thread=False` 后两层均稳定，
   连续 15 轮压测无抖动。生产形态本身就是每请求一连接、请求内不跨线程共享游标。
4. 求解器守卫抛 `ValueError` 属于「不应到达」的深度防御：正常请求已在整批校验阶段被
   409 业务错误拦截；若未来有新调用方绕过 service 直接调 solver，该异常会被 FastAPI 兜底为 500，
   届时可再加一层业务错误映射（当前无此调用路径）。
5. Swagger UI 静态资源默认走 jsDelivr CDN（FastAPI 默认）；纯离线环境界面 JS/CSS 可能加载不出，
   `/openapi.json` 与全部 API、`scripts/demo.py` 不受影响。
6. 无鉴权/多用户、学时按记录合计封顶的建模选择等历史限制维持不变，详见上一版交付说明。

## 7. 结论

题面要求的修复点全部落地并经真实 HTTP、并发线程与自动化测试三重验证：
**试算单创建/查询改为单一数据库快照，暂选核对、两份补修清单与单上起算依据同源；
删课撞创建不再 500（暂选无效照常给基线清单与原因）；一条高数记录无法再被同时算给两门课；
回看旧单保留原清单，stale 与 valid 按同一时点判断；试算仍不占用记录。**
23 个 pytest 用例与 47 条演示断言全部通过（并发用例 15 轮压测无抖动），服务端零 5xx、零 Traceback。
