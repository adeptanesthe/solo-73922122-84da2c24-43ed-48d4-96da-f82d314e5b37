"""核心记账逻辑（与 Web 框架无关，可直接在 SQLite 连接上调用）。

记账顺序模型
------------
events.seq 是全局入账序号。申购 / 结费 / 赎回都先落 events，随后在同一事务内
更新账目。所有生效判定只看 seq：

- 结费只对「结费时已入账」的批次生效（其 sub_seq < 本期 seq）；
- 赎回只对「赎回时仍在余量内」的份额生效，赎回之后的结费不再覆盖退出份额；
- 赎回回执的累计费通过按 seq 线性重放已结期数得到，计算量 O(已结期数)。

水位聚合账
----------
同一高水位值的所有批次合并为 water_levels 一行（份额求和）。结费遇到
nav > hwm 时：按该水位聚合份额计算总额费，删除旧水位行，把全部被跨越水位
合并抬升到 nav 行。结费读写的水位账目数 = 不同水位值的数量，与每个水位下
的批次数无关。

汇总快路径（GET /api/summary、GET /api/batches）
------------------------------------------------
每批每份累计费不再逐期重放，而用高水位费的可伸缩恒等式：

    水位只升不降 ⇒ 各期「每份费 = 水位抬升量 / 5」之和
                 = (最终水位 − 申购净值) / 5
                 = (max(申购净值, 申购后已结期最高净值) − 申购净值) / 5

与 _replay_batch_fee 的逐期重放在精确分数下完全等价（含清仓批：仍按
「申购后全部已结期」口径显示）。因此汇总只需单次线性扫账：

- batches 全表一次（B 行）；
- periods 按 seq 倒序流式扫描（P 行），与按 sub_seq 倒序的批次归并，
  求每批「申购后已结期最高净值」，同时累计各期实际结费合计；
- redemptions 流式扫描（R 行），按批聚合赎回回执里的累计费 / 扣费损益；
- water_levels 全表一次（W 行，W ≤ B+P）。

SQLite 扫过的账目行数 = B + P + R + W，随批数、已结期数、赎回笔数之和
线性增长（不计索引定位）；期与赎回均按游标流式处理，除每批聚合与返回
结果外只用 O(1) 额外内存。整个汇总在同一读事务（db.read_tx）内完成，
即同一份已提交账面；WAL 下读事务不阻塞申购 / 结费 / 赎回归账。
"""

from __future__ import annotations

import json
from fractions import Fraction
from typing import Any

from . import config
from .errors import LedgerError
from .units import frac_decimal, frac_obj, frac_text, fen_to_yuan_text

_ALL_SEQ = 10**18  # 汇总/对账时重放全部已结期

_FEE_DEN = config.PERFORMANCE_FEE_RATE_DEN  # 20% = 1/5


# --------------------------------------------------------------------------- #
# 基础辅助
# --------------------------------------------------------------------------- #

def _insert_event(conn, kind: str, ref: str, payload: dict[str, Any]) -> int:
    cur = conn.execute(
        "INSERT INTO events(kind, ref, payload_json) VALUES (?, ?, ?)",
        (kind, ref, json.dumps(payload, ensure_ascii=False, sort_keys=True)),
    )
    return int(cur.lastrowid)


def _frac_fields(f: Fraction) -> dict[str, Any]:
    """扁平金额对象：既是精确分数（numerator/denominator），又带可读文本。"""
    return {
        "numerator": f.numerator,
        "denominator": f.denominator,
        "text": frac_text(f),
        "decimal": frac_decimal(f),
        "yuan": fen_to_yuan_text(f),
    }


def _load_receipt(row) -> dict[str, Any]:
    return json.loads(row["receipt_json"])


# --------------------------------------------------------------------------- #
# 申购
# --------------------------------------------------------------------------- #

