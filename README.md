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
| PUT | `/api/cues` | 整套替换提示（提示号按顺序 1..n），含 0–20 上限校验 |
| GET | `/api/cues` | 查看提示 |
| POST | `/api/changes` | 登记换装（最多 6 条，校验提示号与 return>exit） |
| GET | `/api/changes` | 查看换装 |
| PATCH | `/api/changes/{id}` | 更新试穿时长（整秒），排程期间照常可用 |
| DELETE | `/api/changes/{id}` | 删除换装 |
| POST | `/api/schedules` | 提交排程（202，返回任务 id，后台计算） |
| GET | `/api/schedules/{id}` | 取排程结果与 `stale`/重排提示 |
| GET | `/api/schedules` | 任务列表 |

排程结果字段：

- `total_extra`：总补时秒数；`extras`：每个补时点（提示号 + 秒数）
- `timeline`：每个提示的预定秒、补时秒、调整后秒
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
```

## 目录

```
app/
  main.py        FastAPI 路由与校验
  scheduler.py   补时/换装调度核心（穷举 + 剪枝）
  worker.py      后台排程 worker，发出前版本复查
  database.py    SQLite 建表、版本号与 CRUD
  models.py      Pydantic 模型与常量
tests/           23 个测试（含暴力参照实现、并发更新端到端）
scripts/demo.sh  三类规定场景的手动实测脚本
```

## 已知约束 / 余项

- Compose 以单进程单 worker 线程运行；若横向扩多进程，需把任务领取改成
  行级锁/队列（当前多进程会重复领取同一任务）。
- 搜索规模受“最多 3 个补时点、最多 6 次换装（720 个顺序）”约束，常规规模
  毫秒级；提示/换装上限放宽后需要改为约束规划求解器。
- 时间均为相对开场的整数秒轴，不处理时钟时区问题。
