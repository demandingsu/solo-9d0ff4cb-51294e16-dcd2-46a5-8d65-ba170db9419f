# 交付报告：交换生抵认补修试算 API

交付时间：2026-12-02　工作区：`/workspace`（git 分支 `main`，基线提交 `1ebca78`，交付改动均为新增文件，未提交）

## 1. 需求对照与做成的功能

| 需求 | 落地方式 | 状态 |
|---|---|---|
| 用 FastAPI 做 API | FastAPI 应用 `app/main.py`，12 个路由，自动生成 OpenAPI 与 `/docs` Swagger UI | ✅ 实测 |
| SQLite 存必修学时 | `required_courses.required_hours`（6 门必修，96/80/64/64/80/48） | ✅ |
| 存各门认可的外校课组合 | `combos` + `combo_items`（6 门必修共 14 个组合，构件来自 20 个外校课程目录） | ✅ |
| 存该生已修记录，最多 16 条 | `student_records`，应用层 `RECORD_LIMIT` 强制 + 测试；种子学生 8 条、5 条 | ✅ 实测第 17 条被拒 |
| 每门必修只认一个组合 | `recognitions UNIQUE(student_id, required_course_id)` + 校验 `REQUIRED_ALREADY_CONFIRMED` | ✅ |
| 每条外校记录只用一次 | `recognition_records UNIQUE(record_id)` + 校验 `RECORD_ALREADY_USED`/批内 `RECORD_CONFLICT_IN_BATCH` | ✅ |
| 试算沿用已确认抵认 | 已确认项作为锁定项先占用记录与学时，两份方案都在其上优化 | ✅ 输出中可见 `[已确认] R3→C31` |
| 比较有无老师暂选的各自最省补修清单与学时差 | `POST /api/trials` 返回 `baseline`、`with_tentative` 两份完整 plan（含 `makeup_list`）与 `comparison.delta_makeup_hours`、逐课差异 | ✅ 56 vs 96，Δ+40 |
| 试算不占记录 | 试算只读 + 写 `trials` 快照表；不写 `recognitions/recognition_records`；实测试算后确认态不变、重复试算结论一致 | ✅ 测试 + 演示 |
| 合规暂选即使增加补修也能确认 | 确认只校验合规（组合归属、记录存在、占用/冲突），不校验最优性；+40 的暂选成功确认 | ✅ 实测 201 |
| 确认按当前记录核对，一项无效整批退回，原有确认照旧 | `validate_selections` 实时查库；`apply_batch` 单事务插入；失败抛 409 `BATCH_INVALID` 且不插入；旧试算置 `conflict` | ✅ 两个场景实测 |
| Docker Compose 启动，/docs 演示 | `Dockerfile`（python:3.11-slim + uvicorn，含 HEALTHCHECK）、`docker-compose.yml`（端口 8000、`./data:/data` 卷、健康检查） | ⚠️ 产物完成并静态/等价验证；交付沙箱无 Docker 守护进程，未能实跑 compose（见第 4 节） |
| 交付前查看实际改动 | 已执行 `git status`/文件树/日志审查；全部源码与测试在工作区 | ✅ |
| 试一次「暂选导致多补课」 | 场景一，真实 HTTP 全链路 | ✅ 见 2.1 |
| 试一次「旧试算遇到冲突」 | 场景二，真实 HTTP 全链路 | ✅ 见 2.2 |

附加能力：学生/记录增删、目录查询、旧试算快照与 `live_check` 指纹复检（`stale`）、
直接整批确认端点、演示数据一键重置、统一错误体、17 个 pytest 用例、纯标准库演示脚本。

## 2. 实测结果（均为本轮真实执行输出）

### 2.0 自动化测试

命令：`/tmp/gsb-venv/bin/python -m pytest tests/ -v`
结果：**17 passed**（存档 `docs/pytest-run.txt`），覆盖：
健康检查与 /docs、种子形态、场景一精确数字（56/96/40）、空试算、试算不占记录、
更差暂选可确认与重复确认拒绝、混合批次原子回退、批内记录冲突、组合错配/缺记录、
旧试算冲突全链路、状态未变旧试算仍可确认、16 条上限与重复、未知外校代码、
已占用记录禁删、重置恢复、求解器全局最优单元测试。

### 2.1 场景一：暂选导致多补课（真实服务 + `scripts/demo.py`，存档 `docs/demo-run.txt`，断言全过，退出码 0）

数据（S2026001 林晓，8 条外校记录，已有种子确认 R3 大学英语→C31 占用 ENG-EXT-01）：

