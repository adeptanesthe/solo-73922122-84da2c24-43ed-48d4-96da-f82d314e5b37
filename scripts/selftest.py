#!/usr/bin/env python3
"""端到端自测：启动真实 uvicorn + SQLite，通过 HTTP 验证全部记账语义。

覆盖：
1. /healthz、/docs、/openapi.json 可达；
2. 题目指定的演示动线：低位申购 → 结费 → 同期同值重放取原回执 → 改报 409
   → 部分赎回回执（累计费/扣费损益）→ 超余量整笔退回 → 二期结费 → 清批；
3. 精确分数（3 份 × 1 分差额 × 20% = 3/5 分）与同水位聚合（N 批同水位
   结费的水位账语句数与 N 无关，用 SQL trace 计数验证）；
4. 入账顺序：赎回早于结费的份额不计费；申购晚于某期的批次不受该期影响；
5. 随机事件流差分测试（对照朴素参考模型）+ 全局费账勾稽差额为 0；
6. 赎回回执扫描期数随已结期数线性增长（150 期）且数值正确。

用法：
    python3 scripts/selftest.py
退出码 0 表示全部通过。
"""

from __future__ import annotations

import json
import os
import random
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from fractions import Fraction
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

E2E_DIR = Path(tempfile.mkdtemp(prefix="fee-ledger-e2e-"))
E2E_DB = E2E_DIR / "e2e.db"
os.environ["LEDGER_DB"] = str(E2E_DB)

# 延迟导入：确保 LEDGER_DB 在 app.config 读取前设置。
import uvicorn  # noqa: E402
from app.main import app  # noqa: E402

HOST = "127.0.0.1"
PORT = 18080
BASE = f"http://{HOST}:{PORT}"

FAILURES: list[str] = []
CHECKS = 0


def check(cond: bool, name: str, detail: str = "") -> None:
    global CHECKS
    CHECKS += 1
    if cond:
        print(f"  PASS  {name}")
    else:
        print(f"  FAIL  {name} {detail}")
        FAILURES.append(f"{name} {detail}")


def F(obj: dict) -> Fraction:
    return Fraction(int(obj["numerator"]), int(obj["denominator"]))


class Client:
    def call(self, method: str, path: str, body=None):
        data = None
        headers = {}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8")
                try:
                    payload = json.loads(raw) if raw else None
                except json.JSONDecodeError:
                    payload = raw  # 非 JSON（如 /docs HTML）原样返回
                return resp.status, payload, resp.headers
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8")
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = raw
            return e.code, payload, e.headers

    def post(self, path, body):
        return self.call("POST", path, body)

    def get(self, path):
        return self.call("GET", path)


# --------------------------------------------------------------------------- #
# 结构化检查：水位账读写语句数与同水位批数无关
# --------------------------------------------------------------------------- #

def structural_checks() -> None:
    print("\n[1] 水位聚合账结构检查（SQL trace 计数）")
    import app.config as cfg
    import app.db as dbmod
    import app.ledger as led

    original_db = os.environ["LEDGER_DB"]
    settle_counts: dict[int, dict[str, int]] = {}
    settle_sqls: dict[int, list[str]] = {}
    settle_fees: dict[int, Fraction] = {}

    for k in (1, 50):
        # 每个 k 使用独立库，避免上一组的水位残留影响读取账户数。
        struct_db = Path(tempfile.mkdtemp(prefix=f"fee-struct-k{k}-")) / "struct.db"
        cfg.DB_PATH = str(struct_db)
        dbmod.init_db()

        # 准备：k 个批次，每批 10 份，同以 100 分申购 → 同一水位 100。
        conn = dbmod.connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            for i in range(k):
                led.subscribe(conn, f"ST{k}-B{i:02d}", 10, 100)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

        # 只对结费事务做 trace；按语句头提取「水位账操作模板」，
        # 忽略绑定值（trace 回调给出的 SQL 会展开参数）。
        counts: dict[str, int] = {}
        sqls: list[str] = []
        import re as _re

        def water_signature(sql: str):
            m = _re.match(
                r"\s*(select|delete|insert|update)\b.*?\b(?:into|from)\s+([a-z_]+)",
                sql.lower(),
                _re.S,
            )
            if not m or m.group(2) != "water_levels":
                return None
            op = m.group(1)
            if op == "insert" and "on conflict" in sql.lower():
                return "INSERT water_levels + ON CONFLICT 合并抬升"
            return f"{op.upper()} water_levels"

        def trace(sql: str, _counts=counts, _sqls=sqls) -> None:
            sig = water_signature(sql)
            if sig:
                _counts[sig] = _counts.get(sig, 0) + 1
                _sqls.append(sig)

        conn = dbmod.connect()
        conn.set_trace_callback(trace)
        conn.execute("BEGIN IMMEDIATE")
        try:
            receipt, replayed = led.settle(conn, f"ST{k}-P1", 101)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

        settle_counts[k] = counts
        settle_sqls[k] = sqls
        settle_fees[k] = F(receipt["total_fee"])
        check(replayed is False, f"k={k} 结费首次执行")
        check(receipt["affected_water_levels"] == 1, f"k={k} 只跨越 1 个水位账户")
        check(receipt["water_accounts_read"] == 1, f"k={k} 只读 1 个水位账户")
        check(settle_fees[k] == Fraction(2 * k, 1), f"k={k} 总费=2k 分",
              f"got {settle_fees[k]}")

    check(settle_counts[1] == settle_counts[50],
          "结费对水位账的操作模板计数 k=1 与 k=50 完全相同",
          f"k1={settle_counts[1]} k50={settle_counts[50]}")
    check(settle_sqls[1] == settle_sqls[50],
          "结费对水位账执行的语句序列 k=1 与 k=50 完全一致（与同水位批数无关）")
    print(f"        trace k=1  : {settle_counts[1]}")
    for s in settle_sqls[1]:
        print(f"          - {s}")
    print(f"        trace k=50 : {settle_counts[50]}")

    # 精确分数：3 份 × 差额 1 分 × 20% = 3/5 分（独立库）。
    frac_db = Path(tempfile.mkdtemp(prefix="fee-struct-frac-")) / "frac.db"
    cfg.DB_PATH = str(frac_db)
    dbmod.init_db()
    conn = dbmod.connect()
    conn.execute("BEGIN IMMEDIATE")
    try:
        led.subscribe(conn, "FRAC-B1", 3, 100)
        receipt, _ = led.settle(conn, "FRAC-P1", 101)
        conn.execute("COMMIT")
    finally:
        conn.close()
    check(F(receipt["total_fee"]) == Fraction(3, 5), "精确分数 3 份×1 分×20% = 3/5 分",
          f"got {receipt['total_fee']}")

    # 还原 e2e 数据库路径，供 HTTP 服务使用。
    cfg.DB_PATH = original_db


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #

