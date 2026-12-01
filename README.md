# 转运区整车换签服务

转运区漏扫了几件行李。地勤在不知道每件行李真实在哪辆车上的情况下，只能靠
「整车换签」——给拖车换线路标签——来尽量减少错送。本服务用 FastAPI 提供接口，
SQLite 保存每批转运记录，并对「可能装法」做最坏情况分析后给出换签单。

## 约束与规则

- 两条接驳线，至多 4 辆拖车、10 件行李。
- 每车录入实装件数 `loaded_count` 和当前线路标签 `label`。
- 每件行李录入应到线 `destination_line` 和可能所在的拖车 `possible_cart_ids`。
- 每件行李只在其中一辆车上；所有车的实装件数之和必须等于行李件数，且必须存在
  至少一种「把每件行李放到它的可能车上、并使各车件数与实装件数完全吻合」的装法，
  否则录入退回（`count_mismatch` / `infeasible_loading` / `unknown_cart` 等）。
- 换签保持每条线的用车数不变：标签只是在本批车辆的标签多重集之内重新分配。
- 已发车的拖车标签锁定，任何方案都不能改它的标签。
- 每套候选标签按「所有可行装法中错送最多」的那种装法计分（最坏情况）。
- 选最坏错送件数最少的方案；平手时选换签数最少的；再平手按标签字典序取最小，
  保证可重复。
- 拖车临发前故障时可以把整车行李转到备用车（见「换车」）。备用车承接故障车的
  实装件数与线路标签，故障车号在本批退役，不得再用于发车或充当备用车。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/batches` | 录入一批转运记录 |
| GET | `/batches` | 列出最近批次 |
| GET | `/batches/{id}` | 查看批次当前状态、可行装法数、当前标签的最坏错送数、已退役的车 |
| POST | `/batches/{id}/swaps` | 换车：`from_cart_id`（故障车）+ `to_cart_id`（备用车） |
| POST | `/batches/{id}/departures` | 登记发车：`cart_id` + 现场所见 `observed_label` |
| POST | `/batches/{id}/plan` | 算单：返回换签清单、最坏件数、一种对应装法，及 `plan_digest` |
| POST | `/batches/{id}/confirm` | 确认：带回 `plan_digest` 或换签清单，整单换签 |

### 换车

`POST /batches/{id}/swaps`，请求体：

```json
{"from_cart_id": "B", "to_cart_id": "N1"}
```

- 备用车必须在本批**从未用过**：不能是现车、不能是已退役的车、也不能是已经被
  另一次换车用掉的备用车，否则 `409 spare_already_used`。故障车与备用车相同返回
  `422`。
- 备用车原地接替故障车：沿用其批次内位置、`loaded_count` 与当前 `label`；所有
  行李的 `possible_cart_ids` 中原故障车号一并换成备用车号。返回 `carts`（现车）
  和 `retired_carts`（退役车及承接车）。
- 故障车已登记发车时退回 `409 cart_departed`，不修改任何数据。
- 换车与发车都走同一个串行化写事务，按成功入账的先后办理：
  - 先发车、后换车：换车被拒（`cart_departed`）。
  - 先换车、后对原车号报发车：退回 `409 cart_replaced`；对备用车号发车正常办理。
- 换车成功会改变批次状态摘要，旧 `plan_digest` 仍可凭原摘要确认：确认时按**现车
  状态**重新核算原算单的目标标签，只要仍可行且最优就入账。回执、批次详情、新算
  单都只列现车号。
- 换车记录落在 SQLite 的 `cart_swaps` 表里，重启后仍能区分现车与退役车；旧库
  （没有该表）启动时会自动补建，已有批次可直接换车。

### 发车

算单前后都可以登记发车。发车时按车号登记，并用现场所见标签核对；所报标签与库中
当前标签不一致时返回 `409 label_mismatch`，该车不会被标记为已发车。

### 算单

返回的 `loading` 是在该方案下真正达到最坏件数的一种装法，逐件列出
`bag_id / cart_id / destination_line / cart_label / misdelivered`，便于地勤对照。

### 确认

确认以「入账前的标签和发车记录」为准重新核算：

- 用 `plan_digest` 时，取回当时算单的目标标签，再对当前状态重新校验；也接受直接
  提交换签清单 `changes`（可带 `from_label` 一起核对）。
- 方案必须仍然**可行**（标签多重集不变、已发车标签不动、每件行李仍只能在其可能车上），
  且仍然**最优**（最坏件数等于当前最优值，换签数等于当前最优换签数），否则返回
  `409 plan_infeasible` / `409 plan_stale`，且**不修改任何标签**。
- 校验通过才在同一事务内整单换签，并记录 `relabel_count` / `relabeled_at`。
- 同一份方案重复确认是幂等的：标签已在位且重新校验仍成立时返回成功，不重复计数。
- 换车后确认旧单：目标标签按**车在批次内的位置**保存，换车只换号不换位，因此旧
  `plan_digest` 按现车状态复核后仍可入账，回执中的换签清单、标签、装法都列现车号。
  若用 `changes` 直接提交，车号必须写现车号，写退役车号返回 `409 cart_replaced`。

所有失败都发生在写标签之前，退回时各车标签照旧。

## 运行

```bash
docker compose up --build
```

打开 <http://localhost:8000/docs> 试单。数据保存在 `yard-data` 卷的 `/data/yard.db`。

跑测试：

```bash
docker compose --profile test run --rm tests
```

### 本地（无 Docker）

```bash
python3 -m pip install -r requirements.txt -r requirements-test.txt
DATABASE_PATH=data/yard.db uvicorn app.main:app --host 0.0.0.0 --port 8000
python3 -m pytest
```

## 试单示例

```bash
BASE=http://localhost:8000

