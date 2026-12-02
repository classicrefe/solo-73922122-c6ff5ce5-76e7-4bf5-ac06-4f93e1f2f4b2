# 补绣工单服务

绣机断线后，师傅要补齐脱线处、尽量少扎完好的针。本服务用 FastAPI 暴露补绣工单接口，SQLite 记录进度，Docker Compose 启动。

## 规则映射

| 需求 | 实现 |
| --- | --- |
| 每件填各剪线段的针数 | `segments[].length` |
| 至多 20 处脱线区间 | `segments[].broken_intervals`，全单合计 ≤ 20，超出返回 422 |
| 可锁线的完好针号 | `segments[].lock_needles`；省略则默认所有非脱线针都可锁线 |
| 剩余穿线次数 | `remaining_threadings`；每领一次工扣一次 |
| 单次针数上限 | `max_needles_per_pass`（走针区间长度，含首尾锁线针） |
| 一次补绣同一剪线段内连续走针、首尾完好针锁线 | 每个工段为闭区间 `[start, end]`，`start`/`end` 均为锁线针，不跨段 |
| 补齐全部脱线处且重扎完好针最少 | 精确 DP，逐段求解后按穿线次数做背包合并 |
| 无解提示停工 | 创建/重排返回 `feasible=false` + `stop_notice`，`status=stopped` |
| 只能领当前清单首段、领出扣穿线、报工后才可再领 | `/claim` 仅取首个 pending 工段；有未报工段时 409 `claim_open` |
| 报工确认走完整段并锁好尾线才划去脱线 | `completed=true` 才扣除；**只划领取记录所指剪线段内**的覆盖针位（针号按段编号，两段可同号）；否则脱线照旧 |
| 两段针号重叠不得误销另一段 | 报工按 `claims.pass_payload.segment` 限定划销范围；回归见 `tests/test_recovery.py` |
| 旧 SQLite 库直接打开并恢复误销针位 | 新增 `order_recovery` 标记表；首次查单按 `segments.initial_intervals` + 同段已完工领段重建待补针位，每单只恢复一次 |
| 受影响工单按剩余穿线重排后才能再领，无解停工 | 无未报领段：恢复后立即 `solve_item` 重排激活新清单，不可行则 `status=stopped` |
| 有已领未报段仍按原领段接报，结清后再换清单 | 恢复置 `held` 且不动当前版本；旧 claim 报完后才重排切换，回执带 `recovery` 信息 |
| 恢复失败保留原账、停发该单工段 | 恢复事务回滚 + 持久化 `failed` 标记；`/claim` 返回 409 `recovery_failed`；其他工单不受影响 |
| 已耗穿线照记、旧报工重送原回执、重启不重复换清单 | 恢复不改 `remaining_threadings`；报工重放走已存回执 `reused=true`；标记持久化保证重启幂等 |
| 未收尾就停机、按剩余次数重排 | `completed=false`：工段回到 pending，按剩余穿线重排，生成新清单版本 |
| 重排无解也照收报工 | 报工永远 200；重排无解时订单转 `stopped`，回执里带停工提示 |
| 报工重送沿用原回执 | 同一 `claim_id` 重复报工返回已存回执，`reused=true`，不重排、不重复扣 |
| 旧清单不能再领 | 重排后当前清单版本递增，领工只按当前版本；旧领取记录只能重送回执 |

“重扎完好针总次数”按所有走针区间内非脱线针位计数；前后两针共用同一个锁线端点时该针计两次。

## 启动

```bash
docker compose up --build
```

- 接口文档：<http://127.0.0.1:8000/docs>
- 健康检查：<http://127.0.0.1:8000/health>
- 数据持久化在 Compose 卷 `repair-data`（容器内 `/data/repair.db`）。

## 在 /docs 试一次「停机重排」

1. `POST /orders`，body 用下面的示例（2 次穿线、单次上限 8：两处脱线各需一段，重排后只剩 1 次必然无解）。
2. `POST /orders/{id}/claim`，空 body 或 `{}`：拿到首段与 `claim_id`，`remaining_threadings` 减 1。
3. 再 `POST /orders/{id}/claim`：返回 409 `claim_open`，证明未报工不能再领。
4. `POST /orders/{id}/report`，body `{"claim_id": 1, "completed": false}`：停机未收尾，报工照收，脱线保留，重排出无解清单，订单转 `stopped`。
5. 重复第 4 步：同 `claim_id` 返回原回执，`reused=true`，不再重排。
6. `GET /orders/{id}`：`plan.version=2`、`plan.feasible=false`、`stop_notice` 有停工提示。

等价的命令行演示（只用标准库，容器起好后在宿主机运行）：