- R1 高等数学A（必修 96）：C11={MATH-EXT-01 80h}→补 16；C12={MATH-EXT-01+MATH-EXT-02}→全覆盖
- R2 工程数学（必修 80）：C21={MATH-EXT-01 80h}→**恰好全覆盖（老师想暂选的）**；C22={MATH-EXT-02 40h}→补 40
- 两条数学记录在 R1/R2 的组合间构成争抢。

**无暂选的全局最省方案（DP 精确解，56 学时）：**

| 必修 | 选择 | 抵认 | 补修 |
|---|---|---|---|
| R1 高等数学A | C11（用 MATH-EXT-01） | 80 | **16** |
| R2 工程数学 | C22（用 MATH-EXT-02） | 40 | **40** |
| R3 大学英语 | C31（已确认锁定） | 64 | 0 |
| R4 程序设计基础 | C42（CS-01+CS-02） | 64 | 0 |
| R5 大学物理 | C51 | 80 | 0 |
| R6 思政 | C61 | 48 | 0 |
| **合计** | | 376/432 | **56** |

**老师暂选 R2→C21（强制占用 MATH-EXT-01）后：** R1 的 C11/C12 都因记录冲突不可选，只能不抵认全补 96；
R2 自身补 0。合计 **96 学时**。

```
学时差：带暂选 96 - 基线 56 = +40 学时
课程差异 R1 高等数学A：C11 补修 16 → 无组合 补修 96 (Δ+80)
课程差异 R2 工程数学：C22 补修 40 → C21 补修 0 (Δ-40)
[PASS] 基线最省补修 = 56 学时
[PASS] 带暂选补修 = 96 学时
[PASS] 学时差 = +40（暂选导致多补 40 学时）
[PASS] 标记 tentative_causes_more=true
```

该暂选合规（组合属于 R2、记录存在且未被确认占用、批内无冲突），
`POST /api/trials/T-E2959943FB3A/confirm` → **201**，批次 `B-5BD6BA0D42C8`，
确认后学生抵认态 `{R3:C31, R2:C21}`；再次确认同一试算 → 409 `TRIAL_ALREADY_CONFIRMED`。
试算之后、确认之前查询，确认态始终只有 R3，证明**试算不占记录**。

### 2.2 场景二：旧试算遇到冲突（同一次演示运行）

S2026002 陈晨（5 条记录，种子确认 R3→C31）：

1. `POST /api/trials` 暂选 `R1→C12`（需 MATH-EXT-01 + MATH-EXT-02）→ 201，旧试算 `T-D1ED235E9A48`，
   创建时 `live_check.valid=true`（该试算自身对比：基线 120、带暂选 144、Δ+24）。
2. 事后 `POST /api/confirmations` 提交 `R2→C21`（只引用 MATH-EXT-01）→ 201，
   该记录被新确认正式占用。
3. `GET /api/trials/T-D1ED235E9A48`：
   `stale=True`（指纹 `eb212d3ca1fccc73 → 1b12460b424642cc`）、`valid=False`，
   预检错误 `[RECORD_ALREADY_USED] 外校记录 MATH-EXT-01 已被确认抵认 R2→C21 占用`。
4. `POST /api/trials/T-D1ED235E9A48/confirm` → **HTTP 409 `BATCH_INVALID`**，
   `details.errors=[RECORD_ALREADY_USED]`，响应带旧试算 id 与 `existing_confirmations`；
   试算单状态置为 `conflict`。
5. 再查学生：确认态为 `{R3:C31（种子原有）, R2:C21（期间新批）}`，
   **旧试算的 R1→C12 未写入**——整批退回、原有确认照旧得到验证。

### 2.3 原子退回与上限的附加实测

- S2026001 混合批 `[R1→C11（MATH-EXT-01 已被 R2 占用，无效）, R4→C41（合法）]`
  → 409 `BATCH_INVALID`，错误码 `RECORD_ALREADY_USED`；回查确认态仍为 `{R3:C31, R2:C21}`，
  **合法的 R4 也未写入**（整批原子）。
- 新学生 S900001：连续加 15 条 → 重复代码 `ART-EXT-01` 被 409 `RECORD_DUPLICATE`；
  第 16 条（PHY-EXT-01）201；第 17 条（PHY-EXT-02）→ 409 `RECORD_LIMIT`
  「每名学生最多 16 条外校修课记录，该生已有 16 条」。
- 服务运行日志（uvicorn）全程无 traceback / 500；容器 HEALTHCHECK 同款命令实测退出码 0；
  以 `DB_PATH=/tmp/gsb-docker-sim/data/credit.db` 按容器方式启动（8001 端口），
  自动建目录、建表、播种成功（2 学生各 8/5 条记录、各 1 条种子确认）。
- 演示脚本总计 30+ 条断言全部 PASS，进程退出码 0。

### 2.4 静态与配置核查