def subscribe(conn, batch_id: str | None, shares: int, nav: int) -> dict[str, Any]:
    """录入一批申购。正整数份额 + 费前整数分申购净值；申购净值即初始高水位。"""
    if batch_id is None or not str(batch_id).strip():
        seq = _insert_event(conn, "subscribe", "", {"shares": shares, "nav": nav})
        batch_id = f"B-{seq:06d}"
        conn.execute("UPDATE events SET ref = ? WHERE seq = ?", (batch_id, seq))
    else:
        batch_id = str(batch_id).strip()
        dup = conn.execute("SELECT batch_id FROM batches WHERE batch_id = ?", (batch_id,)).fetchone()
        if dup is not None:
            raise LedgerError(
                409,
                "batch_exists",
                f"批次号 {batch_id} 已入账，申购接单被退回（如需追加请使用新批次号）",
                {"batch_id": batch_id},
            )
        seq = _insert_event(conn, "subscribe", batch_id, {"shares": shares, "nav": nav})

    conn.execute(
        """
        INSERT INTO batches(batch_id, sub_nav, initial_shares, remaining_shares, hwm, sub_seq)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (batch_id, nav, shares, shares, nav, seq),
    )
    # 同水位聚合：初始水位 = 申购净值。
    conn.execute(
        """
        INSERT INTO water_levels(hwm, shares) VALUES (?, ?)
        ON CONFLICT(hwm) DO UPDATE SET shares = water_levels.shares + excluded.shares
        """,
        (nav, shares),
    )

    return {
        "receipt_type": "subscription",
        "batch_id": batch_id,
        "seq": seq,
        "shares": shares,
        "subscription_nav": nav,
        "initial_hwm": nav,
        "remaining_shares": shares,
        "unit": "净值单位：费前每份整数分（100 = 1.00 元/份）；份额为正整数",
        "message": f"批次 {batch_id} 已按入账序号 {seq} 入账，申购净值 {nav} 分/份登记为初始高水位。",
    }


# --------------------------------------------------------------------------- #
# 期末结费
# --------------------------------------------------------------------------- #

def settle(conn, period: int | str, nav: int) -> tuple[dict[str, Any], bool]:
    """录入一期净值并结费。返回 (回执, 是否为重放)。

    同期同值：返回首次回执（replayed=True 由路由加响应头，回执本体保持原样）。
    同期异值：抛 LedgerError(409)，事务回滚，原账照旧。
    """
    period_key = str(period).strip()
    if not period_key:
        raise LedgerError(422, "empty_period", "期号不能为空")

    existing = conn.execute(
        "SELECT nav, receipt_json FROM periods WHERE period_no = ?", (period_key,)
    ).fetchone()
    if existing is not None:
        if int(existing["nav"]) == nav:
            return _load_receipt(existing), True
        raise LedgerError(
            409,
            "period_value_conflict",
            f"期号 {period_key} 已按净值 {existing['nav']} 分结账；"
            f"改报净值 {nav} 分被整笔退回，原账照旧。",
            {
                "period": period_key,
                "existing_nav": int(existing["nav"]),
                "reported_nav": nav,
            },
        )

    seq = _insert_event(conn, "settle", period_key, {"nav": nav})

    # 读取全部当前水位账户（一行 = 一个不同高水位；与同水位批数无关）。
    level_rows = conn.execute(
        "SELECT hwm, shares FROM water_levels ORDER BY hwm ASC"
    ).fetchall()

    items: list[dict[str, Any]] = []
    total_fee = Fraction(0, 1)
    crossed: list[tuple[int, int, int, Fraction, Fraction]] = []
    crossed_shares_sum = 0

    for row in level_rows:
        hwm = int(row["hwm"])
        level_shares = int(row["shares"])
        if hwm < nav:
            diff = nav - hwm  # 整数分
            fee_per_share = Fraction(diff, _FEE_DEN)  # diff × 20% = diff/5（分/份）
            fee = Fraction(level_shares * diff, _FEE_DEN)
            total_fee += fee
            crossed.append((hwm, level_shares, diff, fee_per_share, fee))
            crossed_shares_sum += level_shares
            items.append(
                {
                    "hwm_before": hwm,
                    "nav": nav,
                    "shares": level_shares,
                    "diff": diff,
                    "fee_per_share": frac_obj(fee_per_share),
                    "fee": frac_obj(fee),
                }
            )
        # hwm == nav：该水位账户本期不触发，份额保留在目标行中；
        # hwm > nav：本期不触发，水位原样保留。

    # 水位账迁移：每个被跨越的旧水位账户删除，份额合并抬升到本期净值账户。
    for hwm, _shares, _diff, _fps, _fee in crossed:
        conn.execute("DELETE FROM water_levels WHERE hwm = ?", (hwm,))
    if crossed:
        # 注意：excluded 只带「本次迁入份额」crossed_shares_sum。
        # 若 nav 目标行已存在（hwm == nav 的账户未被删除），ON CONFLICT 会把
        # 迁入份额加到其既有份额上；若不存在则直接插入。两种情况都不重复计数。
        conn.execute(
            """
            INSERT INTO water_levels(hwm, shares) VALUES (?, ?)
            ON CONFLICT(hwm) DO UPDATE SET shares = water_levels.shares + excluded.shares
            """,
            (nav, crossed_shares_sum),
        )
        # 批次水位同步：一条集合式 UPDATE，语句数与批数无关。
        conn.execute("UPDATE batches SET hwm = ? WHERE hwm < ?", (nav, nav))

    receipt: dict[str, Any] = {
        "receipt_type": "period_settlement",
        "period": period_key,
        "seq": seq,
        "nav": nav,
        "unit": "净值为费前每份整数分；费额单位为分，采用精确分数",
        "fee_rate": "超过高水位差额的 20%（即 1/5）",
        "total_fee": frac_obj(total_fee),
        "total_fee_text": frac_text(total_fee),
        "total_fee_decimal": frac_decimal(total_fee),
        "total_fee_yuan": fen_to_yuan_text(total_fee),
        "affected_water_levels": len(crossed),
        "water_accounts_read": len(level_rows),
        "levels": items,
        "replayed": False,
        "message": (
            f"期号 {period_key} 按入账序号 {seq} 结费完成：本期总费 {frac_text(total_fee)}；"
            f"跨越并抬升 {len(crossed)} 个水位账户（水位账读写数与同水位批数无关）。"
        ),
    }

    conn.execute(
        """
        INSERT INTO periods(period_no, nav, seq, total_fee_num, total_fee_den, receipt_json)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            period_key,
            nav,
            seq,
            total_fee.numerator,
            total_fee.denominator,
            json.dumps(receipt, ensure_ascii=False),
        ),
    )

    # 期主表落账后再写水位明细（period_levels.period_no 外键指向 periods）。
    for hwm, level_shares, diff, fps, fee in crossed:
        conn.execute(
            """
            INSERT INTO period_levels(
                period_no, seq, hwm_before, nav, diff, shares_at_level,
                fee_per_share_num, fee_per_share_den, fee_num, fee_den
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                period_key,
                seq,
                hwm,
                nav,
                diff,
                level_shares,
                fps.numerator,
                fps.denominator,
                fee.numerator,
                fee.denominator,
            ),
        )
    return receipt, False


# --------------------------------------------------------------------------- #
# 赎回：线性重放已结期数
# --------------------------------------------------------------------------- #

def _replay_batch_fee(
    conn,
    batch: Any,
    before_seq: int = _ALL_SEQ,
) -> tuple[Fraction, list[dict[str, Any]], int]:
    """按入账顺序线性重放该批经历的结费，求「每份累计费」。

    只统计 sub_seq < period.seq < before_seq 的期：
    - 早于申购入账的期不适用；
    - 晚于（或等于）本次赎回事件的期不适用——退出份额此后不再计费。

    返回 (每份累计费 Fraction, 逐期触发明细, 重放后当前水位, 实际扫描期数)。
    复杂度 O(已结期数)。
    """
    sub_nav = int(batch["sub_nav"])
    sub_seq = int(batch["sub_seq"])
    hwm = sub_nav
    cum_fps = Fraction(0, 1)
    breakdown: list[dict[str, Any]] = []

    periods = conn.execute(
        """
        SELECT period_no, nav, seq FROM periods
        WHERE seq > ? AND seq < ?
        ORDER BY seq ASC
        """,
        (sub_seq, before_seq),
    ).fetchall()
    scanned = len(periods)

    for p in periods:
        nav = int(p["nav"])
        if nav > hwm:
            diff = nav - hwm
            fps = Fraction(diff, _FEE_DEN)
            cum_fps += fps
            breakdown.append(
                {
                    "period": p["period_no"],
                    "hwm_before": hwm,
                    "nav": nav,
                    "diff": diff,
                    "fee_per_share": frac_obj(fps),
                }
            )
            hwm = nav
    return cum_fps, breakdown, hwm, scanned


def redeem(conn, batch_id: str, shares: int, exit_nav: int) -> dict[str, Any]:
    """按批赎回。超余量整笔退回；否则出回执并扣减余量与水位聚合份额。"""
    batch = conn.execute(
        "SELECT * FROM batches WHERE batch_id = ?", (batch_id,)
    ).fetchone()
    if batch is None:
        raise LedgerError(
            404,
            "batch_not_found",
            f"批次 {batch_id} 不存在，赎回接单被退回",
            {"batch_id": batch_id},
        )

    remaining = int(batch["remaining_shares"])
    if shares > remaining:
        raise LedgerError(
            409,
            "insufficient_remaining_shares",
            f"赎回 {shares} 份超过批次 {batch_id} 剩余 {remaining} 份，整笔退回，账目不变。",
            {
                "batch_id": batch_id,
                "requested_shares": shares,
                "remaining_shares": remaining,
            },
        )

    seq = _insert_event(
        conn, "redeem", batch_id, {"shares": shares, "exit_nav": exit_nav}
    )

    # 出回执的计算量随已结期数次线性增长。
    cum_fps, period_breakdown, hwm_replayed, periods_scanned = _replay_batch_fee(
        conn, batch, before_seq=seq
    )
    current_hwm = int(batch["hwm"])  # 结费时集合式同步，应与重放结果一致
    if hwm_replayed != current_hwm:
        # 防御性对齐：若历史数据不一致，以重放轨迹为准并修正批次水位。
        current_hwm = hwm_replayed

    cumulative_fee = Fraction(shares, 1) * cum_fps
    gross_pnl = Fraction(shares * (exit_nav - int(batch["sub_nav"])), 1)
    net_pnl = gross_pnl - cumulative_fee

    remaining_after = remaining - shares

    # 扣减批次余量。
    conn.execute(
        "UPDATE batches SET remaining_shares = ? WHERE batch_id = ?",
        (remaining_after, batch_id),
    )

    # 扣减该水位聚合账；聚合份额归零则删除水位行。
    wl = conn.execute(
        "SELECT shares FROM water_levels WHERE hwm = ?", (current_hwm,)
    ).fetchone()
    agg_shares = int(wl["shares"]) if wl is not None else 0
    new_agg = agg_shares - shares
    if new_agg < 0:
        #  invariant 被破坏时不应发生；整笔回滚以保账平。
        raise LedgerError(
            500,
            "water_account_inconsistent",
            "水位聚合份额小于赎回份额，账目一致性校验失败，事务回滚",
            {"batch_id": batch_id, "hwm": current_hwm, "agg_shares": agg_shares, "redeem": shares},
        )
    if new_agg == 0:
        conn.execute("DELETE FROM water_levels WHERE hwm = ?", (current_hwm,))
    else:
        conn.execute(
            "UPDATE water_levels SET shares = ? WHERE hwm = ?",
            (new_agg, current_hwm),
        )

    breakdown_out: list[dict[str, Any]] = []
    for item in period_breakdown:
        fee_for_tranche = Fraction(shares) * Fraction(item["diff"], _FEE_DEN)
        breakdown_out.append({**item, "fee_for_redeemed_shares": frac_obj(fee_for_tranche)})

    redemption_id = f"R-{seq:06d}"
    receipt: dict[str, Any] = {
        "receipt_type": "redemption",
        "redemption_id": redemption_id,
        "seq": seq,
        "batch_id": batch_id,
        "redeemed_shares": shares,
        "subscription_nav": int(batch["sub_nav"]),
        "exit_nav": exit_nav,
        "current_hwm": current_hwm,
        "cumulative_fee": frac_obj(cumulative_fee),
        "cumulative_fee_text": frac_text(cumulative_fee),
        "cumulative_fee_decimal": frac_decimal(cumulative_fee),
        "cumulative_fee_yuan": fen_to_yuan_text(cumulative_fee),
        "gross_pnl": frac_obj(gross_pnl),
        "gross_pnl_text": frac_text(gross_pnl),
        "net_pnl": frac_obj(net_pnl),
        "net_pnl_text": frac_text(net_pnl),
        "net_pnl_decimal": frac_decimal(net_pnl),
        "net_pnl_yuan": fen_to_yuan_text(net_pnl),
        "remaining_shares": remaining_after,
        "periods_scanned": periods_scanned,
        "fee_period_count": len(period_breakdown),
        "fee_breakdown": breakdown_out,
        "message": (
            f"赎回回执 {redemption_id}：退出 {shares} 份，累计费 {frac_text(cumulative_fee)}，"
            f"费前损益 {frac_text(gross_pnl)}，扣费损益 {frac_text(net_pnl)}；"
            f"退出份额自此不再参与结费，批次剩余 {remaining_after} 份。"
        ),
    }

    conn.execute(
        """
        INSERT INTO redemptions(
            redemption_id, batch_id, seq, shares, exit_nav, sub_nav,
            remaining_after, current_hwm,
            cum_fee_num, cum_fee_den,
            gross_pnl_num, gross_pnl_den,
            net_pnl_num, net_pnl_den,
            periods_scanned, receipt_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            redemption_id,
            batch_id,
            seq,
            shares,
            exit_nav,
            int(batch["sub_nav"]),
            remaining_after,
            current_hwm,
            cumulative_fee.numerator,
            cumulative_fee.denominator,
            gross_pnl.numerator,
            gross_pnl.denominator,
            net_pnl.numerator,
            net_pnl.denominator,
            len(period_breakdown),
            json.dumps(receipt, ensure_ascii=False),
        ),
    )
    return receipt


