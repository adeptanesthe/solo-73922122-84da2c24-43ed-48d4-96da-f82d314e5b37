#!/usr/bin/env python3
"""GET /api/summary 快路径验证：新旧口径逐字段等价 + 读量 / 耗时 / 内存实测。

1) 等价性：内置「旧算法参考实现」（逐批按已结期线性重放，即本次加速前
   ledger.py 的口径），在多种子随机账本上与现实现逐字段比对（精确分数完全一致）；
2) 旧账兼容：用 git 基线（加速前）代码建账得到旧 SQLite 账，新代码直接查，
   结果与参考实现逐字段一致——旧账可直接查，无需迁移；
3) 读量：包装连接统计 SQLite 实际扫过的账目行数，对比旧 O(B×P) 与新 O(B+P+R+W)；
4) 耗时与内存：长账本下新旧耗时对比；tracemalloc 观察期数 / 赎回笔数放大时
   新实现的峰值内存基本不随之增长。

用法：
    python3 scripts/verify_summary.py
退出码 0 表示全部通过。
"""

from __future__ import annotations

import os
import random
import subprocess
import sys
import tempfile
import time
import tracemalloc
from fractions import Fraction
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

WORK = Path(tempfile.mkdtemp(prefix="fee-verify-"))
os.environ.setdefault("LEDGER_DB", str(WORK / "placeholder.db"))

import app.config as cfg  # noqa: E402
import app.db as dbmod  # noqa: E402
import app.ledger as led  # noqa: E402
from app.errors import LedgerError  # noqa: E402

FAILURES: list[str] = []
CHECKS = 0

_FEE_DEN = cfg.PERFORMANCE_FEE_RATE_DEN


def check(cond: bool, name: str, detail: str = "") -> None:
    global CHECKS
    CHECKS += 1
    if cond:
        print(f"  PASS  {name}")
    else:
        print(f"  FAIL  {name} {detail}")
        FAILURES.append(f"{name} {detail}")


# --------------------------------------------------------------------------- #
# 旧算法参考实现（与加速前 ledger.py 的 list_batches / summary 同口径）
# --------------------------------------------------------------------------- #

def _frac_fields(f: Fraction) -> dict:
    from app.units import frac_decimal, frac_text, fen_to_yuan_text
    return {
        "numerator": f.numerator,
        "denominator": f.denominator,
        "text": frac_text(f),
        "decimal": frac_decimal(f),
        "yuan": fen_to_yuan_text(f),
    }


def _frac_obj(f: Fraction) -> dict:
    return {"numerator": f.numerator, "denominator": f.denominator}


def _ref_replay(conn, batch, before_seq: int = 10**18) -> tuple[Fraction, int]:
    """旧口径：按入账顺序线性重放该批经历的已结期，求每份累计费与当前水位。"""
    sub_nav = int(batch["sub_nav"])
    sub_seq = int(batch["sub_seq"])
    hwm = sub_nav
    cum = Fraction(0, 1)
    for p in conn.execute(
        "SELECT period_no, nav, seq FROM periods WHERE seq > ? AND seq < ? ORDER BY seq ASC",
        (sub_seq, before_seq),
    ):
        nav = int(p["nav"])
        if nav > hwm:
            cum += Fraction(nav - hwm, _FEE_DEN)
            hwm = nav
    return cum, hwm


def _ref_list_batches(conn) -> list[dict]:
    rows = conn.execute("SELECT * FROM batches ORDER BY sub_seq ASC").fetchall()
    out = []
    for r in rows:
        b = dict(r)
        cum_fps, hwm_now = _ref_replay(conn, r)
        fee_sum = Fraction(0, 1)
        for rr in conn.execute(
            "SELECT cum_fee_num, cum_fee_den, net_pnl_num, net_pnl_den, shares FROM redemptions WHERE batch_id=?",
            (b["batch_id"],),
        ).fetchall():
            fee_sum += Fraction(int(rr["cum_fee_num"]), int(rr["cum_fee_den"]))
        net_sum = Fraction(0, 1)
        for rr in conn.execute(
            "SELECT net_pnl_num, net_pnl_den FROM redemptions WHERE batch_id=?", (b["batch_id"],)
        ).fetchall():
            net_sum += Fraction(int(rr["net_pnl_num"]), int(rr["net_pnl_den"]))
        out.append(
            {
                "batch_id": b["batch_id"],
                "sub_seq": b["sub_seq"],
                "sub_nav": b["sub_nav"],
                "initial_shares": b["initial_shares"],
                "remaining_shares": b["remaining_shares"],
                "redeemed_shares": b["initial_shares"] - b["remaining_shares"],
                "hwm": hwm_now,
                "cumulative_fee_per_share": _frac_obj(cum_fps),
                "redeemed_fee_total": _frac_obj(fee_sum),
                "realized_net_pnl": _frac_obj(net_sum),
                "created_at": b["created_at"],
            }
        )
    return out


