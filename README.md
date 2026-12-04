# 电梯日停运时长分段复核服务

维保组复核「哪几次检修前后，电梯的日停运时长变了一档」的 FastAPI + SQLite 服务。
给定段数 k，在**只允许从检修完工次日切段、每段至少 7 天实报**的约束下，
用动态规划返回**总平方差（SSE）最小**的一套分段，并给出每段的日期区间、
实报均值、缺报天数，以及相邻段均值差（直观看“变了一档”的幅度）。

## 1. 业务规则与算法

| 规则 | 实现 |
| --- | --- |
| 连续日期的日停运分钟数，缺报留空 | `outage_records.minutes` 允许 `NULL`，均值/SSE/实报计数均跳过 NULL |
| 检修完工日单独成账 | `maintenance` 表，按电梯 + 完工日唯一 |
| 只能从完工次日切段 | 候选边界 = 完工日 + 1 天且该日存在于台账；完工日当天、台账外的次日都不是边界 |
| 每段至少 7 天实报 | 段内非 NULL 天数 < 7 的切法直接判不可行（阈值在 `app/config.py`） |
| 段基准为实报均值 | `SSE = Σ(x − 段均值)²`，只统计实报日；总 SSE 为各段之和 |
| 总平方差最小 | 前缀和（计数/和/平方和）+ 动态规划求恰好 k 段的最优切法，并回溯边界 |
| 无可行分段要说明 | HTTP 200 + `feasible=false` + 中文 `reason`，并附最大可行段数与候选边界数 |

动态规划：`dp[p][end]` 表示已切出 p 段、末段结束于 `end` 时的最小累计 SSE，
复杂度约 O(k·C·N)（C 为候选边界数），纯函数实现见 `app/segmentation.py`。

## 2. 数据一致性与试算语义

- **批量更正原子化**：停运数据、完工日的批量 upsert 都在单事务
  （`BEGIN IMMEDIATE` + 进程写锁）内完成，任何一行失败即回滚，原台账不变。
- **试算只用已提交台账**：接口不接受试算专用数据，所有计算读 SQLite 已提交数据。
- **换段数不重读逐日明细**：按电梯缓存整份台账及版本号（`ledger_version` 表，
  每次成功更正 +1）。同版本下换 k 直接复用缓存，响应里 `cache_hit=true`；
  更正提交后缓存失效，下一次试算读新台账（`cache_hit=false`）。

## 3. API 一览

服务启动后自带交互文档：`http://localhost:8000/docs`。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| PUT | `/api/elevators/{id}/outage` | 批量更正停运分钟数（缺报传 `null`），整批原子 |
| PUT | `/api/elevators/{id}/maintenance` | 批量更正检修完工日，整批原子 |
| GET | `/api/elevators/{id}/ledger` | 已提交台账摘要（日期范围、实报/缺报天数、完工日、版本） |
| POST | `/api/segments/try` | 分段试算，body：`{"elevator_id": "...", "k": 3}` |

分段响应字段（每段）：`start_date` / `end_date`（含末日）、`days`、
`reported_days`、`missing_days`、`mean_minutes`、`sse`、
`cut_after_completed_date`（本段起点对应的完工日，首段为 null）、
`mean_delta_vs_previous`（与上一段均值之差）。

### 可试跑请求

```bash
docker compose up --build -d          # 启动并自动灌入演示电梯 EL-DEMO-01
bash scripts/try_api.sh               # 9 个场景的 curl 合集（含补报后重查）
```

也可不跑 Docker，本地直接运行：

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python seed_demo.py
uvicorn app.main:app --host 0.0.0.0 --port 8000
bash scripts/try_api.sh
```

## 4. 目录结构

```
app/
  config.py        # 配置（DB 路径、每段最少实报天数 7）
  database.py      # SQLite 表、事务化批量更正、台账读取
  segmentation.py  # 纯函数：候选边界 + 前缀和 + 动态规划
  ledger_cache.py  # 按版本号缓存已提交台账
  schemas.py       # Pydantic v2 请求/响应模型与校验
  main.py          # FastAPI 路由
seed_demo.py       # 幂等灌库：60 天连续数据、3 个完工日、4 个缺报日
tests/             # pytest：算法正确性、约束、回滚、缓存（7 个用例）
scripts/try_api.sh # 可试跑 API 请求合集
Dockerfile, docker-compose.yml, requirements.txt
```

## 5. 实测结果（本仓库环境）

- `pytest`：**7/7 通过**（手造数据最优分段、缺报剔除、7 天约束、完工次日边界、
  DP 选优、失败回滚、版本化缓存）。
- 端到端试跑演示电梯（60 天、3 个完工日、4 个缺报日）：
  - k=4 可行，三段检修后均值依次为 118.21 → 80.69 → 43.57 → 46.00 分钟，
    前两次检修后均值下降约 37 分钟（“降了一档”），第三次检修后基本持平；
  - 同版本连查 k=4 → k=3 → k=2：首次 `cache_hit=false`，之后均 `true`，不重读明细；
  - k=8 不可行，返回中文说明并告知最大可行 4 段；
  - 补报 1 个缺报日后版本号 2 → 3，再查 `cache_hit=false`、缺报 4 → 3；
  - 分钟越界（9999）请求被 422 拒绝，台账不变；
  - 只读库模拟写失败：事务回滚，版本号与数据保持原值。

## 6. 剩余工作 / 已知边界

- 本沙箱无 Docker daemon，`docker compose up` 未在本机实际启动；
  Dockerfile 与 compose 配置已按官方 python:3.11-slim 镜像编写，需在有 Docker 的环境验收。
- 当前按「一部电梯」建模（多电梯以 `elevator_id` 隔离），尚未做鉴权/多租户。
- 分段结果未做历史快照持久化；如需保留每次复核结论，可新增一张试算结果表。
- 缺报日不参与拟合（需求口径）；若后续要对缺报做插补，可在 `segmentation.py` 扩展。
