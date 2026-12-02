# 交换生返校选课 · 外校抵认与补修试算 API

教务老师在交换生返校选课前，用本服务回答一个问题：**指定几项外校课抵认（老师暂选组合）后，学生会多补多少学时的课？**

- FastAPI + SQLite（标准库 `sqlite3`，无额外数据库服务）
- 数据：必修学时、每门必修认可的外校课组合（可多候选）、学生已修外校记录（**每生最多 16 条**）
- 规则：**每门必修只认一个组合；每条外校修课记录只用一次**（锁定层与求解层双重拦截，杜绝一条记录同时算给两门课）
- 试算沿用已确认抵认，对比「无老师暂选」与「带老师暂选」两种情形下**最省学时的补修清单与学时差**
- **试算不占用记录**；合规的暂选即使增加补修学时也能确认
- 确认时按当前记录重新核对：**一批中一项无效即整批退回，原有确认照旧**（单事务 + 唯一约束兜底）
- **试算单的创建与查询在单一数据库快照（单事务）内完成**：暂选核对、两份补修清单、单上保存的起算依据
  （修课记录快照 + 已确认抵认快照 + 指纹）取自同一时点；试算途中删记录不会再 500，
  回看旧单时原清单原样保留，过期提示（stale）与暂选是否仍可用（valid）按同一时点的当前状态判断
- 启动后在 <http://localhost:8000/docs> 使用 Swagger UI 演示

## 一、用 Docker Compose 启动（推荐）

```bash
docker compose up --build
# 首次启动自动建表并播种演示数据
# API 文档：http://localhost:8000/docs
# 健康检查：http://localhost:8000/health
```

- 数据库文件在容器内 `/data/credit.db`，通过卷挂载到宿主机 `./data/credit.db`，重建容器数据不丢。
- 停止：`docker compose down`（加 `-v` 不影响 `./data` 绑定卷；删库可直接删 `./data/credit.db` 后重启）。

> 本仓库在构建/交付沙箱中没有 Docker 守护进程（且禁用了 unprivileged user namespace），
> 因此未能在沙箱内实际执行 `docker compose up`；已用与容器 `CMD` 完全相同的
> `uvicorn app.main:app` 启动真实 HTTP 服务跑通全部剧情，并用 `DB_PATH` 环境变量
> 模拟容器内全新 `/data` 初始化。详见 `DELIVERY.md` 的实测与余项。

## 二、本地开发运行（无 Docker 时）

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --host 127.0.0.1 --port 8000     # 等价于容器 CMD
# 或：DB_PATH=./data/credit.db uvicorn app.main:app --reload
```

跑自动化测试（需 `pytest`、`httpx`）：

```bash
pip install pytest httpx
python -m pytest tests/ -v
```

跑端到端演示脚本（**纯标准库**，系统 `python3` 即可，要求服务已在 8000 端口）：

```bash
python3 scripts/demo.py                 # 默认 http://127.0.0.1:8000
python3 scripts/demo.py http://localhost:8000
```

脚本开头会调用 `POST /api/admin/reset-demo` 把数据重置为标准种子，可反复执行；
全部断言通过时退出码为 0。真实输出存档：`docs/demo-run.txt`、`docs/pytest-run.txt`。

## 三、在 /docs 上手工演示的路径

打开 <http://localhost:8000/docs>，按下面顺序「Try it out」：

1. `POST /api/admin/reset-demo` → Execute（重置标准剧情）。
2. `GET /api/students/S2026001` → 看到林晓的 8 条外校记录与 1 条已确认抵认 `R3→C31`。
3. `GET /api/catalog` → 查看 6 门必修、14 个认可组合及构件。
4. `POST /api/trials`，body：

   ```json
   {"student_id": "S2026001",
    "tentative": [{"required_course_id": "R2", "combo_id": "C21"}]}
   ```

   响应 `result.comparison` 给出：基线补修 **56** 学时、带暂选 **96** 学时、`delta_makeup_hours: 40`、
   `tentative_causes_more: true`；两份 `makeup_list` 即各自最省补修清单。
5. 复制响应里的 `trial_id`，调 `POST /api/trials/{trial_id}/confirm` → 201（更差但合规，照样确认）。
6. 旧试算冲突剧情：
   - `POST /api/trials` 对 `S2026002` 暂选 `R1→C12`，记下 `trial_id`（旧试算）；
   - `POST /api/confirmations` 对 `S2026002` 提交 `[{"required_course_id":"R2","combo_id":"C21"}]`
     （事后占用 `MATH-EXT-01`）；
   - `GET /api/trials/{旧trial_id}` → `live_check.stale=true, valid=false`，错误码 `RECORD_ALREADY_USED`；
   - `POST /api/trials/{旧trial_id}/confirm` → **409 BATCH_INVALID**，整批退回；
     再 `GET /api/students/S2026002` 可见种子确认 `R3→C31` 与期间确认 `R2→C21` 都在，唯独 `R1` 未写入。
7. 边界：`POST /api/students/S2026001/records` 反复加记录到第 17 条 → `409 RECORD_LIMIT`。
8. 删记录后回看旧单（修复点）：先对 `S2026001` 建 `R2→C21` 试算，再
   `DELETE /api/students/S2026001/records/{MATH-EXT-01 的 id}`，然后
   `GET /api/trials/{trial_id}` → 仍返回创建时原清单（Δ40 不变），
   `live_check.stale=true, valid=false`、原因 `RECORD_MISSING`；此时新建同暂选试算
   → 201 且 `with_tentative=null`，但基线 `makeup_list` 与 `creation_errors` 照常给出（不 500）。
9. 起算依据：任一试算响应的 `base_state` 内含创建时点完整 `records` 与 `confirmed` 快照及
   `fingerprint`，与 `result` 两份清单、暂选核对结论同源；并发剧情（删课撞创建、确认撞查单）
   可直接跑 `python3 scripts/demo.py`，全程无 5xx。

## 四、API 一览

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | 健康检查 |
| GET | `/` | 入口与指引 |
| GET | `/docs` | Swagger UI（FastAPI 自动生成） |
| GET | `/api/students` | 学生列表（记录数/确认数） |
| POST | `/api/students` | 新建学生 |
| GET | `/api/students/{id}` | 学生详情：16 条上限、外校记录、已确认抵认及占用记录 |
| POST | `/api/students/{id}/records` | 加外校记录（≤16；代码须在目录；同代码唯一） |
| DELETE | `/api/students/{id}/records/{rid}` | 删未被确认占用的记录 |
| GET | `/api/catalog` | 必修学时 + 每门必修的认可组合（含外校构件学时） |
| POST | `/api/trials` | 发起试算（可带 `tentative` 暂选；空列表=纯自由最优）；单事务快照，暂选无效也返回基线清单与原因 |
| GET | `/api/trials/{tid}` | 旧试算原清单/起算依据快照 + 同一时点当前状态的冲突复检（指纹 stale 与 valid 一致） |
| POST | `/api/trials/{tid}/confirm` | 按当前记录确认该试算暂选，整批事务 |
| POST | `/api/confirmations` | 直接提交一批确认，同样整批核对、事务写入 |
| POST | `/api/admin/reset-demo` | 清空并重播种子（演示可重复） |

错误体统一为 `{"error": {"code", "message", "details"}}`，常用码：
`STUDENT_NOT_FOUND`、`COMBO_NOT_FOUND`、`COMBO_MISMATCH`、`REQUIRED_NOT_FOUND`、
`RECORD_MISSING`、`RECORD_ALREADY_USED`、`RECORD_CONFLICT_IN_BATCH`、
`REQUIRED_ALREADY_CONFIRMED`、`DUPLICATE_REQUIRED`、`RECORD_LIMIT`、`RECORD_DUPLICATE`、
`RECORD_IN_USE`、`BATCH_INVALID`、`TRIAL_ALREADY_CONFIRMED`。

## 五、数据模型与求解口径

```
students 1—N student_records（每生 ≤16，UNIQUE(student, ext_code)）
required_courses 1—N combos 1—N combo_items N—1 ext_courses
students 1—N recognitions N—1 combos
recognitions 1—N recognition_records N—1 student_records（UNIQUE(record_id) 全局一条记录只用一次）
trials（试算快照，不关联 recognition_records，即不占记录；
        base_state_json 保存起算依据：修课记录快照 + 已确认抵认快照 + 状态指纹）