# 1) 录入：A 车 2 件挂 L1，B 车 1 件挂 L1，C 车 1 件挂 L2
curl -s -X POST $BASE/batches -H 'content-type: application/json' -d '{
  "carts": [
    {"cart_id": "A", "loaded_count": 2, "label": "L1"},
    {"cart_id": "B", "loaded_count": 1, "label": "L1"},
    {"cart_id": "C", "loaded_count": 1, "label": "L2"}
  ],
  "bags": [
    {"bag_id": "p1", "destination_line": "L2", "possible_cart_ids": ["A"]},
    {"bag_id": "p2", "destination_line": "L2", "possible_cart_ids": ["A"]},
    {"bag_id": "p3", "destination_line": "L1", "possible_cart_ids": ["B"]},
    {"bag_id": "p4", "destination_line": "L1", "possible_cart_ids": ["C"]}
  ]
}'
# 记下返回的 batch_id

# 2) 可选：换车（故障车 B 换成备用车 N1，B 从此退役）
curl -s -X POST $BASE/batches/<batch_id>/swaps \
  -H 'content-type: application/json' \
  -d '{"from_cart_id": "B", "to_cart_id": "N1"}'

# 3) 可选：登记发车（标签不符会被退回；换车后要用现车号）
curl -s -X POST $BASE/batches/<batch_id>/departures \
  -H 'content-type: application/json' \
  -d '{"cart_id": "B", "observed_label": "L1"}'

# 4) 算单
curl -s -X POST $BASE/batches/<batch_id>/plan

# 5) 确认（把算单的 plan_digest 带回）
curl -s -X POST $BASE/batches/<batch_id>/confirm \
  -H 'content-type: application/json' \
  -d '{"plan_digest": "<plan_digest>"}'
```

## 代码结构

- `app/planner.py` —— 纯逻辑：枚举装法、按最坏情况计分、枚举合法标签、选最优方案。
- `app/db.py` —— SQLite 存储与「录入 / 发车 / 算单 / 确认 / 换车」事务。
- `app/schemas.py` —— Pydantic 入参出参。
- `app/main.py` —— FastAPI 应用与路由。
- `tests/` —— 规划器单测（含独立暴力对照）、接口流程测试、换车与并发争用测试。
