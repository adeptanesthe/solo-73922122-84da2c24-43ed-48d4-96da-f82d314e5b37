# /docs 演示指南：低位申购 → 结费 → 部分赎回

启动服务后打开 <http://localhost:8000/docs>（根路径 `/` 会 302 跳到 `/docs`）。
Swagger UI 中每个接口都带中文说明和预填示例，按下面顺序点 **Try it out → Execute** 即可。

> 单位约定：净值一律是**费前、每份、整数分**（`100 = 1.00 元/份`，`110 = 1.10 元/份`）；
> 费额/损益以**分**为单位，用精确分数 `{numerator, denominator}` 表示。

## 0. 启动

```bash
docker compose up --build        # 推荐；http://localhost:8000/docs
# 或本地：pip install -r requirements.txt && uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 1. 低位申购一批（初始高水位 = 申购净值）

`POST /api/subscriptions`，选择示例 **low_subscribe**：

```json
{ "batch_id": "DEMO-B1", "shares": 100, "nav": 100 }
```

回执：`batch_id=DEMO-B1`，`initial_hwm=100`，`remaining_shares=100`。

## 2. 期末结费（净值高于水位，按差额 20% 计费并抬水位）

`POST /api/settlements`，示例 **settle_up**：

```json
{ "period": "DEMO-P1", "nav": 110 }
```

回执关键值：

- `total_fee = 200/1 分`（= 100 份 × (110−100) 分 × 20%）；
- `levels[0]`：`hwm_before=100, shares=100, diff=10, fee_per_share=2/1, fee=200/1`；
- `affected_water_levels=1`。

## 3. 幂等重报与改报退回

- 再发一次完全相同的 `{"period":"DEMO-P1","nav":110}`：返回**与第 2 步逐字相同的原回执**，
  响应头带 `X-Idempotent-Replay: true`。
- 改报 `{"period":"DEMO-P1","nav":112}`：HTTP **409**
  `error.code = period_value_conflict`，原账不变；`GET /api/periods` 中 P1 仍是 110/总费 200。

## 4. 部分赎回（回执给退出份额累计费与扣费损益）

`POST /api/redemptions`，示例 **partial_redeem**：

```json
{ "batch_id": "DEMO-B1", "shares": 40, "exit_nav": 115 }
```

回执关键值：

| 字段 | 值 | 含义 |
|---|---|---|
| `cumulative_fee` | `80/1` 分 | 40 份 × 每份费 2（P1 差额 10×20%） |
| `gross_pnl` | `600/1` 分 | 40 × (115−100) 费前损益 |
| `net_pnl` | `520/1` 分 | 600 − 80 扣费损益 |
| `remaining_shares` | 60 | 批次剩余 |
| `periods_scanned` | 1 | 线性重放的已结期数 |

## 5. 超余量整笔退回

```json
{ "batch_id": "DEMO-B1", "shares": 99999, "exit_nav": 115 }
```

→ HTTP **409** `insufficient_remaining_shares`，`details.remaining_shares=60`；
`GET /api/batches` 中余量仍是 60，没有任何账目变动。

## 6. 二期结费与清批（验证退出份额不再计费）

```json
POST /api/settlements   { "period": "DEMO-P2", "nav": 120 }
```

P1 后水位已抬到 110，且第 4 步已退出 40 份，故本期只对剩余 60 份计费：
`total_fee = 60 × (120−110) × 20% = 120 分`。

```json
POST /api/redemptions   { "batch_id": "DEMO-B1", "shares": 60, "exit_nav": 125 }
```

线性重放两期（每份费 2 + 2 = 4）：`cumulative_fee=240`，`gross_pnl=1500`，
`net_pnl=1260`，`remaining_shares=0`。

## 7. 精确分数与同水位聚合（可选延伸）

```json
POST /api/subscriptions { "batch_id": "F-G1", "shares": 3, "nav": 100 }
POST /api/subscriptions { "batch_id": "F-G2", "shares": 7, "nav": 100 }
POST /api/settlements   { "period": "F-P1", "nav": 101 }
```

两个批次同水位 100，结费只产生**一个水位账户明细**（`shares=10`）：
每份费 `1/5` 分、本期总费 `2/1` 分；赎回 F-G1 的 3 份时累计费为精确的 `3/5` 分，
扣费损益 `12/5` 分。

## 8. 扣费前后对比与勾稽

`GET /api/summary`（单快照线性扫账：一次响应取自同一份已提交账面，
查账期间申购/结费/赎回照常入账；扫账行数随 批数+已结期数+赎回笔数 线性增长）：

- `realized_comparison`：费前损益 / 已赎回份额累计费 / 扣费后损益；
- `fee_ledger`：结费计费总额 = 已赎回归属费 + 剩余份额应计费，
  `reconciled=true`、`reconciliation_diff=0/1`；
- `water_levels`：当前各水位聚合份额；
- `batches`：每批当前水位与每份累计费（以申购净值为初始高水位，
  只用申购后已结期推算；清仓批同口径显示）。

> 命令行等价动线见 `scripts/demo.sh`（带时间戳 ID，可反复运行），
> 一次完整实测输出存档在 `DEMO_OUTPUT.txt`。
