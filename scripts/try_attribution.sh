#!/usr/bin/env bash
# 改归属 / 改报冲突退回 的端到端可试跑请求合集（依赖 curl；服务默认 http://localhost:8000）
#
# 用法：
#   docker compose up --build -d        # 容器启动时自动灌演示数据
#   bash scripts/try_attribution.sh
#   # 本地：ELEVATOR_DB=/tmp/demo.db python seed_demo.py
#   #       ELEVATOR_DB=/tmp/demo.db .venv/bin/uvicorn app.main:app --port 8000
#
# 脚本自带关键断言：409 响应必须指明电梯+日期、冲突整批退回后版本号不变、
# 被退回的外报不得进入源账、改归属后两部电梯摘要按新归属出数、直登优先。
# 可重复执行：所有成功写请求都是 upsert / 整份替换，冲突请求每次都应被拒。
set -euo pipefail

BASE="${BASE:-http://localhost:8000}"
VENDOR="VENDOR-A"
R1="RPT-REUSE-01"        # 种子编号：30 份日报（2026-09-01..09-30），初始 15+15 归属
R2="RPT-CONFLICT-02"
R3="RPT-CONFLICT-03"
R4="RPT-UNATTRIBUTED-04"
BAD="RPT-BAD-OVERLAP"
A1="EL-ATT-01"
A2="EL-ATT-02"

RESP_FILE="$(mktemp)"
LEDGER_FILE="$(mktemp)"
trap 'rm -f "$RESP_FILE" "$LEDGER_FILE"' EXIT

PASS=0
FAIL=0

say() { printf '\n===== %s =====\n' "$1"; }

ok()  { printf '  [PASS] %s\n' "$1"; PASS=$((PASS + 1)); }
bad() { printf '  [FAIL] %s\n' "$1"; FAIL=$((FAIL + 1)); }

# put_json <path> <json-body>：发 PUT，打印响应与 HTTP 状态；状态码写入全局 STATUS
put_json() {
  local path="$1" body="$2"
  STATUS="$(curl -sS -o "$RESP_FILE" -w '%{http_code}' -X PUT "$BASE$path" \
    -H 'Content-Type: application/json' --data "$body")"
  printf 'PUT %s\n  -> HTTP %s\n' "$path" "$STATUS"
  sed 's/^/  /' "$RESP_FILE"; echo
}

get_json() {
  local path="$1"
  printf 'GET %s\n' "$path"
  curl -sS "$BASE$path" | sed 's/^/  /'; echo
}

# 取电梯台账摘要并压成无空白 JSON（便于 grep 断言），同时写入 LEDGER_FILE
ledger_compact() {
  curl -sS "$BASE/api/elevators/$1/ledger" | tr -d ' \n' > "$LEDGER_FILE"
  cat "$LEDGER_FILE"; echo
}

ledger_version_of() {
  curl -sS "$BASE/api/elevators/$1/ledger" \
    | grep -oE '"ledger_version"[": ]+[0-9]+' | grep -oE '[0-9]+' | head -1
}

# assert_contains <file> <regex> <说明>
assert_contains() {
  local file="$1" pattern="$2" label="$3"
  if grep -Eq "$pattern" "$file"; then ok "$label"; else bad "$label（未匹配 /$pattern/）"; fi
}

# compact_trial <elevator> <k>：分段试算并把压缩 JSON 写入 RESP_FILE
compact_trial() {
  curl -sS -X POST "$BASE/api/segments/try" -H 'Content-Type: application/json' \
    -d "{\"elevator_id\":\"$1\",\"k\":$2}" | tr -d ' \n' > "$RESP_FILE"
  cat "$RESP_FILE"; echo
}

# ---------------------------------------------------------------------------
say "0. 健康检查"
curl -sS "$BASE/health"; echo

# ---------------------------------------------------------------------------
say "1. 种子初始归属：$VENDOR/$R1 = $A1 [09-01,09-16) + $A2 [09-16,10-01)（含起不含止，首尾相接）"
get_json "/api/vendors/$VENDOR/reports/$R1/attribution"

say "2. $R1 外报源账与解析状态（30 份，2 份 null 缺报；应全部 effective）"
get_json "/api/vendors/$VENDOR/reports/$R1/records"