def reference_summary(conn) -> dict:
    """旧口径 summary：逐批重放 + 全表读入内存（加速前实现的原样复刻）。"""
    batches = _ref_list_batches(conn)
    period_rows = conn.execute("SELECT * FROM periods ORDER BY seq ASC").fetchall()
    redemption_rows = conn.execute("SELECT * FROM redemptions ORDER BY seq ASC").fetchall()
    water_rows = conn.execute("SELECT hwm, shares FROM water_levels ORDER BY hwm").fetchall()

    total_subscribed_shares = sum(b["initial_shares"] for b in batches)
    total_subscription_cost = Fraction(
        sum(b["initial_shares"] * b["sub_nav"] for b in batches), 1
    )
    total_redeemed_shares = sum(int(r["shares"]) for r in redemption_rows)
    total_exit_proceeds = Fraction(
        sum(int(r["shares"]) * int(r["exit_nav"]) for r in redemption_rows), 1
    )
    gross_realized = sum(
        (Fraction(int(r["gross_pnl_num"]), int(r["gross_pnl_den"])) for r in redemption_rows),
        Fraction(0, 1),
    )
    fees_on_redeemed = sum(
        (Fraction(int(r["cum_fee_num"]), int(r["cum_fee_den"])) for r in redemption_rows),
        Fraction(0, 1),
    )
    net_realized = gross_realized - fees_on_redeemed
    fees_charged_total = sum(
        (Fraction(int(p["total_fee_num"]), int(p["total_fee_den"])) for p in period_rows),
        Fraction(0, 1),
    )
    remaining_shares_total = sum(b["remaining_shares"] for b in batches)
    fees_on_remaining = Fraction(0, 1)
    for b in batches:
        if b["remaining_shares"] > 0:
            row = conn.execute("SELECT * FROM batches WHERE batch_id=?", (b["batch_id"],)).fetchone()
            cum_fps, _ = _ref_replay(conn, row)
            fees_on_remaining += Fraction(b["remaining_shares"], 1) * cum_fps
    reconciliation_diff = fees_charged_total - (fees_on_redeemed + fees_on_remaining)
    latest_nav = int(period_rows[-1]["nav"]) if period_rows else None
    mtm_gross = Fraction(0, 1)
    if latest_nav is not None:
        for b in batches:
            mtm_gross += Fraction(b["remaining_shares"] * (latest_nav - b["sub_nav"]), 1)
    mtm_net = mtm_gross - fees_on_remaining
    return {
        "unit": "金额单位：分（精确分数）；净值单位：费前每份整数分",
        "counts": {
            "batches": len(batches),
            "settled_periods": len(period_rows),
            "redemptions": len(redemption_rows),
            "water_level_accounts": len(water_rows),
        },
        "shares": {
            "total_subscribed": total_subscribed_shares,
            "total_redeemed": total_redeemed_shares,
            "remaining": remaining_shares_total,
        },
        "subscription_cost": _frac_fields(total_subscription_cost),
        "exit_proceeds": _frac_fields(total_exit_proceeds),
        "realized_comparison": {
            "gross_pnl_before_fee": _frac_fields(gross_realized),
            "fees_on_redeemed_shares": _frac_fields(fees_on_redeemed),
            "net_pnl_after_fee": _frac_fields(net_realized),
            "fee_drag_vs_gross": _frac_fields(fees_on_redeemed),
        },
        "fee_ledger": {
            "settlement_fees_charged_total": _frac_fields(fees_charged_total),
            "fees_attributed_to_redeemed": _frac_fields(fees_on_redeemed),
            "fees_accrued_on_remaining": _frac_fields(fees_on_remaining),
            "reconciliation_diff": _frac_fields(reconciliation_diff),
            "reconciled": reconciliation_diff == 0,
        },
        "mark_to_latest_period": {
            "latest_period_nav": latest_nav,
            "unrealized_gross_pnl": _frac_fields(mtm_gross),
            "unrealized_net_pnl_after_accrued_fee": _frac_fields(mtm_net),
        },
        "water_levels": [{"hwm": int(w["hwm"]), "shares": int(w["shares"])} for w in water_rows],
        "batches": batches,
    }


