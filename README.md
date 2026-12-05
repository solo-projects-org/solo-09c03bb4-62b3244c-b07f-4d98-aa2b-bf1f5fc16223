# 车间工单放行合规核查服务（FastAPI + SQLite + Docker Compose）

面向车间质检员 / 复核组：按月导入完整工单日志（每单 ≤ 12 条
**返工 / 复检合格 / 放行** 记录），按「UTC 分钟定先后、同分钟仅各系统内部
按流水号排」还原不确定的先后偏序，精确找出**在所有可能顺序下都违规**的
工单，并从现行补证中求出**与日志合用即可定案、条数最少**的一组先后关系
交给复核组；单凭日志就能定案时返回空集。

---

## 1. 业务规则与判定口径

### 1.1 日志给出的偏序约束

每条事件含：事件号 `event_no`、来源系统 `source_system`、系统流水号
`serial_no`、UTC 分钟 `minute_utc`，类型为 `rework`(返工 R) /
`reinspection_pass`(复检合格 P) / `release`(放行 L)。

任意两条事件 a、b 的强制先后：

1. `minute(a) < minute(b)` ⇒ `a < b`（跨系统同样按分钟）；
2. 分钟相同且 `source_system` 相同、`serial(a) < serial(b)` ⇒ `a < b`；
3. 同分钟但来源系统不同 ⇒ **日志不规定先后**，两种排列都合法可能。

导入时校验：每单 1–12 条；事件号单内唯一；同一工单内
`(来源系统, 流水号)` 唯一（否则同分钟同系统排序无定义）；事件分钟必须
属于导入月份（UTC）。

### 1.2 流程违规的形式化

对偏序的任一线性扩展（一个具体全序），从左到右扫描并维护状态
`qualified`：

- 初始 `false`；
- 遇到返工 R：`qualified := false`（返工使此前合格结论失效）；
- 遇到复检合格 P：`qualified := true`；
- 遇到放行 L：**仅当 `qualified=true` 时合法**；放行不改变状态。

这等价于题面两条规则的精确编码：

- 每次放行前必须有复检合格（否则放行时 `qualified=false`）；
- 起作用的合格之后到放行之前不得返工：若 P 之后出现 R 且没有再次 P，
  `qualified` 被置回 `false`，其后的 L 即违规；而 `R P R P L` 这类
  返工后重新复检合格再放行的序列是合规的。

> 语义边界（已用测试锁定）：`P L L`（一次合格后两次放行、中间无返工）
> 按题面字面规则判定为合规——每次放行前都存在合格、合格到各放行之间
> 无返工。若业务上要求「每次放行必须对应一次独立复检」，只需在
> `app/domain.py` 的扫描器中调整放行对合格状态的消费方式。

### 1.3 「所有可能顺序下都违规」的精确判定

事件数 ≤ 12，不枚举最多 12! 个排列，而是做**子集 DP**：

- 状态 `reach[mask]` 的两个 bit 表示「已放置子集 mask 能否排成前缀，
  且结束时 `qualified` 为 false / true」；
- 事件 e 可追加当且仅当其全部前驱（约束边）都在 mask 中；
- R → 状态 false，P → true，L 仅允许从 true 转移且保持 true。

若 `reach[全部事件]` 不可达，则**不存在任何合规线性扩展**，即该单在所有
可能顺序下都违规（`app/domain.py:compliant_order`）。复杂度
`O(2^n · n)`，n≤12，毫秒级；另附父指针复原一条合规顺序，以及 Kahn
拓扑序 + 违规扫描生成可直接阅读的定案序列与违规点。

### 1.4 换报（补证）与最小凭据

- `POST .../supplement-batches` 一次提交**整批**关系，每批 1–6 条
  `{before_event_no, after_event_no}`；