```bash
python3 scripts/demo_stop_replan.py --base-url http://127.0.0.1:8000
```

示例工单：

```json
{
  "piece_code": "DEMO-STOP-REPLAN",
  "remaining_threadings": 2,
  "max_needles_per_pass": 8,
  "segments": [
    {
      "name": "S1",
      "length": 40,
      "broken_intervals": [
        {"left": 5, "right": 8},
        {"left": 25, "right": 27}
      ]
    }
  ]
}
```

## 在 /docs 演示「旧单恢复」（两段针号重叠）

旧版本报工时会把一次走针的覆盖针位套用到工单内**所有**剪线段；而针号按剪线段各自编号，两条段的脱线针号完全可能重叠（例如 S1、S2 都有 `[5,8]`）。于是报完 S1 会误销 S2 的待补针位，甚至在 S2 从未施工时把工单提前结单。本次修复同时提供旧库自动恢复：

- 报工只划去**领取记录所指剪线段**内已确认补完的针位（`claims.pass_payload.segment`），其他段的同号针位不受影响。
- 旧 SQLite 库（Compose 卷 `repair-data` 中的 `/data/repair.db`）**直接打开**，不搬数据；首次 `GET /orders/{id}` 时，以 `segments.initial_intervals`（建单脱线记录，旧程序从不改写）为底，减去**同一剪线段** `report_completed=1` 的领段覆盖范围，重建真实待补针位，并在新表 `order_recovery` 落标记——每单只恢复一次。
- 无已领未报段：恢复后按**当前剩余穿线次数**立即重排、激活新清单；无解即 `stopped`。
- 有已领未报段：恢复只补账并置 `held`，当前清单版本不变，旧领段仍按原 `claim_id` 与原工段报工；结清后才重排换清单（报工回执的 `recovery` 字段给出新清单版本）。
- 恢复失败：恢复事务整体回滚（原账保留），写入 `failed` 标记；该单 `/claim` 返回 409 `recovery_failed`，已有领段的报工与旧报工重送仍可用；其他工单照常领工报工。
- 恢复不改动 `remaining_threadings`（已耗穿线照记）；旧报工重送仍返回存储的原回执（`reused=true`）；标记持久化，重启不会重复换清单。

### 脚本化演示（Docker Compose）

```bash
docker compose up --build -d
# 向运行中的旧库写入两类被误销的旧单（幂等，可重复执行）：
docker compose exec repair python scripts/seed_legacy_recovery.py
# 宿主机运行标准库演示驱动（32 项断言，覆盖恢复→报完旧领段→结单→重送回执）：
python3 scripts/demo_recovery.py --base-url http://127.0.0.1:8000
```

种子写入两张旧单（也可用 `--scenario open|finished` 只写一张）：

- `LEGACY-OVERLAP-OPEN`：S1/S2 都有脱线 `[5,8]`；S1 的旧报工已误销 S2 的 `[5,8]`（账上 S2 只剩 `[25,27]`），并留有一张 S2 `[4,9]` 覆盖 `[5,8]` 的**已领未报**记录（claim 2）。演示顺序：首次查单 `recovery.status=held`、S2 待补恢复为 `[[5,8],[25,27]]`、清单仍为 v1 → 期间另建一张无关工单并领报结单（证明互不阻塞）→ `report claim 2 completed=true` → 回执 `recovery.plan_version=2` → 查单见 v2 只剩 S2 `[24,28]` → 领报该段后 `finished` → 重送 S1 旧报工（claim 1）拿到原回执 `reused=true`。
- `LEGACY-OVERLAP-FINISHED`：S1 的旧报工把 S2 唯一的 `[5,8]` 一并误销，旧单已被提前结单（`status=finished`、v1 已关闭）。首次查单即恢复为 `recovered` 并生成可行 v2（S2 `[4,9]`），领报后真正结单；旧报工 claim 3 重送仍返回原回执。

### 在 /docs 手动点击

1. 打开 <http://127.0.0.1:8000/docs>，先执行 `GET /orders`（列表会逐单触发恢复），找到 `piece_code` 为 `LEGACY-OVERLAP-OPEN` 的工单。
2. `GET /orders/{order_id}`：`recovery.status="held"`；`segments` 中 S2 的 `pending_intervals` 为 `[[5,8],[25,27]]`；`plan.version=1`；`open_claim.claim_id=2`。
3. `GET /orders/{order_id}/recovery`：查看 `detail.discrepancies` 里账面前后差异与使用的已完工领段。
4. `POST /orders/{order_id}/report`，body：`{"claim_id": 2, "completed": true}`：回执 `recovery.status="recovered"`、`recovery.plan_version=2`。
5. 再次 `GET /orders/{order_id}`：`plan.version=2` 且只剩 S2 `[24,28]`；`POST /orders/{id}/claim` 领取、`POST /orders/{id}/report`（`completed:true`）报完，工单 `finished`。
6. 对 `LEGACY-OVERLAP-FINISHED` 执行 `GET /orders/{id}`：直接看到 `recovered` + v2（S2 `[4,9]`），领报后结单。
7. 重启幂等核对：`docker compose restart` 后再次 `GET` 旧单，`plan.version` 仍是 2；`GET /orders/{id}/events` 中 `recovery_restored`/`recovery_switched` 各只出现一次。

