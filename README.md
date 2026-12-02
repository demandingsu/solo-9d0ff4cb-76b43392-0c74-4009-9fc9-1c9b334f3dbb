# 排练调度 API（Rehearsal Scheduler）

剧团只有一名服装助理。本服务根据舞台提示（cue）的预定秒数与各次换装（试穿）的
整秒时长，算出**总补时最少**的安排：在最多三个提示前加整秒补时（每处上限可单独
配置，最大 20 秒），补时顺延该提示及其后所有提示；返回每次换装在统一时间轴上的
起止秒，保证助理的工作区间互不重叠且都在返场提示之前完成。排不出时给出原因。

## 规则与建模

- 提示 `cue`：预定秒数 `scheduled_second`（非负整数）+ 该提示前补时上限
  `extra_cap`（0–20 的整数，0 表示该提示前不可补时）。
- 补时：最多选 **3 个**提示，每个加 **0..cap 的整秒**。提示 k 前加 x 秒后，
  提示 k 及之后每个提示的时间点都后移 x 秒（累计）。
- 换装 `change`（最多 6 条）：登记离台提示号 `exit_cue`、返场提示号
  `return_cue`（return > exit）、试穿时长 `duration_seconds`（正整数秒）。
- 助理在 `exit_cue` 的调整后时间点开始该次换装，必须在 `return_cue` 的调整后
  时间点之前完成；同一时刻只能做一次换装，因此各换装区间 `[start, end)`
  互不重叠。助理可按任意顺序服务各次换装（每个换装不早于其离台点开始）。
- 优化目标：总补时秒数最少；同总量下确定性平局裁决（补时点更少优先，再按
  提示号/补时向量字典序）。
- 排程期间允许继续 PATCH 试穿时长：数据带版本号，任务结果发出前若版本已变，
  自动按最新数据重算；结果发出之后数据再变，GET 会把该任务标记为 `stale`
  并提示重新排程。

### 提示表版次与改表

- 每条提示有稳定的内部身份 `cue_key`（不对外）和当前编号 `id`（1..n）。
  换装同时保存当前编号（对外展示）与两个 `cue_key`（内部引用）。
- 提示表有独立版次 `cue_revision`。`GET /api/cues/revision` 返回版次与提示表
  （每条带 `original_id` 即当前原号），供舞监编辑草稿。
- `POST /api/cues/revision` 提交 **版次 + 新顺序的完整表**。保留的提示填
  `original_id`，新增提示不填；**每个原号只能出现一次**，未知/重复原号 422。
  服务端按 `original_id` 把新表与旧表对齐，重排编号，并把已登记换装的
  `exit_cue` / `return_cue` 一起改写成新编号（引用跟随的是原提示，而非位置）。
- 拒绝规则：提交的 `revision` 不是当前版次 → 409 `cue_table_changed`，提示重新
  取表；删除了被换装引用的提示 → 409 `revision_deletes_referenced_cue`；改表后
  某换装的离台不再早于返场 → 409 `revision_inverts_change_window`。后两种拒绝
  都在 `affected_changes` 中列出受影响换装，且原表、引用、版次都保持原样。
- 改表只重写提示行与换装的两个编号，**绝不触碰 `duration_seconds`**；PATCH 试穿
  时长只改时长、不推进 `cue_revision`。因此取表后仅改时长不会让草稿过期，并发
  的改表与改时长也不会互相覆盖。
- 排程在写锁内一次性抓取快照（提示、换装、数据版本、提示表版次），因此任务
  只会读到**改表前或改表后的完整一套**。结果带 `cue_revision` 与每个提示的
  `cue_key`。已完成的排程保留其原始编号与结果不变，改表后仅标记 `stale`。
- `PUT /api/cues` 旧的整表替换入口照常可用：仍按**位置**解释编号（第 k 条对
  应提示号 k），引用不会被旧提示的身份带偏；它同样推进 `cue_revision`。

## 技术栈

- FastAPI + Pydantic v2，SQLite（WAL 模式，单文件，位于 `/data/rehearsal.db`）
- 后台单 worker 线程串行处理排程任务（`pending → running → feasible/infeasible`）
- 穷举搜索：按“补时点数 1..3、总补时 1..N”有序枚举所有有界整秒组合，并枚举
  最多 6! 种助理服务顺序；找到可行解后对更大总量剪枝，保证返回全局最小总补时。
  单元测试中带独立的暴力参照实现交叉验证。

