"""FastAPI 请求体与回执模型（同时用于 /docs 的 schema 展示）。"""

from __future__ import annotations

from typing import Any, Optional, Union

from pydantic import BaseModel, Field, field_validator


# ---------- 精确分数 ----------

class Frac(BaseModel):
    numerator: int = Field(description="分子")
    denominator: int = Field(gt=0, description="分母（恒为正）")


# ---------- 请求 ----------

class SubscriptionIn(BaseModel):
    """申购接单：每批一笔，正整数份额 + 费前整数分申购净值。"""

    batch_id: Optional[str] = Field(
        default=None,
        min_length=1,
        max_length=64,
        pattern=r"^[A-Za-z0-9_\-.:]+$",
        description="批次号；留空则由台账按入账序号生成 B-000001 形式",
        examples=["DEMO-B1"],
    )
    shares: int = Field(..., ge=1, description="申购份额，必须为正整数", examples=[100])
    nav: int = Field(
        ...,
        ge=1,
        description="申购净值：费前、每份、整数分（100 = 1.00 元/份），同时作为该批初始高水位",
        examples=[100],
    )

    @field_validator("shares", "nav")
    @classmethod
    def _reject_bool_and_float(cls, v: int) -> int:
        # Pydantic 已保证 int；这里额外明确拒绝布尔语义之外的奇怪输入。
        if isinstance(v, bool):
            raise ValueError("必须是整数，不能是布尔值")
        return int(v)


class SettlementIn(BaseModel):
    """期末结费录入：期号 + 费前整数分净值。

    同期同值重报返回原回执；同期异值整笔退回（HTTP 409），原账照旧。
    """

    period: Union[int, str] = Field(
        ...,
        description="期号，整数或字符串均可，统一按字符串记账，例如 2024-W01 / 1 / DEMO-P1",
        examples=["DEMO-P1"],
    )
    nav: int = Field(..., ge=1, description="期末净值：费前、每份、整数分", examples=[110])

    @field_validator("period")
    @classmethod
    def _period_nonempty(cls, v: Union[int, str]) -> Union[int, str]:
        if isinstance(v, str) and not v.strip():
            raise ValueError("期号不能为空")
        return v


class RedemptionIn(BaseModel):
    """按批赎回：填批次、赎回份额与退出净值。

    赎回份额超过该批余量时整笔退回（HTTP 409），不产生任何账目。
    """

    batch_id: str = Field(
        ..., min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_\-.:]+$",
        description="要赎回的批次号", examples=["DEMO-B1"],
    )
    shares: int = Field(..., ge=1, description="赎回份额，正整数；超出余量则整笔退回", examples=[40])
    exit_nav: int = Field(..., ge=1, description="退出净值：费前、每份、整数分", examples=[115])

    @field_validator("shares", "exit_nav")
    @classmethod
    def _reject_bool(cls, v: int) -> int:
        if isinstance(v, bool):
            raise ValueError("必须是整数，不能是布尔值")
        return int(v)


# ---------- 回执 ----------

class SubscriptionReceipt(BaseModel):
    receipt_type: str = "subscription"
    batch_id: str
    seq: int
    shares: int
    subscription_nav: int
    initial_hwm: int
    remaining_shares: int
    unit: str
    message: str


class LevelFee(BaseModel):
    hwm_before: int = Field(description="结费前该水位（整数分）")
    nav: int = Field(description="本期净值（整数分）")
    shares: int = Field(description="该水位聚合账上的剩余份额合计")
    diff: int = Field(description="每份差额 = nav - hwm_before（整数分）")
    fee_per_share: Frac = Field(description="每份业绩费 = diff × 20% = diff/5（分/份，精确分数）")
    fee: Frac = Field(description="该水位本期总费 = shares × diff / 5（分，精确分数）")


class SettlementReceipt(BaseModel):
    receipt_type: str = "period_settlement"
    period: str
    seq: int
    nav: int
    unit: str
    fee_rate: str
    total_fee: Frac = Field(description="本期总费（分，精确分数）")
    total_fee_text: str
    total_fee_decimal: str
    total_fee_yuan: str
    affected_water_levels: int = Field(description="本次被跨越并抬升的水位账户数（与同水位批数无关）")
    water_accounts_read: int = Field(description="结费时读取的水位账户总数（不同高水位值的数量）")
    levels: list[LevelFee]
    replayed: bool = Field(default=False, description="是否为同期同值重报（取原回执）")
    message: str


class RedeemFeeBreakdown(BaseModel):
    period: str
    hwm_before: int
    nav: int
    diff: int
    fee_per_share: Frac
    fee_for_redeemed_shares: Frac = Field(description="该期对本次退出份额分摊的费 = 赎回份额 × diff/5")


class RedemptionReceipt(BaseModel):
    receipt_type: str = "redemption"
    redemption_id: str
    seq: int
    batch_id: str
    redeemed_shares: int
    subscription_nav: int
    exit_nav: int
    current_hwm: int
    cumulative_fee: Frac = Field(description="退出份额累计业绩费（分，精确分数；按已结期数线性重放）")
    cumulative_fee_text: str
    cumulative_fee_decimal: str
    cumulative_fee_yuan: str
    gross_pnl: Frac = Field(description="费前损益 = 赎回份额 × (退出净值 - 申购净值)（分）")
    gross_pnl_text: str
    net_pnl: Frac = Field(description="扣费损益 = 费前损益 - 退出份额累计费（分）")
    net_pnl_text: str
    net_pnl_decimal: str
    net_pnl_yuan: str
    remaining_shares: int
    periods_scanned: int = Field(description="出本回执时线性扫描的适用已结期数（O(已结期数)）")
    fee_period_count: int = Field(description="其中实际抬高水位并产生每份费的期数")
    fee_breakdown: list[RedeemFeeBreakdown]
    message: str


class ErrorBody(BaseModel):
    code: str
    message: str
    details: dict[str, Any] = {}


class ErrorResponse(BaseModel):
    error: ErrorBody