def start_server() -> uvicorn.Server:
    cfg_uv = uvicorn.Config(app, host=HOST, port=PORT, log_level="error", lifespan="on")
    server = uvicorn.Server(cfg_uv)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(300):
        if server.started:
            break
        time.sleep(0.05)
    if not server.started:
        raise RuntimeError("uvicorn 未能在测试端口启动")
    return server


def headline_scenario(c: Client) -> None:
    print("\n[2] 题目演示动线：低位申购 → 结费 → 重报/改报 → 部分赎回")
    s, r, _ = c.get("/healthz")
    check(s == 200 and r["status"] == "ok", "GET /healthz 200")

    s, raw, _ = c.call("GET", "/docs")
    check(s == 200 and isinstance(raw, str) and "swagger" in raw.lower(), "/docs 是 Swagger UI")

    s, spec, _ = c.get("/openapi.json")
    paths = set(spec.get("paths", {})) if isinstance(spec, dict) else set()
    check({"/api/subscriptions", "/api/settlements", "/api/redemptions", "/api/summary"} <= paths,
          "OpenAPI 包含全部核心路径")

    s, sub, _ = c.post("/api/subscriptions",
                       {"batch_id": "DEMO-B1", "shares": 100, "nav": 100})
    check(s == 200 and sub["initial_hwm"] == 100 and sub["remaining_shares"] == 100,
          "低位申购 100 份 @100 分，初始高水位=100", f"status={s} body={sub}")

    s, settle1, _ = c.post("/api/settlements", {"period": "DEMO-P1", "nav": 110})
    check(s == 200, "结费 DEMO-P1 nav=110 成功", f"status={s} body={settle1}")
    check(F(settle1["total_fee"]) == Fraction(200, 1), "本期总费 = 100×(110-100)×20% = 200 分",
          f"got {settle1.get('total_fee')}")
    lv = settle1["levels"][0]
    check(lv["shares"] == 100 and lv["diff"] == 10
          and F(lv["fee_per_share"]) == Fraction(2, 1)
          and F(lv["fee"]) == Fraction(200, 1)
          and settle1["affected_water_levels"] == 1,
          "水位明细：1 个水位账户、差额 10、每份费 2、总额 200")

    s, replay, headers = c.post("/api/settlements", {"period": "DEMO-P1", "nav": 110})
    check(s == 200 and replay == settle1, "同期同值重报返回与首次完全相同的原回执")
    check(headers.get("X-Idempotent-Replay") == "true", "重报响应头 X-Idempotent-Replay=true")

    s, conflict, _ = c.post("/api/settlements", {"period": "DEMO-P1", "nav": 112})
    check(s == 409 and conflict["error"]["code"] == "period_value_conflict",
          "同期改报 nav=112 → 409 period_value_conflict", f"status={s} body={conflict}")

    s, periods, _ = c.get("/api/periods")
    p1 = next(p for p in periods["periods"] if p["period"] == "DEMO-P1")
    check(p1["nav"] == 110 and F(p1["total_fee"]) == Fraction(200, 1),
          "改报被退后原账照旧（P1 仍为 nav=110/总费 200）")

    s, red, _ = c.post("/api/redemptions",
                      {"batch_id": "DEMO-B1", "shares": 40, "exit_nav": 115})
    check(s == 200, "部分赎回 40 份 @115 成功", f"status={s} body={red}")
    check(F(red["cumulative_fee"]) == Fraction(80, 1), "退出份额累计费 = 40×2 = 80 分",
          f"got {red.get('cumulative_fee')}")
    check(F(red["gross_pnl"]) == Fraction(600, 1), "费前损益 = 40×(115-100) = 600 分",
          f"got {red.get('gross_pnl')}")
    check(F(red["net_pnl"]) == Fraction(520, 1), "扣费损益 = 600-80 = 520 分",
          f"got {red.get('net_pnl')}")
    check(red["remaining_shares"] == 60 and red["periods_scanned"] == 1
          and red["fee_period_count"] == 1,
          "回执余量 60、扫描 1 期、1 期触发费")
    check(F(red["fee_breakdown"][0]["fee_for_redeemed_shares"]) == Fraction(80, 1),
          "逐期费分摊明细 = 80 分")

    s, over, _ = c.post("/api/redemptions",
                       {"batch_id": "DEMO-B1", "shares": 99999, "exit_nav": 115})
    check(s == 409 and over["error"]["code"] == "insufficient_remaining_shares",
          "赎回 99999 超余量 → 409 整笔退回", f"status={s} body={over}")
    check(over["error"]["details"]["remaining_shares"] == 60, "退回详情给出余量 60")

    s, batches, _ = c.get("/api/batches")
    b1 = next(b for b in batches["batches"] if b["batch_id"] == "DEMO-B1")
    check(b1["remaining_shares"] == 60, "超量退回后批次余量仍为 60")

    s, settle2, _ = c.post("/api/settlements", {"period": "DEMO-P2", "nav": 120})
    check(s == 200 and F(settle2["total_fee"]) == Fraction(120, 1),
          "二期 nav=120：仅对剩余 60 份、自水位 110 的差额 10 计费 = 120 分",
          f"status={s} body={settle2.get('total_fee')}")

    s, red2, _ = c.post("/api/redemptions",
                       {"batch_id": "DEMO-B1", "shares": 60, "exit_nav": 125})
    check(s == 200, "赎回剩余 60 份 @125 成功")
    check(F(red2["cumulative_fee"]) == Fraction(240, 1),
          "第二批退出累计费 = 60×(2+2) = 240 分（两期线性重放）",
          f"got {red2.get('cumulative_fee')}")
    check(F(red2["net_pnl"]) == Fraction(1260, 1),
          "扣费损益 = 60×(125-100)-240 = 1260 分", f"got {red2.get('net_pnl')}")
    check(red2["remaining_shares"] == 0 and red2["periods_scanned"] == 2,
          "清批余量 0、扫描期数 2")

    s, summary, _ = c.get("/api/summary")
    fl = summary["fee_ledger"]
    check(fl["reconciled"] is True and F(fl["reconciliation_diff"]) == 0,
          "费账勾稽：结费总额 = 已赎回归属费 + 剩余份额应计费，差额 0",
          f"reconciled={fl['reconciled']} diff={fl['reconciliation_diff']}")
    check(F(fl["settlement_fees_charged_total"]) == Fraction(320, 1)
          and F(fl["fees_attributed_to_redeemed"]) == Fraction(320, 1),
          "演示动线费额合计 320 分且全部归属退出份额")


