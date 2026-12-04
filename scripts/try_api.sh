#!/usr/bin/env bash
# 原电梯台账 + 分段复核的可试跑 API 请求合集（依赖 curl，服务默认 http://localhost:8000）
# 用法：bash scripts/try_api.sh
# 说明：先打分段试算（此时缓存冷，首次 cache_hit=false），再查台账摘要，
#       保证「同版本只换段数不重读明细」的缓存现象可直接观察。
set -euo pipefail

BASE="${BASE:-http://localhost:8000}"
EID="EL-DEMO-01"

say() { printf '\n===== %s =====\n' "$1"; }

say "0. 健康检查"
curl -s "$BASE/health"; echo

say "1. 试算 k=4 段（服务启动后首次读台账，cache_hit=false，读逐日明细）"
curl -s -X POST "$BASE/api/segments/try" \
  -H 'Content-Type: application/json' \
  -d "{\"elevator_id\":\"$EID\",\"k\":4}"; echo

say "2. 只换段数再查 k=3（同版本，cache_hit=true，不重读逐日明细）"
curl -s -X POST "$BASE/api/segments/try" \
  -H 'Content-Type: application/json' \
  -d "{\"elevator_id\":\"$EID\",\"k\":3}"; echo

say "3. 再查 k=2（仍命中缓存）"
curl -s -X POST "$BASE/api/segments/try" \
  -H 'Content-Type: application/json' \
  -d "{\"elevator_id\":\"$EID\",\"k\":2}"; echo

say "4. 无可行分段：k=8 超出最大可行段数，返回说明而非报错"
curl -s -X POST "$BASE/api/segments/try" \
  -H 'Content-Type: application/json' \
  -d "{\"elevator_id\":\"$EID\",\"k\":8}"; echo

say "5. 台账摘要（60 天连续日期、缺报天数、完工日、版本号；与试算同一份已提交台账）"
curl -s "$BASE/api/elevators/$EID/ledger"; echo

say "6. 补报一个缺报日（2026-09-07，原本缺报），批量更正原子提交"
curl -s -X PUT "$BASE/api/elevators/$EID/outage" \
  -H 'Content-Type: application/json' \
  -d "{\"elevator_id\":\"$EID\",\"records\":[{\"date\":\"2026-09-07\",\"minutes\":118}]}"; echo

say "7. 补报后重查 k=4（版本号 +1，cache_hit=false，使用新台账）"
curl -s -X POST "$BASE/api/segments/try" \
  -H 'Content-Type: application/json' \
  -d "{\"elevator_id\":\"$EID\",\"k\":4}"; echo

say "8. 非法报文被拒（分钟越界 9999），原台账不变"
curl -s -o /tmp/try_api_bad.json -w 'HTTP %{http_code}\n' -X PUT "$BASE/api/elevators/$EID/outage" \
  -H 'Content-Type: application/json' \
  -d "{\"elevator_id\":\"$EID\",\"records\":[{\"date\":\"2026-09-07\",\"minutes\":9999}]}"
cat /tmp/try_api_bad.json; echo

say "9. 再看台账摘要，确认补报已生效、非法请求未改动数据（缺报 4 -> 3）"
curl -s "$BASE/api/elevators/$EID/ledger"; echo