不用 Docker 的本地等价核对：

```bash
python3 -m pip install -r requirements.txt -r requirements-dev.txt
python3 scripts/seed_legacy_recovery.py --db /tmp/legacy.db
REPAIR_DB_PATH=/tmp/legacy.db python3 -m uvicorn app.main:app --port 8000 &
python3 scripts/demo_recovery.py --base-url http://127.0.0.1:8000
```

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| POST | `/orders` | 创建工单并出首份清单 |
| GET | `/orders` | 列出工单（逐单触发旧库恢复） |
| GET | `/orders/{id}` | 当前清单、进度、未报工领取记录、`recovery` 恢复状态 |
| GET | `/orders/{id}/events` | 操作流水（创建/领工/报工/重排/停工/恢复） |
| GET | `/orders/{id}/recovery` | 旧单恢复标记与账目前后差异明细 |
| POST | `/orders/{id}/claim` | 领当前清单首段，扣一次穿线；恢复失败单返回 409 `recovery_failed` |
| POST | `/orders/{id}/report` | 报工；`completed=false` 触发停机重排；held 旧单结清后切换恢复清单 |

错误统一为 `{"error": "<code>", "detail": "<中文说明>"}`，常见 code：`invalid_order`、`order_not_found`、`stopped`、`finished`、`claim_open`、`no_threading`、`no_plan`、`no_pending`、`claim_not_found`、`recovery_failed`（另有 500 级 `recovery_corrupt`/`segment_missing`/`claim_corrupt` 表示账目损坏）。

## 本地测试

```bash
python3 -m pip install -r requirements-dev.txt
python3 -m pytest -q
```

- `tests/test_model.py`：算法单测 + 随机用例与穷举交叉验证（密/疏两种锁线模式）。
- `tests/test_api.py`：通过 TestClient 覆盖建单、领工、报工、停机重排、报工重送、旧清单不可再领等状态机。
- `tests/test_recovery.py`：两段针号重叠的报工范围回归；用 `scripts/seed_legacy_recovery.py` 构造旧库，覆盖 held 旧领段恢复后报完、提前结单单恢复重排、重启不重复换清单、恢复失败保留原账并停发、跨工单互不影响、列表逐单恢复。

`scripts/demo_recovery.py` 是带 32 项断言的端到端核对驱动；`scripts/seed_legacy_recovery.py` 既可命令行播种旧库，也被测试作为旧库夹具构造器导入。

## 求解说明（为什么结果最少）

- 每次补绣对选定的一组连续脱线区间，最优形式一定是「首尾最近锁线针」的最小闭区间，放宽只会多扎完好针。
- 走针若完整包住后面的脱线区间，这些区间也一起算作本次覆盖，每针只归属一次。
- 段内用 `dp[i][k]`（前 i 个区间、k 次走针的最小完好针代价）精确求解；段间按总走针次数 ≤ 剩余穿线做背包；目标先最小化完好针代价，再最小化走针次数。
- 合计脱线区间 ≤ 20，求解是毫秒级；`length` 最大 1,000,000 时用差分前缀，不会展开逐针集合。

## 已知边界

- 只支持单进程（Compose 默认单 uvicorn worker）；多副本需换成外部数据库/分布式锁。
- 未做鉴权与操作人记录，按内部工位使用。
- 重排若把一个原区间拆成多段，`repaired_intervals` 只把完全消失的原区间算作已补，拆出的剩余部分计入 `pending_intervals`。
- 旧单恢复是**按单懒执行**（首次查单/领工/报工触发），标记持久化在 `order_recovery`；恢复判定以建单 `initial_intervals` 与本单同段已完工领段为准，不依赖当前 `segments.intervals` 的正确性。恢复失败的工单保留原账并停发工段，但不阻断其他工单；对已领未报的旧段仍允许报工，以便把现场结清。
- 本仓库的演示脚本只依赖标准库；`docker compose` 演示需要宿主装有 Docker Engine + Compose 插件。