- 服务端把补证边与日志边取并集并做三色 DFS 环检测：
  - **有环**（不存在同时符合日志和补证的顺序）→ 整批退回：落一条
    `status=rejected` 审计记录，返回 `409 SUPPLEMENT_INCONSISTENT`
    与环上事件号；`orders.current_batch_id / effective_version` 不变，
    所有查询继续读到原已生效数据；
  - **无环** → 整批接受，成为该单**现行补证**（整批替换上一已接受批次；
    历史批次全部保留在 `batch_history`），`effective_version += 1`。
- 最小凭据搜索（`app/domain.py:minimal_witness`）：
  1. 先查日志 alone 是否全顺序违规 → 是则返回 **空集 `[]`**；
  2. 否则按基数 1→k 枚举现行批次子集（k≤6，最多 64 个），第一个使
     `日志边 ∪ 子集边` 全顺序违规的组合即为**条数最少**的一组；同基数
     取批次位置字典序最小，结果确定可复现。
- 违规清单接口对每个定案单返回 `minimal_evidence` 与
  `conviction_package`（在「日志 + 最小子集」约束下的一个拓扑序列、
  序列中每个违规放行的事件号/位置/原因/定位事件），可直接作为复核凭据。

### 1.5 并发与「同一份已生效数据」（含月度重导 × 补证交错）

- SQLite 启用 WAL、`foreign_keys=ON`、`busy_timeout=30s`；
- **所有写操作（月度重导、补证提交）统一走 `BEGIN IMMEDIATE` 立即写事务**
  （`db.session(..., write=True)`），由 SQLite 把两类写操作**全局串行化**：
  后到的写事务在 `busy_timeout` 内等锁，先到的事务提交后才拿锁；
- 补证事务**拿锁后按工单号重新读取当前工单及其事件再校验**，因此与月度
  重导交错时只会基于「拿锁时刻的最新日志」判定，从根上消除「按旧日志
  校验、却在新日志下生效」以及「批次挂到被删后 rowid 被复用的别的工单」：
  - **重导先生效**：补证等锁后读到的必然是新日志——工单号已不在新月份
    则 `404 ORDER_NOT_FOUND` 且**不向任何工单写入该批**；新日志下成环则
    `409` 留档退回、该单现行补证照旧；仍相容则 `201` 正常生效；
  - **补证先生效**：重导等补证提交后再整月替换，照常级联清除旧批次；
  - 成功回包在补证事务**提交前物化为普通 dict**，即使提交后、回包前工单
    又被下一次重导移除，`201` 回包仍按本批生效时的数据生成；
- **读操作走单事务快照会话**（`db.session(write=False)`）：一个响应内的
  多条查询锚定同一份 WAL 快照，重导持锁期间工单详情与违规清单照常返回
  重导前或重导后的完整一致数据，不会读到半批替换；读不阻塞写、写不阻塞读；
- 已用 `scripts/concurrency_check.py`（同单换报并发）与
  `scripts/interleave_check.py`（重导/补证多线程交错）实测（见第 7 节）。

---

## 2. 目录结构

