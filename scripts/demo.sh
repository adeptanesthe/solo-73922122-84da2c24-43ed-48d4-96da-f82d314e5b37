#!/usr/bin/env bash
# =============================================================================
# 分批申赎高水位结费 —— 命令行演示动线（与 /docs 中手动操作完全一致）
#
# 前提：服务已启动，例如：
#   docker compose up --build        # 或本地：uvicorn app.main:app --port 8000
#
# 用法：
#   bash scripts/demo.sh                      # 对 http://127.0.0.1:8000 演示
#   BASE=http://127.0.0.1:8000 bash scripts/demo.sh
#
# 本脚本使用带时间戳的批次号/期号，可反复运行；每一步都会打印回执。
# =============================================================================
set -euo pipefail

BASE="${BASE:-http://127.0.0.1:8000}"
TAG="${TAG:-$(date +%Y%m%d%H%M%S)}"
B1="DEMO-${TAG}-B1"
B2="DEMO-${TAG}-B2"
P1="DEMO-${TAG}-P1"
P2="DEMO-${TAG}-P2"
P3="DEMO-${TAG}-P3"

# 美化 JSON（无 jq 依赖；--no-ensure-ascii 保留中文）
pretty() { python3 -m json.tool --no-ensure-ascii 2>/dev/null || cat; }

# post_json PATH JSON  —— 打印 HTTP 状态与美化后的响应
post_json() {
  local path="$1"; local body="$2"
  echo "----------------------------------------------------------------------"
  echo "POST ${path}"
  echo "请求: ${body}"
  local tmp; tmp="$(mktemp)"
  local code
  code="$(curl -sS -o "${tmp}" -w '%{http_code}' -X POST "${BASE}${path}" \
      -H 'Content-Type: application/json' --data "${body}")"
  echo "HTTP ${code}"
  pretty < "${tmp}"
  rm -f "${tmp}"
}

get_json() {
  echo "----------------------------------------------------------------------"
  echo "GET ${1}"
  curl -sS "${BASE}${1}" | pretty
}

echo "======================================================================"
echo " 分批申赎 · 高水位 20% 业绩费演示  BASE=${BASE}  TAG=${TAG}"
echo " 单位约定：净值为费前每份整数分（100 = 1.00 元/份）；费额为精确分数（分）"
echo "======================================================================"

get_json "/healthz"

# 1) 低位申购：1.00 元/份 申购 100 份，初始高水位 = 100
post_json "/api/subscriptions" "{\"batch_id\":\"${B1}\",\"shares\":100,\"nav\":100}"

# 2) 同水位第二批 50 份（用于展示“同水位多批合并为一个水位账”）
post_json "/api/subscriptions" "{\"batch_id\":\"${B2}\",\"shares\":50,\"nav\":100}"

# 3) 期末结费 P1：净值 1.10 元（110 分）
#    水位 100 聚合份额 150；差额 10；每份费 10×20% = 2 分；
#    本期总费 = 150 × 2 = 300 分。
post_json "/api/settlements" "{\"period\":\"${P1}\",\"nav\":110}"

# 4) 同期同值重报：应返回与第 3 步完全相同的原回执（响应头 X-Idempotent-Replay）
echo "----------------------------------------------------------------------"
echo "POST /api/settlements （同期同值重报，观察响应头）"
curl -sS -D - -o /tmp/replay.json -X POST "${BASE}/api/settlements" \
  -H 'Content-Type: application/json' --data "{\"period\":\"${P1}\",\"nav\":110}" \
  | grep -iE 'HTTP/|x-idempotent-replay' || true
pretty < /tmp/replay.json; rm -f /tmp/replay.json

# 5) 同期改报净值 112：应 409 整笔退回，原账照旧
post_json "/api/settlements" "{\"period\":\"${P1}\",\"nav\":112}"

# 6) 对 B1 部分赎回 40 份，退出净值 1.15 元（115 分）
#    B1 在 P1 被计费：每份累计费 2 分；退出 40 份 → 累计费 80 分；
#    费前损益 = 40×(115-100) = 600 分；扣费损益 = 600-80 = 520 分；剩余 60 份。
post_json "/api/redemptions" "{\"batch_id\":\"${B1}\",\"shares\":40,\"exit_nav\":115}"

# 7) 超余量赎回 99999 份：应 409 整笔退回，余量不变
post_json "/api/redemptions" "{\"batch_id\":\"${B1}\",\"shares\":99999,\"exit_nav\":115}"

# 8) 二期结费 P2：净值 1.20 元（120 分）
#    B1 剩余 60 份在水位 110（P1 已抬升），差额 10 → 费 60×2 = 120；
#    B2 仍有 50 份在水位 110（同一聚合账）→ 费 50×2 = 100；本期总费 220。
post_json "/api/settlements" "{\"period\":\"${P2}\",\"nav\":120}"

# 9) 赎回 B1 剩余 60 份，退出净值 1.25 元（125 分）
#    线性重放两期：每份累计费 2+2=4；累计费 60×4=240；
#    费前损益 60×(125-100)=1500；扣费损益 1260。
post_json "/api/redemptions" "{\"batch_id\":\"${B1}\",\"shares\":60,\"exit_nav\":125}"

# 10) 精确分数演示：新批 3 份 @100，P3 净值 101 → 总费 3×1×20% = 3/5 分
post_json "/api/subscriptions" "{\"batch_id\":\"${B2}-FRAC\",\"shares\":3,\"nav\":100}"
post_json "/api/settlements" "{\"period\":\"${P3}\",\"nav\":101}"
post_json "/api/redemptions" "{\"batch_id\":\"${B2}-FRAC\",\"shares\":3,\"exit_nav\":101}"

# 11) 账目与扣费前后对比
get_json "/api/summary"
get_json "/api/batches"

echo "======================================================================"
echo " 演示完成。可在 ${BASE}/docs 中重复以上操作（示例已预填到 Swagger）。"
echo " 关键勾稽：/api/summary -> fee_ledger.reconciled 应为 true、reconciliation_diff=0"
echo "======================================================================"