# --------------------------------------------------------------------------- #
# 读量统计包装
# --------------------------------------------------------------------------- #

class CountingConn:
    def __init__(self, conn):
        self._conn = conn
        self.total = 0
        self.per_query: list[tuple[str, int, str]] = []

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


# --------------------------------------------------------------------------- #
# 账本构造
# --------------------------------------------------------------------------- #

def build_random_book(db_path: Path, seed: int, ops: int, prefix: str) -> dict[str, int]:
    """随机事件流建账：晚申购、零费期、清仓、超量退回、精确分数全覆盖。"""
    cfg.DB_PATH = str(db_path)
    dbmod.init_db()
    rnd = random.Random(seed)
    remaining: dict[str, int] = {}
    nav_choices = [90, 95, 98, 100, 100, 101, 105, 110, 120, 130]
    counts = {"batches": 0, "periods": 0, "redemptions": 0}
    conn = dbmod.connect()
    conn.execute("BEGIN IMMEDIATE")
    try:
        for i in range(ops):
            action = rnd.choices(["subscribe", "settle", "redeem"], weights=[0.3, 0.36, 0.34])[0]
            if action == "subscribe" or not remaining:
                bid = f"{prefix}-B{counts['batches']:04d}"
                shares = rnd.randint(1, 25)
                led.subscribe(conn, bid, shares, rnd.choice(nav_choices))
                remaining[bid] = shares
                counts["batches"] += 1
            elif action == "settle":
                led.settle(conn, f"{prefix}-P{counts['periods']:04d}", rnd.choice(nav_choices))
                counts["periods"] += 1
            else:
                bid = rnd.choice(list(remaining))
                shares = rnd.randint(1, remaining[bid] + 4)  # 含超量退回
                try:
                    led.redeem(conn, bid, shares, rnd.choice(nav_choices))
                    remaining[bid] -= shares
                    counts["redemptions"] += 1
                except LedgerError:
                    pass
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    return counts


def open_db(db_path: Path):
    cfg.DB_PATH = str(db_path)
    return dbmod.connect()


# --------------------------------------------------------------------------- #
# 1) 随机账本新旧等价
# --------------------------------------------------------------------------- #

def equivalence_checks() -> None:
    print("\n[V1] 随机账本：新汇总 == 旧算法参考实现（逐字段、精确分数）")
    for seed in (1, 7, 42, 777, 20261202):
        db_path = WORK / f"eq-{seed}.db"
        counts = build_random_book(db_path, seed, ops=260, prefix=f"EQ{seed}")
        conn = open_db(db_path)
        try:
            new = led.summary(conn)
            ref = reference_summary(conn)
            check(new == ref,
                  f"seed={seed} 汇总逐字段一致（B={counts['batches']} "
                  f"P={counts['periods']} R={counts['redemptions']}）",
                  _first_diff(new, ref))
            check(led.list_batches(conn) == _ref_list_batches(conn),
                  f"seed={seed} 批次台账逐字段一致")
            check(new["fee_ledger"]["reconciled"] is True,
                  f"seed={seed} 勾稽差额为 0")
        finally:
            conn.close()


def _first_diff(new, ref, path: str = "") -> str:
    if type(new) is not type(ref):
        return f"{path}: type {type(new).__name__} != {type(ref).__name__}"
    if isinstance(new, dict):
        for k in new:
            if k not in ref:
                return f"{path}.{k}: 参考缺少键"
            d = _first_diff(new[k], ref[k], f"{path}.{k}")
            if d:
                return d
        return ""
    if isinstance(new, list):
        if len(new) != len(ref):
            return f"{path}: len {len(new)} != {len(ref)}"
        for i, (a, b) in enumerate(zip(new, ref)):
            d = _first_diff(a, b, f"{path}[{i}]")
            if d:
                return d
        return ""
    return "" if new == ref else f"{path}: {new!r} != {ref!r}"


# --------------------------------------------------------------------------- #
# 2) 旧 SQLite 账直接查（git 基线代码建账）
# --------------------------------------------------------------------------- #