say "3. 改归属前两部电梯台账：$A1 15 天(14 实报/1 缺)，$A2 15 天(14 实报/1 缺)"
echo "--- $A1 ---"; ledger_compact "$A1"
assert_contains "$LEDGER_FILE" '"total_days":15' "$A1 初始 15 天"
assert_contains "$LEDGER_FILE" '"missing_days":1' "$A1 初始缺报 1"
echo "--- $A2 ---"; ledger_compact "$A2"
assert_contains "$LEDGER_FILE" '"total_days":15' "$A2 初始 15 天"
assert_contains "$LEDGER_FILE" '"missing_days":1' "$A2 初始缺报 1"
V_A1_BEFORE="$(ledger_version_of "$A1")"
V_A2_BEFORE="$(ledger_version_of "$A2")"

# ---------------------------------------------------------------------------
say "4. 改归属（整份替换）：改成 20+10 —— $A1 [09-01,09-21)，$A2 [09-21,10-01)"
put_json "/api/vendors/$VENDOR/reports/$R1/attribution" \
  "{\"vendor_id\":\"$VENDOR\",\"report_no\":\"$R1\",\"attributions\":[
    {\"elevator_id\":\"$A1\",\"start_date\":\"2026-09-01\",\"end_date\":\"2026-09-21\"},
    {\"elevator_id\":\"$A2\",\"start_date\":\"2026-09-21\",\"end_date\":\"2026-10-01\"}
  ]}"
[ "$STATUS" = "200" ] && ok "改归属提交成功 HTTP 200" || bad "改归属期望 200，实际 $STATUS"
assert_contains "$RESP_FILE" '"effective_records": *30' "30 份日报全部按新归属落梯"
assert_contains "$RESP_FILE" '"unattributed_records": *0' "无遗漏的无归属日报"

say "5. 改归属后立即分段试算 $A1 k=1（缓存已随归属提交失效：首次 cache_hit=false）"
compact_trial "$A1" 1
assert_contains "$RESP_FILE" '"feasible":true' "$A1 分段可行"
assert_contains "$RESP_FILE" '"reported_days":19' "分段只按 19 个实报日拟合（09-05 null 剔除）"
assert_contains "$RESP_FILE" '"cache_hit":false' "归属变更后首次试算缓存未命中"
compact_trial "$A1" 1
assert_contains "$RESP_FILE" '"cache_hit":true' "同版本再查不重读明细、缓存命中"

say "6. 改好后两边都按新归属出数：$A1 应为 20 天(19 实报/1 缺)，$A2 应为 10 天(9 实报/1 缺)"
echo "--- $A1 ---"; ledger_compact "$A1"
assert_contains "$LEDGER_FILE" '"total_days":20' "$A1 台账天数随迁入变为 20"
assert_contains "$LEDGER_FILE" '"reported_days":19' "$A1 实报 19"
assert_contains "$LEDGER_FILE" '"missing_days":1' "$A1 缺报 1"
V_A1_AFTER_MOVE="$(ledger_version_of "$A1")"
[ "$V_A1_BEFORE" != "$V_A1_AFTER_MOVE" ] && ok "$A1 版本号随迁账 +1（$V_A1_BEFORE -> $V_A1_AFTER_MOVE）" || bad "$A1 版本未变"

echo "--- $A2 ---"; ledger_compact "$A2"
assert_contains "$LEDGER_FILE" '"total_days":10' "$A2 台账天数随迁出变为 10"
assert_contains "$LEDGER_FILE" '"reported_days":9' "$A2 实报 9（09-25 null 剔除）"
assert_contains "$LEDGER_FILE" '"missing_days":1' "$A2 缺报 1"
V_A2_AFTER_MOVE="$(ledger_version_of "$A2")"
[ "$V_A2_BEFORE" != "$V_A2_AFTER_MOVE" ] && ok "$A2 版本号随迁账 +1（$V_A2_BEFORE -> $V_A2_AFTER_MOVE）" || bad "$A2 版本未变"

