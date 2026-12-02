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
| 换针登记唯一针号与可走针数 | `POST /needles`，针号全局只能登记一次，重复登记返回 409 `needle_exists`；新登记的就是“当前针” |
| 查各针余额 | `GET /needles`、`GET /needles/{needle_no}`：可走针数、在领占用、已走、已退回、余额 |
| 领段按首尾都算的针数占当前针额度 | 领出的整段闭区间长度（含首尾锁线针）在领段事务里占用；余额不足 409 `needle_quota`，整笔退回（穿线次数也不扣） |
| 两单并发领段不超额 | 额度检查与领取写入在同一个 `BEGIN IMMEDIATE` 事务内串行化，跨工单也不会超领 |
| 完工按全段扣账 | `completed=true` 按整段针数扣原针额度，未走为 0 |
| 停机报工须填实走针数 | `completed=false` 必填 `walked_needles`（0..整段针数）；填错 422 `walked_needles_invalid`，整笔退回（不关单、不重排、不动额度） |
| 重排无解也退未走的针 | 停机报工按实走扣账、其余退回领段时的那根针，重排是否无解都不影响退款 |
| 中途换针/重启后迟报仍按原针结账 | 领取记录里固化 `needle_no`；报工只认原针，与当前针无关，重启后从 SQLite 读回 |
| 换针期间其他工单可领 | 换针是全局登记，不受任何工单状态影响；其他工单按当时可用余额领段 |
| 启用前已领出的段照旧报工 | 没有挂针的旧领取记录不扣不退款，停机报工可不填 `walked_needles` |

“重扎完好针总次数”按所有走针区间内非脱线针位计数；前后两针共用同一个锁线端点时该针计两次。

## 启用换针额度后的领工/报工口径

- 领段时按 `end - start + 1`（首尾都算）的整段针数占用**当前针**；没有登记过任何针时沿用旧行为，领段不挂针。
- 报工只认领取记录上固化的 `needle_no`，即使中途已换针或服务重启。
- `completed=true`：按整段针数扣账；`walked_needles` 可省略，若填必须等于整段。
- `completed=false`：必须填实走针数 `walked_needles`，0 到整段针数都合法；扣实走针数，差额退回原针；重排照旧按剩余穿线次数进行。
- 完工/停机报工以外的业务规则（穿线次数、脱线扣除、重排、幂等回执）与之前一致。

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
4. `POST /orders/{id}/report`，body `{"claim_id": 1, "completed": false, "walked_needles": 3}`：停机未收尾，报工照收，脱线保留，重排出无解清单，订单转 `stopped`。
5. 重复第 4 步：同 `claim_id` 返回原回执，`reused=true`，不再重排。
6. `GET /orders/{id}`：`plan.version=2`、`plan.feasible=false`、`stop_notice` 有停工提示。

等价的命令行演示（只用标准库，容器起好后在宿主机运行）：

```bash
python3 scripts/demo_stop_replan.py --base-url http://127.0.0.1:8000
```

> 未登记过针时单一旧工单流程照旧；`walked_needles` 可省略。README 默认演示启用了针额度，所以这里带上实走针数。

## 在 /docs 试一次「换针后为旧针结账」

1. `POST /needles`，body `{"needle_no": "N1", "walkable_needles": 10}`：登记旧针，返回余额 10。
2. `POST /orders` 创建工单（可直接用上面的示例，把 `remaining_threadings` 改成 4、`max_needles_per_pass` 改成 100），首段为 `[4,9]`，整段 6 针。
3. `POST /orders/{id}/claim`：返回 `needle_no=N1`、`reserved_needles=6`、`needle_balance_after=4`（领段按首尾都算的 6 针占用旧针）。
4. 领段未报工时 `POST /needles` 登记新针 `{"needle_no": "N2", "walkable_needles": 50}`：换针成功，N2 成为当前针，N1 余额不变。
5. `POST /orders/{id}/report`，body `{"claim_id": 1, "completed": false, "walked_needles": 2}`：迟报按原针 N1 结账，扣 2 针、退回 4 针，N1 余额 8，同时照旧重排。
6. `GET /needles/N1` 查旧针余额；再 `POST /orders/{id}/claim`：新领段挂在新针 N2 上。
7. 再次 `POST /needles` 登记 `N1`：返回 409 `needle_exists`，证明针号只能登记一次。
8. 重送第 5 步：返回原回执 `reused=true`，不重复扣针。

命令行演示：

```bash
python3 scripts/demo_needle_swap.py --base-url http://127.0.0.1:8000 --stamp DEMO
```

同一针号只能登记一次，重复演示请换一个 `--stamp`。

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
| POST | `/needles` | 登记新针（唯一针号 + 可走针数），成为当前针 |
| GET | `/needles` | 列出所有针的额度余额 |
| GET | `/needles/{needle_no}` | 查单根针的余额 |
| POST | `/orders` | 创建工单并出首份清单 |
| GET | `/orders` | 列出工单 |
| GET | `/orders/{id}` | 当前清单、进度、未报工领取记录 |
| GET | `/orders/{id}/events` | 操作流水（创建/领工/报工/重排/停工） |
| POST | `/orders/{id}/claim` | 领当前清单首段，扣一次穿线并占用当前针额度 |
| POST | `/orders/{id}/report` | 报工；`completed=false` 触发停机重排，须填 `walked_needles` |

错误统一为 `{"error": "<code>", "detail": "<中文说明>"}`，常见 code：`invalid_order`、`order_not_found`、`needle_exists`、`needle_not_found`、`needle_quota`、`walked_needles_invalid`、`stopped`、`finished`、`claim_open`、`no_threading`、`no_plan`、`no_pending`、`claim_not_found`。

## 本地测试

```bash
python3 -m pip install -r requirements-dev.txt
python3 -m pytest -q
```

- `tests/test_model.py`：算法单测 + 随机用例与穷举交叉验证（密/疏两种锁线模式）。
- `tests/test_api.py`：通过 TestClient 覆盖建单、领工、报工、停机重排、报工重送、旧清单不可再领等状态机。
- `tests/test_needles.py`：针号唯一登记、领段占额、余额不足整笔退回、两单并发不超额、完工/停机扣账退款、重排无解退款、换针/重启后迟报仍按原针结账、旧领取记录照旧报工。

## 求解说明（为什么结果最少）

- 每次补绣对选定的一组连续脱线区间，最优形式一定是「首尾最近锁线针」的最小闭区间，放宽只会多扎完好针。
- 走针若完整包住后面的脱线区间，这些区间也一起算作本次覆盖，每针只归属一次。
- 段内用 `dp[i][k]`（前 i 个区间、k 次走针的最小完好针代价）精确求解；段间按总走针次数 ≤ 剩余穿线做背包；目标先最小化完好针代价，再最小化走针次数。
- 合计脱线区间 ≤ 20，求解是毫秒级；`length` 最大 1,000,000 时用差分前缀，不会展开逐针集合。

## 已知边界

- 只支持单进程（Compose 默认单 uvicorn worker）；多副本需换成外部数据库/分布式锁。
- 未做鉴权与操作人记录，按内部工位使用。
- 重排若把一个原区间拆成多段，`repaired_intervals` 只把完全消失的原区间算作已补，拆出的剩余部分计入 `pending_intervals`。
- 针额度是“登记表里唯一的那根当前针”共用的全局额度，不按工位/机器分账。