```
/workspace
├── app/                     # FastAPI 服务
│   ├── main.py              # 路由、请求校验、换报写事务（BEGIN IMMEDIATE）与 409 退回
│   ├── domain.py            # 偏序构造、子集 DP、环检测、最小见证、违规扫描
│   ├── db.py                # SQLite 连接/建表/事务会话/月度替换导入/批次写入
│   ├── ingest.py            # 月度日志语义校验与归一化（含中文类型别名）
│   ├── schemas.py           # Pydantic 请求模型（12 事件 / 6 关系上限）
│   ├── analysis.py          # DB 行 -> 单工单核查结论 / 清单条目装配
│   ├── config.py            # 路径与常量（DB_PATH 可覆盖）
│   └── cli.py               # python -m app.cli init-db / seed
├── data/
│   ├── sample_month_2026-11.json   # 7 单 / 32 事件，覆盖全部判定分支
│   └── sample_month_2026-12.json   # 2 单 / 4 事件，验证按月隔离
├── examples/
│   ├── requests.sh          # 一键可试跑全流程 curl 脚本
│   ├── race_requests.sh     # 月度重导 × 补证交错全分支试跑脚本（新增）
│   ├── show_violations.py   # 违规清单紧凑表格格式化
│   ├── race_*.json          # 交错演示 4 版月度日志 v1~v4 与 2 个补证批（新增）
│   └── batch_*.json         # 各换报场景的请求载荷（含矛盾/超限/未知事件）
├── scripts/
│   ├── concurrency_check.py # 换报并发读一致性自测
│   └── interleave_check.py  # 重导/补证多线程交错不变量压测（新增）
├── tests/                   # pytest：共 40 个用例（算法 + API 全流程 + CLI + 交错并发）
├── deploy/entrypoint.sh     # 容器入口（AUTO_SEED=1 时自动播种样例）
├── Dockerfile
├── docker-compose.yml       # quality-api 服务 + 命名卷 + 健康检查 + seed profile
├── requirements.txt         # 运行依赖（按实测版本锁定）
├── requirements-dev.txt     # 测试依赖
└── pyproject.toml           # pytest pythonpath 等配置
```

---

## 3. 启动方式

### 3.1 Docker Compose（要求的交付方式）

```bash
cd /workspace
docker compose up --build -d          # 构建并后台启动，首次启动自动导入样例
docker compose ps                    # 等待 healthcheck healthy
curl http://127.0.0.1:8000/healthz   # {"status":"ok",...}
```

- 服务地址 `http://127.0.0.1:8000`，交互式文档 `http://127.0.0.1:8000/docs`
  （Swagger，可直接在页面上试请求）、`/redoc`；
- SQLite 数据在命名卷 `gsb-quality-db`（容器内 `/data/quality.db`），
  `docker compose down` 不删卷；`docker compose down -v` 清除数据；
- 不想自动播种：在 `docker-compose.yml` 把 `AUTO_SEED` 改为 `"0"`，
  然后用第 4 节的导入请求写入真实月度日志；
- 可选的一次性 CLI 播种服务（与 HTTP 导入等价）：

```bash
docker compose --profile seed run --rm seed-demo
```

### 3.2 本地直接运行（无 Docker 时用于自测/开发）

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
# 注意：Debian 若提示 ensurepip 缺失，可用
#   python3 -m venv --without-pip .venv && curl -sSL https://bootstrap.pypa.io/get-pip.py | .venv/bin/python
DB_PATH=./data/quality.db uvicorn app.main:app --host 127.0.0.1 --port 8000
```

或直接用 CLI 播种：`python -m app.cli seed --file data/sample_month_2026-11.json data/sample_month_2026-12.json`。

---

## 4. 可试跑的 API 请求

### 4.1 一键脚本（推荐）

```bash
bash examples/requests.sh                 # 默认 BASE_URL=http://127.0.0.1:8000
BASE_URL=http://host:8000 bash examples/requests.sh
```

脚本按顺序执行：健康检查 → 导入 2026-11/2026-12 完整日志 →
`basis=log` 清单 → 全量月报 → 002 单条补证 → 003 三条链式补证（含
冗余）→ 006 矛盾批次被 409 退回并复查不变 → 422/404 错误演示 →
006 正确补证 → 最终 effective/log/12 月清单表格。重复运行安全
（月度导入为整月替换，会重置该月补证）。

### 4.2 手动 curl 序列

```bash
BASE=http://127.0.0.1:8000

# (1) 按月导入完整日志（201；整月替换）
curl -sS -X POST "$BASE/api/v1/months/2026-11/import" \
  -H 'Content-Type: application/json' \
  --data-binary @data/sample_month_2026-11.json

# (2) 仅凭日志的月度定案清单（minimal_evidence 恒为 []）
curl -sS "$BASE/api/v1/months/2026-11/violations?basis=log" \
  | python3 examples/show_violations.py

