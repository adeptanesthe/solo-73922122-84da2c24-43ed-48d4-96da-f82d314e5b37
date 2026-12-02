"""精确分数工具。

业务上每份差额是整数分，20% 计费后每份费可能是 1/5 分（例如差额 1 分、
3 份时总费 3/5 分）。因此全程使用 fractions.Fraction，落库为分子/分母，
回执同时给出分数对象、分数字符串和精确小数字符串。
"""

from __future__ import annotations

from decimal import Decimal, getcontext
from fractions import Fraction
from typing import Any

getcontext().prec = 40


def frac_obj(value: Fraction) -> dict[str, int]:
    """序列化为 JSON 友好的精确分数对象。"""
    return {"numerator": value.numerator, "denominator": value.denominator}


def frac_text(value: Fraction, unit: str = "分") -> str:
    """人类可读的精确费额，例如 3/5 分、200 分。"""
    return f"{value.numerator}/{value.denominator} {unit}" if value.denominator != 1 else f"{value.numerator} {unit}"


def frac_decimal(value: Fraction) -> str:
    """精确十进制字符串（本业务分母约尽于 5，至多一位小数；通用实现保留精度）。"""
    return str(Decimal(value.numerator) / Decimal(value.denominator))


def fen_to_yuan_text(value: Fraction) -> str:
    """把以「分」为单位的精确金额换算成「元」字符串。"""
    return frac_decimal(value / Fraction(100, 1))


def frac_from_row(num: int, den: int) -> Fraction:
    return Fraction(num, den)


def as_fraction_obj(data: Any) -> dict[str, int]:
    """把回执里的分数对象原样返回（用于模型校验）。"""
    return {"numerator": int(data["numerator"]), "denominator": int(data["denominator"])}