- `docker-compose.yml` 通过 PyYAML 解析：服务 `credit-api`、`build .`、端口 `8000:8000`、
  `DB_PATH=/data/credit.db`、卷 `./data:/data`、healthcheck 齐全。
- `GET /docs` 返回 200 且页面含 Swagger 标识；`GET /openapi.json` 列出全部 12 个路径。
- 交付文件树（除 `.git`、缓存与被忽略的 `data/*.db`）：
  `Dockerfile  docker-compose.yml  requirements.txt  pytest.ini  README.md  DELIVERY.md
  .dockerignore  .gitignore  app/（7 个模块）  app/routers/api.py  scripts/demo.py
  tests/test_api.py  docs/demo-run.txt  docs/pytest-run.txt`。

## 3. 怎么复现

```bash
# 有 Docker 的环境（验收推荐）
docker compose up --build
# 浏览器打开 http://localhost:8000/docs，按 README 第三节点击；或另开终端：
python3 scripts/demo.py            # 自动重置并跑完两个规定场景，退出码 0

# 无 Docker 的环境（本轮实测方式）
python3 -m venv /tmp/gsb-venv && /tmp/gsb-venv/bin/pip install -r requirements.txt \
  pytest httpx
/tmp/gsb-venv/bin/python -m uvicorn app.main:app --app-dir /workspace --port 8000 &
python3 scripts/demo.py
/tmp/gsb-venv/bin/python -m pytest tests/ -v
```

## 4. 余项与已知限制（如实说明）

1. **未在本沙箱实跑 Docker Compose**：环境内没有 `docker`/`podman` 二进制、
   没有 `/var/run/docker.sock`，且 `unshare -Ur` 被拒（无 user namespace），
   无法启动容器守护进程。已做的等价验证：① 用 Dockerfile 同一启动命令
   `uvicorn app.main:app --host 0.0.0.0 --port 8000`（本地以 127.0.0.1）真实起服务；
   ② 用 `DB_PATH` 指向全新路径模拟容器内 `/data` 初始化与播种；
   ③ 校验 compose YAML 与 healthcheck 命令；④ 全部 API 剧情经真实 HTTP 验证。
   Docker 构建本身（`pip install` 拉取基础镜像与依赖）需在有 Docker 的验收环境执行；
   依赖均为 PyPI 主流 wheel，Dockerfile 为标准写法，预期一次通过。
2. **学时口径是显式建模选择**：当前把「组合抵认」按记录学时合计、必修学时封顶，
   补修量=学时缺口（因此能输出学时差与补修学时清单）。若教务口径是「整门必修要么认要么不认」，
   只需把 `solver.make_option` 中的 `makeup_hours` 改为 `0`（覆盖）或 `required_hours`
   （不覆盖），DP、API、确认流程均不变。
3. **Swagger UI 静态资源默认走 jsDelivr CDN**（FastAPI 默认行为）：
   纯离线浏览器打开 `/docs` 时交互界面的 JS/CSS 可能加载不出，但 `/openapi.json` 与
   所有 API 不受影响，`scripts/demo.py` 与 curl 可完整演示；如需完全离线可再加
   `swagger-ui-dist` 本地挂载（当前未做，避免引入额外打包复杂度）。
4. **无鉴权/多用户**：按题面做的是教务内网演示 API；`/api/admin/reset-demo` 可清空数据，
   生产化前应加认证与角色（教务确认权限）、操作审计，并把重置端点关掉或加权限。
5. **并发确认**：单进程 SQLite + 校验后事务 + 唯一约束兜底；高并发下两个批次同时确认
   同一记录时，败者会收到 409 `BATCH_CONFLICT`（整批回滚），不会产生脏数据，
   但未做队列化/乐观锁重试；对选课季教务老师低频操作足够。
6. **记录与组合按外校课程代码精确匹配**，且同一学生同一 `ext_code` 仅一条记录
   （归一化成绩单）；若需要同一外校课多次修读/多学期多条，可放宽唯一约束并在
   组合解析中增加选择规则（当前 16 条上限仍由计数保证）。
7. 演示库在实测后已调用重置接口回到种子态；交付工作区中的 `data/credit.db`
   为本地运行产物且被 `.gitignore` 忽略，容器首次启动（或删除该文件）会自动重建播种。

## 5. 结论

题面要求的核心闭环已全部实现并经真实 HTTP 与自动化测试双重验证：
**试算（不占记录、沿用已确认、双方案最省清单 + 学时差）→ 老师更差但合规的暂选可确认
→ 确认时按当前记录整批核对、一项无效全批退回且原有确认照旧 → 旧试算冲突可被检出并拒绝**；
两个指定剧情均按预期产生 `+40 学时` 的多补课结论与 `409 RECORD_ALREADY_USED` 的旧试算冲突。
