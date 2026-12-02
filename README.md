# 分批申赎 · 高水位业绩费回测台账（FastAPI + SQLite + Docker Compose）

回测**同一量化策略**上的分批申购 / 赎回，按高水位规则计提 20% 业绩费，
并给出扣费前后的损益对比。FastAPI 接单、SQLite 留账，Docker Compose 一键启动，
在 `/docs` 中可直接演示「低位申购 → 期末结费 → 部分赎回」全流程。

---

## 1. 业务语义（与题目逐条对齐）

| 规则 | 实现 |
|---|---|
| 每批录正整数份额 + 申购净值 | `POST /api/subscriptions`，Pydantic 校验 `shares≥1`、`nav≥1` 的整数；批次号可传或自动生成 `B-000001` |
| 以申购净值为初始高水位 | `batches.hwm = sub_nav`，同时写入水位聚合账 `water_levels[sub_nav] += shares` |
| 净值均用费前每份整数分 | 所有 `nav` 字段为整数「分/份」（100 = 1.00 元/份），接口与文档明确单位；不接受小数净值 |
| 费额用精确分数 | 全程 `fractions.Fraction`；SQLite 存分子/分母；回执给 `{numerator, denominator}` + 文本 + 精确十进制 + 元换算 |
| 申赎和结费按入账顺序生效 | 全局 `events.seq` 自增；所有生效判定按 `seq` 比较，写事务 `BEGIN IMMEDIATE` + 进程写锁串行化 |
| 期末录期号和净值，超水位按差额 20% 对剩余份额计费并抬高水位 | `POST /api/settlements`：`fee_per_share = (nav-hwm)/5`，`fee = shares×diff/5`，随后水位抬到 `nav` |
| 回执给本期总费 | 结费回执 `total_fee`（精确分数）+ 每个水位的明细 |
| 同期同值重报取原回执 | `periods.receipt_json` 保存首次回执；重放返回**逐字相同**的 JSON，响应头 `X-Idempotent-Replay: true` |
| 改报退回、原账照旧 | 同期异值 → `409 period_value_conflict`，事务回滚，不写任何事件/账目 |
| 按批赎回填份额和退出净值，超余量整笔退回 | `POST /api/redemptions`；`shares > remaining` → `409 insufficient_remaining_shares`，不写事件、不改账 |
| 回执给退出份额累计费和扣费损益 | 累计费 = 赎回份额 × 该批经历的各期每份费之和；`net_pnl = shares×(exit_nav-sub_nav) − cumulative_fee` |
| 退出份额此后不再计费 | 赎回立即扣减批次余量与水位聚合份额；赎回扫描期号区间为 `sub_seq < period.seq < redeem_seq` |
| 结费读写账目数与同水位批数无关 | 见 §3 的水位聚合账设计与 SQL trace 实证 |
| 出赎回回执计算量随已结期数次线性增长 | 赎回时按 `seq` 顺序线性重放该批已结期（O(P)），回执带 `periods_scanned`；150 期实测约 21 ms |

## 2. 快速开始

### Docker Compose（题目指定方式）

```bash
docker compose up --build        # 首次构建并启动
# 浏览器打开 http://localhost:8000/docs
docker compose logs -f           # 看日志
docker compose down              # 停止（命名卷 batch-fee-ledger-data 保留账本）
```

- 容器内服务监听 `0.0.0.0:8000`，宿主映射 `8000:8000`；
- SQLite 账本落在命名卷 `/data/ledger.db`（环境变量 `LEDGER_DB` 可改路径）；
- 内置 `HEALTHCHECK` 与 Compose healthcheck，`GET /healthz` 检查数据库连通性；
- 根路径 `/` 302 跳转到 `/docs`。

