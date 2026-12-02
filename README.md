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
| 报工确认走完整段并锁好尾线才划去脱线 | `completed=true` 才从剩余区间里扣除；否则脱线照旧 |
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

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| POST | `/orders` | 创建工单并出首份清单 |
| GET | `/orders` | 列出工单 |
| GET | `/orders/{id}` | 当前清单、进度、未报工领取记录 |
| GET | `/orders/{id}/events` | 操作流水（创建/领工/报工/重排/停工） |
| POST | `/orders/{id}/claim` | 领当前清单首段，扣一次穿线 |
| POST | `/orders/{id}/report` | 报工；`completed=false` 触发停机重排 |

错误统一为 `{"error": "<code>", "detail": "<中文说明>"}`，常见 code：`invalid_order`、`order_not_found`、`stopped`、`finished`、`claim_open`、`no_threading`、`no_plan`、`no_pending`、`claim_not_found`。

## 本地测试

```bash
python3 -m pip install -r requirements-dev.txt
python3 -m pytest -q
```

- `tests/test_model.py`：算法单测 + 随机用例与穷举交叉验证（密/疏两种锁线模式）。
- `tests/test_api.py`：通过 TestClient 覆盖建单、领工、报工、停机重排、报工重送、旧清单不可再领等状态机。

## 求解说明（为什么结果最少）

- 每次补绣对选定的一组连续脱线区间，最优形式一定是「首尾最近锁线针」的最小闭区间，放宽只会多扎完好针。
- 走针若完整包住后面的脱线区间，这些区间也一起算作本次覆盖，每针只归属一次。
- 段内用 `dp[i][k]`（前 i 个区间、k 次走针的最小完好针代价）精确求解；段间按总走针次数 ≤ 剩余穿线做背包；目标先最小化完好针代价，再最小化走针次数。
- 合计脱线区间 ≤ 20，求解是毫秒级；`length` 最大 1,000,000 时用差分前缀，不会展开逐针集合。

## 已知边界

- 只支持单进程（Compose 默认单 uvicorn worker）；多副本需换成外部数据库/分布式锁。
- 未做鉴权与操作人记录，按内部工位使用。
- 重排若把一个原区间拆成多段，`repaired_intervals` 只把完全消失的原区间算作已补，拆出的剩余部分计入 `pending_intervals`。
