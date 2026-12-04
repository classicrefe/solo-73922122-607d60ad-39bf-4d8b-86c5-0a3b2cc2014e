#!/usr/bin/env bash
# 溢水补记演示：实测缩窄本轮累计溢水范围 + 坏更正退回原账。
#
# 用法：
#   bash scripts/demo_overflow.sh [BASE_URL]
# 默认 BASE_URL=http://localhost:8000（即 docker compose 映射的端口）。
# 每一步都对应 http://localhost:8000/docs 里可手工点击的同一个接口。
# 脚本只依赖 curl 与 python3（用于美化 JSON / 取更正单 id）。
set -u

BASE="${1:-${BASE:-http://localhost:8000}}"
BODY_FILE="$(mktemp)"
trap 'rm -f "$BODY_FILE"' EXIT

# req METHOD PATH [JSON_BODY]：打印请求行、HTTP 状态码与美化后的响应体。
req() {
  local method="$1" path="$2" payload="${3:-}"
  if [ -n "$payload" ]; then
    RC="$(curl -sS -m 15 -o "$BODY_FILE" -w '%{http_code}' -X "$method" \
      "$BASE$path" -H 'Content-Type: application/json' --data "$payload")"
  else
    RC="$(curl -sS -m 15 -o "$BODY_FILE" -w '%{http_code}' -X "$method" \
      "$BASE$path")"
  fi
  printf '\n=== %s %s -> HTTP %s\n' "$method" "$path" "$RC"
  python3 -m json.tool "$BODY_FILE" 2>/dev/null || cat "$BODY_FILE"
}

# 从最近一次响应体取字段。
json_field() {
  python3 -c 'import json,sys
d=json.load(open(sys.argv[1]))
cur=d
for k in sys.argv[2].split("."):
    cur=cur[k]
print(cur)' "$BODY_FILE" "$1" 2>/dev/null || true
}

echo "############################################################"
echo "# 水运馆溢水补记演示  BASE=$BASE"
echo "# 故事：几次补水演示没量回收桶，收场时按倒入池口总量 + 全账"
echo "#       过程盘点本轮累计溢水；桶测/后续池量实测把范围缩窄。"
echo "############################################################"

# 0. 等待服务就绪（curl 自带重试，不依赖 sleep）
curl -sS --retry 30 --retry-connrefused --retry-delay 1 -o /dev/null "$BASE/pool" \
  && echo "服务已就绪：$BASE/pool" || { echo "服务不可达：$BASE"; exit 1; }

# 1. 标准演示场景
req POST /admin/reset '{"capacity":1000,"initial_level":600}'

# 2. 早先一次回水补记 [100,200]：溢水前池量不确定在 [700,800]
req POST /entries/backfill '{"direction":"in","amount_lo":100,"amount_hi":200}'

# 3. 溢水补记：本笔倒入池口 450 升，桶没量 -> 物理溢水 ∈ [150,250]
req POST /entries/overflow '{"poured_total":450}'

# 4. 查询本轮累计溢水最小/最大（两端各带一条全账见证过程）
req GET /overflow

# 5. 事后量了桶：提交更正，附本笔溢水闭区间 [180,220]（pending 预检）
req POST '/corrections?entry_id=2' \
  '{"poured_total":450,"overflow_lo":180,"overflow_hi":220}'
CID="$(json_field correction_id)"
echo ">> 更正单 #$CID 已提交（pending，不影响现账）"

req GET /overflow
echo ">> 上面仍应是 [150, 250]：pending 更正不参与核账"

req POST "/corrections/$CID/apply"
req GET /overflow
echo ">> 范围应缩窄为 [180, 220]（桶测区间与全账物理过程求交后的全局极值）"

# 6. 更正退回：再提交一个与物理过程不相容的桶测 [300,400]
req POST '/corrections?entry_id=2' \
  '{"poured_total":450,"overflow_lo":300,"overflow_hi":400}'
BAD_CID="$(json_field correction_id)"
req POST "/corrections/$BAD_CID/apply"
echo ">> 上面 apply 应返回 HTTP 422 ledger_infeasible，最早冲突为流水 #2"
req GET /overflow
echo ">> 累计范围必须仍是 [180, 220]：坏更正被拒，原账照用（更正退回）"

# 7. 第二个场景：后续池量实测反向约束早先溢水
req POST /admin/reset '{"capacity":1000,"initial_level":600}'
req POST /entries/backfill '{"direction":"in","amount_lo":0,"amount_hi":400}'
req POST /entries/overflow '{"poured_total":300}'
echo ">> 此刻累计溢水应为 [0, 300]（池前 x∈[600,1000]，o=max(0,x-700)）"
req GET /overflow
req POST /entries/backfill \
  '{"direction":"in","amount_lo":0,"amount_hi":0,"measured_after":950}'
echo ">> 追加后续实测池量 950：唯一可行过程是池前 650 -> 倒 300 后 950，未溢水"
req GET /overflow
echo ">> 累计范围应缩窄为 [0, 0]：后续实测约束了早先溢水"

# 8. 两闸放行仍以当前可行池量为准（此刻确定 950）
req POST /locks/intake '{"lock_id":1,"amount":950}'
echo ">> 1 闸取 950 应放行，池量落到 0"
req POST /locks/intake '{"lock_id":2,"amount":1}'
echo ">> 2 闸再取 1 应 HTTP 409 insufficient_water（最低池量 0 不够）"

# 9. 溢水补记的容量适用上限 2000 升
req POST /admin/reset '{"capacity":2001,"initial_level":1000}'
req POST /entries/overflow '{"poured_total":100}'
echo ">> 容量 2001 > 2000：应 HTTP 422 overflow_capacity_unsupported"

# 恢复标准场景并收尾查询
req POST /admin/reset '{"capacity":1000,"initial_level":600}'
req GET /pool
echo "############################################################"
echo "# 演示结束。可在 $BASE/docs 用 Swagger UI 重复以上每一步。"
echo "############################################################"