def fraction_and_ordering(c: Client) -> None:
    print("\n[3] 精确分数 / 同水位多批 / 入账顺序")
    # 同水位两批：3 + 7 = 10 份 @100，一期 nav=101。
    c.post("/api/subscriptions", {"batch_id": "FR-G1", "shares": 3, "nav": 100})
    c.post("/api/subscriptions", {"batch_id": "FR-G2", "shares": 7, "nav": 100})
    s, st, _ = c.post("/api/settlements", {"period": "FR-P1", "nav": 101})
    check(s == 200 and F(st["total_fee"]) == Fraction(2, 1)
          and st["levels"][0]["shares"] == 10
          and F(st["levels"][0]["fee_per_share"]) == Fraction(1, 5),
          "同水位 3+7 聚合为 1 个账户 10 份；每份费 1/5、总费 2 分",
          f"body={st}")

    s, r1, _ = c.post("/api/redemptions", {"batch_id": "FR-G1", "shares": 3, "exit_nav": 101})
    check(s == 200 and F(r1["cumulative_fee"]) == Fraction(3, 5)
          and F(r1["gross_pnl"]) == Fraction(3, 1)
          and F(r1["net_pnl"]) == Fraction(12, 5),
          "3 份赎回：累计费 3/5、费前 3、扣费损益 12/5", f"body={r1}")
    s, r2, _ = c.post("/api/redemptions", {"batch_id": "FR-G2", "shares": 7, "exit_nav": 101})
    check(F(r2["cumulative_fee"]) == Fraction(7, 5) and F(r2["net_pnl"]) == Fraction(28, 5),
          "7 份赎回：累计费 7/5、扣费损益 28/5")

    # 顺序：先部分赎回 4 份，再结费 → 退出的 4 份不被计费。
    c.post("/api/subscriptions", {"batch_id": "ORD-C1", "shares": 10, "nav": 100})
    s, early, _ = c.post("/api/redemptions",
                        {"batch_id": "ORD-C1", "shares": 4, "exit_nav": 105})
    check(s == 200 and F(early["cumulative_fee"]) == 0 and F(early["net_pnl"]) == Fraction(20, 1)
          and early["periods_scanned"] == 0,
          "结费前赎回 4 份：累计费 0、损益 4×(105-100)=20、扫描 0 期", f"body={early}")

    s, st3, _ = c.post("/api/settlements", {"period": "ORD-P1", "nav": 110})
    check(F(st3["total_fee"]) == Fraction(12, 1)
          and st3["levels"][0]["shares"] == 6,
          "随后结费只对剩余 6 份计费：6×10/5 = 12", f"body={st3}")

    s, late, _ = c.post("/api/redemptions",
                       {"batch_id": "ORD-C1", "shares": 6, "exit_nav": 110})
    check(F(late["cumulative_fee"]) == Fraction(12, 1) and F(late["net_pnl"]) == Fraction(48, 1),
          "剩余 6 份赎回：累计费 12、扣费损益 6×(110-100)-12=48")

    # 晚于某期入账的批次不受该期影响。
    c.post("/api/subscriptions", {"batch_id": "ORD-C2", "shares": 2, "nav": 100})
    s, st4, _ = c.post("/api/settlements", {"period": "ORD-P2", "nav": 115})
    check(F(st4["total_fee"]) == Fraction(6, 1)
          and st4["levels"][0]["hwm_before"] == 100
          and st4["levels"][0]["shares"] == 2,
          "ORD-C2 在 ORD-P1(nav110) 之后才入账 @100；ORD-P2 只对其按差额 15 计费 6 分",
          f"body={st4}")
    s, c2r, _ = c.post("/api/redemptions",
                       {"batch_id": "ORD-C2", "shares": 2, "exit_nav": 115})
    check(c2r["periods_scanned"] == 1 and F(c2r["cumulative_fee"]) == Fraction(6, 1),
          "ORD-C2 赎回只线性重放 ORD-P2 一期")

    # 未知批次 / 非法入参。
    s, nf, _ = c.post("/api/redemptions", {"batch_id": "NO-SUCH", "shares": 1, "exit_nav": 100})
    check(s == 404 and nf["error"]["code"] == "batch_not_found", "未知批次赎回 → 404")
    s, bad, _ = c.post("/api/subscriptions", {"batch_id": "BAD", "shares": 0, "nav": 100})
    check(s == 422, "份额 0 → 422 校验错误")
    s, bad2, _ = c.post("/api/subscriptions", {"batch_id": "BAD2", "shares": 1, "nav": 0})
    check(s == 422, "净值 0 → 422 校验错误")


