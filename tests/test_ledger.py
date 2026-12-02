"""pytest 用例：与 scripts/selftest.py 同源语义的精简回归集。

运行：
    pip install -r requirements-dev.txt
    pytest -q
"""

from __future__ import annotations

import os
import tempfile
from fractions import Fraction
from pathlib import Path

import pytest

# 必须在导入 app 之前指定独立账本。
_TMP = Path(tempfile.mkdtemp(prefix="fee-ledger-pytest-"))
os.environ["LEDGER_DB"] = str(_TMP / "test.db")

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def frac(d: dict) -> Fraction:
    return Fraction(d["numerator"], d["denominator"])


def test_health_and_docs(client):
    assert client.get("/healthz").status_code == 200
    assert client.get("/docs").status_code == 200
    spec = client.get("/openapi.json").json()
    for path in ("/api/subscriptions", "/api/settlements", "/api/redemptions", "/api/summary"):
        assert path in spec["paths"]


def test_headline_demo_flow(client):
    r = client.post("/api/subscriptions",
                    json={"batch_id": "T-B1", "shares": 100, "nav": 100})
    assert r.status_code == 200
    assert r.json()["initial_hwm"] == 100

    r = client.post("/api/settlements", json={"period": "T-P1", "nav": 110})
    assert r.status_code == 200
    body = r.json()
    assert frac(body["total_fee"]) == Fraction(200)
    assert frac(body["levels"][0]["fee_per_share"]) == Fraction(2)

    # 同期同值取原回执。
    r2 = client.post("/api/settlements", json={"period": "T-P1", "nav": 110})
    assert r2.status_code == 200
    assert r2.json() == body
    assert r2.headers.get("x-idempotent-replay") == "true"

    # 同期改报退回。
    r = client.post("/api/settlements", json={"period": "T-P1", "nav": 112})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "period_value_conflict"

    # 部分赎回。
    r = client.post("/api/redemptions",
                    json={"batch_id": "T-B1", "shares": 40, "exit_nav": 115})
    assert r.status_code == 200
    red = r.json()
    assert frac(red["cumulative_fee"]) == Fraction(80)
    assert frac(red["gross_pnl"]) == Fraction(600)
    assert frac(red["net_pnl"]) == Fraction(520)
    assert red["remaining_shares"] == 60

    # 超余量整笔退回。
    r = client.post("/api/redemptions",
                    json={"batch_id": "T-B1", "shares": 99999, "exit_nav": 115})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "insufficient_remaining_shares"
    batches = client.get("/api/batches").json()["batches"]
    b1 = next(b for b in batches if b["batch_id"] == "T-B1")
    assert b1["remaining_shares"] == 60

    # 二期结费 + 清批 + 勾稽。
    r = client.post("/api/settlements", json={"period": "T-P2", "nav": 120})
    assert frac(r.json()["total_fee"]) == Fraction(120)
    r = client.post("/api/redemptions",
                    json={"batch_id": "T-B1", "shares": 60, "exit_nav": 125})
    red2 = r.json()
    assert frac(red2["cumulative_fee"]) == Fraction(240)
    assert frac(red2["net_pnl"]) == Fraction(1260)
    assert red2["periods_scanned"] == 2

    summary = client.get("/api/summary").json()
    assert summary["fee_ledger"]["reconciled"] is True
    assert frac(summary["fee_ledger"]["reconciliation_diff"]) == 0


def test_exact_fraction_and_grouping(client):
    client.post("/api/subscriptions", json={"batch_id": "F-G1", "shares": 3, "nav": 100})
    client.post("/api/subscriptions", json={"batch_id": "F-G2", "shares": 7, "nav": 100})
    r = client.post("/api/settlements", json={"period": "F-P1", "nav": 101})
    body = r.json()
    assert body["affected_water_levels"] == 1
    assert body["levels"][0]["shares"] == 10
    assert frac(body["total_fee"]) == Fraction(2)
    r = client.post("/api/redemptions",
                    json={"batch_id": "F-G1", "shares": 3, "exit_nav": 101})
    assert frac(r.json()["cumulative_fee"]) == Fraction(3, 5)
    assert frac(r.json()["net_pnl"]) == Fraction(12, 5)


def test_ordering(client):
    client.post("/api/subscriptions", json={"batch_id": "O-C1", "shares": 10, "nav": 100})
    r = client.post("/api/redemptions",
                    json={"batch_id": "O-C1", "shares": 4, "exit_nav": 105})
    assert frac(r.json()["cumulative_fee"]) == 0
    assert r.json()["periods_scanned"] == 0
    client.post("/api/settlements", json={"period": "O-P1", "nav": 110})
    r = client.post("/api/redemptions",
                    json={"batch_id": "O-C1", "shares": 6, "exit_nav": 110})
    assert frac(r.json()["cumulative_fee"]) == Fraction(12)


def test_validation(client):
    assert client.post("/api/subscriptions",
                       json={"batch_id": "X", "shares": 0, "nav": 100}).status_code == 422
    assert client.post("/api/redemptions",
                       json={"batch_id": "missing", "shares": 1, "exit_nav": 100}).status_code == 404