def old_db_compat_check() -> None:
    print("\n[V2] 旧 SQLite 账可直接查（git 基线代码建账，新代码读取）")
    old_src = WORK / "baseline"
    (old_src / "app").mkdir(parents=True)
    for f in ("__init__.py", "config.py", "db.py", "errors.py", "units.py", "ledger.py"):
        content = subprocess.run(
            ["git", "-C", str(ROOT), "show", f"HEAD:app/{f}"],
            capture_output=True, text=True, check=True,
        ).stdout
        (old_src / "app" / f).write_text(content, encoding="utf-8")

    old_db = WORK / "old-ledger.db"
    builder = old_src / "build_old.py"
    builder.write_text(
        """\
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from app import db, ledger

db.init_db()
conn = db.connect()
conn.execute("BEGIN IMMEDIATE")
try:
    ledger.subscribe(conn, "OLD-B1", 100, 100)
    ledger.settle(conn, "OLD-P1", 110)
    ledger.subscribe(conn, "OLD-B2", 50, 105)          # 晚申购
    ledger.settle(conn, "OLD-P2", 108)                 # 对 B1 零费、对 B2 每份 3/5
    ledger.redeem(conn, "OLD-B1", 30, 115)
    ledger.settle(conn, "OLD-P3", 120)
    ledger.redeem(conn, "OLD-B2", 50, 125)             # 清仓
    ledger.subscribe(conn, "OLD-B3", 10, 130)          # 晚于全部已结期
    ledger.settle(conn, "OLD-P4", 115)                 # 全局零费期
    ledger.redeem(conn, "OLD-B1", 70, 118)             # 清仓
    conn.execute("COMMIT")
except Exception:
    conn.execute("ROLLBACK")
    raise
finally:
    conn.close()
print("old db built")
""",
        encoding="utf-8",
    )
    env = {"PATH": os.environ.get("PATH", ""), "LEDGER_DB": str(old_db)}
    subprocess.run([sys.executable, "-I", str(builder)], check=True, env=env,
                   capture_output=True, text=True)

    conn = open_db(old_db)
    try:
        new = led.summary(conn)
        ref = reference_summary(conn)
        check(new == ref, "旧账新查 == 旧口径参考（逐字段一致，无需迁移）",
              _first_diff(new, ref))
        b2 = next(b for b in new["batches"] if b["batch_id"] == "OLD-B2")
        check(b2["cumulative_fee_per_share"] == {"numerator": 3, "denominator": 1},
              "旧账晚申购批 OLD-B2 每份累计费=(120-105)/5=3（P1 不计）",
              f"{b2['cumulative_fee_per_share']}")
        b3 = next(b for b in new["batches"] if b["batch_id"] == "OLD-B3")
        check(b3["cumulative_fee_per_share"] == {"numerator": 0, "denominator": 1}
              and b3["hwm"] == 130,
              "晚于全部已结期的 OLD-B3 每份累计费=0、水位=申购净值 130")
        check(new["fee_ledger"]["reconciled"] is True, "旧账勾稽差额为 0")
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 3) 长账本：读量 / 耗时对比
# --------------------------------------------------------------------------- #

def perf_checks() -> None:
    print("\n[V3] 长账本读量与耗时：旧 O(B×P) vs 新 O(B+P+R+W)")
    scenarios = [(60, 600, "M"), (150, 2000, "L")]
    for n_batch, n_period, tag in scenarios:
        db_path = WORK / f"perf-{tag}.db"
        cfg.DB_PATH = str(db_path)
        dbmod.init_db()
        conn = dbmod.connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            for i in range(n_batch):
                led.subscribe(conn, f"{tag}-B{i:03d}", 20, 95 + (i % 11))
            nav = 100
            n_redeem = 0
            remain = {f"{tag}-B{i:03d}": 20 for i in range(n_batch)}
            for p in range(1, n_period + 1):
                nav += (-3 if p % 4 == 0 else 2)
                led.settle(conn, f"{tag}-P{p:04d}", nav)
                if p % 3 == 0:
                    bid = f"{tag}-B{(p // 3) % n_batch:03d}"
                    if remain[bid] > 0:
                        led.redeem(conn, bid, 1, nav + 5)
                        remain[bid] -= 1
                        n_redeem += 1
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

        conn = open_db(db_path)
        try:
            c_old = CountingConn(conn)
            t0 = time.perf_counter()
            ref = reference_summary(c_old)
            t_old = time.perf_counter() - t0

            c_new = CountingConn(conn)
            t0 = time.perf_counter()
            new = led.summary(c_new)
            t_new = time.perf_counter() - t0

            w = new["counts"]["water_level_accounts"]
            bound = n_batch + n_period + n_redeem + w + 8
            check(new == ref, f"[{tag}] 长账本新旧汇总逐字段一致", _first_diff(new, ref))
            check(c_new.total <= bound,
                  f"[{tag}] 新读量 {c_new.total} 行 ≤ B+P+R+W+8 = {bound}",
                  f"rows={c_new.total}")
            check(c_old.total >= n_batch * n_period,
                  f"[{tag}] 旧读量 {c_old.total} 行 ≥ B×P = {n_batch*n_period}（逐批重放）")
            speed = (t_old / t_new) if t_new > 0 else float("inf")
            print(f"        [{tag}] B={n_batch} P={n_period} R={n_redeem} W={w} | "
                  f"读量 旧={c_old.total} 行 → 新={c_new.total} 行 | "
                  f"耗时 旧={t_old*1000:.1f}ms → 新={t_new*1000:.1f}ms（{speed:.0f}×）")
        finally:
            conn.close()