# (3) 默认口径：日志 + 现行已生效补证下“所有顺序都违规”的工单
curl -sS "$BASE/api/v1/months/2026-11/violations" | python3 -m json.tool

# (4) 单工单完整核查（事件、日志约束边、两种口径结论、最小凭据、批次历史）
curl -sS "$BASE/api/v1/orders/WO-2026-11-003" | python3 -m json.tool

# (5) 提交整批补证（≤6 条）——002：核实 P(1102-E2) 在 R(1102-E1) 之前
curl -sS -X POST "$BASE/api/v1/orders/WO-2026-11-002/supplement-batches" \
  -H 'Content-Type: application/json' \
  --data-binary @examples/batch_1102_convict.json

# (6) 矛盾批次（与日志分钟顺序成环）-> 409 退回，现行数据不变
curl -sS -i -X POST "$BASE/api/v1/orders/WO-2026-11-006/supplement-batches" \
  -H 'Content-Type: application/json' \
  --data-binary @examples/batch_1106_contradictory.json

# (7) 查看换报历史（含 rejected 审计记录）
curl -sS "$BASE/api/v1/orders/WO-2026-11-006/supplement-batches" | python3 -m json.tool
```

请求体也支持中文事件类型（`返工` / `复检合格` / `放行`）与
`2026-11-03 09:00` 等时间写法，服务端归一化。

### 4.3 月度重导 × 补证交错试跑（本次修复重点）

```bash
# 顺序化、确定性地走完全部交错分支（不依赖线程时序）
bash examples/race_requests.sh
BASE_URL=http://host:8000 bash examples/race_requests.sh

# 真实多线程交错压测（1 个重导 + 3 个补证 + 4 个读线程，默认 15s）
python3 scripts/interleave_check.py http://127.0.0.1:8000 15
```

`race_requests.sh` 使用独立演示月份 `2026-09`（不影响 11/12 样例），配合
`examples/race_*.json` 的 4 版月度日志，逐条覆盖修复口径：

| 步骤 | 交错情形 | 预期结果 |
|---|---|---|
| A | v1 初始日志 + 相容补证 | `201` 生效，版本 1 |
| B | 重导 v2（新日志强制 `RA-E1<RA-E2`）后提交同一补证 | `409 SUPPLEMENT_INCONSISTENT`，环 `RA-E1→RA-E2→RA-E1`，留档 rejected，现行补证照旧 |
| C | 重导 v3（`WO-RACE-001` 被移除）后提交补证 | `404 ORDER_NOT_FOUND`，且 `WO-RACE-002` 批次历史为空（任何工单都不新增该批） |
| D | 重导 v4（仍为同分钟歧义）后提交相容补证 | `201` 照常生效 |
| E | 补证先生效（版本 2）后再重导 v4 | 重导整月替换、旧批次被级联清除、版本归零 |
| F | 重导完成后的清单 / 详情 / 历史 | 按新日志及其生效补证出数 |

四份日志的差异仅在 `WO-RACE-001`：v1/v4 中 `RA-E1`(返工,MES) 与
`RA-E2`(复检合格,QMS) 同分钟跨系统、日志不规定先后；v2 把 `RA-E2`
挪到后一分钟，使 `RA-E1<RA-E2` 成为强制边（补证 `RA-E2<RA-E1` 因此成环）；
v3 直接移除该单。`WO-RACE-002` 全程保留，用于验证批次不会挂错工单。

### 4.4 API 一览

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/healthz` | 健康检查（含 DB 探活） |
| GET | `/` | 服务信息与端点目录 |
| GET | `/api/v1/months` | 已导入月份索引与计数 |
| POST | `/api/v1/months/{month}/import` | 整月完整日志导入（事务性整月替换；422 聚合错误） |
| GET | `/api/v1/months/{month}/report` | 该月全部工单的完整诊断与汇总计数 |
| GET | `/api/v1/months/{month}/violations?basis=effective\|log` | **月度违规清单**（核心交付） |
| GET | `/api/v1/orders/{order_no}` | 单工单核查详情 + 凭据包 + 批次历史 |
| GET | `/api/v1/orders/{order_no}/supplement-batches` | 换报批次历史 |
| POST | `/api/v1/orders/{order_no}/supplement-batches` | 整批换报（1–6 条；相容 201 生效 / 矛盾 409 退回 / 非法 422 / 单 404） |