# --------------------------------------------------------------------------- #
# 随机差分测试
# --------------------------------------------------------------------------- #

class RefBatch:
    def __init__(self, bid, shares, nav):
        self.bid = bid
        self.sub_nav = nav
        self.remaining = shares
        self.hwm = nav
        self.cum_fps = Fraction(0)
        self.sub_seq = 0
        self.raise_count = 0


class RefBook:
    """朴素逐批参考模型（与水位聚合实现应严格等价）。"""

    def __init__(self, prefix: str = "RND"):
        self.prefix = prefix
        self.seq = 0
        self.batches: dict[str, RefBatch] = {}
        self.period_nav: dict[str, int] = {}
        self.period_seq: list[int] = []
        self.charge_total = Fraction(0)
        self.fee_on_redeemed = Fraction(0)
        self.gross_realized = Fraction(0)
        self.net_realized = Fraction(0)
        self.redeem_fee_by_ns = Fraction(0)
        self.gross_by_ns = Fraction(0)
        self.net_by_ns = Fraction(0)
        self.charge_by_ns = Fraction(0)

    def subscribe(self, bid, shares, nav):
        if bid in self.batches:
            return "batch_exists"
        self.seq += 1
        b = RefBatch(bid, shares, nav)
        b.sub_seq = self.seq
        self.batches[bid] = b
        return "ok"

    def settle(self, period, nav):
        if period in self.period_nav:
            return ("replay" if self.period_nav[period] == nav else "conflict"), None
        self.seq += 1
        self.period_nav[period] = nav
        self.period_seq.append(self.seq)
        fee = Fraction(0)
        for b in self.batches.values():
            if nav > b.hwm:
                diff = nav - b.hwm
                fps = Fraction(diff, 5)
                b.cum_fps += fps
                b.raise_count += 1
                fee += b.remaining * fps
                b.hwm = nav
        self.charge_total += fee
        if period.startswith(f"{self.prefix}-P"):
            self.charge_by_ns += fee
        return "ok", fee

    def redeem(self, bid, r, e):
        b = self.batches.get(bid)
        if b is None:
            return "not_found", None
        if r > b.remaining:
            return "over", None
        self.seq += 1
        redeem_seq = self.seq
        scanned = sum(1 for ps in self.period_seq if b.sub_seq < ps < redeem_seq)
        fee = r * b.cum_fps
        gross = Fraction(r * (e - b.sub_nav))
        net = gross - fee
        b.remaining -= r
        self.fee_on_redeemed += fee
        self.gross_realized += gross
        self.net_realized += net
        if bid.startswith(f"{self.prefix}-"):
            self.redeem_fee_by_ns += fee
            self.gross_by_ns += gross
            self.net_by_ns += net
        return "ok", {"fee": fee, "gross": gross, "net": net,
                      "remaining": b.remaining, "scanned": scanned}


