# 电梯日停运时长分段复核 + 维保商报表编号归属服务

FastAPI + SQLite 服务，包含两块业务：

1. **分段复核**：给定段数 k，在「只允许从检修完工次日切段、每段至少 7 天实报」
   的约束下，用动态规划返回总平方差（SSE）最小的一套分段，并给出每段日期区间、
   实报均值、缺报天数与相邻段均值差。
2. **维保商报表编号归属**（本次新增）：维保商常会**复用报表编号**，物业需要把
   旧日报按「当时这个编号归属在哪部电梯」归账。新增按 **维保商 + 报表编号**
   成批补报/更正每日停运分钟的 API，以及该编号**归属表整份替换**的 API
   （归属行 = 电梯 + 起止日期，**含起日、不含止日**，同一维保商同一编号
   区间不得重叠）。外报按日报日期入账；无归属留在源账；归属一变，已报日报
   随之迁入/迁出；两条外报若落到同梯同日则 409 指明电梯与日期、整批退回，
   源账与台账全部照旧；原接口直登日报同梯同日优先，填 null 仍算缺报。

服务启动后自带交互文档：`http://localhost:8000/docs`。

---

## 1. 分段复核业务规则与算法

| 规则 | 实现 |
| --- | --- |
| 连续日期的日停运分钟数，缺报留空 | `outage_records.minutes` 允许 `NULL`，均值/SSE/实报计数均跳过 NULL |
| 检修完工日单独成账 | `maintenance` 表，按电梯 + 完工日唯一 |
| 只能从完工次日切段 | 候选边界 = 完工日 + 1 天且该日存在于台账；完工日当天、台账外的次日都不是边界 |
| 每段至少 7 天实报 | 段内非 NULL 天数 < 7 的切法判不可行（阈值在 `app/config.py`） |
| 段基准为实报均值 | `SSE = Σ(x − 段均值)²`，只统计实报日；总 SSE 为各段之和 |
| 总平方差最小 | 前缀和（计数/和/平方和）+ 动态规划求恰好 k 段的最优切法，并回溯边界 |
| 无可行分段要说明 | HTTP 200 + `feasible=false` + 中文 `reason`，附最大可行段数与候选边界数 |

DP 复杂度约 O(k·C·N)（C 为候选边界数），纯函数见 `app/segmentation.py`。

## 2. 报表编号归属：口径与一致性

### 2.1 三张新表（`app/database.py` 建表/迁移）

- `vendor_reports(vendor_id, report_no, report_date, minutes)`：**外报源账**，
  主键 `(维保商, 报表编号, 日报日期)`，upsert 即补报/更正；`minutes=NULL` 表示外报缺报。
- `report_attributions(vendor_id, report_no, elevator_id, start_date, end_date)`：
  **归属表**，区间半开 `[start_date, end_date)`；同一 `(vendor_id, report_no)`
  的区间由 Pydantic 与服务层双重校验不重叠（首尾相接 `[a,b)` + `[b,c)` 合法）。
- `external_landings(vendor_id, report_no, report_date, elevator_id)`：每份外报按
  日报日期解析出的**逻辑落梯结果**；`UNIQUE(elevator_id, report_date)` 在库层
  保证已提交状态下不存在两条外报同梯同日。

`outage_records` 增加来源列：`origin='direct'`（原接口按电梯登记，默认值，
旧库自动 ALTER 升级）或 `origin='external'`（外报入账，带 `ext_vendor` /
`ext_report_no` 溯源）。

### 2.2 对账语义（`app/reporting.py` 的 `_reconcile_report`，与写操作同一事务）

1. 取该编号当前归属区间，用二分把每份外报的**日报日期**解析到电梯；
   覆盖不到的日报 `landing_state=unattributed`，**只留在源账**，不写台账。
2. 重建该编号的 `external_landings`，并对每个候选 `(电梯, 日期)` 做精确索引
   冲突查询：命中其他编号的落点即收集为冲突（响应给出电梯、日期、涉及的
   `维保商/编号` 列表），抛 `LandingConflict` → 路由返回 **HTTP 409**，
   事务回滚，源账/归属/台账/版本全部照旧。
3. 同步有效台账：先按溯源删除本编号全部 `origin='external'` 台账行，再把当前
   落点重新 upsert —— 归属变化后旧梯行被删、新梯行被写，**已报日报自动
   迁入/迁出**；只动本编号溯源行，绝不扫描或修改无关电梯的日报。
4. 若目标 `(电梯, 日期)` 已存在 `origin='direct'` 行（原接口登记），外报不覆盖：
   该外报标记 `direct_priority`，有效台账沿用直登值；直登值为 `NULL` 时
   分段/摘要仍按缺报处理。原接口的批量 upsert 也会把同日旧外报行**认领**为
   `direct`（清空溯源），保证「原接口登记的日报留在原梯、同梯同日优先」。