错误响应统一为 `{"detail": {"error_code": ..., ...}}`，错误码：
`IMPORT_VALIDATION_FAILED`、`REQUEST_VALIDATION_FAILED`、
`RELATION_VALIDATION_FAILED`、`SUPPLEMENT_INCONSISTENT`(409)、
`MONTH_NOT_FOUND`(404)、`ORDER_NOT_FOUND`(404)。

---

## 5. 样例数据与预期结论（2026-11）

| 工单号 | 设计场景 | 日志口径 | 现行补证 | 最终有效口径最小凭据 |
|---|---|---|---|---|
| `WO-2026-11-001` | R(08:00) → L(08:06)，无 P，分钟固定 | **定案**（违规点 `1101-E2`） | 无 | `[]`（空集） |
| `WO-2026-11-002` | 同分钟 MES-R / QMS-P 跨系统不明，L 在 09:02 | 有合规顺序 `R P L`，不定案 | 1 条 `1102-E2(P)<1102-E1(R)` | **1 条**：该关系；锁定 `P R L` |
| `WO-2026-11-003` | P/R/L 三事件同分钟、分属 QMS/MES/ERP，日志零约束 | 不定案 | 3 条（链 P<R、R<L、冗余 P<L） | **2 条**：`1103-E1<1103-E2`、`1103-E2<1103-E3`；冗余传递边被剔除 |
| `WO-2026-11-004` | L(07:55) → P(08:02) → R(08:10) 分钟固定 | **定案**（首条 L 即违规 `1104-E1`） | 无 | `[]` |
| `WO-2026-11-005` | 两轮 `R P L` 闭环，6 事件分钟互异 | 全部顺序合规 | 无 | 不在清单 |
| `WO-2026-11-006` | 同 002 型歧义；先交矛盾批 `E3<E1`（与日志 `E1<E3` 成环） | 不定案 | 矛盾批 409 退回不生效；随后正确批 `1106-E2<1106-E1` 生效 | **1 条**；退回前后版本均为 0、清单不含该单 |
| `WO-2026-11-007` | 满额 12 事件固定时间线；第二轮 P→R→L（E7） | **定案**（违规 `1107-E7`，定位 `1107-E6`） | 无 | `[]` |

`2026-12`：`WO-2026-12-001` 仅一条放行 → 日志直接定案；
`WO-2026-12-002` 为 `R P L` 合规。月份之间数据与清单完全隔离。

`bash examples/requests.sh` 跑完后，
`GET /api/v1/months/2026-11/violations`（默认 effective）应返回
**6 单**，最小凭据条数依次为 `0,1,2,0,1,0`（工单号序
001/002/003/004/006/007）；`?basis=log` 恒为 **3 单**（001/004/007）且
证据全为空集。

---

## 6. 测试与自测

### 6.1 自动化测试（pytest，40 个用例）

```bash
pip install -r requirements-dev.txt
python -m pytest -q
```

覆盖：日志排序三规则（分钟 / 同分钟同系统流水号 / 跨系统自由）、
时间解析、合规 DP 的 7 种序列形态（含 `P L L`、`P L R L`、
`R P R P L`）、环检测、最小见证的单条/双链/不足三种情形、
12 事件满额性能（<2s）；API 全流程（导入计数、两种口径清单、
002/003 最小子集、006 退回不变与重报、422/404、中文类型、
整月重导重置补证）；CLI 播种；**新增 `test_race_interleave.py` 的
7 个重导/补证交错回归用例**——用独立连接手动持有 `BEGIN IMMEDIATE`
写锁，确定性强制「重导持锁 → 补证等锁 → 重导提交 → 补证按新日志
重校验」时序，覆盖矛盾批 409、工单移除 404 且不新增批次、相容批 201、
rowid 复用不挂错单、补证先生效后被重导清除、重导期间读一致快照、
回包前工单被移除仍按生效时数据返回。