def random_differential(c: Client, seed: int = 20261201, ops: int = 260,
                        prefix: str = "RND") -> None:
    print(f"\n[4] 随机事件流差分测试（seed={seed}, ops={ops}, prefix={prefix}）")
    rnd = random.Random(seed)
    ref = RefBook(prefix=prefix)
    first_settle_receipt: dict[str, dict] = {}
    created_batches: list[str] = []
    created_periods: list[str] = []
    nav_choices = [90, 95, 100, 100, 105, 110, 120, 130]

    for i in range(ops):
        action = rnd.choices(
            ["subscribe", "settle", "redeem"], weights=[0.34, 0.30, 0.36], k=1
        )[0]

        if action == "subscribe":
            bid = f"{prefix}-B{i:04d}"
            shares = rnd.randint(1, 20)
            nav = rnd.choice(nav_choices)
            expect = ref.subscribe(bid, shares, nav)
            s, body, _ = c.post("/api/subscriptions",
                               {"batch_id": bid, "shares": shares, "nav": nav})
            if expect == "ok":
                check(s == 200 and body["batch_id"] == bid
                      and body["initial_hwm"] == nav, f"rnd#{i} subscribe {bid}")
                created_batches.append(bid)
            else:
                check(s == 409 and body["error"]["code"] == "batch_exists",
                      f"rnd#{i} duplicate batch {bid} → 409")
            # 偶尔重复申购已存在批次。
            if created_batches and rnd.random() < 0.15:
                old = rnd.choice(created_batches)
                s, body, _ = c.post("/api/subscriptions",
                                   {"batch_id": old, "shares": 1, "nav": 100})
                check(s == 409 and body["error"]["code"] == "batch_exists",
                      f"rnd#{i} re-subscribe existing {old} → 409")

        elif action == "settle":
            p = f"{prefix}-P{i:04d}"
            nav = rnd.choice(nav_choices)
            outcome, ref_fee = ref.settle(p, nav)
            if outcome == "ok":
                s, body, _ = c.post("/api/settlements", {"period": p, "nav": nav})
                check(s == 200, f"rnd#{i} settle {p} nav={nav}")
                first_settle_receipt[p] = body
                created_periods.append(p)
                api_fee = F(body["total_fee"])
                check(api_fee == ref_fee,
                      f"rnd#{i} {p} 本期总费与朴素参考模型一致 ref={ref_fee} api={api_fee}")
                check(F(body["total_fee"]) == sum((F(lv["fee"]) for lv in body["levels"]),
                                                  Fraction(0)),
                      f"rnd#{i} 回执总费 == 水位明细之和")
            elif outcome == "replay":
                # 驱动使用全新期号名，重放/改报由下方专门分支覆盖。
                pass

        # 专门制造同期重放与改报（每 ~12 步一次）。
        if i % 12 == 5 and created_periods:
            p = rnd.choice(created_periods)
            orig_nav = ref.period_nav[p]
            s, replay, hdr = c.post("/api/settlements", {"period": p, "nav": orig_nav})
            check(s == 200 and replay == first_settle_receipt[p]
                  and hdr.get("X-Idempotent-Replay") == "true",
                  f"rnd#{i} 同期同值重放 {p} 取原回执")
            bad_nav = orig_nav + rnd.choice([1, 2, 5])
            s, conf, _ = c.post("/api/settlements", {"period": p, "nav": bad_nav})
            check(s == 409 and conf["error"]["code"] == "period_value_conflict",
                  f"rnd#{i} 同期改报 {p} nav={bad_nav} → 409")

        if action == "redeem" and created_batches:
            bid = rnd.choice(created_batches)
            b = ref.batches[bid]
            # 上限 = 余量 + 6：既覆盖余量内的合法赎回，也稳定构造超量退回
            # （余量为 0 时 r 仍 ≥1，必然超量）。
            r = rnd.randint(1, b.remaining + 6)
            e = rnd.choice(nav_choices)
            outcome, expected = ref.redeem(bid, r, e)
            s, body, _ = c.post("/api/redemptions",
                               {"batch_id": bid, "shares": r, "exit_nav": e})
            if outcome == "over":
                check(s == 409 and body["error"]["code"] == "insufficient_remaining_shares",
                      f"rnd#{i} redeem {bid} r={r} > rem={b.remaining} → 409 整笔退回")
                # 余量必须未变。
                s, batches, _ = c.get("/api/batches")
                bb = next(x for x in batches["batches"] if x["batch_id"] == bid)
                check(bb["remaining_shares"] == b.remaining,
                      f"rnd#{i} 超量退回后 {bid} 余量不变 {b.remaining}")
            elif outcome == "not_found":
                check(s == 404, f"rnd#{i} redeem unknown → 404")
            else:
                check(s == 200, f"rnd#{i} redeem {bid} r={r} e={e} 成功", f"body={body}")
                check(F(body["cumulative_fee"]) == expected["fee"],
                      f"rnd#{i} {bid} 累计费 {expected['fee']} == API {body.get('cumulative_fee')}")
                check(F(body["gross_pnl"]) == expected["gross"],
                      f"rnd#{i} {bid} 费前损益 {expected['gross']}")
                check(F(body["net_pnl"]) == expected["net"],
                      f"rnd#{i} {bid} 扣费损益 {expected['net']}")
                check(body["remaining_shares"] == expected["remaining"],
                      f"rnd#{i} {bid} 余量 {expected['remaining']}")
                check(body["periods_scanned"] == expected["scanned"],
                      f"rnd#{i} {bid} 扫描期数 {expected['scanned']}")

    # 命名空间汇总核对（本前缀的赎回回执与期回执）。
    s, reds, _ = c.get("/api/redemptions")
    api_fee = sum((F(x["cumulative_fee"]) for x in reds["redemptions"]
                   if x["batch_id"].startswith(f"{prefix}-")), Fraction(0))
    api_gross = sum((F(x["gross_pnl"]) for x in reds["redemptions"]
                     if x["batch_id"].startswith(f"{prefix}-")), Fraction(0))
    api_net = sum((F(x["net_pnl"]) for x in reds["redemptions"]
                   if x["batch_id"].startswith(f"{prefix}-")), Fraction(0))
    check(api_fee == ref.redeem_fee_by_ns, "随机流 RND 累计费总额与参考模型一致",
          f"api={api_fee} ref={ref.redeem_fee_by_ns}")
    check(api_gross == ref.gross_by_ns, "随机流 RND 费前损益总额一致")
    check(api_net == ref.net_by_ns, "随机流 RND 扣费损益总额一致")

    s, periods, _ = c.get("/api/periods")
    api_charge = sum((F(p["total_fee"]) for p in periods["periods"]
                      if p["period"].startswith(f"{prefix}-P")), Fraction(0))
    check(api_charge == ref.charge_by_ns, "随机流 RND 结费总额与参考模型一致",
          f"api={api_charge} ref={ref.charge_by_ns}")

    s, summary, _ = c.get("/api/summary")
    fl = summary["fee_ledger"]
    check(fl["reconciled"] is True and F(fl["reconciliation_diff"]) == 0,
          "随机流结束后全局费账勾稽差额为 0", f"{fl}")