5. 所有受影响电梯（旧落点 ∪ 新落点）的 `ledger_version` 在同一事务 +1，
   提交后失效对应缓存；读路径用 WAL + 单快照事务，**改归属期间可照常查询**，
   提交后两边电梯的摘要与分段都按新归属出数。

### 2.3 「一份已提交台账」与缓存

- `database.load_versioned_ledger` 在一个只读快照事务内同时读出版本号与逐日
  明细；`ledger_cache` 只在版本变化时重读明细，同版本换 k 直接复用
  （响应 `cache_hit=true`）。
- 台账摘要 `GET /api/elevators/{id}/ledger` 也改走该快照缓存，版本与天数/
  缺报/均值来自同一份已提交台账，不再两次独立读。
- 所有批量写（原接口 outage/maintenance、外报批次、归属整份替换）都是
  进程写锁 + `BEGIN IMMEDIATE` 的单事务，失败即回滚。

## 3. API 一览

交互文档：`http://localhost:8000/docs`。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| PUT | `/api/elevators/{id}/outage` | 原接口：按电梯批量 upsert 停运分钟（缺报 `null`），整批原子；直登同梯同日优先 |
| PUT | `/api/elevators/{id}/maintenance` | 批量 upsert 检修完工日 |
| GET | `/api/elevators/{id}/ledger` | 已提交台账摘要（一份快照 + 版本） |
| POST | `/api/segments/try` | 分段试算，body `{"elevator_id": "...", "k": 3}` |
| PUT | `/api/vendors/{vendor_id}/reports/{report_no}/records` | **按维保商+编号成批补报/更正外报**，body `{"vendor_id","report_no","records":[{"date","minutes"}]}` |
| PUT | `/api/vendors/{vendor_id}/reports/{report_no}/attribution` | **整份替换归属表**，body `{"vendor_id","report_no","attributions":[{"elevator_id","start_date","end_date"}]}`；空列表 = 清空归属 |
| GET | `/api/vendors/{vendor_id}/reports/{report_no}/attribution` | 查看当前归属区间 |
| GET | `/api/vendors/{vendor_id}/reports/{report_no}/records` | 外报源账 + 每份日报的 `elevator_id` 与 `landing_state` |
| GET | `/api/vendors/{vendor_id}/reports` | 列出该维保商的全部报表编号与规模 |

错误约定：报文/区间非法或重叠 → `422`（Pydantic/服务层校验，不写库）；
路径与报文 id 不一致 → `400`；外报落梯冲突 → `409`，
`detail = {code:"landing_conflict", message, conflicts:[{elevator_id, report_date, reports:[{vendor_id, report_no}]}]}`；
其他写失败 → `500` 且事务已回滚。

分段响应每段字段：`index` / `start_date` / `end_date`（含末日）/ `days` /
`reported_days` / `missing_days` / `mean_minutes` / `sse` /
`cut_after_completed_date` / `mean_delta_vs_previous`。

## 4. 用 Docker Compose 启动并试跑

```bash
docker compose up --build -d     # 构建、启动；容器启动时自动幂等灌库
bash scripts/try_api.sh          # 原分段复核 9 场景（缓存命中/补报/422）
bash scripts/try_attribution.sh # 改归属迁移 + 两类冲突退回 + 直登优先，自带 59 条断言
```

`try_attribution.sh` 在种子数据（`VENDOR-A / RPT-REUSE-01`，30 份 9 月日报，
初始 `EL-ATT-01 [09-01,09-16)` + `EL-ATT-02 [09-16,10-01)`）上依次验证：

1. 整份改成 20+10 区间 → `EL-ATT-01` 15→20 天（19 实报/1 缺）、
   `EL-ATT-02` 15→10 天（9 实报/1 缺），两梯版本号都 +1，分段按新归属出数，
   首次试算 `cache_hit=false`、再查 `true`；
2. 重叠区间 → `422`；
3. **改归属冲突**：`RPT-CONFLICT-02` 的 09-10 想归到 `EL-ATT-01`，与
   `RPT-REUSE-01` 同日外报相撞 → `409`，响应指明 `EL-ATT-01 / 2026-09-10`
   及两个编号；脚本断言版本号不变、被拒归属未写入；
4. 化解后把 `RPT-CONFLICT-02` 的 10-05 归到 `EL-ATT-01`（成功）；
5. **改报冲突**：先给 `RPT-REUSE-01` 加 11-11 区间、让 `RPT-CONFLICT-03`
   的 11-11 先落 `EL-ATT-01`，再给 `RPT-REUSE-01` 补 11-11 → `409`
   （`EL-ATT-01 / 2026-11-11`），断言被退回的 R1 源报不存在、版本不变、R3 完好；