### 6.2 本次实测记录（本环境，2026-12-05）

| 核对项 | 命令 | 结果 |
|---|---|---|
| 单元 + 接口 + CLI + 交错测试 | `/tmp/gsb-venv/bin/python -m pytest -q` | **40 passed**（约 5s） |
| 旧代码能否被新测试抓到 | 在 git HEAD 归档代码上跑 `test_race_interleave.py` | 矛盾批重校验、工单移除 404 两个关键用例**如期 FAIL**（旧实现误返 201 / 500），修复后转 PASS |
| 原全流程试跑（真实 uvicorn + 临时 SQLite） | `bash examples/requests.sh` | **exit=0**；HTTP 序列 201/201 → 200 → 201/201 → **409** → 200/200 → **422/422** → **404** → 201，与修复前基线完全一致 |
| 交错全分支试跑 | `bash examples/race_requests.sh` | **exit=0**；状态码 8×201 / 8×200 / **1×409** / **2×404**；409 环为 `RA-E1→RA-E2→RA-E1`，404 时另一工单批次历史为空 |
| 重导/补证多线程交错压测 | `python scripts/interleave_check.py http://127.0.0.1:8002 15`（连跑 3 轮）+ 一轮 30s | 三轮全 `[PASS]`；30s 轮约 **9600** 个请求：读 200 共 8042、合法 404 共 647、补证 201/409/404 = 680/153/125、重导 240，**0 挂错工单 / 0 半批生效 / 0 脏读 / 0 异常状态** |
| 同单换报并发一致性 | `python scripts/concurrency_check.py http://127.0.0.1:8000 10` | 6 读线程 ×3 接口各 229 轮、**0 错误/0 不一致**；写线程 89 次相容批全部 201（版本 1–89 均被读到）、5 次矛盾批全部 409；输出 `[PASS]` |
| CLI / 容器入口播种 | `python -m app.cli seed ...`；`AUTO_SEED=1 sh deploy/entrypoint.sh ...` | 两份样例 9 单 / 36 事件落库；全新库自动建表；入口脚本本地模拟通过 |
| 静态校验 | `python -m compileall app tests scripts`、`bash -n`、PyYAML 解析 compose | 全部 OK；OpenAPI 注册 9 个路径 |

试跑完整输出保存在本机临时目录 `/tmp/gsb-runtime/`（`requests-final.log`、
`race-final.log`、`uvicorn*.log` 等，不在仓库内）。

### 6.3 Docker 说明（未完成的验证项，见第 8 节）

本沙箱**没有 Docker 运行时**（无 `docker`/`docker compose` 二进制、
无 daemon、无 root/sudo，仅有 `docker-init`），因此未能实际执行
`docker compose build/up`。已完成的等价核对：`docker-compose.yml`
通过 YAML 解析且服务/卷/健康检查/seed profile 结构正确；Dockerfile
基于官方 `python:3.11-slim`、依赖按本机实测版本锁定、入口脚本与
CLI 播种逻辑已在本机用 Python 3.11 实测；应用本体在真实 uvicorn
进程上完成了第 6.2 节全部 HTTP 实测（与容器内启动命令一致：
`uvicorn app.main:app --host 0.0.0.0 --port 8000`）。

---

## 7. 关键设计取舍

1. **「所有可能顺序」用子集 DP 精确判定而非枚举排列或启发式**：n≤12
   下 4096 个状态，结果是数学精确的，且同时产出合规反例与违规证明。