# --------------------------------------------------------------------------- #
# 查询与对比汇总：单次线性扫账
# --------------------------------------------------------------------------- #

def _stream_book(conn) -> dict[str, Any]:
    """一次线性扫账，返回批次台账与全局汇总所需的全部聚合。

    调用方须保证整个调用处于同一读事务（路由层用 db.read_tx），即所有
    扫描落在同一份已提交账面上。

    扫描行数 = B（批）+ P（已结期）+ R（赎回）+ W（水位账户，W ≤ B+P），
    与 B×P 无关；periods / redemptions 均按游标流式处理，除每批聚合与
    返回结果外只用 O(1) 额外内存。
    """
    batch_rows = conn.execute(
        """
        SELECT batch_id, sub_nav, initial_shares, remaining_shares, sub_seq, created_at
        FROM batches ORDER BY sub_seq ASC
        """
    ).fetchall()

    # --- 流式扫描已结期（seq 倒序）：累计实际结费合计 / 期数 / 最新净值，
    #     并与按 sub_seq 倒序的批次归并，求每批「申购后已结期最高净值」。
    #     归并正确性：某批在「首个 seq 小于其 sub_seq 的期」处定稿，此时
    #     running_max 恰好是 sub_seq 之后各期净值的最高值（两序列之间不可能
    #     再有别的期，否则该期会更早触发定稿）。 ---
    desc_batches = sorted(batch_rows, key=lambda r: int(r["sub_seq"]), reverse=True)
    n_desc = len(desc_batches)
    bi = 0
    max_nav_after: dict[str, int] = {}  # 仅记录存在申购后已结期的批
    running_max: int | None = None
    fees_charged_total = Fraction(0, 1)
    period_count = 0
    latest_nav: int | None = None

    for p in conn.execute(
        "SELECT seq, nav, total_fee_num, total_fee_den FROM periods ORDER BY seq DESC"
    ):
        pseq = int(p["seq"])
        nav = int(p["nav"])
        while bi < n_desc and int(desc_batches[bi]["sub_seq"]) > pseq:
            if running_max is not None:
                max_nav_after[desc_batches[bi]["batch_id"]] = running_max
            bi += 1
        running_max = nav if running_max is None else max(running_max, nav)
        fees_charged_total += Fraction(int(p["total_fee_num"]), int(p["total_fee_den"]))
        period_count += 1
        if latest_nav is None:
            latest_nav = nav
    # 申购早于所有已结期的批：全部期都适用。
    while bi < n_desc:
        if running_max is not None:
            max_nav_after[desc_batches[bi]["batch_id"]] = running_max
        bi += 1

    # --- 流式扫描赎回回执：按批聚合累计费 / 扣费损益，同时累计全局口径。 ---
    fee_by_batch: dict[str, Fraction] = {}
    net_by_batch: dict[str, Fraction] = {}
    redemption_count = 0
    total_redeemed_shares = 0
    total_exit_proceeds = 0  # 整数分
    gross_realized = Fraction(0, 1)
    fees_on_redeemed = Fraction(0, 1)

    for r in conn.execute(
        """
        SELECT batch_id, shares, exit_nav,
               cum_fee_num, cum_fee_den, gross_pnl_num, gross_pnl_den,
               net_pnl_num, net_pnl_den
        FROM redemptions
        """
    ):
        redemption_count += 1
        shares = int(r["shares"])
        total_redeemed_shares += shares
        total_exit_proceeds += shares * int(r["exit_nav"])
        fee = Fraction(int(r["cum_fee_num"]), int(r["cum_fee_den"]))
        gross = Fraction(int(r["gross_pnl_num"]), int(r["gross_pnl_den"]))
        net = Fraction(int(r["net_pnl_num"]), int(r["net_pnl_den"]))
        gross_realized += gross
        fees_on_redeemed += fee
        bid = r["batch_id"]
        fee_by_batch[bid] = fee_by_batch.get(bid, Fraction(0, 1)) + fee
        net_by_batch[bid] = net_by_batch.get(bid, Fraction(0, 1)) + net

    water_rows = conn.execute(
        "SELECT hwm, shares FROM water_levels ORDER BY hwm ASC"
    ).fetchall()

    # --- 按批装配（内存中 O(B)）：每份累计费 = (max(申购净值, 申购后最高净值)
    #     − 申购净值) / 5，与逐期重放严格等价；清仓批同口径显示。 ---
    batches_out: list[dict[str, Any]] = []
    total_subscribed_shares = 0
    total_subscription_cost = 0  # 整数分
    remaining_shares_total = 0
    fees_on_remaining = Fraction(0, 1)
    mtm_gross = Fraction(0, 1)

    for row in batch_rows:
        bid = row["batch_id"]
        sub_nav = int(row["sub_nav"])
        initial = int(row["initial_shares"])
        remaining = int(row["remaining_shares"])
        top = max_nav_after.get(bid)
        hwm_now = sub_nav if top is None or top < sub_nav else top
        cum_fps = Fraction(hwm_now - sub_nav, _FEE_DEN)
        fee_sum = fee_by_batch.get(bid, Fraction(0, 1))
        net_sum = net_by_batch.get(bid, Fraction(0, 1))
        batches_out.append(
            {
                "batch_id": bid,
                "sub_seq": int(row["sub_seq"]),
                "sub_nav": sub_nav,
                "initial_shares": initial,
                "remaining_shares": remaining,
                "redeemed_shares": initial - remaining,
                "hwm": hwm_now,
                "cumulative_fee_per_share": frac_obj(cum_fps),
                "redeemed_fee_total": frac_obj(fee_sum),
                "realized_net_pnl": frac_obj(net_sum),
                "created_at": row["created_at"],
            }
        )
        total_subscribed_shares += initial
        total_subscription_cost += initial * sub_nav
        remaining_shares_total += remaining
        fees_on_remaining += Fraction(remaining, 1) * cum_fps
        if latest_nav is not None:
            mtm_gross += Fraction(remaining * (latest_nav - sub_nav), 1)

    return {
        "batches": batches_out,
        "period_count": period_count,
        "latest_period_nav": latest_nav,
        "fees_charged_total": fees_charged_total,
        "redemption_count": redemption_count,
        "total_redeemed_shares": total_redeemed_shares,
        "total_exit_proceeds": total_exit_proceeds,
        "gross_realized": gross_realized,
        "fees_on_redeemed": fees_on_redeemed,
        "water_rows": water_rows,
        "total_subscribed_shares": total_subscribed_shares,
        "total_subscription_cost": total_subscription_cost,
        "remaining_shares_total": remaining_shares_total,
        "fees_on_remaining": fees_on_remaining,
        "mtm_gross": mtm_gross,
    }