6. 无归属的 `RPT-UNATTRIBUTED-04`（12-25）只留源账，`affected_elevators=[]`；
7. 原接口把 `EL-ATT-01` 的 09-10 登成 `null` → 该外报视图变
   `direct_priority`，摘要 22 天 / 20 实报 / 2 缺，分段 `reported_days=20`。

脚本面向**全新种子库**编写并含基线断言；如需从头再跑：
`docker compose down -v && docker compose up --build -d`（删除命名卷重新灌库）。

### 不走 Docker 的本地运行

```bash
python3 -m venv .venv && . .venv/bin/activate   # 或 uv venv
pip install -r requirements.txt -r requirements-dev.txt
python seed_demo.py
uvicorn app.main:app --host 0.0.0.0 --port 8000
bash scripts/try_api.sh
bash scripts/try_attribution.sh
pytest -q
```

数据库路径由 `ELEVATOR_DB` 覆盖（默认 `data/elevator.db`；容器内为
`/data/elevator.db`，由命名卷 `elevator_data` 持久化）。

## 5. 目录结构

```
app/
  config.py        # 配置（DB 路径、每段最少实报天数 7）
  database.py      # SQLite DDL/迁移、写事务、原接口批量更正、快照台账读取
  reporting.py     # 【新】外报源账/归属表/落点对账、冲突检测与原子退回
  ledger_cache.py  # 按版本号缓存整份已提交台账（快照读取）
  segmentation.py  # 纯函数：候选边界 + 前缀和 + 动态规划
  schemas.py       # Pydantic v2 请求/响应与区间/重叠校验
  main.py          # FastAPI 路由（原接口 + 归属 API + 试算）
seed_demo.py       # 幂等灌库：EL-DEMO-01 60 天 + VENDOR-A/RPT-REUSE-01 归属演示
tests/
  test_segmentation.py  # 算法/原 API/回滚/缓存（8 用例）
  test_attribution.py   # 【新】归属校验、迁移、两类冲突退回、直登优先、隔离（14 用例）
scripts/
  try_api.sh            # 原分段复核 9 场景
  try_attribution.sh    # 【新】改归属/冲突退回端到端 + 59 条断言
Dockerfile, docker-compose.yml, requirements.txt, requirements-dev.txt
```

## 6. 本次交付的自测结果（本仓库环境）

- `pytest tests/ -q`：**22/22 通过**（原 8 + 新增 14；新用例每例独立临时库，
  覆盖半开边界、重叠 422、无归属留源账、20+10 双向迁移与版本/缓存、
  归属冲突与改报冲突的整批回滚（源账/归属/台账/版本）、多行批次原子性、
  直登优先与 null 缺报、直登先于归属不被覆盖、无关电梯不受影响、列表与快照一致性、
  旧分段链路回归）。
- 全新库启动 uvicorn + 灌种子后实跑 `scripts/try_api.sh`：退出码 0；
  k=4→k=3→k=2 的 `cache_hit` 依次 `false/true/true`，补报后 k=4 为
  `false` 且版本 2→3、缺报 4→3；9999 分钟返回 `422`。
- 同栈实跑 `scripts/try_attribution.sh`：**PASS=59 FAIL=0**，退出码 0；
  两类冲突均为 HTTP 409 且响应含电梯+日期+双方编号，冲突后版本号不变、
  回滚内容经脚本与 SQL 双重核对。
- 并发冒烟（6 读线程 + 1 写线程持续 8 秒，1560 次摘要/试算读、160 次更正写）：
  **0 错误**，无 SQLite 锁/500，响应字段自洽。
- `docker-compose.yml` 已用 YAML 解析校验，`/openapi.json` 列出全部 8 个路径组；
  容器启动命令（`python seed_demo.py && uvicorn ...`）已用项目虚拟环境按
  相同 `ELEVATOR_DB` 在本机实际执行验证。

## 7. 未完成项 / 已知边界

- 本沙箱**没有 Docker daemon 也没有 docker CLI**，未实际执行
  `docker compose up`；Dockerfile/compose 按官方 `python:3.11-slim` 与
  已在 Python 3.11 实装成功的锁定依赖编写，需在有 Docker 的环境做一次
  容器级验收（脚本在宿主机对 `localhost:8000` 运行即可）。
- 尚无鉴权/多租户；`vendor_id` 是业务标识而非认证主体。
- 归属/外报没有提供删除单条外报或历史版本审计接口；归属历史只保留当前整份
  替换结果（每次替换在单事务内对账，冲突不会产生中间态）。
- 分段结果仍未做历史快照持久化；缺报日不参与拟合（既定口径）。
- `try_attribution.sh` 的基线断言面向种子初始状态；在已试跑过的库上重复运行
  前需按第 4 节重置卷/库（成功写请求本身是 upsert/整份替换，冲突请求幂等被拒）。