2. **双口径清单**：`basis=effective`（默认，日志+现行补证，对应质检员
   当前可定案清单）与 `basis=log`（严格日志）。题面「单凭日志能定案时
   返回空集」在两种口径下都成立；默认清单每条都带最小子集，日志直接
   定案的条目 `minimal_evidence=[]`、`conviction="log"`。
3. **换报采用整批替换现行补证语义**：与「整批换报、每单至多 6 条」
   及最小子集在 ≤6 条上精确枚举的边界一致；被拒绝的批次与历史已接受
   批次均保留在 `batch_history`，审计不丢证据。若后续业务改为累计
   补证，`analysis.py` 的生效关系来源与 `minimal_witness` 的枚举规模
   需要相应扩展（事件数仍 ≤12，可改为带剪枝的子集搜索）。
4. **导入即整月完整快照替换**：符合「按月导入完整的工单日志」；
   重复导入同月会重置该月工单及其换报（外键级联）。样例试跑脚本
   依赖这一幂等重置特性。
5. **SQLite + stdlib `sqlite3`**：零额外数据库服务、随 Compose 命名卷
   持久化、WAL 支持并发读；FastAPI 负责 HTTP/校验/文档。
6. **写操作 `BEGIN IMMEDIATE` 全局串行 + 拿锁后按工单号重读校验（本次
   修复核心）**：补证与月度重导不再可能互相穿插。补证事务拿写锁后才
   读取工单/事件，因此校验基准必然是拿锁时刻的最新日志；以工单号
   （而非缓存的行 id）为锚点，重导删除并重建工单（rowid 可能复用）也
   不会把批次挂到别的工单。代价是同一时刻只允许一个写事务，但两者都是
   毫秒级短事务、压测实测吞吐充足（30s 内 240 次整月重导 + 958 次补证），
   且读路径走快照完全不被阻塞。响应在提交前物化，保证回包自洽。

---

## 8. 未完成项与已知限制

- [ ] **未在本环境实际构建/启动 Docker 镜像**（沙箱无 Docker）；
  在有 Docker 的环境执行 `docker compose up --build` 即可，若基础镜像
  拉取或 PyPI 网络受限，需配置镜像源；依赖版本已按可安装版本锁定。
- [ ] 未做身份认证 / 权限与多租户；`submitted_by` 仅作记录字段，
  适用于内网质检系统或前置网关鉴权的部署形态。
- [ ] 导入格式目前为 JSON（与 API 请求体一致）；如车间日志原始件是
  CSV/Excel，可在 `app/ingest.py` 前加一个格式转换适配层，领域逻辑
  无需改动。
- [ ] 未接真实消息/审计外部系统；换报审计目前落 SQLite
  `supplement_batches(status/reason)` 与 `import_runs`。
- [ ] 容器默认 `AUTO_SEED=1` 仅写入公开样例；接入真实月份时建议置
  `AUTO_SEED=0` 并走导入 API（或挂载只读 `data/` 替换样例文件）。

---

## 9. 完工核对

- 改动均在 `/workspace` 工作树（当前分支 `main`，未提交；按约定
  未经明确要求不执行 git commit）。
- 已核对：所有 Python 模块编译通过；`pytest` **40 项全绿**（含 7 个
  交错并发回归，且已验证它们在修复前代码上如期失败）；真实 uvicorn 上
  `examples/requests.sh` 与新增 `examples/race_requests.sh` 均 exit 0；
  多线程交错压测连跑 3 轮 + 30s 长测全部 `[PASS]`，原同单换报并发冒烟
  仍 `[PASS]`；CLI 播种与容器入口本地模拟通过；Compose YAML 与 shell
  语法校验通过；仓库内无遗留 SQLite 运行库（`data/` 仅保留样例 JSON，
  `*.db` 已在 `.gitignore` / `.dockerignore` 中排除）。
- API 路径、请求/响应字段与错误码格式保持不变；SQLite 仍用原 Compose
  命名卷 `gsb-quality-db`（容器内 `/data/quality.db`），无表结构变更，
  旧卷可直接挂载使用。