```

- **单一快照一致性**：`POST /api/trials` 与 `GET /api/trials/{id}` 在一个数据库事务内
  完成「装载当前记录与确认 → 暂选核对 → 两份补修清单 → 指纹/起算依据」，全程同一时点；
  事务持锁期间并发的删记录/确认写入被序列化，因此试算途中删记录不会产生 500，
  也不会出现一条记录被同时算给两门课。回看旧单返回的 `result`/`base_state` 永远是创建时
  保存的原清单与依据，`live_check.stale`（指纹是否变化）与 `live_check.valid`（暂选当前是否
  仍可用）取自同一份当前状态快照，二者时点严格一致。
- 组合可行性：组合内每个外校代码都能在该生记录中找到（按 `ext_code` 匹配）。
- 抵认学时 = 组合所匹配记录的当前学时之和，按必修学时封顶；
  某门必修的补修学时 = `max(0, 必修学时 − 抵认学时)`；补修清单 = 补修学时 > 0 的必修项。
  （这是把「学时差」落到可计算口径的建模选择；若学校实际按课程整门认定，
  只需把选项成本改为 0/必修学时，求解器与接口结构不变——见 DELIVERY.md 余项。）
- 精确求解：记录子集位掩码（≤16 → 2^16）+ 按必修顺序的 DP，
  锁定项（已确认 + 老师暂选）先占用记录，其余必修求全局最小补修学时；
  锁定项之间若共享记录会被求解器显式拒绝（`ValueError` 兜底，正常路径已由整批校验拦截）；
  同分时按「占用记录更少 → 组合 id 字典序」确定唯一方案。

## 六、目录结构

```
app/
  main.py          # FastAPI 入口、lifespan 播种、异常处理、/docs
  db.py            # SQLite 连接、PRAGMA、建表 DDL
  schemas.py       # Pydantic 请求模型
  errors.py        # 统一业务错误
  solver.py        # 位掩码 DP 最省补修求解与方案对比
  seed.py          # 演示种子数据与重置
  service.py       # 状态装载、整批校验、试算编排、确认事务
  routers/api.py   # 全部 HTTP 路由
scripts/demo.py    # 端到端演示（纯标准库，含断言）
tests/test_api.py  # 17 个 pytest 用例（TestClient + 临时 SQLite）
docs/              # 实测输出存档
Dockerfile / docker-compose.yml / requirements.txt / pytest.ini
```