def collision_regression(c: Client) -> None:
    print("\n[4b] 回归：本期净值等于已存在水位账户时合并不重复计数")
    c.post("/api/subscriptions", {"batch_id": "COL-A", "shares": 10, "nav": 100})
    s, st, _ = c.post("/api/settlements", {"period": "COL-P1", "nav": 110})
    check(s == 200 and F(st["total_fee"]) == Fraction(20, 1),
          "COL-P1：10 份 @100 → 110，费 10×10/5 = 20")

    # 之后才入账的低位批次 @95，其水位 95 与既有水位 110 并存。
    c.post("/api/subscriptions", {"batch_id": "COL-B", "shares": 5, "nav": 95})
    s, st2, _ = c.post("/api/settlements", {"period": "COL-P2", "nav": 110})
    check(s == 200 and F(st2["total_fee"]) == Fraction(15, 1)
          and st2["affected_water_levels"] == 1,
          "COL-P2：仅低位水位 95 被跨越（5×15/5=15）；目标水位 110 当期不费")

    # 关键：合并进已存在的 110 账户后，聚合份额必须是 10+5=15，而不是 25。
    s, st3, _ = c.post("/api/settlements", {"period": "COL-P3", "nav": 111})
    check(s == 200 and F(st3["total_fee"]) == Fraction(3, 1),
          "COL-P3：合并水位 110 聚合 15 份 ×1 分 ×20% = 3 分（旧 bug 会算成 5）",
          f"body={st3.get('total_fee')}")

    s, summary, _ = c.get("/api/summary")
    wl = {w["hwm"]: w["shares"] for w in summary["water_levels"]}
    check(wl.get(111) == 15, "水位账最终 hwm=111 的聚合份额为 15", f"water={wl}")
    fl = summary["fee_ledger"]
    check(fl["reconciled"] is True and F(fl["reconciliation_diff"]) == 0,
          "COL 场景后全局费账勾稽仍为 0", f"diff={fl['reconciliation_diff']}")


def linearity_check(c: Client) -> None:
    print("\n[5] 赎回回执线性扫描检查（150 个已结期）")
    c.post("/api/subscriptions", {"batch_id": "PERF-B1", "shares": 1000, "nav": 100})
    first_p001 = None
    for i in range(1, 151):
        s, body, _ = c.post("/api/settlements",
                            {"period": f"PERF-P{i:03d}", "nav": 100 + i})
        if s != 200:
            check(False, f"PERF settle {i} 失败", str(body))
            return
        if i == 1:
            first_p001 = body
    t0 = time.perf_counter()
    s, red, _ = c.post("/api/redemptions",
                       {"batch_id": "PERF-B1", "shares": 1, "exit_nav": 260})
    elapsed = time.perf_counter() - t0
    check(s == 200, "150 期后赎回 1 份成功", str(red)[:300])
    check(red["periods_scanned"] == 150 and red["fee_period_count"] == 150,
          "回执扫描/触发期数均为 150（随已结期数线性）",
          f"scanned={red.get('periods_scanned')}")
    # 每期差额恒为 1 → 每份每期费 1/5；150 期累计每份 30 分；1 份 → 30 分。
    check(F(red["cumulative_fee"]) == Fraction(30, 1),
          "150 期单调抬升的累计费 = 150×(1/5) = 30 分/份", f"got {red.get('cumulative_fee')}")
    check(elapsed < 5.0, f"赎回回执耗时 {elapsed*1000:.1f}ms（线性扫描，远低于阈值）")
    print(f"        redemption HTTP+scan elapsed = {elapsed*1000:.1f} ms")

    # 重放一个早期期号仍取原回执（与循环中首次响应逐字一致）。
    s, replay, hdr = c.post("/api/settlements", {"period": "PERF-P001", "nav": 101})
    check(s == 200 and hdr.get("X-Idempotent-Replay") == "true"
          and replay == first_p001,
          "150 期后重放 PERF-P001 仍返回首次原回执")


# --------------------------------------------------------------------------- #
# /api/summary 快路径：晚申购口径、单快照读、线性读量
# --------------------------------------------------------------------------- #

class CountingConn:
    """包装 sqlite3.Connection：统计每次查询实际取回的行数与取数方式。

    本项目的汇总查询均为全表扫描（期表走 seq 索引排序、赎回全表、水位全表），
    因此「取回行数」即「SQLite 扫过的账目行数」（不计索引定位）。
    """

    def __init__(self, conn):
        self._conn = conn
        self.total = 0
        self.per_query: list[tuple[str, int, str]] = []  # (sql 摘要, 行数, 取数方式)

    def _add(self, sql: str, n: int, mode: str) -> None:
        self.total += n
        self.per_query.append((" ".join(sql.split())[:64], n, mode))

    def execute(self, sql, params=()):
        return _CountingCursor(self._conn.execute(sql, params), self, sql)