# ---------------------------------------------------------------------------
say "7. 重叠区间被拒（同一维保商同一编号不得重叠），HTTP 422"
put_json "/api/vendors/$VENDOR/reports/$BAD/attribution" \
  "{\"vendor_id\":\"$VENDOR\",\"report_no\":\"$BAD\",\"attributions\":[
    {\"elevator_id\":\"$A1\",\"start_date\":\"2026-09-01\",\"end_date\":\"2026-09-20\"},
    {\"elevator_id\":\"$A2\",\"start_date\":\"2026-09-10\",\"end_date\":\"2026-09-30\"}
  ]}"
[ "$STATUS" = "422" ] && ok "重叠归属 HTTP 422" || bad "重叠归属期望 422，实际 $STATUS"
assert_contains "$RESP_FILE" '重叠' "422 报文说明区间重叠"

# ---------------------------------------------------------------------------
say "8. 冲突退回（改归属触发）：先给 $R2 报 09-10（此时无归属，留源账）"
put_json "/api/vendors/$VENDOR/reports/$R2/records" \
  "{\"vendor_id\":\"$VENDOR\",\"report_no\":\"$R2\",\"records\":[{\"date\":\"2026-09-10\",\"minutes\":77}]}"
[ "$STATUS" = "200" ] && ok "$R2 外报提交成功（暂无归属）" || bad "$R2 外报提交失败 $STATUS"
assert_contains "$RESP_FILE" '"unattributed_records": *1' "无归属日报留在源账"

V_A1_BEFORE_CONFLICT="$(ledger_version_of "$A1")"
say "9. 把 $R2 归属到 $A1 的 2026-09-10 —— 与 $R1 同日外报撞梯同日，应 409 整批退回"
put_json "/api/vendors/$VENDOR/reports/$R2/attribution" \
  "{\"vendor_id\":\"$VENDOR\",\"report_no\":\"$R2\",\"attributions\":[
    {\"elevator_id\":\"$A1\",\"start_date\":\"2026-09-10\",\"end_date\":\"2026-09-11\"}
  ]}"
if [ "$STATUS" = "409" ]; then ok "冲突归属 HTTP 409"; else bad "冲突归属期望 409，实际 $STATUS"; fi
assert_contains "$RESP_FILE" "\"elevator_id\": *\"$A1\"" "冲突指明电梯 $A1"
assert_contains "$RESP_FILE" '"report_date": *"2026-09-10"' "冲突指明日期 2026-09-10"
assert_contains "$RESP_FILE" "$R1" "冲突涉及既有编号 $R1"
assert_contains "$RESP_FILE" "$R2" "冲突涉及本批编号 $R2"
V_A1_AFTER_CONFLICT="$(ledger_version_of "$A1")"
if [ "$V_A1_BEFORE_CONFLICT" = "$V_A1_AFTER_CONFLICT" ]; then
  ok "退回后 $A1 版本不变（$V_A1_AFTER_CONFLICT），台账照旧"
else
  bad "退回后版本变化 $V_A1_BEFORE_CONFLICT -> $V_A1_AFTER_CONFLICT"
fi
say "  检查 $R2 归属表：被退回的 09-10 区间不得存在"
curl -sS "$BASE/api/vendors/$VENDOR/reports/$R2/attribution" > "$RESP_FILE"
sed 's/^/  /' "$RESP_FILE"; echo
if grep -q '2026-09-10' "$RESP_FILE"; then bad "冲突归属竟已写入"; else ok "冲突归属已随事务回滚，归属表无 09-10"; fi

# ---------------------------------------------------------------------------
say "10. 化解：给 $R2 补 10-05 日报，并把归属放到 $A1 的 2026-10-05（与 $R1 日期不撞）"
put_json "/api/vendors/$VENDOR/reports/$R2/records" \
  "{\"vendor_id\":\"$VENDOR\",\"report_no\":\"$R2\",\"records\":[{\"date\":\"2026-10-05\",\"minutes\":88}]}"
[ "$STATUS" = "200" ] && ok "$R2 补报 10-05 成功" || bad "$R2 补报失败 $STATUS"
put_json "/api/vendors/$VENDOR/reports/$R2/attribution" \
  "{\"vendor_id\":\"$VENDOR\",\"report_no\":\"$R2\",\"attributions\":[
    {\"elevator_id\":\"$A1\",\"start_date\":\"2026-10-05\",\"end_date\":\"2026-10-06\"}
  ]}"