# --------------------------------------------------------------------------- #
# 4) 内存：期数 / 赎回笔数放大时峰值基本不变
# --------------------------------------------------------------------------- #

def memory_check() -> None:
    print("\n[V4] 额外内存不随期数 / 赎回笔数增长（tracemalloc 峰值）")
    peaks: dict[str, dict[int, int]] = {"periods": {}, "redemptions": {}}

    # 4a 期数放大：30 批、0 赎回，P = 1500 vs 15000。
    for scale in (1, 10):
        db_path = WORK / f"mem-p{scale}.db"
        n_period = 1500 * scale
        cfg.DB_PATH = str(db_path)
        dbmod.init_db()
        conn = dbmod.connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            for i in range(30):
                led.subscribe(conn, f"MEMP-B{i:02d}", 10, 95 + (i % 7))
            nav = 100
            for p in range(1, n_period + 1):
                nav += (-3 if p % 4 == 0 else 2)
                led.settle(conn, f"MEMP-P{p:05d}", nav)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
        conn = open_db(db_path)
        try:
            tracemalloc.start()
            led.summary(conn)
            _cur, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            peaks["periods"][scale] = peak
            print(f"        期数场景 scale={scale:>2}（P={n_period} R=0）峰值内存 {peak/1024:.0f} KiB")
        finally:
            conn.close()

    # 4b 赎回笔数放大：30 批、30 期，R = 600 vs 6000。
    for scale in (1, 10):
        db_path = WORK / f"mem-r{scale}.db"
        n_redeem = 600 * scale
        cfg.DB_PATH = str(db_path)
        dbmod.init_db()
        conn = dbmod.connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            for i in range(30):
                led.subscribe(conn, f"MEMR-B{i:02d}", 100000, 95 + (i % 7))
            nav = 100
            for p in range(1, 31):
                nav += 2
                led.settle(conn, f"MEMR-P{p:03d}", nav)
            for r in range(n_redeem):
                led.redeem(conn, f"MEMR-B{r % 30:02d}", 1, nav + 5)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
        conn = open_db(db_path)
        try:
            tracemalloc.start()
            led.summary(conn)
            _cur, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            peaks["redemptions"][scale] = peak
            print(f"        赎回场景 scale={scale:>2}（P=30 R={n_redeem}）峰值内存 {peak/1024:.0f} KiB")
        finally:
            conn.close()

    rp = peaks["periods"][10] / max(peaks["periods"][1], 1)
    rr = peaks["redemptions"][10] / max(peaks["redemptions"][1], 1)
    check(rp < 3.0, f"期数 ×10 后峰值内存比 {rp:.2f} < 3（不随期数增长）",
          f"{peaks['periods']}")
    check(rr < 3.0, f"赎回笔数 ×10 后峰值内存比 {rr:.2f} < 3（不随赎回笔数增长）",
          f"{peaks['redemptions']}")


def main() -> int:
    equivalence_checks()
    old_db_compat_check()
    perf_checks()
    memory_check()

    print("\n" + "=" * 72)
    print(f"检查项 {CHECKS} 个，失败 {len(FAILURES)} 个")
    if FAILURES:
        print("失败项：")
        for f in FAILURES:
            print("  - " + f)
        print("VERIFY FAILED")
        return 1
    print("VERIFY OK：新旧口径等价、旧账直查、读量线性、内存不随期数/赎回增长")
    return 0


if __name__ == "__main__":
    sys.exit(main())