### 本地直接运行（无 Docker 时的等价验证方式）

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
# 或带独立测试账本：LEDGER_DB=/tmp/ledger.db uvicorn app.main:app --port 8000
```

### 演示

- 手动：按 [`DEMO.md`](DEMO.md) 在 `/docs` 点选示例执行；
- 脚本：`bash scripts/demo.sh`（可用 `BASE`、`TAG` 环境变量；带时间戳 ID，可反复运行）。
  本次实测完整输出存档于 [`DEMO_OUTPUT.txt`](DEMO_OUTPUT.txt)。

## 3. 数据模型与两条复杂度约束的落实

### 表（`app/db.py`）

- `events(seq PK AUTOINCREMENT, kind, ref, payload_json)`：全局入账顺序；
- `batches(batch_id PK, sub_nav, initial_shares, remaining_shares, hwm, sub_seq)`：批次账；
- `water_levels(hwm PK, shares)`：**同水位聚合账**——一行 = 一个当前高水位值，
  `shares` = 处于该水位的所有批次剩余份额之和；
- `periods(period_no PK, nav, seq UNIQUE, total_fee_num/den, receipt_json)`：期账与原回执；
- `period_levels(period_no, seq, hwm_before, nav, diff, shares_at_level,
  fee_per_share_*, fee_*)`：每期每水位的精确费明细；
- `redemptions(redemption_id PK, batch_id, seq, shares, exit_nav, ...,
  cum_fee_*, gross_pnl_*, net_pnl_*, periods_scanned, receipt_json)`：赎回回执留账。

### 结费：水位账 O(不同水位数)，与同水位批数无关

结费事务只：

1. 一次 `SELECT hwm, shares FROM water_levels`（读取全部**不同水位**账户）；
2. 对每个被跨越的旧水位执行一条 `DELETE`；
3. 一条 `INSERT ... ON CONFLICT DO UPDATE` 把所有被跨越水位的份额合并抬升到本期 `nav`
   （`excluded` 只带迁入份额，已存在的目标行靠 `ON CONFLICT` 累加，不重复计数）；
4. 一条集合式 `UPDATE batches SET hwm=nav WHERE hwm<nav` 同步批次水位（语句数与批数无关）；
5. 写 `periods` 主表与 `period_levels` 明细。

因此结费读写的「账目」是水位账户，数量只取决于不同高水位值的个数；
同一水位下挂 1 个批还是 50 个批，水位账的 SQL 操作模板完全相同
（自测用 `set_trace_callback` 对 k=1 与 k=50 做了计数与语句序列比对，均为
`SELECT×1 / DELETE×1 / INSERT-UPSERT×1`，见 `SELFTEST_OUTPUT.txt` 第 [1] 节）。

> 开发中随机差分曾抓到一个真实缺陷：当本期净值恰好等于一个**已存在**的水位账户时，
> 旧 UPSERT 把目标行既有份额又放进 `excluded` 导致重复累计、后续期多计费。
> 已修复并加入确定性回归 `collision_regression`（COL-A/COL-B/COL-P1..P3）。

### 赎回：O(已结期数) 线性重放

赎回回执不依赖任何缓存的批次累计费，而是按 `seq` 顺序扫描
`sub_seq < period.seq < redeem_seq` 的已结期，用批次初始水位 `sub_nav` 逐期推演：
`nav > hwm` 时累加 `Fraction(nav-hwm, 5)` 并抬 `hwm`。
退出份额累计费 = `redeemed_shares × Σ 每份费`。
计算量与已结期数 P 成线性；回执返回 `periods_scanned`（扫描期数）与
`fee_period_count`（实际触发费的期数）及逐期分摊明细。
150 期单调抬升场景下，赎回 HTTP+重放耗时约 **21 ms**，且数值精确
（每期差额 1 分 → 每份每期 1/5 分 → 150 期每份累计 30 分）。

### 费账勾稽（`GET /api/summary`）

恒等式（精确分数，差额必须为 0）：

```
各期结费总额 = Σ 每笔赎回回执的退出份额累计费 + Σ 仍持有批次的剩余份额 × 当前每份累计费
```

随机差分与全部脚本场景结束后 `fee_ledger.reconciled=true`、`reconciliation_diff=0`。

## 4. HTTP 接口一览

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 302 → `/docs` |
| GET | `/healthz` | 健康检查 + SQLite `SELECT 1` |
| POST | `/api/subscriptions` | 申购接单（批次号可选） |
| POST | `/api/settlements` | 期末结费 / 同期重放 / 改报 409 |
| POST | `/api/redemptions` | 按批赎回（超余量 409 整笔退回） |
| GET | `/api/batches` | 批次台账（余量、当前水位、每份累计费、已实现费/损益） |
| GET | `/api/periods` | 各期原回执列表 |
| GET | `/api/redemptions` | 赎回回执列表 |
| GET | `/api/events?limit=` | 全局入账事件流（seq 顺序） |
| GET | `/api/summary` | 扣费前后损益对比 + 费账勾稽 + 水位账 + 最近净值盯市 |

错误响应统一为 `{"error":{"code","message","details"}}`：
`404 batch_not_found`、`409 batch_exists / period_value_conflict /
insufficient_remaining_shares`、`422` 参数校验。

## 5. 实测结果（交付前已实际执行）

| 验证 | 命令 | 结果 |
|---|---|---|
| 端到端自测（真实 uvicorn + SQLite + HTTP） | `python3 scripts/selftest.py` | **808 项断言全部通过，退出码 0**；输出存档 `SELFTEST_OUTPUT.txt` |
| pytest 回归集（TestClient） | `python3 -m pytest tests/ -q` | **5 passed** |
| 多种子随机差分（朴素逐批参考模型对照） | `/tmp/stress_run.py` 种子 1/42/777，各 400 事件 | **3 轮均 `STRESS_FAILURES 0`**，每期总费、每笔赎回费/损益/扫描期数、命名空间汇总、全局勾稽全部一致 |
| 演示动线脚本（对运行中的 :8000 服务） | `BASE=http://127.0.0.1:8000 TAG=FINAL bash scripts/demo.sh` | **退出码 0**；输出 `DEMO_OUTPUT.txt` |
| Compose 清单校验 | PyYAML 解析 `docker-compose.yml` | YAML 合法，服务 `ledger-api` + 命名卷 `ledger-data` |
| /docs 与 OpenAPI | `curl /docs`、`/openapi.json` | 均 200，核心路径齐全，示例已预填 |