[ "$STATUS" = "200" ] && ok "无冲突归属提交成功 HTTP 200" || bad "化解归属期望 200，实际 $STATUS"
assert_contains "$RESP_FILE" '"effective_records": *1' "$R2 的 10-05 入 $A1 台账"
assert_contains "$RESP_FILE" '"unattributed_records": *1' "$R2 的 09-10 仍无归属、留源账"
get_json "/api/vendors/$VENDOR/reports/$R2/records"

# ---------------------------------------------------------------------------
say "11. 冲突退回（改报触发）：先给 $R1 增加 11-11 的归属区间（当时 $R1 无该日报）"
put_json "/api/vendors/$VENDOR/reports/$R1/attribution" \
  "{\"vendor_id\":\"$VENDOR\",\"report_no\":\"$R1\",\"attributions\":[
    {\"elevator_id\":\"$A1\",\"start_date\":\"2026-09-01\",\"end_date\":\"2026-09-21\"},
    {\"elevator_id\":\"$A2\",\"start_date\":\"2026-09-21\",\"end_date\":\"2026-10-01\"},
    {\"elevator_id\":\"$A1\",\"start_date\":\"2026-11-11\",\"end_date\":\"2026-11-12\"}
  ]}"
[ "$STATUS" = "200" ] && ok "$R1 增加 11-11 区间成功" || bad "$R1 扩展归属失败 $STATUS"

say "12. 让 $R3 的 11-11 外报先落到 $A1 11-11（成功提交）"
put_json "/api/vendors/$VENDOR/reports/$R3/records" \
  "{\"vendor_id\":\"$VENDOR\",\"report_no\":\"$R3\",\"records\":[{\"date\":\"2026-11-11\",\"minutes\":55}]}"
put_json "/api/vendors/$VENDOR/reports/$R3/attribution" \
  "{\"vendor_id\":\"$VENDOR\",\"report_no\":\"$R3\",\"attributions\":[
    {\"elevator_id\":\"$A1\",\"start_date\":\"2026-11-11\",\"end_date\":\"2026-11-12\"}
  ]}"
[ "$STATUS" = "200" ] && ok "$R3 11-11 落账成功" || bad "$R3 归属失败 $STATUS"
assert_contains "$RESP_FILE" '"effective_records": *1' "$R3 外报生效"

V_A1_BEFORE_REPORT_CONFLICT="$(ledger_version_of "$A1")"
say "13. 再给 $R1 成批补报 2026-11-11=120 —— 两条外报撞 $A1 11-11，应 409 整批退回"
put_json "/api/vendors/$VENDOR/reports/$R1/records" \
  "{\"vendor_id\":\"$VENDOR\",\"report_no\":\"$R1\",\"records\":[{\"date\":\"2026-11-11\",\"minutes\":120}]}"
if [ "$STATUS" = "409" ]; then ok "改报冲突 HTTP 409"; else bad "改报冲突期望 409，实际 $STATUS"; fi
assert_contains "$RESP_FILE" "\"elevator_id\": *\"$A1\"" "冲突指明电梯 $A1"
assert_contains "$RESP_FILE" '"report_date": *"2026-11-11"' "冲突指明日期 2026-11-11"
assert_contains "$RESP_FILE" "$R1" "冲突涉及本批 $R1"
assert_contains "$RESP_FILE" "$R3" "冲突涉及已入账 $R3"
V_A1_AFTER_REPORT_CONFLICT="$(ledger_version_of "$A1")"
if [ "$V_A1_BEFORE_REPORT_CONFLICT" = "$V_A1_AFTER_REPORT_CONFLICT" ]; then
  ok "改报退回后 $A1 版本不变（$V_A1_AFTER_REPORT_CONFLICT），台账照旧"
else
  bad "改报退回后版本变化 $V_A1_BEFORE_REPORT_CONFLICT -> $V_A1_AFTER_REPORT_CONFLICT"
fi