def list_batches(conn) -> list[dict[str, Any]]:
    return _stream_book(conn)["batches"]


def list_periods(conn) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT receipt_json FROM periods ORDER BY seq ASC").fetchall()
    return [_load_receipt(r) for r in rows]


def list_redemptions(conn) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT receipt_json FROM redemptions ORDER BY seq ASC").fetchall()
    return [_load_receipt(r) for r in rows]


def list_events(conn, limit: int = 200) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT seq, kind, ref, payload_json, created_at FROM events ORDER BY seq DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [
        {
            "seq": int(r["seq"]),
            "kind": r["kind"],
            "ref": r["ref"],
            "payload": json.loads(r["payload_json"]),
            "created_at": r["created_at"],
        }
        for r in rows
    ]


def summary(conn) -> dict[str, Any]:
    """扣费前后损益对比 + 费账勾稽（精确分数，差额应为 0）。

    单次线性扫账（见 _stream_book）：SQLite 扫过的账目行数随
    批数 + 已结期数 + 赎回笔数之和线性增长；调用方保证同一读事务，
    即整份响应来自同一份已提交账面。
    """
    book = _stream_book(conn)
    batches = book["batches"]
    water_rows = book["water_rows"]

    total_subscription_cost = Fraction(book["total_subscription_cost"], 1)
    total_exit_proceeds = Fraction(book["total_exit_proceeds"], 1)

    gross_realized = book["gross_realized"]
    fees_on_redeemed = book["fees_on_redeemed"]
    net_realized = gross_realized - fees_on_redeemed

    fees_charged_total = book["fees_charged_total"]
    fees_on_remaining = book["fees_on_remaining"]

    # 勾稽：各期实际结费合计 −（赎回回执累计费合计 + 剩余份额按批累计费）。
    reconciliation_diff = fees_charged_total - (fees_on_redeemed + fees_on_remaining)

    latest_nav = book["latest_period_nav"]
    mtm_gross = book["mtm_gross"]
    mtm_net = mtm_gross - fees_on_remaining

    return {
        "unit": "金额单位：分（精确分数）；净值单位：费前每份整数分",
        "counts": {
            "batches": len(batches),
            "settled_periods": book["period_count"],
            "redemptions": book["redemption_count"],
            "water_level_accounts": len(water_rows),
        },
        "shares": {
            "total_subscribed": book["total_subscribed_shares"],
            "total_redeemed": book["total_redeemed_shares"],
            "remaining": book["remaining_shares_total"],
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