演示动线实测数值（`DEMO_OUTPUT.txt`）：

- `DEMO-FINAL-B1`：100 份 @100 分；`DEMO-FINAL-B2`：50 份 @100 分；
- P1 `nav=110`：水位 100 聚合 150 份 → **本期总费 300 分**；同值重放返回同一回执（响应头 `true`）；改报 112 → **409**；
- B1 部分赎回 40 份 @115：**累计费 80、费前损益 600、扣费损益 520 分**，余量 60；
  超量赎回 99999 → **409** 且详情余量 60、账目不变；
- P2 `nav=120`：仅余 110 水位聚合 110 份（B1 60 + B2 50）→ **总费 220 分**；
- B1 赎回剩余 60 份 @125：重放两期 → **累计费 240、费前 1500、扣费损益 1260**，余量 0；
- 精确分数批 3 份 @100，P3 `nav=101`：**总费 3/5 分**；赎回回执累计费 `3/5`、扣费损益 `12/5`；
- `GET /api/summary`：`reconciled=true`、`reconciliation_diff=0`。

自测覆盖还包括：入账顺序（结费前赎回的份额不计费、晚于某期入账的批次不受该期影响）、
整数/字符串期号归一化与跨类型重放、未知批次 404、非法份额/净值 422、
根路径跳转、150 期线性扫描性能与数值。

## 6. 交付文件清单（本次新增，git 基线为空提交）

```
app/
  __init__.py        包说明与版本
  config.py          环境配置、单位与费率常量（LEDGER_DB 等）
  units.py           Fraction 序列化（分数对象/文本/十进制/元）
  errors.py          LedgerError 业务退回异常
  db.py              SQLite schema、连接、写事务与进程写锁
  schemas.py         Pydantic 请求/回执模型与 OpenAPI 示例
  ledger.py          申购/结费/赎回/查询/汇总核心记账（约 600 行）
  main.py            FastAPI 路由、异常处理、 lifespan 建表、/docs 文案
tests/test_ledger.py pytest 回归（5 用例）
scripts/selftest.py  808 项端到端+差分+结构+性能自测
scripts/demo.sh      /docs 同动线命令行演示
Dockerfile           python:3.12-slim + uvicorn + HEALTHCHECK
docker-compose.yml   单服务 + 8000 端口 + 命名卷 + healthcheck
requirements.txt      运行依赖（fastapi/uvicorn/pydantic）
requirements-dev.txt  pytest/httpx
.dockerignore .gitignore conftest.py
DEMO.md              /docs 分步演示与预期数值
DEMO_OUTPUT.txt      演示脚本实测输出（证据）
SELFTEST_OUTPUT.txt  808 项自测完整输出（证据）
```

## 7. 余项与限制（如实说明）

1. **本沙箱没有 Docker  CLI / 守护进程**（`which docker` 无结果、无 `/var/run/docker.sock`、
   无 podman/nerdctl），因此**未能在本机实际执行 `docker compose up --build`**。
   已完成的等价验证：用与 Dockerfile `CMD` 相同的 `uvicorn app.main:app` 启动服务并通过
   HTTP 全量自测与演示；`docker-compose.yml` 通过 YAML 解析；Dockerfile 为标准
   python:3.12-slim 流程，依赖版本在本地（Python 3.11 + fastapi 0.165 / pydantic 2.14 /
   uvicorn 0.55）已实测通过。在带 Docker 的环境执行 `docker compose up --build` 即可复现。
2. 服务按**单 worker** 部署；写路径有进程锁 + SQLite `BEGIN IMMEDIATE`/WAL/`busy_timeout`
   保证串行与一致性。若要多 worker 水平扩展，需把进程锁去掉并依赖 SQLite 写锁
   （或换 Postgres），当前回测台账场景单 worker 足够。
3. 单位采用题目明确的「费前每份整数分」；若上游净值实际是元的小数，需要先在录入层
   换算为整数分（当前接口拒绝小数净值）。费额是台账口径的**应计业绩费**（精确分数分），
   不模拟真实资金划转、税费或管理费；`/api/summary` 的盯市损益以最近一期净值标记。
4. 未加鉴权与多租户；这是本地回测/演示台账。生产化时应加认证、审计与备份。
5. 自测中的随机差分参考模型是独立的朴素逐批实现，与水位聚合实现互为对照；
   它验证了数值等价性，但不替代真实行情数据下的策略回测——本系统提供的是
   「分批申赎 + 高水位结费 + 扣费损益」的记账与回执能力，策略净值序列由期号录入驱动。