say "14. 核验源账：被退回的 $R1 不得出现 11-11；$R3 的 11-11 仍在且 effective"
curl -sS "$BASE/api/vendors/$VENDOR/reports/$R1/records" | tr -d ' \n' > "$RESP_FILE"
if grep -q '"date":"2026-11-11"' "$RESP_FILE"; then bad "$R1 源账竟含被退回的 11-11"; else ok "$R1 源账无 11-11（整批回滚）"; fi
curl -sS "$BASE/api/vendors/$VENDOR/reports/$R3/records" | tr -d ' \n' > "$RESP_FILE"
assert_contains "$RESP_FILE" \
  "\"date\":\"2026-11-11\",\"minutes\":55,\"elevator_id\":\"$A1\",\"landing_state\":\"effective\"" \
  "$R3 的 11-11 外报与台账保持有效"

# ---------------------------------------------------------------------------
say "15. 完全没有归属的外报只留源账（$R4 2026-12-25），不触碰任何电梯台账"
put_json "/api/vendors/$VENDOR/reports/$R4/records" \
  "{\"vendor_id\":\"$VENDOR\",\"report_no\":\"$R4\",\"records\":[{\"date\":\"2026-12-25\",\"minutes\":30}]}"
[ "$STATUS" = "200" ] && ok "$R4 提交成功" || bad "$R4 提交失败 $STATUS"
assert_contains "$RESP_FILE" '"unattributed_records": *1' "无归属计数 1"
assert_contains "$RESP_FILE" '"affected_elevators": *\[\]' "不影响任何电梯版本/台账"
get_json "/api/vendors/$VENDOR/reports/$R4/records"

# ---------------------------------------------------------------------------
say "16. 原接口直登优先：对 $A1 的 2026-09-10 用原接口登记 null（缺报）"
put_json "/api/elevators/$A1/outage" \
  "{\"elevator_id\":\"$A1\",\"records\":[{\"date\":\"2026-09-10\",\"minutes\":null}]}"
[ "$STATUS" = "200" ] && ok "原接口直登成功" || bad "原接口直登失败 $STATUS"

say "17. 直登后立即分段试算 $A1 k=1（缓存已失效：首次 cache_hit=false；实报 20）"
compact_trial "$A1" 1
assert_contains "$RESP_FILE" '"feasible":true' "$A1 分段可行"
assert_contains "$RESP_FILE" '"reported_days":20' "分段实报天数不含两个 null（09-05 外报缺 + 09-10 直登缺）"
assert_contains "$RESP_FILE" '"cache_hit":false' "直登提交后首次试算缓存未命中"

say "18. $A1 摘要：共 22 天（R1 九月 20 + R2 10-05 + R3 11-11），09-10 被直登为 null"
ledger_compact "$A1"
assert_contains "$LEDGER_FILE" '"total_days":22' "$A1 总天数 22"
assert_contains "$LEDGER_FILE" '"reported_days":20' "$A1 实报 20"
assert_contains "$LEDGER_FILE" '"missing_days":2' "$A1 缺报 2（直登 null 仍算缺报）"

say "19. $R1 的 09-10 外报仍在源账，但落账状态变为 direct_priority（有效台账用直登 null）"
curl -sS "$BASE/api/vendors/$VENDOR/reports/$R1/records" | tr -d ' \n' > "$RESP_FILE"
assert_contains "$RESP_FILE" \
  "\"date\":\"2026-09-10\",\"minutes\":[0-9]+,\"elevator_id\":\"$A1\",\"landing_state\":\"direct_priority\"" \
  "外报被同梯同日直登优先遮蔽"

say "20. $A2 最终仍按新归属出数（10 天、9 实报、1 缺）"
ledger_compact "$A2"
assert_contains "$LEDGER_FILE" '"total_days":10' "$A2 总天数 10"
assert_contains "$LEDGER_FILE" '"reported_days":9' "$A2 实报 9"
assert_contains "$LEDGER_FILE" '"missing_days":1' "$A2 缺报 1"

say "21. 维保商下全部报表编号一览"
get_json "/api/vendors/$VENDOR/reports"

# ---------------------------------------------------------------------------
printf '\n========== 试跑断言汇总：PASS=%d FAIL=%d ==========\n' "$PASS" "$FAIL"
if [ "$FAIL" -ne 0 ]; then
  echo "存在失败断言，请查看上方 [FAIL] 与响应体。"
  exit 1
fi
echo "全部关键断言通过：改归属迁移、两类冲突 409 退回、源账/台账回滚、无归属留源账、直登优先均符合预期。"