class _CountingCursor:
    def __init__(self, cur, counter: CountingConn, sql: str):
        self._cur = cur
        self._counter = counter
        self._sql = sql

    def fetchall(self):
        rows = self._cur.fetchall()
        self._counter._add(self._sql, len(rows), "fetchall")
        return rows

    def fetchone(self):
        row = self._cur.fetchone()
        self._counter._add(self._sql, 1 if row is not None else 0, "fetchone")
        return row

    def __iter__(self):
        n = 0
        for row in self._cur:
            n += 1
            yield row
        self._counter._add(self._sql, n, "stream")


def summary_fastpath_checks(c: Client) -> None:
    print("\n[6] /api/summary 快路径：晚申购口径、查账中途赎回、长账本读量")
    import app.config as cfg
    import app.db as dbmod
    import app.ledger as led

    original_db = os.environ["LEDGER_DB"]

    # ---- 6a 晚申购：每份累计费只用申购后已结期推算（HTTP 全链路） ----
    c.post("/api/subscriptions", {"batch_id": "LATE-E1", "shares": 10, "nav": 100})
    c.post("/api/settlements", {"period": "LATE-P1", "nav": 130})
    c.post("/api/settlements", {"period": "LATE-P2", "nav": 125})  # 未超水位，零费期
    c.post("/api/subscriptions", {"batch_id": "LATE-B2", "shares": 7, "nav": 120})  # 晚申购
    c.post("/api/settlements", {"period": "LATE-P3", "nav": 140})
    c.post("/api/settlements", {"period": "LATE-P4", "nav": 135})  # 零费期

    s, summ, _ = c.get("/api/summary")
    check(s == 200, "GET /api/summary 200")
    b2 = next(b for b in summ["batches"] if b["batch_id"] == "LATE-B2")
    check(F(b2["cumulative_fee_per_share"]) == Fraction(4, 1) and b2["hwm"] == 140,
          "晚申购 LATE-B2：每份累计费=(140-120)/5=4，申购前的 P1/P2 不计",
          f"got {b2['cumulative_fee_per_share']} hwm={b2['hwm']}")
    b1 = next(b for b in summ["batches"] if b["batch_id"] == "LATE-E1")
    check(F(b1["cumulative_fee_per_share"]) == Fraction(8, 1) and b1["hwm"] == 140,
          "早申购 LATE-E1：每份累计费=(140-100)/5=8（水位只升不降的伸缩和）")

    # 清仓批：全部赎回后仍按同口径显示每份累计费（含精确分数）
    c.post("/api/subscriptions", {"batch_id": "LATE-B3", "shares": 4, "nav": 139})
    c.post("/api/settlements", {"period": "LATE-P5", "nav": 150})
    s, red_b3, _ = c.post("/api/redemptions",
                          {"batch_id": "LATE-B3", "shares": 4, "exit_nav": 155})
    check(s == 200 and red_b3["remaining_shares"] == 0
          and F(red_b3["cumulative_fee"]) == Fraction(44, 5),
          "LATE-B3 清仓：回执累计费 4×11/5 = 44/5（精确分数）",
          f"got {red_b3.get('cumulative_fee')}")

    s, summ2, _ = c.get("/api/summary")
    b3 = next(b for b in summ2["batches"] if b["batch_id"] == "LATE-B3")
    check(b3["remaining_shares"] == 0
          and F(b3["cumulative_fee_per_share"]) == Fraction(11, 5) and b3["hwm"] == 150,
          "清仓批 LATE-B3 同口径显示：每份累计费=(150-139)/5=11/5、余量 0",
          f"got {b3['cumulative_fee_per_share']} hwm={b3['hwm']}")
    b2b = next(b for b in summ2["batches"] if b["batch_id"] == "LATE-B2")
    check(F(b2b["cumulative_fee_per_share"]) == Fraction(6, 1),
          "LATE-P5 后 LATE-B2 每份累计费=(150-120)/5=6（仍不含申购前的期）")
    fl = summ2["fee_ledger"]
    check(fl["reconciled"] is True and F(fl["reconciliation_diff"]) == 0,
          "晚申购+清仓批场景全局勾稽差额为 0", f"{fl}")

    # ---- 6b 查账中途赎回：同一读事务看到同一份已提交账面，写不被阻塞 ----
    snap_db = Path(tempfile.mkdtemp(prefix="fee-snap-")) / "snap.db"
    cfg.DB_PATH = str(snap_db)
    dbmod.init_db()
    with dbmod.write_tx() as w:
        led.subscribe(w, "SNAP-B1", 100, 100)
        led.settle(w, "SNAP-P1", 110)
        led.settle(w, "SNAP-P2", 120)

    reader = dbmod.connect()
    reader.execute("BEGIN DEFERRED")
    snap1 = led.summary(reader)  # 第一条读语句建立快照
    # 查账进行期间，另一连接照常入账：申购 + 结费 + 赎回各一笔。
    with dbmod.write_tx() as w:
        led.subscribe(w, "SNAP-B2", 5, 118)
    with dbmod.write_tx() as w:
        led.settle(w, "SNAP-P3", 125)
    with dbmod.write_tx() as w:
        led.redeem(w, "SNAP-B1", 40, 130)
    snap2 = led.summary(reader)  # 同一读事务再汇总一次
    check(snap2 == snap1,
          "查账中途有申购/结费/赎回归账：读事务内两次汇总逐字一致（同一份已提交账面）")
    check(snap1["counts"] == {"batches": 1, "settled_periods": 2,
                              "redemptions": 0, "water_level_accounts": 1},
          "快照内计数保持入账前状态", f"{snap1['counts']}")
    reader.execute("COMMIT")
    reader.close()

    with dbmod.read_tx() as rc:
        snap3 = led.summary(rc)
    check(snap3["counts"]["batches"] == 2 and snap3["counts"]["settled_periods"] == 3
          and snap3["counts"]["redemptions"] == 1,
          "读事务提交后重新查账：三笔新入账全部可见", f"{snap3['counts']}")
    check(snap3["fee_ledger"]["reconciled"] is True
          and F(snap3["fee_ledger"]["reconciliation_diff"]) == 0,
          "查账中途赎回后新快照勾稽差额仍为 0")
    rb1 = next(b for b in snap3["batches"] if b["batch_id"] == "SNAP-B1")
    check(rb1["remaining_shares"] == 60
          and F(rb1["redeemed_fee_total"]) == Fraction(200, 1),
          "新快照中 SNAP-B1 余量 60、已赎回费 40×(2+2+1)=200（含 P3）",
          f"got {rb1['redeemed_fee_total']}")

    # ---- 6c 长账本读量：扫描行数 = B+P+R+W，随三者之和线性增长 ----
    lin_db = Path(tempfile.mkdtemp(prefix="fee-lin-")) / "lin.db"
    cfg.DB_PATH = str(lin_db)
    dbmod.init_db()

    n_batches, n_periods, redeem_every = 40, 300, 3
    remaining: dict[str, int] = {}
    conn = dbmod.connect()
    conn.execute("BEGIN IMMEDIATE")
    try:
        nav = 100
        period_no = 0
        n_redeems = 0

        def seed_book(periods: int) -> None:
            nonlocal nav, period_no, n_redeems
            for _ in range(periods):
                period_no += 1
                nav += (-3 if period_no % 4 == 0 else 2)  # 上下波动，含零费期
                led.settle(conn, f"LIN-P{period_no:04d}", nav)
                if period_no % redeem_every == 0:
                    bid = f"LIN-B{(period_no // redeem_every) % n_batches:03d}"
                    if remaining[bid] > 0:
                        led.redeem(conn, bid, 1, nav + 5)
                        remaining[bid] -= 1
                        n_redeems += 1

        for i in range(n_batches):
            bid = f"LIN-B{i:03d}"
            led.subscribe(conn, bid, 20, 95 + (i % 11))
            remaining[bid] = 20
        seed_book(n_periods)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()

    def measure() -> tuple[int, list[tuple[str, int, str]], dict]:
        rc = dbmod.connect()
        rc.execute("BEGIN DEFERRED")
        counter = CountingConn(rc)
        result = led.summary(counter)
        rc.execute("COMMIT")
        rc.close()
        return counter.total, counter.per_query, result

    rows1, queries1, summ1 = measure()
    w1 = summ1["counts"]["water_level_accounts"]
    n_redeems_1 = n_redeems
    check(len(queries1) == 4,
          "汇总只发 4 条查询（批/期/赎回/水位各一），无逐批查询",
          f"queries={queries1}")
    check(all(mode == "stream" for sql, _n, mode in queries1
              if "FROM periods" in sql or "FROM redemptions" in sql),
          "期表与赎回表按游标流式读取（额外内存不随期数/赎回笔数增长）",
          f"{queries1}")
    bound1 = n_batches + n_periods + n_redeems_1 + w1 + 8
    check(rows1 <= bound1,
          f"读量 {rows1} 行 ≤ B+P+R+W+8 = {bound1}（旧逐批重放约为 B×P={n_batches*n_periods} 行）",
          f"rows={rows1}")
    check(summ1["counts"]["batches"] == n_batches
          and summ1["counts"]["settled_periods"] == n_periods
          and summ1["counts"]["redemptions"] == n_redeems_1,
          "长账本计数正确", f"{summ1['counts']}")
    check(summ1["fee_ledger"]["reconciled"] is True
          and F(summ1["fee_ledger"]["reconciliation_diff"]) == 0,
          "长账本勾稽差额为 0")

    # 追加 300 期 + 100 笔赎回：读量增量必须恰好等于新增行数（线性，而非 B×P）。
    conn = dbmod.connect()
    conn.execute("BEGIN IMMEDIATE")
    try:
        seed_book(n_periods)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    rows2, _q2, summ2 = measure()
    w2 = summ2["counts"]["water_level_accounts"]
    added_periods = n_periods
    added_redeems = n_redeems - n_redeems_1
    expected_delta = added_periods + added_redeems + (w2 - w1)
    check(rows2 - rows1 == expected_delta,
          f"追加 {added_periods} 期 + {added_redeems} 笔赎回后，读量增量 "
          f"{rows2 - rows1} == 新增行数 {expected_delta}（严格线性）",
          f"rows1={rows1} rows2={rows2}")
    print(f"        长账本读量：B={n_batches} P={n_periods} R={n_redeems_1} W={w1} → rows={rows1}；"
          f"期/赎回翻倍后 → rows={rows2}（Δ={rows2-rows1}）")

    cfg.DB_PATH = original_db


def main() -> int:
    structural_checks()
    server = start_server()
    c = Client()
    try:
        headline_scenario(c)
        fraction_and_ordering(c)
        random_differential(c)
        collision_regression(c)
        linearity_check(c)
        summary_fastpath_checks(c)
    finally:
        server.should_exit = True
        time.sleep(0.3)

    print("\n" + "=" * 72)
    print(f"检查项 {CHECKS} 个，失败 {len(FAILURES)} 个")
    if FAILURES:
        print("失败项：")
        for f in FAILURES:
            print("  - " + f)
        print("SELFTEST FAILED")
        return 1
    print("SELFTEST OK：全部断言通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