## 启动（Docker Compose）

```bash
docker compose up --build
# API:      http://localhost:8000
# Swagger:  http://localhost:8000/docs   （可直接在页面上演示全部接口）
# ReDoc:    http://localhost:8000/redoc
```

数据保存在命名卷 `rehearsal-data` 中。想演示“排程进行中改时长”，可把
`docker-compose.yml` 里的 `REHEARSAL_JOB_DELAY` 调大（例如 `"1"`，单位秒），
它会给每个排程任务加人工延迟，生产保持 `0`。

## 接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| PUT | `/api/cues` | 整套替换提示（旧入口：按位置 1..n，含 0–20 上限校验） |
| GET | `/api/cues` | 查看提示（响应头 `X-Cue-Revision` 为当前提示表版次） |
| GET | `/api/cues/revision` | 取版次 + 提示表（每条带 `original_id`），改表草稿的起点 |
| POST | `/api/cues/revision` | 带版次改表：新顺序 + 保留提示的原号；引用随原提示更新 |
| POST | `/api/changes` | 登记换装（最多 6 条，校验提示号与 return>exit） |
| GET | `/api/changes` | 查看换装 |
| PATCH | `/api/changes/{id}` | 更新试穿时长（整秒），排程期间照常可用 |
| DELETE | `/api/changes/{id}` | 删除换装 |
| POST | `/api/schedules` | 提交排程（202，返回任务 id，后台计算） |
| GET | `/api/schedules/{id}` | 取排程结果与 `stale`/重排提示 |
| GET | `/api/schedules` | 任务列表 |

排程结果字段：

- `total_extra`：总补时秒数；`extras`：每个补时点（提示号 + 秒数 + `cue_key`）
- `timeline`：每个提示的 `cue_id`、`cue_key`、预定秒、补时秒、调整后秒
- `cue_revision`：本结果所依据的提示表版次
- `assignments`：每次换装的 `start_second` / `end_second`（统一时间轴，互不重叠）
- `permutation`：助理服务顺序（换装 id 序列）
- `status=infeasible` 时 `reasons` 给出排不出的中文说明

## 本地开发与测试（无 Docker 时）

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
REHEARSAL_DB=/tmp/rehearsal.db pytest
```

手动实测脚本（先 `docker compose up`，或本地起 uvicorn）：

```bash
scripts/demo.sh overlap   # 两次换装撞时 → 最小补时与不重叠起止秒
scripts/demo.sh update    # 排程进行中 PATCH 时长 → 按新时长出结果（需 JOB_DELAY>0）
scripts/demo.sh stale     # 结果发出后改时长 → stale 标记 + 重新排程
scripts/demo.sh insert    # 两条提示之间插入一条 → 引用顺延、换装按新号排程
scripts/demo.sh reject    # 删除被引用提示 → 409 列出受影响换装，原表不动
scripts/demo.sh conflict  # 取表后只改试穿时长再提交草稿 → 不被判过期，时长保留
```

`/docs` 上可直接演示：先 `GET /api/cues/revision` 取版次，再在
`POST /api/cues/revision` 中把 `revision` 与带 `original_id` 的新表一起提交。

## 目录

```
app/
  main.py        FastAPI 路由与校验（含改表/拒绝/删除引用）
  scheduler.py   补时/换装调度核心（穷举 + 剪枝）
  worker.py      后台排程 worker，快照与发出前版本复查
  database.py    SQLite 建表、迁移、版次/身份与 CRUD
  models.py      Pydantic 模型与常量
tests/           37 个测试（含暴力参照实现、改表/拒绝/并发更新端到端）
scripts/demo.sh  规定场景的手动实测脚本
```

## 已知约束 / 余项

- 改表接口是同步阻塞的；提示规模上限 100，常规规模毫秒级。
- 并发写入靠进程内写锁串行；若横向扩多进程，需把写事务与任务领取改成
  数据库事务/行级锁或外部队列（当前多进程可能重复领取同一任务）。
- 搜索规模受“最多 3 个补时点、最多 6 次换装（720 个顺序）”约束，常规规模
  毫秒级；提示/换装上限放宽后需要改为约束规划求解器。
- 时间均为相对开场的整数秒轴，不处理时钟时区问题。
